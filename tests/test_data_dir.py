import os

import pytest

from webkvm import auth


def test_private_data_dir_has_no_warnings(tmp_path):
    tmp_path.chmod(0o755)  # 其他人可讀但不可寫
    assert auth.data_dir_warnings(tmp_path) == []
    auth.write_password(tmp_path, "some-password")
    assert auth.data_dir_warnings(tmp_path) == []
    assert auth.data_dir_warnings(tmp_path / "missing") == []


@pytest.mark.parametrize("mode", [0o770, 0o702, 0o1777])
def test_writable_data_dir_is_reported(tmp_path, mode):
    tmp_path.chmod(mode)
    (warning,) = auth.data_dir_warnings(tmp_path)
    assert f"chmod go-w {tmp_path}" in warning


def test_writable_or_foreign_password_file_is_reported(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    p = tmp_path / "password"
    p.write_text("hash")
    p.chmod(0o666)
    (warning,) = auth.data_dir_warnings(tmp_path)
    assert str(p) in warning
    p.chmod(0o600)
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    assert len(auth.data_dir_warnings(tmp_path)) == (2 if uid else 0)
