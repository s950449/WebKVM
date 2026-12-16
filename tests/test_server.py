from webkvm import config, server


def _run(monkeypatch, tmp_path, cfg):
    seen = {}

    def fake_create_app(cfg, data_dir, pw_hash, secure):
        seen["secure"] = secure
        return object()

    monkeypatch.setattr(server.auth, "load_or_init_password", lambda data_dir: ("hash", None))
    monkeypatch.setattr(server.auth, "ssl_context", lambda *a, **k: object())
    monkeypatch.setattr(server.config, "load_state", lambda cfg, data_dir: None)
    monkeypatch.setattr(server, "create_app", fake_create_app)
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
