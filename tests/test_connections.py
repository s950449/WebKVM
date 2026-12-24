import asyncio
import contextlib
import errno
import ssl

import pytest
from aiohttp import ClientSession, web

from webkvm import auth, config, server


def _serve(tmp_path, monkeypatch, scenario, host="127.0.0.1", limit=5, ssl_context=None):
    async def main():
        cfg = config.Config()
        cfg.hid.port = str(tmp_path / "no-such-port")
        app = server.create_app(cfg, tmp_path, "unused", secure=False)
        conns = app[server.K_CONNS] = server.AnonConnections(limit)
        socks = server._listen(host, 0, conns)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            for sock in socks:
                await web.SockSite(runner, sock, ssl_context=ssl_context).start()
            await asyncio.wait_for(scenario(app, conns, socks[0].getsockname()[1]), 15)
        finally:
            await runner.cleanup()

    asyncio.run(main())


async def _is_closed(reader):
    with contextlib.suppress(ConnectionError):
        return await asyncio.wait_for(reader.read(1), 2) == b""
    return True


def test_oldest_silent_connection_is_closed(tmp_path, monkeypatch):
    async def scenario(app, conns, port):
        silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(20)]
        assert all(await asyncio.gather(*(_is_closed(r) for r, _ in silent[:15])))
        assert len(conns._socks) == 5
        async with ClientSession() as http:  # 滿載時新的連線仍可登入
            async with http.get(f"http://127.0.0.1:{port}/login") as r:
                assert r.status == 200
        for _, w in silent:
            w.close()

    _serve(tmp_path, monkeypatch, scenario)


def test_logged_in_connection_is_not_evicted(tmp_path, monkeypatch):
    async def scenario(app, conns, port):
        cookie = {"Cookie": f"{server.COOKIE}={app[server.K_SESSIONS].create()}"}
        async with ClientSession() as http:
            async with http.ws_connect(f"http://127.0.0.1:{port}/ws/hid", headers=cookie) as ws:
                assert (await ws.receive_json(timeout=4))["t"] == "status"
                silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(20)]
                assert await _is_closed(silent[0][0])
                await ws.send_json({"t": "txt", "s": "a"})
                while (await ws.receive_json(timeout=4))["t"] != "typed":
                    pass
                for _, w in silent:
                    w.close()

    _serve(tmp_path, monkeypatch, scenario)


@pytest.mark.parametrize("host", ["127.0.0.1", ["127.0.0.1"], ["127.0.0.1", "127.0.0.1"]])
def test_listen_accepts_string_or_list(host):
    socks = server._listen(host, 0, server.AnonConnections())
    try:
        assert [s.getsockname()[0] for s in socks] == ["127.0.0.1"]
    finally:
        for s in socks:
            s.close()


def test_closed_connections_do_not_count():
    a, b = server.socket.socketpair()
    c, d = server.socket.socketpair()
    conns = server.AnonConnections(1)
    conns.add(a)
    a.close()
    conns.add(c)
    assert list(conns._socks) == [c]
    for s in (b, c, d):
        s.close()


def test_only_logged_in_requests_leave_the_limit(tmp_path, monkeypatch):
    async def scenario(app, conns, port):
        url = f"http://127.0.0.1:{port}/login"
        token = app[server.K_SESSIONS].create()
        async with ClientSession() as anon, ClientSession() as owner:
            async with anon.get(url, headers={"Cookie": f"{server.COOKIE}=wrong"}) as r:
                await r.read()
            assert len(conns._socks) == 1
            async with owner.get(url, headers={"Cookie": f"{server.COOKIE}={token}"}) as r:
                await r.read()
            assert len(conns._socks) == 1  # 只剩未登入的那條

    _serve(tmp_path, monkeypatch, scenario)


def test_evicted_tls_connection_with_pipelined_requests_is_closed(tmp_path, monkeypatch):
    """TLS 下請求佇列滿了會暫停讀取而收不到 EOF，仍須很快關閉。"""
    server_ctx = auth.ssl_context(tmp_path)
    client_ctx = ssl.create_default_context(cafile=str(tmp_path / "cert.pem"))

    async def scenario(app, conns, port):
        accepted = []
        add = conns.add
        monkeypatch.setattr(conns, "add", lambda s: (accepted.append(s), add(s)))
        flood = b"GET /static/app.js HTTP/1.1\r\nHost: x\r\n\r\n" * 3000
        writers = []
        for _ in range(5):
            _, w = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx)
            w.write(flood)
            writers.append(w)
        await asyncio.sleep(0.3)  # 讓伺服器收滿請求並暫停讀取
        for _ in range(5):
            _, w = await asyncio.open_connection("127.0.0.1", port, ssl=client_ctx)
            writers.append(w)
        await asyncio.sleep(1)
        assert [s.fileno() != -1 for s in accepted] == [False] * 5 + [True] * 5
        for w in writers:
            w.transport.abort()

    _serve(tmp_path, monkeypatch, scenario, ssl_context=server_ctx)


@pytest.mark.parametrize("code", [errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT])
def test_listen_skips_unavailable_family(monkeypatch, code):
    create = server.socket.create_server

    def no_ipv6(addr, family):
        if family == server.socket.AF_INET6:
            raise OSError(code, "no IPv6")
        return create(addr, family=family)

    v4 = (server.socket.AF_INET, 1, 6, "", ("127.0.0.1", 0))
    v6 = (server.socket.AF_INET6, 1, 6, "", ("::1", 0, 0, 0))
    monkeypatch.setattr(server.socket, "create_server", no_ipv6)
    monkeypatch.setattr(server.socket, "getaddrinfo", lambda host, *a, **k: [v6] if host == "v6only" else [v6, v4])
    socks = server._listen("localhost", 0, server.AnonConnections())
    assert [s.getsockname()[0] for s in socks] == ["127.0.0.1"]
    socks[0].close()
    with pytest.raises(OSError):
        server._listen("v6only", 0, server.AnonConnections())
