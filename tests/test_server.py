import asyncio
import builtins
import socket
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from webkvm import auth, config, server

PROXY = "127.0.0.1"
ATTACKER = "198.51.100.7"
OPERATOR = "203.0.113.20"


@pytest.fixture(autouse=True)
def no_io(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"unexpected I/O: {args!r}")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(builtins, "open", refuse)


def _app(proxies=()):
    app = web.Application()
    app[server.K_PROXIES] = server._parse_proxies(proxies)
    return app


def _request(app, peer, xff=()):
    transport = mock.Mock()
    transport.get_extra_info.side_effect = (
        lambda key, default=None: (peer, 40000) if key == "peername" else default)
    headers = CIMultiDict(("X-Forwarded-For", v) for v in ([xff] if isinstance(xff, str) else xff))
    return make_mocked_request("POST", "/login", headers=headers, app=app, transport=transport)


def test_header_ignored_without_trusted_proxies():
    assert server._client_ip(_request(_app(), PROXY, ATTACKER)) == PROXY


def test_header_ignored_from_untrusted_peer():
    app = _app(["10.0.0.0/8"])
    assert server._client_ip(_request(app, ATTACKER, "192.0.2.1")) == ATTACKER


def test_client_from_trusted_proxy():
    assert server._client_ip(_request(_app([PROXY]), PROXY, ATTACKER)) == ATTACKER


def test_spoofed_entries_left_of_proxy_ignored():
    app = _app([PROXY])
    assert server._client_ip(_request(app, PROXY, f"192.0.2.1, {ATTACKER}")) == ATTACKER
    assert server._client_ip(_request(app, PROXY, ["192.0.2.1", ATTACKER])) == ATTACKER


def test_proxy_chain():
    app = _app(["10.0.0.0/8"])
    assert server._client_ip(_request(app, "10.0.0.2", f"{ATTACKER}, 10.0.0.1")) == ATTACKER


def test_missing_or_invalid_header_falls_back_to_proxy():
    app = _app([PROXY])
    assert server._client_ip(_request(app, PROXY)) == PROXY
    assert server._client_ip(_request(app, PROXY, "not-an-ip")) == PROXY


def test_ipv4_mapped_peer():
    app = _app([PROXY])
    assert server._client_ip(_request(app, "::ffff:127.0.0.1", ATTACKER)) == ATTACKER


def test_parse_proxies():
    assert server._parse_proxies("127.0.0.1") == server._parse_proxies(["127.0.0.1/32"])
    with pytest.raises(ValueError):
        server._parse_proxies(["not-an-ip"])


def test_lockout_behind_proxy_is_per_client():
    async def attempt(app, client):
        request = _request(app, PROXY, client)
        with pytest.raises(web.HTTPFound) as exc:
            await server.login(request)
        return exc.value.location

    async def scenario():
        app = _app([PROXY])
        app[server.K_LIMITER] = auth.LoginLimiter()
        app[server.K_PWHASH] = auth.hash_password("made-up-test-password")
        app[server.K_PWCHECK] = server.PasswordChecker()
        try:
            await _attempts(app)
        finally:
            app[server.K_PWCHECK].close()

    async def _attempts(app):
        for _ in range(auth.MAX_FAILS):
            assert await attempt(app, ATTACKER) == "/login?e=bad"
        assert await attempt(app, ATTACKER) == "/login?e=locked"
        assert await attempt(app, OPERATOR) == "/login?e=bad"

    asyncio.run(scenario())


def test_run_listens_with_the_apps_connection_limit(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(server.auth, "load_or_init_password", lambda data_dir: ("hash", None))
    monkeypatch.setattr(server.config, "load_state", lambda cfg, data_dir: None)
    monkeypatch.setattr(server, "_listen", lambda host, port, conns: (host, port, conns))
    monkeypatch.setattr(server.web, "run_app", lambda app, **kw: seen.update(kw, app=app))
    cfg = config.Config()
    cfg.server.tls, cfg.server.host = False, "192.0.2.1"
    server.run(cfg, tmp_path)
    assert seen["sock"] == ("192.0.2.1", 8443, seen["app"][server.K_CONNS])
    assert seen["app"][server.K_CONNS]._limit == 256


def _run(monkeypatch, tmp_path, cfg):
    seen = {}

    def fake_create_app(cfg, data_dir, pw_hash, secure):
        seen["secure"] = secure
        return {server.K_CONNS: server.AnonConnections()}

    monkeypatch.setattr(server.auth, "load_or_init_password", lambda data_dir: ("hash", None))
    monkeypatch.setattr(server.auth, "ssl_context", lambda *a, **k: object())
    monkeypatch.setattr(server.config, "load_state", lambda cfg, data_dir: None)
    monkeypatch.setattr(server, "create_app", fake_create_app)
    monkeypatch.setattr(server, "_listen", lambda *a: [])
    monkeypatch.setattr(server.web, "run_app", lambda *a, **k: None)
    server.run(cfg, tmp_path)
    return seen["secure"]


def test_cookie_secure_with_tls(monkeypatch, tmp_path):
    cfg = config.Config()
    assert _run(monkeypatch, tmp_path, cfg) is True


def test_cookie_secure_without_tls_behind_proxy(monkeypatch, tmp_path):
    cfg = config.Config()
    cfg.server.tls = False
    assert _run(monkeypatch, tmp_path, cfg) is True


def test_cookie_secure_opt_out_without_tls(monkeypatch, tmp_path):
    cfg = config.Config()
    cfg.server.tls = False
    cfg.server.secure_cookie = False
    assert _run(monkeypatch, tmp_path, cfg) is False


def test_cookie_secure_opt_out_ignored_with_tls(monkeypatch, tmp_path):
    cfg = config.Config()
    cfg.server.secure_cookie = False
    assert _run(monkeypatch, tmp_path, cfg) is True


@pytest.mark.parametrize("tls, secure_cookie, origin, allowed", [
    (True, True, "https://kvm:8443", True),
    (True, True, "http://kvm:8443", False),
    (True, False, "http://kvm:8443", False),
    (True, True, "http://localhost:8443", False),
    (True, True, "https://other:8443", False),
    (True, True, "null", False),
    (True, True, None, True),
    (False, True, "https://kvm:8443", True),
    (False, True, "http://kvm:8443", False),
    (False, True, "http://localhost:8443", True),
    (False, True, "http://127.0.0.1:8443", True),
    (False, True, "http://[::1]:8443", True),
    (False, False, "http://kvm:8443", True),
    (False, False, "http://other:8443", False),
    (False, True, "http://app.localhost:8443", True),
    (False, True, "http://[", False),
])
def test_same_origin_checks_scheme(tls, secure_cookie, origin, allowed):
    app = web.Application()
    cfg = app[server.K_CFG] = config.Config()
    cfg.server.tls, cfg.server.secure_cookie = tls, secure_cookie
    host = "kvm:8443"
    if origin and ("localhost" in origin or "127.0.0.1" in origin or "::1" in origin):
        host = origin.split("//")[1]
    headers = {"Host": host, **({"Origin": origin} if origin else {})}
    assert server._same_origin(make_mocked_request("GET", "/ws/hid", headers=headers, app=app)) is allowed


def test_origin_without_hostname_is_refused():
    app = web.Application()
    app[server.K_CFG] = config.Config()
    app[server.K_CFG].server.tls = False
    request = make_mocked_request("GET", "/ws/hid", headers={"Host": ":80", "Origin": "http://:80"}, app=app)
    assert not server._same_origin(request)
