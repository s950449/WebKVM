import asyncio
import socket

import pytest
from aiohttp.test_utils import TestClient, TestServer

from webkvm import config, server

LOOPBACK = "127.0.0.1"


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    connect = socket.socket.connect

    def guarded(self, address):
        if address[0] != LOOPBACK:
            raise AssertionError(f"unexpected connect: {address!r}")
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.mark.parametrize("path, logged_in, status", [
    ("/", True, 200),
    ("/", False, 302),
    ("/login", False, 200),
    ("/static/index.html", False, 200),  # 與 / 相同的頁面
    ("/api/state", False, 401),
    ("/no-such-page", True, 404),
])
def test_responses_deny_framing(tmp_path, path, logged_in, status):
    async def main():
        cfg = config.Config()
        cfg.hid.port = str(tmp_path / "no-such-port")
        app = server.create_app(cfg, tmp_path, "unused", secure=False)
        async with TestClient(TestServer(app, host=LOOPBACK)) as client:
            headers = {"Cookie": f"{server.COOKIE}={app[server.K_SESSIONS].create()}"} if logged_in else {}
            r = await client.get(path, headers=headers, allow_redirects=False)
            assert r.status == status
            assert r.headers.getall("Content-Security-Policy") == ["frame-ancestors 'none'"]
            assert r.headers.getall("X-Frame-Options") == ["DENY"]
            assert r.headers["Cross-Origin-Opener-Policy"] == "same-origin"
            if status == 200 and not path.startswith("/static/"):
                assert r.headers["Cache-Control"] == "no-store"

    asyncio.run(asyncio.wait_for(main(), 15))
