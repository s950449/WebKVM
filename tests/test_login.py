import asyncio

from aiohttp import web

from webkvm import auth, server


class FakeRequest:
    remote = "192.0.2.1"
    host = "192.0.2.10:8443"
    headers = {}

    def __init__(self, app, body_ready, password):
        self.app = app
        self._body_ready = body_ready
        self._password = password

    async def post(self):
        await self._body_ready.wait()
        return {"password": self._password}


def make_app():
    return {
        server.K_LIMITER: auth.LoginLimiter(),
        server.K_PWHASH: "unused",
        server.K_SESSIONS: auth.Sessions(1),
        server.K_SECURE: True,
    }


def test_staged_logins_cannot_exceed_limit(monkeypatch):
    checked = []

    def verify(pw, stored):
        checked.append(pw)
        return False

    monkeypatch.setattr(auth, "verify_password", verify)

    async def scenario():
        app = make_app()
        body_ready = asyncio.Event()
        tasks = [asyncio.create_task(server.login(FakeRequest(app, body_ready, f"guess{i}")))
                 for i in range(20)]
        for _ in range(5):
            await asyncio.sleep(0)
        body_ready.set()
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = asyncio.run(scenario())
    assert all(isinstance(r, web.HTTPFound) for r in results)
    locations = [r.location for r in results]
    assert len(checked) == auth.MAX_FAILS
    assert locations.count("/login?e=bad") == auth.MAX_FAILS
    assert locations.count("/login?e=locked") == 20 - auth.MAX_FAILS


def test_successful_login_clears_attempts(monkeypatch):
    monkeypatch.setattr(auth, "verify_password", lambda pw, stored: pw == "right")

    async def attempt(app, password):
        body_ready = asyncio.Event()
        body_ready.set()
        try:
            await server.login(FakeRequest(app, body_ready, password))
        except web.HTTPFound as e:
            return e.location

    async def scenario():
        app = make_app()
        seen = [await attempt(app, "wrong") for _ in range(auth.MAX_FAILS - 1)]
        seen.append(await attempt(app, "right"))
        seen.extend([await attempt(app, "wrong") for _ in range(auth.MAX_FAILS)])
        seen.append(await attempt(app, "right"))
        return seen

    seen = asyncio.run(scenario())
    n = auth.MAX_FAILS
    assert seen[:n - 1] == ["/login?e=bad"] * (n - 1)
    assert seen[n - 1] == "/"
    assert seen[n:2 * n] == ["/login?e=bad"] * n
    assert seen[-1] == "/login?e=locked"
