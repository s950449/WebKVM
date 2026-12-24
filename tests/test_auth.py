import asyncio
import threading
import types

from webkvm import auth, server


def test_limiter_counts_in_flight_attempts():
    lim = auth.LoginLimiter()
    for _ in range(auth.MAX_FAILS):
        assert lim.begin("192.0.2.1")
    # 進行中的嘗試已用完名額，尚未記錄任何失敗也要擋下
    assert lim.blocked("192.0.2.1")
    assert not lim.begin("192.0.2.1")
    assert lim.begin("192.0.2.2")
    lim.end("192.0.2.1")
    assert lim.begin("192.0.2.1")


def test_limiter_failures_and_in_flight_share_limit():
    lim = auth.LoginLimiter()
    for _ in range(auth.MAX_FAILS - 1):
        assert lim.begin("192.0.2.1")
        lim.fail("192.0.2.1")
        lim.end("192.0.2.1")
    assert lim.begin("192.0.2.1")
    assert not lim.begin("192.0.2.1")
    lim.end("192.0.2.1")
    lim.reset("192.0.2.1")
    assert not lim.blocked("192.0.2.1")


def _clock(monkeypatch):
    clock = types.SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(auth, "time", types.SimpleNamespace(time=lambda: clock.now))
    return clock


def test_limiter_keeps_nothing_without_failures():
    lim = auth.LoginLimiter()
    assert not lim.blocked("192.0.2.1")
    assert lim.begin("192.0.2.1")
    lim.end("192.0.2.1")
    assert not lim._fails
    assert not lim._inflight


def test_limiter_purge_drops_only_expired_entries(monkeypatch):
    clock = _clock(monkeypatch)
    lim = auth.LoginLimiter()
    lim.fail("192.0.2.1")
    lim.fail("192.0.2.2")
    clock.now += auth.FAIL_WINDOW - 1
    for _ in range(auth.MAX_FAILS):
        lim.fail("192.0.2.2")
    lim.purge()
    assert set(lim._fails) == {"192.0.2.1", "192.0.2.2"}
    clock.now += 1
    lim.purge()
    assert set(lim._fails) == {"192.0.2.2"}
    assert lim.blocked("192.0.2.2")
    clock.now += auth.FAIL_WINDOW
    assert not lim.blocked("192.0.2.2")
    lim.purge()
    assert not lim._fails


def test_limiter_caps_tracked_addresses(monkeypatch):
    monkeypatch.setattr(auth, "MAX_TRACKED_IPS", 3)
    lim = auth.LoginLimiter()
    for ip in ("192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.1"):
        lim.fail(ip)
    assert len(lim._fails) == 3
    lim.fail("192.0.2.4")  # 已滿：移除最久沒有失敗的 192.0.2.2
    assert set(lim._fails) == {"192.0.2.3", "192.0.2.1", "192.0.2.4"}
    assert len(lim._fails["192.0.2.1"]) == 2


def test_reaper_purges_limiter(monkeypatch):
    clock = _clock(monkeypatch)
    lim = auth.LoginLimiter()
    lim.fail("192.0.2.1")
    clock.now += auth.FAIL_WINDOW
    app = {server.K_SESSIONS: auth.Sessions(1), server.K_LIMITER: lim}

    async def main():
        task = asyncio.create_task(server._session_reaper(app))
        try:
            async with asyncio.timeout(5):
                while lim._fails:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()

    asyncio.run(main())


def test_password_checker_rejects_instead_of_queueing(monkeypatch):
    gate = threading.Event()
    calls = []

    def fake_verify(pw, stored):
        calls.append(threading.current_thread().name)
        gate.wait(5)
        return pw == stored

    monkeypatch.setattr(auth, "verify_password", fake_verify)
    checker = server.PasswordChecker(max_pending=2)

    async def main():
        a = asyncio.create_task(checker.verify("pw", "pw"))
        b = asyncio.create_task(checker.verify("nope", "pw"))
        await asyncio.sleep(0)
        assert await checker.verify("pw", "pw") is None
        gate.set()
        assert await a is True
        assert await b is False
        assert await checker.verify("pw", "pw") is True

    try:
        asyncio.run(main())
    finally:
        gate.set()
        checker.close()
    assert len(calls) == 3
    assert all(name.startswith("webkvm-login") for name in calls)


def _fail(lim, ip):
    """嘗試一次錯誤密碼；已鎖定時回傳 False。"""
    if not lim.begin(ip):
        return False
    lim.fail(ip)
    lim.end(ip)
    return True


def test_limiter_counts_ipv6_by_64():
    lim = auth.LoginLimiter()
    assert sum(_fail(lim, f"2001:db8::{i:x}") for i in range(1, 100)) == auth.MAX_FAILS
    assert not lim.blocked("2001:db8:0:1::1")
    lim.reset("2001:db8::ffff")
    assert not lim.blocked("2001:db8::1")


def test_limiter_caps_ipv6_48():
    lim = auth.LoginLimiter()
    assert sum(_fail(lim, f"2001:db8:0:{i:x}::1") for i in range(500)) == auth.MAX_FAILS_SITE
    assert not lim.blocked("2001:db8:1::1")
    assert not lim._inflight
    lim.reset("2001:db8:0:1::1")
    assert lim.blocked("2001:db8:0:1::1")


def test_limiter_treats_translated_ipv4_as_ipv4():
    lim = auth.LoginLimiter()
    for ip in ("192.0.2.1", "::ffff:192.0.2.1", "64:ff9b::192.0.2.1", "192.0.2.1", "::ffff:192.0.2.1"):
        assert _fail(lim, ip)
    assert lim.blocked("64:ff9b::192.0.2.1")
    assert not lim.blocked("64:ff9b::192.0.2.2")
    assert not lim.blocked("::ffff:192.0.2.2")
    assert not lim.blocked("?")
