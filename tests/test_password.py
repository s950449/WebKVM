import errno
import os

import pytest

from webkvm import auth


def _check_password(data_dir, pw):
    p = data_dir / "password"
    assert auth.verify_password(pw, p.read_text())
    assert p.stat().st_mode & 0o777 == 0o600
    assert not list(data_dir.glob(".password-*"))


def test_new_password_file_is_never_readable_by_others(tmp_path, monkeypatch):
    modes = []
    replace = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (modes.append(os.stat(a).st_mode & 0o777), replace(a, b)))
    old = os.umask(0)
    try:
        auth.write_password(tmp_path, "first-password")
    finally:
        os.umask(old)
    assert modes == [0o600]
    _check_password(tmp_path, "first-password")


def test_open_descriptor_does_not_see_new_hash(tmp_path):
    p = tmp_path / "password"
    p.write_text("old\n")
    p.chmod(0o644)
    with p.open() as held:
        auth.write_password(tmp_path, "second-password")
        assert held.read() == "old\n"
    _check_password(tmp_path, "second-password")


def test_password_symlink_is_kept(tmp_path):
    (tmp_path / "real").mkdir()
    link = tmp_path / "password"
    link.symlink_to(tmp_path / "real" / "pw")
    auth.write_password(tmp_path, "linked-password")
    assert link.is_symlink()
    _check_password(tmp_path, "linked-password")


@pytest.mark.parametrize("fail, code", [
    ("replace", errno.EBUSY), ("fchown", errno.EPERM), ("fchown", errno.EINVAL),
    ("mkstemp", errno.EACCES), ("mkstemp", errno.EROFS)])
def test_password_is_rewritten_in_place_when_it_cannot_be_replaced(tmp_path, monkeypatch, fail, code):
    def refuse(*args, **kwargs):
        raise OSError(code, "refused")

    p = tmp_path / "password"
    p.write_text("old\n" * 100)
    p.chmod(0o644)
    inode = p.stat().st_ino
    with monkeypatch.context() as m:
        if fail == "fchown":  # 假裝舊檔屬於其他帳號
            fstat = os.fstat
            m.setattr(os, "fstat", lambda fd: os.stat_result([*fstat(fd)[:4], fstat(fd).st_uid + 1, *fstat(fd)[5:]]))
        m.setattr(auth.tempfile if fail == "mkstemp" else os, fail, refuse)
        fchmod, before = os.fchmod, []
        m.setattr(os, "fchmod", lambda fd, mode: (before.append(p.read_text()), fchmod(fd, mode)))
        auth.write_password(tmp_path, "in-place-password")
    assert before == ["old\n" * 100]  # 先限制權限才寫入
    assert p.stat().st_ino == inode
    _check_password(tmp_path, "in-place-password")


def test_failed_password_write_keeps_old_file(tmp_path, monkeypatch):
    def full(*args):
        raise OSError(errno.ENOSPC, "full")

    auth.write_password(tmp_path, "old-password")
    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError):
        auth.write_password(tmp_path, "new-password")
    _check_password(tmp_path, "old-password")


def test_password_file_keeps_its_owner(tmp_path, monkeypatch):
    auth.write_password(tmp_path, "old-password")
    st = (tmp_path / "password").stat()
    chowned = []
    with monkeypatch.context() as m:
        fstat = os.fstat
        m.setattr(os, "fstat", lambda fd: os.stat_result([*fstat(fd)[:4], st.st_uid + 1, *fstat(fd)[5:]]))
        m.setattr(os, "fchown", lambda fd, uid, gid: chowned.append((uid, gid)))
        auth.write_password(tmp_path, "new-password")
    assert chowned == [(st.st_uid, st.st_gid)]
    _check_password(tmp_path, "new-password")
