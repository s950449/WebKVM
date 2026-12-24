"""瀏覽器麥克風 (WebCodecs Opus 封包) → 包成 Ogg → ffmpeg 解碼 → 輸出到 ALSA / PulseAudio 裝置。

被控端要能「聽到」這個聲音，需要硬體把該輸出裝置接到被控端的麥克風輸入，
例如 USB 音效卡的耳機孔用 3.5 mm 線接到被控端的 Mic-in。
"""
import asyncio
import collections
import contextlib
import fcntl
import logging
import random
import shlex
import struct

from .pipeline import PipelineError

log = logging.getLogger(__name__)

CHANNELS = 1          # 瀏覽器端固定編碼成單聲道
PRE_SKIP = 312        # libopus 在 48 kHz 的標準 pre-skip
MAX_BACKLOG = 2048    # 寫不進 ffmpeg 的位元組超過這個量就丟封包，避免延遲累積
DISMISS_TIMEOUT = 5   # 秒；通知並關閉被接手連線的時限
F_SETPIPE_SZ = 1031   # Linux：縮小 pipe 緩衝，否則 64 KB 等於好幾秒的延遲


# ---------- Ogg 封裝 (RFC 3533 / RFC 7845) ----------

def _crc_table():
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        table.append(r & 0xFFFFFFFF)
    return table


_CRC = _crc_table()


def ogg_crc(data):
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[((crc >> 24) ^ b) & 0xFF]
    return crc


def opus_samples(packet):
    """依 TOC 位元組 (RFC 6716 §3.1) 算出封包在 48 kHz 下的取樣數。"""
    toc = packet[0]
    cfg = toc >> 3
    if cfg < 12:
        frame = (480, 960, 1920, 2880)[cfg & 3]
    elif cfg < 16:
        frame = (480, 960)[cfg & 1]
    else:
        frame = (120, 240, 480, 960)[cfg & 3]
    code = toc & 3
    if code == 0:
        n = 1
    elif code in (1, 2):
        n = 2
    else:
        n = packet[1] & 0x3F if len(packet) > 1 else 0
    return frame * n


class OggOpusWriter:
    """每個 Opus 封包各自成一頁，讓 ffmpeg 收到就能解碼。"""

    def __init__(self, channels=CHANNELS):
        self.channels = channels
        self.serial = random.getrandbits(32)
        self.seq = 0
        self.granule = 0

    def _page(self, packet, granule, flags=0):
        lacing = bytes([255] * (len(packet) // 255) + [len(packet) % 255])
        page = bytearray(struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule,
                                     self.serial, self.seq, 0, len(lacing)))
        page += lacing
        page += packet
        struct.pack_into("<I", page, 22, ogg_crc(page))
        self.seq += 1
        return bytes(page)

    def header(self):
        head = b"OpusHead" + struct.pack("<BBHIhB", 1, self.channels, PRE_SKIP, 48000, 0, 0)
        vendor = b"WebKVM"
        tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
        return self._page(head, 0, flags=0x02) + self._page(tags, 0)

    def packet(self, packet):
        """回傳整頁；封包不合法（空的或超過單頁上限）時回傳 None。"""
        if not packet or len(packet) >= 255 * 255:
            return None
        self.granule += opus_samples(packet)
        return self._page(packet, self.granule)


# ---------- ffmpeg 輸出 ----------

def build_cmd(cfg):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
           "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
           "-f", "ogg", "-i", "pipe:0", "-ac", str(int(cfg.channels)), "-ar", "48000"]
    dev = cfg.device
    if dev.startswith("pulse:"):
        sink = dev.removeprefix("pulse:")
        cmd += ["-f", "pulse", "-buffer_duration", "60"]
        if sink:
            cmd += ["-device", sink]
        cmd += ["WebKVM microphone"]
    else:
        cmd += ["-f", "alsa", dev]
    return cmd


class MicSession:
    def __init__(self, ws, proc):
        self.ws = ws
        self.proc = proc
        self.writer = OggOpusWriter()
        self.closing = False
        self.dropped = 0
        self.tail = collections.deque(maxlen=15)
        self.watch = None

    def write(self, packet):
        stdin = self.proc.stdin
        if self.closing or self.proc.returncode is not None or stdin.is_closing():
            return
        if stdin.transport.get_write_buffer_size() > MAX_BACKLOG:
            # 輸出裝置跟不上（或時脈較慢），丟掉以免延遲越積越多；
            # 在封裝前丟，Ogg 頁序號與 granule 才不會出現缺口
            self.dropped += 1
            return
        page = self.writer.packet(packet)
        if page is not None:
            stdin.write(page)


class MicSink:
    """同一時間只有一個瀏覽器能使用麥克風；新的連線會接手舊的。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.session = None
        self.last_error = None
        self._dismissing = set()  # 保留參照，避免進行中的 task 被回收
        self._lock = asyncio.Lock()  # 避免兩個連線同時 open 各自啟動 ffmpeg

    def describe(self):
        reason = None
        if not self.cfg.enabled:
            reason = "麥克風已在設定檔中停用"
        elif not self.cfg.device:
            reason = "尚未設定輸出裝置（config.toml 的 [mic] device）"
        return {"enabled": self.cfg.enabled, "device": self.cfg.device,
                "available": reason is None, "reason": reason,
                "active": self.session is not None, "error": self.last_error}

    async def open(self, ws):
        reason = self.describe()["reason"]
        if reason:
            raise PipelineError(reason)
        async with self._lock:
            return await self._open(ws)

    async def _open(self, ws):
        if self.session:
            old = self.session
            # 不等待：對方不讀取時送出會一直卡住，而這裡持有 _lock，其他人就都無法接手
            task = asyncio.create_task(self._dismiss(old.ws))
            self._dismissing.add(task)
            task.add_done_callback(self._dismissing.discard)
            await self.close(old)

        cmd = build_cmd(self.cfg)
        log.info("mic: 啟動 ffmpeg: %s", shlex.join(cmd))
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        pipe = proc.stdin.transport.get_extra_info("pipe")
        with contextlib.suppress(OSError, AttributeError):
            fcntl.fcntl(pipe.fileno(), F_SETPIPE_SZ, 4096)

        s = MicSession(ws, proc)
        s.watch = asyncio.create_task(self._watch(s))
        proc.stdin.write(s.writer.header())
        self.session = s
        self.last_error = None
        return s

    async def _dismiss(self, ws):
        with contextlib.suppress(ConnectionError, RuntimeError, TimeoutError):
            async with asyncio.timeout(DISMISS_TIMEOUT):
                await ws.send_json({"t": "error", "msg": "麥克風已被其他連線接手"})
                await ws.close()

    async def close(self, s):
        if s.closing:
            return
        s.closing = True
        if self.session is s:
            self.session = None
        p = s.proc
        if p.returncode is None:
            with contextlib.suppress(OSError):
                p.stdin.close()
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 2)
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()
        if s.watch:
            await s.watch
        if s.dropped:
            log.info("mic: 輸出跟不上，共丟棄 %d 個封包", s.dropped)

    async def shutdown(self):
        if self.session:
            await self.close(self.session)

    async def _watch(self, s):
        async for line in s.proc.stderr:
            t = line.decode(errors="replace").strip()
            if t:
                s.tail.append(t)
                log.info("mic ffmpeg: %s", t)
        await s.proc.wait()
        if s.closing:
            return
        # ffmpeg 自己結束了（裝置不存在、被占用…）：通知瀏覽器並結束這次連線
        msg = "\n".join(s.tail) or f"ffmpeg 結束 (code {s.proc.returncode})"
        log.warning("mic 輸出中斷: %s", msg)
        self.last_error = msg
        s.closing = True
        if self.session is s:
            self.session = None
        with contextlib.suppress(ConnectionError, RuntimeError):
            await s.ws.send_json({"t": "error", "msg": msg})
        with contextlib.suppress(ConnectionError, RuntimeError):
            await s.ws.close()
