import base64
import contextlib
import errno
import hashlib
import hmac
import ipaddress
import os
import pathlib
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import tempfile
import time

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
MAX_FAILS, FAIL_WINDOW = 5, 300
MAX_FAILS_SITE = 50  # 同一 IPv6 /48 的失敗上限
NAT64 = ipaddress.ip_network("64:ff9b::/96")
MAX_TRACKED_IPS = 10000  # LoginLimiter 最多記錄幾個 IP 的失敗，避免記憶體無限成長


def hash_password(pw):
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    b64 = base64.b64encode
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt).decode()}${b64(h).decode()}"


def verify_password(pw, stored):
    try:
        _, n, r, p, salt, h = stored.strip().split("$")
        expect = base64.b64decode(h)
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt),
                             n=int(n), r=int(r), p=int(p), dklen=len(expect))
    except ValueError:
        return False
    return hmac.compare_digest(got, expect)


def write_password(data_dir, pw):
    text = hash_password(pw) + "\n"
    p = pathlib.Path(os.path.realpath(data_dir / "password"))  # 是 symlink 時更新它指向的檔案
    try:
        _replace_private(p, text)
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY, errno.EROFS, errno.EINVAL):
            raise
        # 目錄不可寫、無法保留擁有者，或檔案本身是掛載點：只能原地改寫，仍須先限制權限再寫入。
        # 這時擋不住先前已開啟舊檔的人
        with open(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.truncate(0)
            f.write(text)


def _replace_private(p, text):
    """以全新的 0600 檔案取代 p 並保留擁有者，先前已開啟舊檔的人讀不到新內容。"""
    fd, tmp = tempfile.mkstemp(prefix=".password-", dir=p.parent)
    try:
        with open(fd, "w") as f:
            if p.exists():
                old, new = p.stat(), os.fstat(fd)
                if (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
                    os.fchown(fd, old.st_uid, old.st_gid)
            f.write(text)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def data_dir_warnings(data_dir):
    """其他帳號能寫入資料目錄或密碼檔時，就能換掉登入密碼；回傳要提醒使用者的訊息。"""
    warnings = []
    for p in (data_dir, data_dir / "password"):
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mode & 0o022:
            warnings.append(f"{p} 可被其他使用者寫入，對方可藉此更換登入密碼；請執行 chmod go-w {shlex.quote(str(p))}")
        if st.st_uid not in (0, os.geteuid()):
            warnings.append(f"{p} 屬於其他使用者 (uid {st.st_uid})，請確認這是你預期的設定")
    return warnings


def load_or_init_password(data_dir):
    """讀取密碼雜湊；第一次啟動時產生隨機密碼並回傳明文以便顯示。"""
    p = data_dir / "password"
    if p.exists():
        return p.read_text().strip(), None
    pw = secrets.token_urlsafe(9)
    write_password(data_dir, pw)
    return p.read_text().strip(), pw


class Sessions:
    """on_end(token) 與 watch() 註冊的 callback 會在 session 登出或到期時同步呼叫。"""

    def __init__(self, hours, on_end=None):
        self.ttl = hours * 3600
        self._tokens = {}
        self._watchers = {}
        self._on_end = on_end

    def create(self):
        token = secrets.token_urlsafe(32)
        self._tokens[token] = time.time() + self.ttl
        return token

    def valid(self, token):
        exp = self._tokens.get(token) if token else None
        if exp is None:
            return False
        if exp < time.time():
            self.revoke(token)
            return False
        return True

    def revoke(self, token):
        if self._tokens.pop(token, None) is None:
            return
        for callback in self._watchers.pop(token, ()):
            callback()
        if self._on_end:
            self._on_end(token)

    def purge(self):
        """結束所有已到期的 session（到期本身不會觸發任何事件，須定期呼叫）。"""
        now = time.time()
        for token in [t for t, exp in self._tokens.items() if exp < now]:
            self.revoke(token)

    def watch(self, token, callback):
        self._watchers.setdefault(token, set()).add(callback)

    def unwatch(self, token, callback):
        callbacks = self._watchers.get(token)
        if callbacks:
            callbacks.discard(callback)
            if not callbacks:
                del self._watchers[token]


def _limit_keys(ip):
    """回傳 ip 要計入的 [(key, 失敗上限)]，第一個是客戶端本身。

    IPv6 用戶通常至少拿到一整個 /64，可任意更換位址，所以以 /64 計；
    持有更大網段的人可再更換 /64，另以 /48 設較寬的上限。
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return [(ip, MAX_FAILS)]
    if addr.version == 6:
        v4 = addr.ipv4_mapped
        if v4 is None and int(addr) >> 32 == int(NAT64.network_address) >> 32:
            v4 = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if v4 is None:
            return [(str(ipaddress.ip_network((int(addr), n), strict=False)), limit)
                    for n, limit in ((64, MAX_FAILS), (48, MAX_FAILS_SITE))]
        addr = v4
    return [(str(addr), MAX_FAILS)]


class LoginLimiter:
    """同一 IP（IPv6 為同一 /64）在 5 分鐘內失敗 5 次就暫時鎖定；同一 IPv6 /48 合計 50 次。"""

    def __init__(self):
        self._fails = {}
        self._inflight = {}

    def _recent(self, key):
        now = time.time()
        return [t for t in self._fails.get(key, ()) if now - t < FAIL_WINDOW]

    def blocked(self, ip):
        return any(len(self._recent(key)) + self._inflight.get(key, 0) >= limit
                   for key, limit in _limit_keys(ip))

    def begin(self, ip):
        """檢查並佔用一次嘗試名額（進行中的嘗試也算），已達上限回傳 False；回傳 True 時，嘗試結束後須呼叫 end()。"""
        if self.blocked(ip):
            return False
        for key, _ in _limit_keys(ip):
            self._inflight[key] = self._inflight.get(key, 0) + 1
        return True

    def end(self, ip):
        for key, _ in _limit_keys(ip):
            n = self._inflight.get(key, 0) - 1
            if n > 0:
                self._inflight[key] = n
            else:
                self._inflight.pop(key, None)

    def fail(self, ip):
        for key, _ in _limit_keys(ip):
            fails = self._recent(key) + [time.time()]
            self._fails.pop(key, None)  # 重新插入，讓最久沒有失敗的排在最前面
            if len(self._fails) >= MAX_TRACKED_IPS:
                del self._fails[next(iter(self._fails))]
            self._fails[key] = fails

    def reset(self, ip):
        """登入成功後清除該客戶端的紀錄；/48 的保留，以免別人的成功登入讓同網段的攻擊者重新計數。"""
        self._fails.pop(_limit_keys(ip)[0][0], None)

    def purge(self):
        """移除已超過鎖定時間的紀錄（不再連線的 IP 不會觸發任何事件，須定期呼叫）。"""
        now = time.time()
        for ip in [ip for ip, fails in self._fails.items() if now - fails[-1] >= FAIL_WINDOW]:
            del self._fails[ip]


def _local_ips():
    ips = {"127.0.0.1"}
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=5).stdout
        ips.update(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return sorted(ips)


def ssl_context(data_dir, cert="", key=""):
    if not (cert and key):
        cert, key = data_dir / "cert.pem", data_dir / "key.pem"
        if not (cert.exists() and key.exists()):
            san = ",".join(["DNS:localhost", f"DNS:{socket.gethostname()}"]
                           + [f"IP:{ip}" for ip in _local_ips()])
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                            "-days", "3650", "-subj", "/CN=webkvm",
                            "-addext", f"subjectAltName={san}",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, capture_output=True)
            key.chmod(0o600)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    return ctx
