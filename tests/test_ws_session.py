import asyncio
import contextlib
import time
from unittest import mock

import pytest
from aiohttp import WSMsgType, WSServerHandshakeError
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
        assert hid._items[-1] == (CMD_KB_GENERAL, bytes(8), None)  # 最後放開所有按鍵

    _run(tmp_path, monkeypatch, scenario)


def test_discard_resends_dropped_button_release():
    chip = CH9329()
    chip._set(serial=True)
    with chip.owned_by("a"):
        chip.mouse_abs(10, 20, 1)
        chip._items.clear()  # 「按下」已送出
        chip.mouse_abs(10, 20, 0)
    chip.discard("a")
    (cmd, data, owner), = chip._items
    assert (cmd, data[1], owner) == (CMD_MS_ABS, 0, None)
