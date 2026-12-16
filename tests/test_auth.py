import asyncio
import threading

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
