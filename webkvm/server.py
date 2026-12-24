import asyncio
import contextlib
import errno
import functools
import ipaddress
import json
import logging
import pathlib
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from aiohttp import WSCloseCode, WSMsgType, web

from . import auth, config
from .audio import AudioPipeline
from .ch9329 import CH9329
from .mic import MicSink
from .pipeline import FFmpegPipeline, PipelineError
from .video import VideoPipeline, list_devices, list_modes

log = logging.getLogger(__name__)

STATIC = pathlib.Path(__file__).parent / "static"
COOKIE = "webkvm_session"
PUBLIC_PATHS = ("/login",)
NO_CACHE = {"Cache-Control": "no-store"}
# 禁止被任何頁面以框架嵌入：同站的其他來源嵌入時 Cookie 照樣送出，可誘騙操作者把點擊與按鍵送到被控端
NO_FRAMING = {"Content-Security-Policy": "frame-ancestors 'none'", "X-Frame-Options": "DENY",
              # 以 window.open 開啟本站的其他來源拿不到視窗的控制權，無法之後再切換網址或焦點
              "Cross-Origin-Opener-Policy": "same-origin"}
BODY_TIMEOUT = 15  # 秒；讀取請求內容的時限
WS_SESSION_ENDED = 4401  # WebSocket 關閉代碼：session 已登出或到期
MAX_ANON_CONNECTIONS = 256  # 尚未出示有效 session 的連線上限，超過時關閉其中最舊的
HID_SILENCE = 3.0  # 瀏覽器按著按鍵卻這麼久沒有任何訊息（正常每秒 ping 一次），視為斷線並放開
LOGIN_MAX_PENDING = 4  # 全域同時驗證中的登入上限，超過直接拒絕而不排隊
HID_MAX_PENDING = 50000  # HID 佇列上限（見 CH9329.overfilled_by）；約 250 萬字，正常使用不會達到
STATUS_SEND_TIMEOUT = 5  # 秒；HID 連線超過這個時間仍收不下狀態就中斷

K_CFG = web.AppKey("cfg", config.Config)
K_DATA = web.AppKey("data_dir", pathlib.Path)
K_PWHASH = web.AppKey("pw_hash", str)
K_SECURE = web.AppKey("secure", bool)
K_SESSIONS = web.AppKey("sessions", auth.Sessions)
K_LIMITER = web.AppKey("limiter", auth.LoginLimiter)
K_PROXIES = web.AppKey("trusted_proxies", tuple)
K_HID = web.AppKey("hid", CH9329)
K_VIDEO = web.AppKey("video", VideoPipeline)
K_AUDIO = web.AppKey("audio", AudioPipeline)
K_MIC = web.AppKey("mic", MicSink)
K_HID_WS = web.AppKey("hid_ws", dict)  # ws → 開啟它的 request


def _same_origin(request):
    """Origin 須與請求的主機及協定都相同；只比對主機的話，同一主機上偽造的 http 頁面也會通過。"""
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.netloc != request.host:
        return False
    if parts.scheme == "https":
        return True
    # http 只在伺服器自己不做 TLS 時才可能是本站：明確設定 secure_cookie = false，
    # 或直接從本機連線（瀏覽器在 localhost 的 http 下也接受 Secure Cookie）
    cfg = request.app[K_CFG].server
    return parts.scheme == "http" and not cfg.tls and (not cfg.secure_cookie or _is_loopback(parts.hostname))


def _is_loopback(host):
    if not host:
        return False
    ip = _parse_ip(host)
    return host == "localhost" or host.endswith(".localhost") or (ip is not None and ip.is_loopback)


def _parse_proxies(entries):
    """把 [server] trusted_proxies（IP 或網段）轉成 ip_network；格式錯誤時拋出 ValueError。"""
    if isinstance(entries, str):
        entries = [entries]
    nets = []
    for entry in entries:
        try:
            nets.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError:
            raise ValueError(f"[server] trusted_proxies 中無效的位址: {entry!r}") from None
    return tuple(nets)


def _parse_ip(value):
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _client_ip(request):
    """登入失敗鎖定所用的客戶端 IP。

    只有 TCP 對端在 trusted_proxies 中時才採用 X-Forwarded-For：由右往左跳過受信任的代理，
    取第一個不受信任的位址（最右邊的項目由受信任代理加上，客戶端無法偽造）。
    其餘情況一律使用 TCP 對端位址。
    """
    remote = request.remote or "?"
    proxies = request.app[K_PROXIES]
    client = _parse_ip(remote)
    if client is None or not any(client in net for net in proxies):
        return remote
    hops = [h for v in request.headers.getall("X-Forwarded-For", ()) for h in v.split(",")]
    for hop in reversed(hops):
        ip = _parse_ip(hop)
        if ip is None:
            break
        client = ip
        if not any(ip in net for net in proxies):
            break
    return str(client)


class AnonConnections:
    """限制尚未登入的連線數，避免未登入者用光檔案描述子。

    從 accept 起就列管，因此 TLS 握手未完成或一直不送請求的連線也算在內。達上限時關閉最舊的
    而不是拒絕新的，佔著連線不放的人就無法把操作者擋在外面。連線送出帶有效 session 的請求後不再列管。
    """

    def __init__(self, limit=MAX_ANON_CONNECTIONS):
        self._limit = limit
        self._socks = {}  # 依接受順序排列
        self._evicted = set()  # 已 shutdown 但 transport 尚未關閉

    def add(self, sock):
        for s in [s for s in self._socks if s.fileno() == -1]:
            del self._socks[s]
        self._evicted = {s for s in self._evicted if s.fileno() != -1}
        if len(self._socks) >= self._limit:
            oldest = next(iter(self._socks))
            del self._socks[oldest]
            # 只 shutdown 不 close：描述子仍由 asyncio 的 transport 持有，由它讀到 EOF 後關閉
            with contextlib.suppress(OSError):
                oldest.shutdown(socket.SHUT_RDWR)
            self._evicted.add(oldest)
        self._socks[sock] = None

    @staticmethod
    def _find(socks, transport):
        sock = transport.get_extra_info("socket") if transport else None
        fd = sock.fileno() if sock else -1
        return next((s for s in socks if s.fileno() == fd), None) if fd != -1 else None

    def release(self, transport):
        self._socks.pop(self._find(self._socks, transport), None)

    def evicted(self, transport):
        """連線已被淘汰卻還在處理先前收下的請求（TLS 下 aiohttp 暫停讀取時不會察覺 EOF）。"""
        return self._find(self._evicted, transport) is not None


K_CONNS = web.AppKey("anon_connections", AnonConnections)


class _Listener(socket.socket):
    conns = None

    def accept(self):
        conn, addr = super().accept()
        self.conns.add(conn)
        return conn, addr


def _listen(hosts, port, conns):
    """建立監聽 socket；hosts 是單一位址或位址清單，空白代表所有介面。"""
    socks, seen = [], set()
    try:
        for host in [hosts] if isinstance(hosts, str) or hosts is None else hosts:
            bound, skipped = False, None
            for family, _, _, _, addr in socket.getaddrinfo(
                    host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE):
                if (family, addr) in seen:
                    bound = True
                    continue
                try:
                    plain = socket.create_server(addr, family=family)
                except OSError as e:
                    # 與 asyncio 相同：主機沒有啟用 IPv6 等情況只略過該位址
                    if e.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                        raise
                    skipped = e
                    continue
                sock = _Listener(fileno=plain.detach())
                sock.conns = conns
                socks.append(sock)
                seen.add((family, addr))
                bound = True
            if not bound and skipped:
                raise skipped
    except OSError:
        for sock in socks:
            sock.close()
        raise
    return socks


@web.middleware
async def auth_middleware(request, handler):
    path = request.path
    conns = request.app[K_CONNS]
    if conns.evicted(request.transport):
        request.transport.abort()
        raise web.HTTPServiceUnavailable()
    logged_in = request.app[K_SESSIONS].valid(request.cookies.get(COOKIE))
    if logged_in:
        conns.release(request.transport)
    if path in PUBLIC_PATHS or path.startswith("/static/"):
        return await handler(request)
    if not logged_in:
        if path.startswith(("/api/", "/ws/")):
            raise web.HTTPUnauthorized()
        raise web.HTTPFound("/login")
    # 擋掉跨站 WebSocket 與跨站 POST
    if (request.method != "GET" or path.startswith("/ws/")) and not _same_origin(request):
        raise web.HTTPForbidden()
    return await handler(request)


async def _deny_framing(request, response):
    """on_response_prepare：套用到所有回應，包含 /static/index.html、轉址與錯誤頁。"""
    response.headers.update(NO_FRAMING)


# ---------- 頁面與登入 ----------

class PasswordChecker:
    """在專用的單執行緒池做 scrypt 驗證，不佔用預設執行緒池；
    同時驗證中的數量達上限時直接拒絕，不讓請求無限排隊。"""

    def __init__(self, max_pending=LOGIN_MAX_PENDING):
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="webkvm-login")
        self._max = max_pending
        self._pending = 0

    async def verify(self, pw, stored):
        """回傳 True/False；忙碌（已達上限）時回傳 None。"""
        if self._pending >= self._max:
            return None
        self._pending += 1
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._pool, auth.verify_password, pw, stored)
        finally:
            self._pending -= 1

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


K_PWCHECK = web.AppKey("pw_check", PasswordChecker)


async def index(request):
    return web.FileResponse(STATIC / "index.html", headers=NO_CACHE)


async def login_page(request):
    return web.FileResponse(STATIC / "login.html", headers=NO_CACHE)


async def _read_body(read):
    try:
        async with asyncio.timeout(BODY_TIMEOUT):
            return await read()
    except TimeoutError:
        raise web.HTTPRequestTimeout() from None


async def login(request):
    app = request.app
    ip = _client_ip(request)
    if not _same_origin(request):
        raise web.HTTPForbidden()
    limiter = app[K_LIMITER]
    # 在任何 await 之前佔用名額，進行中的嘗試也計入失敗上限
    if not limiter.begin(ip):
        raise web.HTTPFound("/login?e=locked")
    try:
        form = await _read_body(request.post)
        pw = str(form.get("password", ""))
        ok = await app[K_PWCHECK].verify(pw, app[K_PWHASH])
        if ok is None:
            raise web.HTTPFound("/login?e=busy")
        if not ok:
            limiter.fail(ip)
            log.warning("登入失敗: %s", ip)
            raise web.HTTPFound("/login?e=bad")
    finally:
        limiter.end(ip)
    limiter.reset(ip)
    log.info("登入成功: %s", ip)
    resp = web.HTTPFound("/")
    resp.set_cookie(COOKIE, app[K_SESSIONS].create(), httponly=True, secure=app[K_SECURE],
                    samesite="Strict", max_age=int(app[K_SESSIONS].ttl))
    raise resp


async def logout(request):
    request.app[K_SESSIONS].revoke(request.cookies.get(COOKIE))
    resp = web.HTTPFound("/login")
    resp.del_cookie(COOKIE)
    raise resp


# ---------- API ----------

async def api_session(request):
    """瀏覽器重連失敗時用來分辨「session 已失效」與「伺服器離線」，不碰任何裝置。"""
    return web.Response(status=204, headers=NO_CACHE)


async def api_state(request):
    video = request.app[K_VIDEO]
    desc = video.describe()
    loop = asyncio.get_running_loop()
    devices = await loop.run_in_executor(None, list_devices)
    modes = await loop.run_in_executor(None, list_modes, desc["resolved"])
    return web.json_response({"video": desc, "devices": devices, "modes": modes,
                              "audio": request.app[K_AUDIO].describe(),
                              "mic": request.app[K_MIC].describe(),
                              "hid": request.app[K_HID].status()}, headers=NO_CACHE)


async def api_video(request):
    app = request.app
    video = app[K_VIDEO]
    try:
        body = await _read_body(request.json)
        device = str(body.get("device", video.cfg.device))
        width, height, fps = int(body["width"]), int(body["height"]), int(body["fps"])
        bitrate = max(500, min(50000, int(body.get("bitrate", video.cfg.bitrate))))
        auto = bool(body.get("auto_bitrate", video.cfg.auto_bitrate))
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="參數錯誤")

    loop = asyncio.get_running_loop()
    if device != "auto" and device not in {d["path"] for d in await loop.run_in_executor(None, list_devices)}:
        raise web.HTTPBadRequest(text="未知的擷取裝置")
    modes = await loop.run_in_executor(None, list_modes, device if device != "auto" else video.describe()["resolved"])
    if modes and not any(m["width"] == width and m["height"] == height and fps in m["fps"] for m in modes):
        raise web.HTTPBadRequest(text="裝置不支援此 YUYV 解析度/更新率")

    # 等待請求內容與裝置查詢期間 session 可能已登出或到期；此後到套用完成之間不可再有 await
    if not app[K_SESSIONS].valid(request.cookies.get(COOKIE)):
        raise web.HTTPUnauthorized()
    c = video.cfg
    c.device, c.width, c.height, c.fps, c.bitrate = device, width, height, fps, bitrate
    c.auto_bitrate = auto
    config.save_state(app[K_CFG], app[K_DATA])
    video.restart()
    return web.json_response(video.describe())


# ---------- WebSocket ----------

def _session_ws(body):
    """把 body(request, ws) 包成 WebSocket handler，並綁定到開啟它的 session。

    session 登出或到期時直接取消 body，不等下一則訊息，因此對方持續送 ping 或
    已在緩衝區的訊息都無法延長連線。
    """
    @functools.wraps(body)
    async def handler(request):
        sessions = request.app[K_SESSIONS]
        token = request.cookies.get(COOKIE)
        ws = web.WebSocketResponse(heartbeat=20, compress=False)  # 影音已壓縮過，再壓只會浪費時間
        await ws.prepare(request)
        if sessions.valid(token):  # 握手期間可能已登出
            task = asyncio.create_task(body(request, ws))
            cancel = task.cancel
            sessions.watch(token, cancel)
            try:
                await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # 被取消的是 handler 本身（例如伺服器關閉），不是 session 結束
            except ConnectionError as e:
                log.debug("WebSocket 已中斷: %s", e)
            finally:
                sessions.unwatch(token, cancel)
        if not sessions.valid(token):
            with contextlib.suppress(ConnectionError, RuntimeError, TimeoutError):
                await asyncio.wait_for(ws.close(code=WS_SESSION_ENDED, message=b"session ended"), 5)
        return ws
    return handler


@_session_ws
async def ws_video(request, ws):
    video = request.app[K_VIDEO]
    await _stream_ws(ws, video, video.subscribe(av1=request.query.get("av1") != "0"))


@_session_ws
async def ws_audio(request, ws):
    audio = request.app[K_AUDIO]
    await _stream_ws(ws, audio, audio.subscribe())


async def _stream_ws(ws, pipeline: FFmpegPipeline, client):
    async def pump():
        while True:
            item = await client.next()
            if isinstance(item, str):
                await ws.send_str(item)
            else:
                await ws.send_bytes(item)

    sender = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                pipeline.on_message(client, json.loads(msg.data))
            except (ValueError, KeyError, TypeError, OverflowError) as e:
                log.debug("無效的串流訊息 %r: %s", msg.data[:200], e)
    finally:
        sender.cancel()
        with contextlib.suppress(asyncio.CancelledError, ConnectionError):
            await sender
        pipeline.unsubscribe(client)


@_session_ws
async def ws_mic(request, ws):
    mic = request.app[K_MIC]
    try:
        session = await mic.open(ws)
    except (PipelineError, OSError) as e:
        with contextlib.suppress(ConnectionError, RuntimeError):
            await ws.send_json({"t": "error", "msg": str(e)})
        await ws.close()
        return
    try:
        await ws.send_json({"t": "ready"})
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                session.write(msg.data)
    finally:
        await mic.close(session)


def _handle_hid(app, m, source):
    hid = app[K_HID]
    t = m["t"]
    if t == "ping":
        return {"t": "pong", "id": m["id"]}
    if t == "kd":
        hid.key(m["c"], True)
    elif t == "ku":
        hid.key(m["c"], False)
    elif t == "ma":
        hid.mouse_abs(m["x"], m["y"], m.get("b", 0))
    elif t == "mr":
        hid.mouse_rel(m["dx"], m["dy"], m.get("b", 0))
    elif t == "mw":
        hid.mouse_wheel(m["d"])
    elif t == "combo":
        hid.combo(m["c"])
    elif t == "txt":
        return {"t": "typed", "skipped": hid.type_text(m["s"])}
    elif t == "release":
        if m.get("all"):
            hid.release_all()
        else:
            hid.release_owned(source)
    elif t == "jiggle":
        on = bool(m["on"])
        hid.set_jiggle(on)
        app[K_CFG].hid.jiggle = on
        config.save_state(app[K_CFG], app[K_DATA])
        log.info("防休眠%s", "開啟" if on else "關閉")


@_session_ws
async def ws_hid(request, ws):
    hid = request.app[K_HID]
    token = request.cookies.get(COOKIE)
    clients = request.app[K_HID_WS]
    clients[ws] = request
    last_seen = None  # 收到第一個 ping 後才開始計時

    async def release_when_silent():
        while True:
            await asyncio.sleep(0.5)
            if last_seen and time.monotonic() - last_seen > HID_SILENCE and hid.holding(ws):
                log.info("瀏覽器沒有回應，放開它按住的按鍵")
                hid.release_owned(ws)
                # 若只是短暫停頓，讓畫面上的按鍵狀態一致。shield 的原因見 _send_or_abort：等待中的傳送不可取消
                await asyncio.shield(_send_or_abort(ws, request, {"t": "released"}))

    watchdog = asyncio.create_task(release_when_silent())
    try:
        await ws.send_json({"t": "status", **hid.status()})
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            if hid.overfilled_by(token, HID_MAX_PENDING):
                log.warning("HID 佇列已滿，中斷連線")
                await ws.close(code=WSCloseCode.TRY_AGAIN_LATER, message=b"HID queue full")
                break
            try:
                m = json.loads(msg.data)
                if last_seen or m["t"] == "ping":
                    last_seen = time.monotonic()
                with hid.owned_by(token, ws):
                    reply = _handle_hid(request.app, m, ws)
            except (ValueError, KeyError, TypeError, OverflowError) as e:
                log.debug("無效的 HID 訊息 %r: %s", msg.data[:200], e)
                continue
            if reply:
                await ws.send_json(reply)
    finally:
        watchdog.cancel()
        clients.pop(ws, None)
        hid.release_owned(ws)  # 送出的報告不屬於任何 session，不會被 discard() 清掉


async def _send_or_abort(ws, request, msg):
    """把訊息送給單一連線；對方遲遲不讀取時中斷該連線。

    逾時用中斷連線而不是取消來結束等待：aiohttp 同一連線的所有寫入共用一個 drain future，
    取消其中一個等待者會連帶取消其他等待者。
    """
    def abort():
        if request.transport is not None:
            request.transport.abort()

    timer = asyncio.get_running_loop().call_later(STATUS_SEND_TIMEOUT, abort)
    try:
        with contextlib.suppress(ConnectionError, RuntimeError):
            await ws.send_json(msg)
    finally:
        timer.cancel()


async def _status_broadcaster(app):
    last = None
    sends = set()  # 保留參照，避免進行中的 task 被回收
    while True:
        await asyncio.sleep(0.5)
        st = app[K_HID].status()
        if st != last:
            last = st
            # 各連線用獨立的 task 送出且不等待，單一連線卡住或被取消都不影響其他人
            for ws, request in app[K_HID_WS].items():
                task = asyncio.create_task(_send_or_abort(ws, request, {"t": "status", **st}))
                sends.add(task)
                task.add_done_callback(sends.discard)


async def _jiggler(app):
    while True:
        await asyncio.sleep(1)
        app[K_HID].jiggle_tick()


async def _video_ticker(app):
    while True:
        await asyncio.sleep(1)
        app[K_VIDEO].tick()


async def _session_reaper(app):
    while True:
        await asyncio.sleep(1)
        app[K_SESSIONS].purge()
        app[K_LIMITER].purge()


async def _lifecycle(app):
    app[K_HID].start()
    tasks = [asyncio.create_task(f(app)) for f in (_status_broadcaster, _jiggler, _video_ticker, _session_reaper)]
    yield
    for task in tasks:
        task.cancel()
    await app[K_VIDEO].shutdown()
    await app[K_AUDIO].shutdown()
    await app[K_MIC].shutdown()
    app[K_PWCHECK].close()
    await asyncio.get_running_loop().run_in_executor(None, app[K_HID].close)


def create_app(cfg, data_dir, pw_hash, secure):
    app = web.Application(middlewares=[auth_middleware])
    app.on_response_prepare.append(_deny_framing)
    app[K_CFG] = cfg
    app[K_DATA] = data_dir
    app[K_PWHASH] = pw_hash
    app[K_SECURE] = secure
    app[K_CONNS] = AnonConnections()
    app[K_LIMITER] = auth.LoginLimiter()
    app[K_PWCHECK] = PasswordChecker()
    app[K_PROXIES] = _parse_proxies(cfg.server.trusted_proxies)
    app[K_HID] = CH9329(cfg.hid.port, cfg.hid.baud, cfg.hid.address,
                        cfg.hid.jiggle, cfg.hid.jiggle_interval)
    app[K_SESSIONS] = auth.Sessions(cfg.server.session_hours, on_end=app[K_HID].discard)
    app[K_VIDEO] = VideoPipeline(cfg.video)
    app[K_AUDIO] = AudioPipeline(cfg.audio)
    app[K_MIC] = MicSink(cfg.mic)
    app[K_HID_WS] = {}
    app.cleanup_ctx.append(_lifecycle)
    app.add_routes([
        web.get("/", index),
        web.get("/login", login_page),
        web.post("/login", login),
        web.post("/logout", logout),
        web.get("/api/session", api_session),
        web.get("/api/state", api_state),
        web.post("/api/video", api_video),
        web.get("/ws/video", ws_video),
        web.get("/ws/audio", ws_audio),
        web.get("/ws/mic", ws_mic),
        web.get("/ws/hid", ws_hid),
        web.static("/static", STATIC),
    ])
    return app


def run(cfg, data_dir):
    pw_hash, new_pw = auth.load_or_init_password(data_dir)
    if new_pw:
        print(f"\n  已產生初始登入密碼: {new_pw}\n  可用 `python -m webkvm passwd` 修改。\n", flush=True)
    ssl_ctx = auth.ssl_context(data_dir, cfg.server.cert, cfg.server.key) if cfg.server.tls else None
    config.load_state(cfg, data_dir)
    # 關閉 TLS 時通常由前方的 HTTPS 反向代理終止 TLS，Cookie 仍須標記 Secure
    secure = ssl_ctx is not None or bool(cfg.server.secure_cookie)
    app = create_app(cfg, data_dir, pw_hash, secure=secure)
    scheme = "https" if ssl_ctx else "http"
    log.info("WebKVM 監聽 %s://%s:%d", scheme, cfg.server.host, cfg.server.port)
    web.run_app(app, sock=_listen(cfg.server.host, cfg.server.port, app[K_CONNS]), ssl_context=ssl_ctx,
                print=None, access_log=None)
