"""擷取卡 (YUYV) → ffmpeg AV1 / H.264 編碼 → 逐影格分送。"""
import asyncio
import functools
import glob
import json
import logging
import os
import re
import subprocess
import time

from .flow import BitrateLadder, Sample
from .pipeline import FFmpegPipeline

log = logging.getLogger(__name__)

AUD = b"\x00\x00\x01\x09"

# 即時要求關鍵影格：濾鏡鏈最前面放一個平常停用的 metadata 濾鏡，從 stdin 送指令讓它只對
# 下一個影格加上標記，-force_key_frames scd_metadata 看到標記就編成關鍵影格。
# 這樣可以用很長的 GOP（靜止畫面省下大量頻寬），需要時又不必重啟 ffmpeg。
KEY_FILTER = "metadata@k=mode=add:key=lavfi.scd.time:value=1:enable=0,"
KEY_COMMAND = b"cmetadata@k -1 enable eq(t,if(ld(0),ld(1),st(0,1)*st(1,t)))\n"
KEY_GOP = 10.0          # 可即時要求時的關鍵影格間隔（秒）
KEY_INTERVAL = 0.3      # 兩次要求的最短間隔，多個觀看者的要求會合併
KEY_RETRY = 1.0
KEY_TIMEOUT = 2.0       # 要求後這麼久、又過了 KEY_TIMEOUT_UNITS 個影格仍沒有回應就視為不支援
KEY_TIMEOUT_UNITS = 30
AV1_RETURN_DELAY = 10.0  # 不支援 AV1 的瀏覽器離開多久後切回 AV1，避免它重連時來回切換


def list_devices():
    out = []
    for p in sorted(glob.glob("/dev/v4l/by-id/*-video-index0")):
        name = os.path.basename(p).removeprefix("usb-").removesuffix("-video-index0")
        out.append({"path": p, "name": name})
    return out


def resolve_device(dev):
    if dev != "auto":
        return dev
    devs = list_devices()
    for d in devs:
        if "MACROSILICON" in d["name"].upper():
            return d["path"]
    return devs[0]["path"] if devs else "/dev/video0"


def list_modes(dev):
    """列出裝置支援的 YUYV 解析度與畫面更新率。"""
    try:
        out = subprocess.run(["v4l2-ctl", "-d", dev, "--list-formats-ext"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    modes, in_yuyv, cur = [], False, None
    for line in out.splitlines():
        if m := re.search(r"\[\d+\]: '(\w+)'", line):
            in_yuyv = m.group(1) == "YUYV"
            continue
        if not in_yuyv:
            continue
        if m := re.search(r"Size: Discrete (\d+)x(\d+)", line):
            cur = {"width": int(m.group(1)), "height": int(m.group(2)), "fps": []}
            modes.append(cur)
        elif (m := re.search(r"\(([\d.]+) fps\)", line)) and cur is not None:
            cur["fps"].append(round(float(m.group(1))))
    return modes


@functools.cache
def _ffmpeg_encoders():
    try:
        return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                              capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def build_cmd(cfg, device, encoder, bitrate=None, key_on_demand=False):
    gop = max(1, round(cfg.fps * (max(cfg.gop, KEY_GOP) if key_on_demand else cfg.gop)))
    br = int(bitrate or cfg.bitrate)
    vf = KEY_FILTER if key_on_demand else ""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning"]
    # stdin 的指令每個 stats_period 才檢查一次，縮短它才能很快拿到關鍵影格
    cmd += ["-nostats", "-stats_period", "0.02"] if key_on_demand else ["-nostdin"]
    if encoder == "vaapi":
        cmd += ["-vaapi_device", cfg.vaapi_device]
    elif encoder == "qsv":
        cmd += ["-init_hw_device", f"qsv=qs:hw,child_device={cfg.qsv_device}",
                "-filter_hw_device", "qs"]
    cmd += ["-fflags", "nobuffer", "-flags", "low_delay",
            "-f", "v4l2", "-input_format", "yuyv422",
            "-video_size", f"{cfg.width}x{cfg.height}", "-framerate", str(cfg.fps),
            "-i", device]
    if encoder == "qsv":
        cmd += ["-vf", vf + "format=nv12,hwupload=extra_hw_frames=16",
                "-c:v", "av1_qsv", "-preset", "veryfast", "-async_depth", "1",
                "-low_delay_brc", "1", "-look_ahead_depth", "0",
                "-b:v", f"{br}k", "-maxrate", f"{br * 3 // 2}k"]
    elif encoder == "vaapi":
        cmd += ["-vf", vf + "format=nv12,hwupload", "-c:v", "h264_vaapi", "-profile:v", "high",
                "-async_depth", "1", "-aud", "1", "-rc_mode", "VBR",
                "-b:v", f"{br}k", "-maxrate", f"{br * 3 // 2}k"]
    else:
        cmd += ["-vf", vf + "format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                "-tune", "zerolatency", "-x264-params", "aud=1:repeat-headers=1",
                "-b:v", f"{br}k", "-maxrate", f"{br}k", "-bufsize", f"{br // 2}k"]
    if key_on_demand:
        cmd += ["-force_key_frames", "scd_metadata"]
        if encoder != "vaapi":  # h264_vaapi 的強制關鍵影格一律是 IDR
            cmd += ["-forced_idr" if encoder == "qsv" else "-forced-idr", "1"]
    cmd += ["-bf", "0", "-g", str(gop), "-flush_packets", "1",
            "-f", "ivf" if encoder == "qsv" else "h264", "-"]
    return cmd


def is_keyframe(au):
    i = au.find(b"\x00\x00\x01")
    while 0 <= i < len(au) - 3:
        t = au[i + 3] & 0x1F
        if t == 5:
            return True
        if t == 1:
            return False
        i = au.find(b"\x00\x00\x01", i + 3)
    return False


def av1_is_keyframe(frame):
    """QSV 的隨機存取影格會包含 sequence header OBU。"""
    pos = 0
    while pos < len(frame):
        header = frame[pos]
        pos += 1
        obu_type = (header >> 3) & 15
        if header & 4:
            pos += 1
        if not header & 2:
            return obu_type == 1
        size = 0
        for shift in range(0, 56, 7):
            if pos >= len(frame):
                return False
            value = frame[pos]
            pos += 1
            size |= (value & 127) << shift
            if not value & 128:
                break
        else:
            return False
        if pos + size > len(frame):
            return False
        if obu_type == 1:
            return True
        pos += size
    return False


def ivf_splitter():
    """拆除 IVF 標頭，容許任意 stdout 區塊邊界。"""
    buf = bytearray()
    header_done = False

    def feed(chunk):
        nonlocal header_done
        buf.extend(chunk)
        if not header_done:
            if len(buf) < 32:
                return []
            if buf[:4] != b"DKIF" or buf[8:12] != b"AV01":
                raise ValueError("預期 AV1 IVF 串流")
            header_size = int.from_bytes(buf[6:8], "little")
            if header_size < 32:
                raise ValueError("無效的 IVF 標頭")
            if len(buf) < header_size:
                return []
            del buf[:header_size]
            header_done = True
        out = []
        while len(buf) >= 12:
            size = int.from_bytes(buf[:4], "little")
            if len(buf) < 12 + size:
                break
            frame = bytes(buf[12:12 + size])
            del buf[:12 + size]
            out.append((frame, av1_is_keyframe(frame)))
        return out

    return feed


def annexb_splitter():
    """以 AUD 切分 Annex-B 串流；一個存取單元要等到下一個 AUD 出現才送出。"""
    buf = bytearray()

    def feed(chunk):
        buf.extend(chunk)
        out = []
        while (i := buf.find(AUD, 5)) >= 0:
            if buf[i - 1] == 0:
                i -= 1
            au = bytes(buf[:i])
            out.append((au, is_keyframe(au)))
            del buf[:i]
        return out

    return feed


class VideoPipeline(FFmpegPipeline):
    name = "video"
    gop = True
    stall_timeout = 5.0

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.device = None
        self.encoder = None
        self._vaapi_failed = False
        self._key_failed = False    # 這個 ffmpeg 不支援即時要求關鍵影格
        self._key_sent = 0.0
        self._key_wait = None       # 尚未得到回應的要求：(時間, 當時的影格數)
        self._rate = None           # 自動位元率目前的值；None 表示使用設定值
        self._ladder = BitrateLadder()
        self._seen_skips = {}

    @property
    def bitrate(self):
        limit = self.cfg.bitrate
        return min(self._rate or limit, limit) if self.cfg.auto_bitrate else limit

    @property
    def key_on_demand(self):
        return self.cfg.keyframe_on_demand and not self._key_failed

    def subscribe(self, av1=True):
        """av1=False 表示這個瀏覽器無法解碼 AV1；編碼器由所有人共用，它在線時改用 H.264。"""
        c = super().subscribe()
        c.av1 = av1
        if not av1 and self.encoder == "qsv":  # 啟動途中也算，_run_once 會發現並重來
            log.info("video: 有瀏覽器不支援 AV1，改用 H.264")
            self._respawn()
        return c

    def unsubscribe(self, c):
        super().unsubscribe(c)
        if not c.av1:
            asyncio.get_running_loop().call_later(AV1_RETURN_DELAY, self._return_to_av1)

    def _return_to_av1(self):
        if self.running and self.encoder != "qsv" and self._pick_encoder() == "qsv":
            log.info("video: 所有瀏覽器都支援 AV1，切回 AV1")
            self._respawn()

    def describe(self):
        c = self.cfg
        return {"device": c.device, "resolved": self.device or resolve_device(c.device),
                "width": c.width, "height": c.height, "fps": c.fps, "bitrate": c.bitrate,
                "auto_bitrate": c.auto_bitrate, "current_bitrate": self.bitrate,
                "encoder": self.encoder, "running": self.running, "error": self.last_error}

    def restart(self):
        self._vaapi_failed = False
        self._rate = None
        self._ladder = BitrateLadder()
        super().restart()

    def tick(self):
        """每秒呼叫一次：把網路狀況告訴各觀看者，並視需要調整位元率。"""
        if not (self.running and self._units):
            return
        samples = []
        seen, self._seen_skips = self._seen_skips, {}
        for c in self.clients:
            self._seen_skips[c] = c.skips
            if c.paused or c.flow.base_rtt is None:
                continue
            s = Sample(c.flow.queue_delay(), c.flow.delivered_kbps(), c.skips - seen.get(c, 0),
                       c.blocked)
            samples.append(s)
            c.send_text(json.dumps({"t": "flow", "q": round(s.queue_delay * 1000), "skips": s.skips,
                                    "rate": self.bitrate}), droppable=True)
        if not (self.cfg.auto_bitrate and samples):
            return
        rate = self._ladder.update(time.monotonic(), samples, self.bitrate, self.cfg.bitrate)
        if rate:
            log.info("video: 自動位元率 %d → %d kbps", self.bitrate, rate)
            self._rate = rate
            self._respawn()

    def _publish(self, payload, key):
        if key:
            self._key_wait = None
        super()._publish(payload, key)

    def _request_key(self):
        proc = self._proc
        if not self.key_on_demand or self._restart or proc.stdin.is_closing():
            return
        now = time.monotonic()
        if self._key_wait:
            t, units = self._key_wait
            if now - t > KEY_TIMEOUT and self._units - units >= KEY_TIMEOUT_UNITS:
                log.warning("video: ffmpeg 沒有回應關鍵影格要求，改用固定間隔 (%g 秒)", self.cfg.gop)
                self._key_failed = True
                self._respawn()
                return
        if now - self._key_sent < (KEY_RETRY if self._key_wait else KEY_INTERVAL):
            return
        self._key_sent = now
        self._key_wait = self._key_wait or (now, self._units)
        proc.stdin.write(KEY_COMMAND)

    def _pick_encoder(self):
        enc = self.cfg.encoder
        if enc == "auto" or (enc == "qsv" and any(not c.av1 for c in self.clients)):
            vaapi_ok = (os.path.exists(self.cfg.vaapi_device)
                        and " h264_vaapi " in _ffmpeg_encoders()
                        and not self._vaapi_failed)
            enc = "vaapi" if vaapi_ok else "libx264"
        return enc

    def _command(self):
        self.device = resolve_device(self.cfg.device)
        self.encoder = self._pick_encoder()
        self._key_wait = None
        return build_cmd(self.cfg, self.device, self.encoder, self.bitrate, self.key_on_demand)

    def _info(self):
        c = self.cfg
        return {"width": c.width, "height": c.height, "fps": c.fps,
                "encoder": self.encoder, "device": self.device,
                "codec": "av01.0.08M.08" if self.encoder == "qsv" else "h264"}

    def _parser(self):
        return ivf_splitter() if self.encoder == "qsv" else annexb_splitter()

    def _on_failure(self, units, msg):
        if units == 0 and self.key_on_demand and re.search(
                r"force_key_frames|forced[-_]idr|metadata|stats_period", msg):
            self._key_failed = True
            msg += "\n此版本的 ffmpeg 不支援即時要求關鍵影格，改用固定間隔重試"
        elif self.encoder == "vaapi" and units == 0 and self.cfg.encoder != "vaapi":
            self._vaapi_failed = True
            msg += "\nVAAPI 編碼失敗，改用 libx264 重試"
        return msg
