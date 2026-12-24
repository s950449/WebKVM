"""共用的 ffmpeg 串流管線：有觀看者時才啟動、失敗自動重試、把切好的封包分送給 WebSocket 客戶端。"""
import asyncio
import collections
import json
import logging
import shlex
import struct
import time

from .flow import FlowControl

log = logging.getLogger(__name__)

FLAG_KEY = 0x01
CLIENT_QUEUE = 15     # 每個封包都能獨立解碼的串流（音訊）：客戶端跟不上時最多排這麼多
STALE_AGE = 0.25      # 影像排隊超過這麼久就略過，等下一個關鍵影格
STALE_AGE_KEY = 1.0   # 關鍵影格還在路上時放寬，否則大影格會一直被自己擠掉
IDLE_STOP = 5.0       # 最後一個觀看者離開後多久停止 ffmpeg
RETRY_DELAY = 2.0
PROBE = json.dumps({"t": "probe"})


class PipelineError(Exception):
    pass


class Client:
    """一個觀看者的送出佇列。文字訊息與影音分開存放，丟棄影音時不會連帶丟掉。"""

    def __init__(self, gop=False, clock=time.monotonic):
        self.flow = FlowControl(clock) if gop else None  # 只有影像有影格相依，需要依 GOP 丟棄
        self.need_key = True
        self.paused = False
        self.skips = 0
        self._clock = clock
        self._texts = collections.deque()
        self._packets = collections.deque()  # (排入時間, id, 是否關鍵, 封包)
        self._wake = asyncio.Event()
        self._probe_due = gop

    def send_text(self, msg, droppable=False):
        if droppable and len(self._texts) >= 4:
            return
        self._texts.append(msg)
        self._wake.set()

    def push(self, id_, key, pkt):
        if self.paused:
            return
        now = self._clock()
        if self.flow is None:
            if len(self._packets) >= CLIENT_QUEUE:
                self._packets.clear()
        elif key:
            if self._packets and (self.need_key or now - self._packets[0][0] > STALE_AGE / 2):
                self._packets.clear()  # 新的關鍵影格取代所有還沒送的舊影格
            self.need_key = False
        elif self.need_key:
            return
        elif self._packets and now - self._packets[0][0] > (
                STALE_AGE_KEY if self.flow.key_in_flight else STALE_AGE):
            # 只留下排在最前面的關鍵影格（可獨立顯示），極慢的網路至少還能逐張更新
            first = self._packets[0]
            self._packets.clear()
            if first[2]:
                self._packets.append(first)
            self.need_key = True
            self._probe_due = True
            self.skips += 1
            return
        self._packets.append((now, id_, key, pkt))
        self._wake.set()

    def ack(self, id_):
        if self.flow:
            self.flow.ack(id_)
            self._wake.set()

    def reset(self):
        """丟棄尚未送出的影音，從下一個關鍵影格重新開始。"""
        self._packets.clear()
        self.need_key = True
        self._probe_due = self.flow is not None
        self._wake.set()

    @property
    def wants_key(self):
        """正在等關鍵影格，而且網路已經清空、可以立刻送出。"""
        return (self.need_key and not self.paused and not self._packets
                and (self.flow is None or self.flow.idle))

    @property
    def blocked(self):
        """網路跟不上：有影格送不出去，或略過影格後還在等線路清空。"""
        return self.flow is not None and (
            self.need_key or bool(self._packets) or not self.flow.ready())

    async def next(self):
        while True:
            if self._texts:
                return self._texts.popleft()
            if self._probe_due and self.flow.idle:
                self._probe_due = False
                self.flow.probe_sent()
                return PROBE
            if self._packets and (self.flow is None or self.flow.ready()):
                _, id_, key, pkt = self._packets.popleft()
                if self.flow:
                    self.flow.sent(id_, len(pkt), key)
                return pkt
            self._wake.clear()
            await self._wake.wait()


class FFmpegPipeline:
    """子類別實作 _command()、_info()、_parser()，可選擇覆寫 _on_failure()。"""

    name = "stream"
    gop = False           # 封包之間是否有相依（影像）
    stall_timeout = None  # ffmpeg 超過幾秒沒有輸出就視為卡住並重啟

    def __init__(self):
        self.clients = set()
        self.running = False
        self.last_error = None
        self._task = None
        self._proc = None
        self._stop_handle = None
        self._restart = False
        self._closing = False
        self._units = 0  # 這次啟動 ffmpeg 後收到的封包數
        self._t0 = time.monotonic()

    # ---------- 子類別介面 ----------

    def _command(self):
        """回傳 ffmpeg 參數列；無法啟動時丟出 PipelineError。"""
        raise NotImplementedError

    def _info(self):
        raise NotImplementedError

    def _parser(self):
        """回傳 feed(bytes) -> [(payload, is_key), ...] 的函式，每次啟動 ffmpeg 都會重新建立。"""
        raise NotImplementedError

    def _on_failure(self, units, msg):
        return msg

    def _request_key(self):
        """有觀看者在等關鍵封包時，每收到一個封包都會呼叫。"""

    # ---------- 對外 API ----------

    def subscribe(self):
        c = Client(self.gop)
        self.clients.add(c)
        self._ensure_running()
        if self.running:
            c.send_text(self._info_msg())
        return c

    def unsubscribe(self, c):
        self.clients.discard(c)
        self._stop_later()

    def on_message(self, c, m):
        """處理瀏覽器從串流 WebSocket 送來的訊息。"""
        t = m["t"]
        if t == "ack":
            c.ack(int(m["ts"]))
        elif t == "probe" and c.flow:
            c.flow.probe_acked()
            c._wake.set()
        elif t == "ping":
            c.send_text(json.dumps({"t": "pong", "id": m["id"]}), droppable=True)
        elif t == "key":
            c.reset()
        elif t == "pause":
            c.paused = True
            c.reset()
            self._stop_later()
        elif t == "resume":
            c.paused = False
            c.reset()
            self._ensure_running()

    def restart(self):
        """套用新參數：結束目前的 ffmpeg，主迴圈會立刻以新設定重啟。"""
        self.last_error = None
        self._respawn()

    async def shutdown(self):
        self._closing = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ---------- 內部 ----------

    def _wanted(self):
        return any(not c.paused for c in self.clients)

    def _ensure_running(self):
        if self._stop_handle:
            self._stop_handle.cancel()
            self._stop_handle = None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def _stop_later(self):
        if not self._wanted() and self._task and not self._stop_handle:
            self._stop_handle = asyncio.get_running_loop().call_later(IDLE_STOP, self._stop_if_idle)

    def _stop_if_idle(self):
        self._stop_handle = None
        if not self._wanted() and self._task:
            log.info("%s: 沒有觀看者，停止擷取", self.name)
            self._task.cancel()

    def _respawn(self):
        self._restart = True
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()

    def _info_msg(self):
        return json.dumps({"t": "info", **self._info()})

    def _broadcast_text(self, msg):
        for c in self.clients:
            c.send_text(msg)

    def _publish(self, payload, key):
        ts = int((time.monotonic() - self._t0) * 1e6)
        pkt = struct.pack("!BQ", FLAG_KEY if key else 0, ts) + payload
        for c in self.clients:
            c.push(ts, key, pkt)
        if any(c.wants_key for c in self.clients):
            self._request_key()

    def _fail(self, msg):
        log.warning("%s 擷取中斷: %s", self.name, msg)
        self.last_error = msg
        self._broadcast_text(json.dumps({"t": "error", "msg": msg}))

    async def _kill(self):
        p = self._proc
        if p and p.returncode is None:
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 2)
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()

    async def _run(self):
        try:
            while self._wanted():
                self._restart = False
                await self._run_once()
                if self._restart:
                    continue
                if self._wanted():
                    await asyncio.sleep(RETRY_DELAY)
        except asyncio.CancelledError:
            pass
        finally:
            await self._kill()
            self.running = False
            self._proc = None
        # 停止途中又有人連上：上面的取消不會為新的觀看者重新開始，要自己接手
        if self._wanted() and not self._closing:
            self._task = asyncio.create_task(self._run())

    async def _run_once(self):
        try:
            cmd = self._command()
        except PipelineError as e:
            self._fail(str(e))
            return
        log.info("%s: 啟動 ffmpeg: %s", self.name, shlex.join(cmd))
        self._proc = proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.running = True
        self._units = 0
        for c in self.clients:
            c.reset()  # 上一個 ffmpeg 的影格不能接在新的 info 之後
        self._broadcast_text(self._info_msg())

        tail = collections.deque(maxlen=15)
        err_task = asyncio.create_task(self._drain_stderr(proc, tail))
        feed = self._parser()
        reason = None
        try:
            while not self._restart:  # 啟動期間可能已經要求以新設定重啟
                # 剛啟動時擷取卡要重新鎖定訊號，多等一會
                limit = self.stall_timeout and self.stall_timeout * (1 if self._units else 2)
                async with asyncio.timeout(limit):
                    chunk = await proc.stdout.read(1 << 16)
                if not chunk:
                    break
                for payload, key in feed(chunk):
                    self._units += 1
                    self._publish(payload, key)
        except TimeoutError:
            reason = f"超過 {limit:g} 秒沒有收到資料，重新啟動擷取"
        except ValueError as e:
            reason = f"串流格式錯誤: {e}"
        finally:
            await self._kill()
            await err_task
            self.running = False

        if self._restart:
            return
        msg = "\n".join(([reason] if reason else []) + list(tail)) or f"ffmpeg 結束 (code {proc.returncode})"
        # 沒有輸出多半是擷取卡沒有訊號，不能當成編碼器失敗
        self._fail(msg if reason else self._on_failure(self._units, msg))

    async def _drain_stderr(self, proc, tail):
        async for line in proc.stderr:
            s = line.decode(errors="replace").strip()
            # ffmpeg 對 stdin 指令的回覆，不是錯誤
            if s and not s.startswith(("Enter command:", "Command reply for stream")):
                tail.append(s)
                log.info("%s ffmpeg: %s", self.name, s)
