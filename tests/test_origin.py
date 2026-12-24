import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from webkvm import config, server


@pytest.mark.parametrize("method, path", [("GET", "/ws/hid"), ("POST", "/login"), ("POST", "/logout")])
def test_http_origin_is_refused_when_served_over_https(tmp_path, method, path):
    async def main():
        cfg = config.Config()  # tls = true；測試本身走明文
        cfg.hid.port = str(tmp_path / "no-such-port")
        app = server.create_app(cfg, tmp_path, "unused", secure=True)
        async with TestClient(TestServer(app)) as client:
            headers = {"Cookie": f"{server.COOKIE}={app[server.K_SESSIONS].create()}",
                       "Origin": str(client.make_url("")).rstrip("/")}
            assert headers["Origin"].startswith("http://127.0.0.1:")
            r = await client.request(method, path, headers=headers, allow_redirects=False)
            assert r.status == 403

    asyncio.run(main())
