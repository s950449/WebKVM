"""CH9329 UART→USB HID 驅動。所有序列埠 I/O 都在單一背景執行緒上進行。"""
import contextlib
import glob
import logging
import threading
import time
from collections import deque

import serial

log = logging.getLogger(__name__)

CMD_GET_INFO = 0x01
CMD_KB_GENERAL = 0x02
CMD_MS_ABS = 0x04
CMD_MS_REL = 0x05
TEXT = None  # 佇列中的文字項目：data 為每字 2 bytes（修飾鍵、按鍵），送出時才展開成按下與放開

ABS_MAX = 4095
POLL_INTERVAL = 1.0
JIGGLE_MIN, JIGGLE_MAX = 5, 3600
MAX_TEXT = 5000
MAX_REL = 4096  # 單一相對移動訊息的最大位移；每 127 要送一筆，不設限會卡住 event loop

# US 鍵盤配置下的 ASCII → (HID usage, 是否需要 Shift)
_SHIFT_DIGITS = ")!@#$%^&*("
_PUNCT = {
    " ": (0x2C, False), "\n": (0x28, False), "\t": (0x2B, False),
    "-": (0x2D, False), "_": (0x2D, True), "=": (0x2E, False), "+": (0x2E, True),
    "[": (0x2F, False), "{": (0x2F, True), "]": (0x30, False), "}": (0x30, True),
    "\\": (0x31, False), "|": (0x31, True), ";": (0x33, False), ":": (0x33, True),
    "'": (0x34, False), '"': (0x34, True), "`": (0x35, False), "~": (0x35, True),
    ",": (0x36, False), "<": (0x36, True), ".": (0x37, False), ">": (0x37, True),
    "/": (0x38, False), "?": (0x38, True),
}


def char_to_hid(ch):
    if "a" <= ch <= "z":
        return 0x04 + ord(ch) - ord("a"), False
    if "A" <= ch <= "Z":
        return 0x04 + ord(ch) - ord("A"), True
    if "1" <= ch <= "9":
        return 0x1D + int(ch), False
    if ch == "0":
        return 0x27, False
    if ch in _SHIFT_DIGITS:
        d = _SHIFT_DIGITS.index(ch)
        return (0x27 if d == 0 else 0x1D + d), True
    return _PUNCT.get(ch)


def find_port():
    ports = sorted(glob.glob("/dev/serial/by-id/usb-1a86_*")) or sorted(glob.glob("/dev/ttyUSB*"))
    return ports[0] if ports else None


def _s8(v):
    return max(-127, min(127, int(v))) & 0xFF


class CH9329Error(Exception):
    pass


class CH9329:
    def __init__(self, port="auto", baud=115200, address=0, jiggle=False, jiggle_interval=60):
        self.port_cfg = port
        self.baud = baud
        self.addr = address
        self._cv = threading.Condition()
        self._items = deque()  # (cmd, data, owner, src)；滑鼠的 src 見 _mouse_src，鍵盤的 src 是當時的 _held
        self._move = None  # 只保留最新一筆尚未送出的滑鼠移動
        self._typed = 0  # 佇列最前面的文字項目已送出幾筆報告
        self._weight = 0  # _items 中文字項目的 data 總長度
        self._sent_pos = None  # 最後實際送出的絕對座標
        self._ser = None
        self._open_err = None
        self._stop = threading.Event()
        self._status = {"serial": False, "chip": False, "usb": False,
                        "num": False, "caps": False, "scroll": False,
                        "port": None, "version": None,
                        "jiggle": bool(jiggle),
                        "jiggle_interval": max(JIGGLE_MIN, min(JIGGLE_MAX, int(jiggle_interval)))}
        # 以下狀態只會在 asyncio 執行緒上存取
        self._held = []  # 按住的鍵 (usage, owner, source)，依按下順序
        self._buttons = 0
        self._pos = (ABS_MAX // 2, ABS_MAX // 2)
        self._abs = True
        self._mouse_src = None  # 目前的位置與按鍵狀態是由哪個 owner 設定的
        self._mouse_conn = None  # 同上，但記的是 source
        self._owner = self._source = None
        self._last_input = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="ch9329", daemon=True)

    # ---------- 對外 API（從 asyncio 執行緒呼叫） ----------

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        with self._cv:
            self._cv.notify()
        self._thread.join(timeout=2)
        self._close_serial()

    def status(self):
        with self._cv:
            return dict(self._status)

    def pending(self):
        """佇列的大小：每個項目算 1，文字另外每 50 字算 1，大致與佔用的記憶體成正比。"""
        with self._cv:
            return len(self._items) + self._weight // 100

    def overfilled_by(self, owner, limit):
        """佇列達到 limit 且 owner 佔了一成以上，或已達 limit 的兩倍；只中斷塞滿佇列的人，不牽連其他人。"""
        total = self.pending()
        if total < limit:
            return False
        with self._cv:
            own = sum(1 + (len(i[1]) // 100 if i[0] is TEXT else 0) for i in self._items if i[2] == owner)
        return own * 10 >= limit or total >= 2 * limit

    @contextlib.contextmanager
    def owned_by(self, owner, source=None):
        """區塊內送出的輸入都標記為 owner 所有，之後可用 discard(owner) 清掉；按住的鍵另外記在 source
        （同一 owner 的其中一條連線，省略時即 owner）名下，可用 release_owned(source) 放開。區塊內不可 await。"""
        self._owner, self._source = owner, owner if source is None else source
        try:
            yield
        finally:
            self._owner = self._source = None

    def discard(self, owner):
        """丟棄 owner 尚未送出的輸入，其他人的保留。

        其他人的滾輪訊息會沿用當時的位置與按鍵；若那是 owner 設定的，改成放開並停在前一個位置，
        否則 owner 沒送出的點擊會跟著別人的滾輪送出去。鍵盤報告同樣去掉 owner 按住的鍵。
        """
        with self._cv:
            queued = list(self._items) + ([self._move] if self._move else [])
            kept, dropped, pos = [], set(), self._sent_pos
            for cmd, data, own, src in queued:
                if own == owner:
                    dropped.add(cmd)
                    continue
                if src == owner and cmd in (CMD_MS_ABS, CMD_MS_REL):
                    dropped.add(cmd)
                    if cmd == CMD_MS_ABS:
                        data = self._abs_report(*(pos or self._report_pos(data)), 0, data[6])
                    else:
                        data = bytes([data[0], 0]) + data[2:]
                if cmd == CMD_KB_GENERAL and src:
                    src = tuple(h for h in src if h[1] != owner)
                    data = self._kb_report(src)
                if cmd == CMD_MS_ABS:
                    pos = self._report_pos(data)
                kept.append((cmd, data, own, src))
            half_typed = False
            if self._items and self._items[0][2] == owner:
                half_typed = self._typed % 2 == 1
                self._typed = 0
            self._move = kept.pop() if self._move and self._move[2] != owner else None
            if half_typed:  # 字已按下但還沒放開，後面若接著同一個字會被當成一直按著
                kept.insert(0, (CMD_KB_GENERAL, bytes(8), None, ()))
            self._items = deque(kept)
            self._weight = sum(len(i[1]) for i in kept if i[0] is TEXT)
        self._held = [h for h in self._held if h[1] != owner]
        if self._mouse_src == owner:
            if self._buttons:
                dropped.add(CMD_MS_ABS if self._abs else CMD_MS_REL)
                self._buttons = 0
        if CMD_MS_ABS in dropped and (self._mouse_src == owner or not self._abs):
            self._pos = pos or self._pos
        # 丟掉的可能包含「放開滑鼠鍵」，補送目前的按鍵狀態以免卡住；
        # 鍵盤不必補，連線結束時的 release_owned() 一定會送出目前按住的鍵
        if CMD_MS_ABS in dropped:
            self._submit(CMD_MS_ABS, self._abs_report(*self._pos, self._buttons if self._abs else 0),
                         src=self._mouse_src)
        if CMD_MS_REL in dropped:
            self._submit(CMD_MS_REL, bytes([0x01, 0 if self._abs else self._buttons, 0, 0, 0]),
                         src=self._mouse_src)

    def key(self, usage, down):
        usage = int(usage) & 0xFF
        if not down:
            self._held = [h for h in self._held if h[0] != usage]
        elif all(h[0] != usage for h in self._held) and (
                0xE0 <= usage <= 0xE7 or sum(not 0xE0 <= h[0] <= 0xE7 for h in self._held) < 6):
            self._held.append((usage, self._owner, self._source))
        self._send_held()

    def combo(self, usages):
        """同時按下一組按鍵後全部放開，例如 Ctrl+Alt+Del。"""
        mods, keys = 0, []
        for u in list(usages)[:8]:
            u = int(u) & 0xFF
            if 0xE0 <= u <= 0xE7:
                mods |= 1 << (u - 0xE0)
            elif len(keys) < 6:
                keys.append(u)
        self._send_kb(mods, keys)
        self._send_kb(0, [])
        self._send_held()

    def type_text(self, text):
        """以 US 鍵盤配置逐字輸入，回傳略過的字元數。"""
        skipped = 0
        keys = bytearray()
        for ch in str(text)[:MAX_TEXT]:
            if ch == "\r":
                continue
            k = char_to_hid(ch)
            if k is None:
                skipped += 1
                continue
            usage, shift = k
            keys += bytes([0x02 if shift else 0, usage])
        if keys:
            self._submit(TEXT, bytes(keys))
        self._send_held()
        return skipped

    def holding(self, source):
        """source 是否正按著任何按鍵或滑鼠鍵。"""
        return any(h[2] == source for h in self._held) or bool(self._buttons and self._mouse_conn == source)

    def release_owned(self, source):
        """放開 source 按住的鍵與滑鼠鍵，不影響其他連線按住的。"""
        self._held = [h for h in self._held if h[2] != source]
        self._send_held()
        if self._mouse_conn == source:
            self._release_buttons()

    def release_all(self):
        self._held = []
        self._send_held()
        self._release_buttons()

    def _release_buttons(self):
        if self._buttons:
            self._buttons = 0
            if self._abs:
                self._mouse_abs(*self._pos, 0, 0, self._mouse_src)
            else:
                self._mouse_rel(0, 0, 0, 0, self._mouse_src)

    def mouse_abs(self, x, y, buttons, wheel=0):
        self._mouse_abs(x, y, buttons, wheel, self._owner)
        self._mouse_conn = self._source

    def _mouse_abs(self, x, y, buttons, wheel, src):
        x = max(0, min(ABS_MAX, int(x)))
        y = max(0, min(ABS_MAX, int(y)))
        buttons = int(buttons) & 0x07
        coalesce = wheel == 0 and buttons == self._buttons and self._abs
        if not self._abs:
            self._release_other_mode()
        data = self._abs_report(x, y, buttons, _s8(wheel))
        self._pos, self._buttons, self._abs, self._mouse_src = (x, y), buttons, True, src
        self._submit(CMD_MS_ABS, data, coalesce, src)

    def mouse_rel(self, dx, dy, buttons, wheel=0):
        self._mouse_rel(dx, dy, buttons, wheel, self._owner)
        self._mouse_conn = self._source

    def _mouse_rel(self, dx, dy, buttons, wheel, src):
        dx = max(-MAX_REL, min(MAX_REL, int(dx)))
        dy = max(-MAX_REL, min(MAX_REL, int(dy)))
        buttons = int(buttons) & 0x07
        if self._abs:
            self._release_other_mode()
        self._buttons, self._abs, self._mouse_src = buttons, False, src
        while True:
            sx, sy = max(-127, min(127, dx)), max(-127, min(127, dy))
            self._submit(CMD_MS_REL, bytes([0x01, buttons, _s8(sx), _s8(sy), _s8(wheel)]), src=src)
            dx, dy, wheel = dx - sx, dy - sy, 0
            if not dx and not dy:
                break

    def _release_other_mode(self):
        """切換絕對／相對模式前先放開原模式按住的鍵；兩種報告各自保有按鍵狀態，否則會一直按著。"""
        if self._buttons and self._abs:
            self._submit(CMD_MS_ABS, self._abs_report(*self._pos, 0), src=self._mouse_src)
        elif self._buttons:
            self._submit(CMD_MS_REL, bytes([0x01, 0, 0, 0, 0]), src=self._mouse_src)

    def mouse_wheel(self, steps):
        steps = max(-127, min(127, int(steps)))
        if self._abs:
            self._mouse_abs(*self._pos, self._buttons, steps, self._mouse_src)
        else:
            self._mouse_rel(0, 0, self._buttons, steps, self._mouse_src)

    def set_jiggle(self, on):
        self._last_input = time.monotonic()
        self._set(jiggle=bool(on))

    def jiggle_tick(self, now=None):
        """防休眠：閒置超過設定秒數時把滑鼠右移 1 再移回，淨位移為 0。回傳是否有送出。"""
        now = time.monotonic() if now is None else now
        st = self.status()
        if not (st["jiggle"] and st["chip"] and st["usb"]):
            return False
        if self._held or self._buttons:
            return False  # 使用者正按著按鍵或滑鼠鍵，不要插入移動
        if now - self._last_input < st["jiggle_interval"]:
            return False
        self._submit(CMD_MS_REL, bytes([0x01, 0, 1, 0, 0]))
        self._submit(CMD_MS_REL, bytes([0x01, 0, _s8(-1), 0, 0]))
        self._last_input = now
        return True

    # ---------- 內部 ----------

    @staticmethod
    def _abs_report(x, y, buttons, wheel=0):
        return bytes([0x02, buttons, x & 0xFF, x >> 8, y & 0xFF, y >> 8, wheel])

    @staticmethod
    def _report_pos(data):
        return data[2] | data[3] << 8, data[4] | data[5] << 8

    @staticmethod
    def _kb_report(held):
        mods, keys = 0, []
        for usage, *_ in held:
            if 0xE0 <= usage <= 0xE7:
                mods |= 1 << (usage - 0xE0)
            else:
                keys.append(usage)
        return bytes([mods, 0] + keys + [0] * (6 - len(keys)))

    def _send_held(self):
        held = tuple(self._held)
        self._submit(CMD_KB_GENERAL, self._kb_report(held), src=held)

    def _send_kb(self, mods, keys):
        data = bytes([mods & 0xFF, 0] + list(keys[:6]) + [0] * (6 - len(keys[:6])))
        self._submit(CMD_KB_GENERAL, data)

    def _submit(self, cmd, data, coalesce=False, src=None):
        self._last_input = time.monotonic()
        with self._cv:
            if not self._status["serial"]:
                return
            if coalesce:
                self._move = (cmd, data, self._owner, src)
            else:
                if self._move:
                    self._items.append(self._move)
                    self._move = None
                self._items.append((cmd, data, self._owner, src))
                if cmd is TEXT:
                    self._weight += len(data)
            self._cv.notify()

    def _take(self, timeout):
        with self._cv:
            if not self._items and self._move is None and timeout > 0:
                self._cv.wait(timeout)
            item = None
            if self._items and self._items[0][0] is TEXT:
                item = self._next_key()
            elif self._items:
                item = self._items.popleft()
            elif self._move:
                item, self._move = self._move, None
            if item and item[0] == CMD_MS_ABS:
                self._sent_pos = self._report_pos(item[1])
            return item

    def _next_key(self):
        """取出最前面文字項目的下一筆報告：每字先按下再放開。"""
        _, data, owner, src = self._items[0]
        i, release = divmod(self._typed, 2)
        self._typed += 1
        if release and 2 * i + 2 >= len(data):
            self._items.popleft()
            self._typed = 0
            self._weight -= len(data)
        mods, usage = (0, 0) if release else data[2 * i:2 * i + 2]
        return CMD_KB_GENERAL, bytes([mods, 0, usage, 0, 0, 0, 0, 0]), owner, src

    def _set(self, **kw):
        with self._cv:
            self._status.update(kw)

    def _open(self):
        port = find_port() if self.port_cfg == "auto" else self.port_cfg
        try:
            if not port:
                raise CH9329Error("找不到 CH340 序列埠")
            self._ser = serial.Serial(port, self.baud, timeout=0.1, write_timeout=0.5)
        except (serial.SerialException, OSError, CH9329Error) as e:
            if str(e) != self._open_err:
                log.warning("無法開啟 CH9329 序列埠: %s", e)
                self._open_err = str(e)
            return False
        self._open_err = None
        log.info("CH9329 序列埠已開啟: %s @ %d", port, self.baud)
        self._set(serial=True, port=port)
        return True

    def _close_serial(self):
        if self._ser is not None:
            try:
                self._ser.close()
            except (serial.SerialException, OSError):
                pass
            self._ser = None
        with self._cv:
            self._items.clear()
            self._typed = self._weight = 0
            self._move = None
            self._status.update(serial=False, chip=False, usb=False)

    def _xfer(self, cmd, data):
        pkt = bytes([0x57, 0xAB, self.addr, cmd, len(data)]) + data
        self._ser.write(pkt + bytes([sum(pkt) & 0xFF]))
        hdr = self._ser.read(5)
        if len(hdr) < 5 or hdr[:2] != b"\x57\xab":
            self._ser.reset_input_buffer()
            raise CH9329Error(f"指令 0x{cmd:02X} 無回應或格式錯誤: {hdr.hex(' ')}")
        body = self._ser.read(hdr[4] + 1)
        if len(body) != hdr[4] + 1 or (sum(hdr + body[:-1]) & 0xFF) != body[-1]:
            self._ser.reset_input_buffer()
            raise CH9329Error(f"指令 0x{cmd:02X} 回應校驗失敗")
        if hdr[2] != self.addr or hdr[3] not in (cmd | 0x80, cmd | 0xC0):
            self._ser.reset_input_buffer()
            raise CH9329Error(f"指令 0x{cmd:02X} 回應位址或指令不符: {hdr.hex(' ')}")
        if hdr[3] == cmd | 0xC0:
            if not hdr[4]:
                raise CH9329Error(f"指令 0x{cmd:02X} 錯誤回應缺少狀態碼")
            raise CH9329Error(f"指令 0x{cmd:02X} 失敗，狀態碼 0x{body[0]:02X}")
        return body[:-1]

    def _poll_info(self):
        try:
            d = self._xfer(CMD_GET_INFO, b"")
            if len(d) < 3:
                raise CH9329Error(f"晶片資訊回應過短: {d.hex(' ')}")
        except CH9329Error as e:
            log.debug("%s", e)
            self._set(chip=False, usb=False)
            return
        self._set(chip=True, usb=bool(d[1]), num=bool(d[2] & 1), caps=bool(d[2] & 2),
                  scroll=bool(d[2] & 4), version=f"V{(d[0] - 0x30) / 10 + 1:.1f}")

    def _run(self):
        next_poll = 0.0
        while not self._stop.is_set():
            if self._ser is None and not self._open():
                self._stop.wait(2)
                continue
            item = self._take(next_poll - time.monotonic())
            try:
                if item:
                    try:
                        self._xfer(*item[:2])
                    except CH9329Error as e:
                        log.debug("%s", e)
                if time.monotonic() >= next_poll:
                    next_poll = time.monotonic() + POLL_INTERVAL
                    self._poll_info()
            except (serial.SerialException, OSError) as e:
                log.warning("CH9329 序列埠錯誤: %s", e)
                self._close_serial()
