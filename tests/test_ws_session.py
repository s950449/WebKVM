import asyncio
import builtins
import contextlib
import io
import json
import socket
import time
from unittest import mock

import pytest
from aiohttp import WSCloseCode, WSMsgType, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from webkvm import config, server
from webkvm.ch9329 import CH9329, CMD_KB_GENERAL, CMD_MS_ABS
from webkvm.pipeline import PipelineError


def _run(tmp_path, monkeypatch, scenario):
    def no_capture(self):
        raise PipelineError("test")

    monkeypatch.setattr(server.VideoPipeline, "_command", no_capture)
    monkeypatch.setattr(server.AudioPipeline, "_command", no_capture)

    async def main():
        cfg = config.Config()
        cfg.hid.port = str(tmp_path / "no-such-port")
        app = server.create_app(cfg, tmp_path, "unused", secure=False)
        async with TestClient(TestServer(app)) as client:
            app[server.K_HID]._set(serial=True)  # 沒有真的序列埠：輸入只會留在佇列
            await asyncio.wait_for(scenario(app, client), 15)

    asyncio.run(main())


def _cookie(token):
    return {"Cookie": f"{server.COOKIE}={token}"}


async def _closed(ws):
    """讀到關閉為止，回傳關閉代碼。"""
    while (await ws.receive(timeout=4)).type not in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
        pass
    return ws.close_code


async def _until(cond):
    while not cond():
        await asyncio.sleep(0.01)


def _owners(hid):
    return [i[2] for i in hid._items]


@pytest.mark.parametrize("path", ["/ws/hid", "/ws/video", "/ws/audio", "/ws/mic"])
@pytest.mark.parametrize("how", ["logout", "expiry"])
def test_session_end_closes_socket(tmp_path, monkeypatch, path, how):
    async def scenario(app, client):
        mic = app[server.K_MIC]
        mic.open, mic.close = mock.AsyncMock(), mock.AsyncMock()
        sessions = app[server.K_SESSIONS]
        token, other = sessions.create(), sessions.create()
        ws = await client.ws_connect(path, headers=_cookie(token))
        kept = await client.ws_connect("/ws/hid", headers=_cookie(other))
        await ws.receive(timeout=4)
        if how == "logout":
            r = await client.post("/logout", headers=_cookie(token), allow_redirects=False)
            assert r.status == 302
        else:
            sessions._tokens[token] = time.time() - 1
        assert await _closed(ws) == server.WS_SESSION_ENDED
        with pytest.raises(WSServerHandshakeError):
            await client.ws_connect(path, headers=_cookie(token))
        if path == "/ws/mic":
            mic.close.assert_awaited_once()
        await kept.send_json({"t": "kd", "c": 4})
        await _until(lambda: other in _owners(app[server.K_HID]))
        assert not kept.closed
        assert token not in sessions._watchers

    _run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("how", ["logout", "expiry", None])
def test_video_post_held_past_session_end(tmp_path, monkeypatch, how):
    """標頭在 session 有效時送達、內容在 session 結束後才送完的 POST 不得變更設定。"""
    unexpected = []
    connect = socket.socket.connect

    def loopback_only(sock, address):
        if address[0] != "127.0.0.1":
            unexpected.append(address)
            raise AssertionError(f"unexpected connect: {address!r}")
        return connect(sock, address)

    def refuse_open(*args, **kwargs):
        unexpected.append(args)
        raise AssertionError(f"unexpected open: {args!r}")

    save, restart = mock.Mock(), mock.Mock()
    monkeypatch.setattr(server.config, "save_state", save)
    monkeypatch.setattr(server.VideoPipeline, "restart", restart)
    monkeypatch.setattr(server, "list_devices", lambda: [])
    monkeypatch.setattr(server, "list_modes", lambda dev: [])

    async def scenario(app, client):
        monkeypatch.setattr(socket.socket, "connect", loopback_only)
        monkeypatch.setattr(builtins, "open", refuse_open)
        monkeypatch.setattr(io, "open", refuse_open)
        sessions, cfg = app[server.K_SESSIONS], app[server.K_CFG].video
        token = sessions.create()
        before = (cfg.device, cfg.width, cfg.height, cfg.fps, cfg.bitrate)
        payload = json.dumps({"device": "auto", "width": 640, "height": 480, "fps": 30, "bitrate": 900}).encode()
        finish = asyncio.Event()

        async def body():
            yield payload[:-1]
            await finish.wait()
            yield payload[-1:]

        with mock.patch.object(sessions, "valid", wraps=sessions.valid) as valid:
            post = asyncio.create_task(client.post("/api/video", data=body(), headers=_cookie(token)))
            await _until(lambda: valid.called)  # 已通過 auth_middleware，正在等內容
        if how == "logout":
            r = await client.post("/logout", headers=_cookie(token), allow_redirects=False)
            assert r.status == 302
        elif how == "expiry":
            sessions._tokens[token] = time.time() - 1
        finish.set()
        status = (await post).status
        after = (cfg.device, cfg.width, cfg.height, cfg.fps, cfg.bitrate)
        if how is None:
            assert (status, after) == (200, ("auto", 640, 480, 30, 900))
            save.assert_called_once()
            restart.assert_called_once()
        else:
            assert (status, after) == (401, before)
            save.assert_not_called()
            restart.assert_not_called()

    _run(tmp_path, monkeypatch, scenario)
    assert not unexpected


def test_pings_do_not_keep_stream_open(tmp_path, monkeypatch):
    async def scenario(app, client):
        token = app[server.K_SESSIONS].create()
        ws = await client.ws_connect("/ws/video", headers=_cookie(token))
        await ws.receive(timeout=4)

        async def flood():
            with contextlib.suppress(ConnectionError):
                while True:
                    await ws.ping()
                    await asyncio.sleep(0.005)

        task = asyncio.create_task(flood())
        try:
            await asyncio.sleep(0.05)
            app[server.K_SESSIONS].revoke(token)
            assert await _closed(ws) == server.WS_SESSION_ENDED
            assert not app[server.K_VIDEO].clients
        finally:
            task.cancel()

    _run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("disconnect_first", [False, True])
def test_only_ended_sessions_input_is_dropped(tmp_path, monkeypatch, disconnect_first):
    async def scenario(app, client):
        hid, sessions = app[server.K_HID], app[server.K_SESSIONS]
        a, b = sessions.create(), sessions.create()
        wa = await client.ws_connect("/ws/hid", headers=_cookie(a))
        wb = await client.ws_connect("/ws/hid", headers=_cookie(b))
        await wa.send_json({"t": "txt", "s": "x" * 100})
        await _until(lambda: a in _owners(hid))
        await wb.send_json({"t": "txt", "s": "y" * 10})
        await _until(lambda: b in _owners(hid))
        if disconnect_first:  # 先送滿佇列再自行斷線，登出後仍須清掉
            await wa.close()
            await _until(lambda: len(app[server.K_HID_WS]) == 1)
        before = [i for i in hid._items if i[2] == b]
        sessions.revoke(a)
        assert a not in _owners(hid)
        assert [i for i in hid._items if i[2] == b] == before
        if not disconnect_first:
            await _closed(wa)
        await _until(lambda: len(app[server.K_HID_WS]) == 1)
        assert hid._items[-1][:3] == (CMD_KB_GENERAL, bytes(8), None)  # 最後放開所有按鍵

    _run(tmp_path, monkeypatch, scenario)


def _numbered_status(hid, monkeypatch):
    """讓測試控制狀態何時改變；pad 讓每一筆都超過 aiohttp 檢查 drain 的門檻 (256 KiB)。"""
    real, state = hid.status, {"n": 0}
    monkeypatch.setattr(hid, "status", lambda: {**real(), **state, "pad": "x" * 300_000})
    return state


async def _stalled_hid(app, client, token):
    """開一個不讀取的 /ws/hid 並塞滿伺服器的送出緩衝，回傳它的 request 與卡在 drain 的 task。"""
    await client.ws_connect("/ws/hid", headers=_cookie(token))
    await _until(lambda: app[server.K_HID_WS])
    (ws, request), = app[server.K_HID_WS].items()

    async def fill():
        while True:
            await ws.send_bytes(bytes(1 << 20))

    task = asyncio.create_task(fill())
    high = request.transport.get_write_buffer_limits()[1]
    await _until(lambda: request.transport.get_write_buffer_size() > high)
    return request, task


async def _status(ws, n):
    while (await ws.receive_json(timeout=4))["n"] != n:
        pass


def test_stalled_socket_does_not_block_status_for_others(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATUS_SEND_TIMEOUT", 2)

    async def scenario(app, client):
        state = _numbered_status(app[server.K_HID], monkeypatch)
        sessions = app[server.K_SESSIONS]
        request, fill = await _stalled_hid(app, client, sessions.create())
        kept = await client.ws_connect("/ws/hid", headers=_cookie(sessions.create()))
        for n in (1, 2):
            state["n"] = n
            await _status(kept, n)
        assert request.transport is not None and not fill.done()  # 仍然卡住
        await _until(lambda: len(app[server.K_HID_WS]) == 1)  # 逾時後只中斷卡住的連線
        with pytest.raises(ConnectionError):
            await fill
        state["n"] = 3
        await _status(kept, 3)

    _run(tmp_path, monkeypatch, scenario)


def test_cancelled_send_does_not_end_status_updates(tmp_path, monkeypatch):
    async def scenario(app, client):
        state = _numbered_status(app[server.K_HID], monkeypatch)
        sessions = app[server.K_SESSIONS]
        request, fill = await _stalled_hid(app, client, sessions.create())
        kept = await client.ws_connect("/ws/hid", headers=_cookie(sessions.create()))
        state["n"] = 1
        await _status(kept, 1)
        fill.cancel()  # 與狀態的送出共用同一個 drain future，兩者一起被取消
        for n in (2, 3):
            state["n"] = n
            await _status(kept, n)
        request.transport.abort()

    _run(tmp_path, monkeypatch, scenario)


def test_discard_resends_dropped_button_release():
    chip = CH9329()
    chip._set(serial=True)
    with chip.owned_by("a"):
        chip.mouse_abs(10, 20, 1)
        chip._items.clear()  # 「按下」已送出
        chip.mouse_abs(10, 20, 0)
    chip.discard("a")
    (cmd, data, owner, _), = chip._items
    assert (cmd, data[1], owner) == (CMD_MS_ABS, 0, None)


def test_client_that_overfills_hid_queue_is_disconnected(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "HID_MAX_PENDING", 500)

    async def scenario(app, client):
        hid = app[server.K_HID]
        ws = await client.ws_connect("/ws/hid", headers=_cookie(app[server.K_SESSIONS].create()))
        for _ in range(50):
            await ws.send_json({"t": "txt", "s": "a" * 5000})
        assert await _closed(ws) == WSCloseCode.TRY_AGAIN_LATER
        assert 500 <= hid.pending() < 700
        await _until(lambda: not app[server.K_HID_WS])

    _run(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("bad", ['{"t":"mr","dx":Infinity,"dy":0}', '{"t":"ma","x":"zz","y":0}', "[]", "{}"])
def test_invalid_hid_message_is_ignored(tmp_path, monkeypatch, bad):
    async def scenario(app, client):
        ws = await client.ws_connect("/ws/hid", headers=_cookie(app[server.K_SESSIONS].create()))
        await ws.send_str(bad)
        await ws.send_json({"t": "txt", "s": "a"})
        while (await ws.receive_json(timeout=4))["t"] != "typed":
            pass

    _run(tmp_path, monkeypatch, scenario)


def _held(hid):
    return sorted(h[0] for h in hid._held)


def test_disconnect_keeps_keys_held_by_other_connection(tmp_path, monkeypatch):
    async def scenario(app, client):
        hid = app[server.K_HID]
        token = app[server.K_SESSIONS].create()
        wa = await client.ws_connect("/ws/hid", headers=_cookie(token))
        wb = await client.ws_connect("/ws/hid", headers=_cookie(token))
        await wa.send_json({"t": "kd", "c": 4})
        await wb.send_json({"t": "kd", "c": 5})
        await wb.send_json({"t": "ma", "x": 1, "y": 2, "b": 1})
        await _until(lambda: hid._buttons == 1 and _held(hid) == [4, 5])
        await wb.close()
        await _until(lambda: _held(hid) == [4])
        assert hid._buttons == 0
        await wa.send_json({"t": "release", "all": True})
        await _until(lambda: _held(hid) == [])

    _run(tmp_path, monkeypatch, scenario)


def test_silent_browser_releases_held_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "HID_SILENCE", 0.2)

    async def scenario(app, client):
        hid = app[server.K_HID]
        token = app[server.K_SESSIONS].create()
        ws = await client.ws_connect("/ws/hid", headers=_cookie(token))
        await ws.receive(timeout=4)
        await ws.send_json({"t": "kd", "c": 4})
        await asyncio.sleep(0.8)
        assert _held(hid) == [4]  # 從未 ping 過的客戶端不適用
        await ws.send_json({"t": "ping", "id": 1})
        while (m := await ws.receive_json(timeout=4))["t"] == "status":
            pass
        assert m == {"t": "pong", "id": 1}
        while (await ws.receive_json(timeout=4))["t"] != "released":
            pass
        assert _held(hid) == [] and not ws.closed

    _run(tmp_path, monkeypatch, scenario)


def test_session_probe(tmp_path, monkeypatch):
    async def scenario(app, client):
        assert (await client.get("/api/session")).status == 401
        r = await client.get("/api/session", headers=_cookie(app[server.K_SESSIONS].create()))
        assert r.status == 204

    _run(tmp_path, monkeypatch, scenario)
