import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from webkvm import config, server


@pytest.mark.parametrize("path", ["/login", "/api/video"])
def test_unfinished_body_times_out(tmp_path, monkeypatch, path):
    monkeypatch.setattr(server, "BODY_TIMEOUT", 0.2)

    async def main():
        cfg = config.Config()
        cfg.hid.port = str(tmp_path / "no-such-port")
        app = server.create_app(cfg, tmp_path, "unused", secure=False)
        async with TestClient(TestServer(app)) as client:
            token = app[server.K_SESSIONS].create()
            reader, writer = await asyncio.open_connection("127.0.0.1", client.port)
            writer.write(f"POST {path} HTTP/1.1\r\nHost: x\r\nCookie: {server.COOKIE}={token}\r\n"
                         "Content-Type: application/x-www-form-urlencoded\r\n"
                         "Content-Length: 50\r\n\r\npassword=".encode())
            line = await asyncio.wait_for(reader.readline(), 5)
            assert b" 408 " in line
            assert not app[server.K_LIMITER]._inflight  # 名額已歸還
            writer.close()

    asyncio.run(main())
