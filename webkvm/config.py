import dataclasses
import json
import logging
import tomllib
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8443
    tls: bool = True
    cert: str = ""      # 留空則自動產生自簽憑證
    key: str = ""
    session_hours: float = 12
    secure_cookie: bool = True  # 關閉 TLS 時 Session Cookie 仍標記 Secure（前有 HTTPS 反向代理）
    trusted_proxies: list[str] = field(default_factory=list)   # 反向代理的 IP 或網段，只有來自這些位址的連線才採用 X-Forwarded-For


@dataclass
class VideoConfig:
    device: str = "auto"    # auto 或 /dev/v4l/by-id/... 路徑
    width: int = 1920
    height: int = 1080
    fps: int = 60
    encoder: str = "qsv"    # qsv (AV1) | auto | vaapi | libx264
    bitrate: int = 8000     # kbps
    auto_bitrate: bool = False  # 依網路狀況自動降低位元率，以 bitrate 為上限
    gop: float = 1.0        # 關鍵影格間隔（秒）；keyframe_on_demand 生效時不使用
    keyframe_on_demand: bool = True  # 平常用長 GOP，需要時才向 ffmpeg 要求關鍵影格；不支援時自動改用 gop
    vaapi_device: str = "/dev/dri/renderD128"
    qsv_device: str = "/dev/dri/renderD128"


@dataclass
class AudioConfig:
    enabled: bool = True
    device: str = "auto"    # auto、ALSA 裝置（如 hw:CARD=Video,DEV=0）或 pulse:<來源名稱>
    bitrate: int = 128      # Opus kbps


@dataclass
class MicConfig:
    enabled: bool = True
    device: str = ""        # 空白 = 未設定；ALSA 名稱（如 plughw:CARD=Device,DEV=0）或 pulse:<sink 名稱>
    channels: int = 2       # 輸出到裝置的聲道數（瀏覽器送來的是單聲道）


@dataclass
class HidConfig:
    port: str = "auto"      # auto 或序列埠路徑
    baud: int = 115200
    address: int = 0
    jiggle: bool = False        # 防休眠：被控端閒置時輕微移動滑鼠（WebUI 可切換，存到 state.json）
    jiggle_interval: int = 60   # 閒置幾秒後移動一次（5–3600）


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    mic: MicConfig = field(default_factory=MicConfig)
    hid: HidConfig = field(default_factory=HidConfig)


def _fill(obj, values, section):
    names = {f.name for f in dataclasses.fields(obj)}
    for k, v in values.items():
        if k in names:
            setattr(obj, k, v)
        else:
            log.warning("設定檔 [%s] 中未知的選項: %s", section, k)


def load(path):
    cfg = Config()
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        for section in ("server", "video", "audio", "mic", "hid"):
            _fill(getattr(cfg, section), raw.get(section, {}), section)
    return cfg


# WebUI 中調整的影像設定與防休眠開關存在 state.json，重啟後沿用
VIDEO_STATE_KEYS = ("device", "width", "height", "fps", "bitrate", "auto_bitrate")


def load_state(cfg, data_dir):
    p = data_dir / "state.json"
    try:
        state = json.loads(p.read_text())
    except (OSError, ValueError):
        return
    for k in VIDEO_STATE_KEYS:
        if k in state.get("video", {}):
            setattr(cfg.video, k, state["video"][k])
    if "jiggle" in state.get("hid", {}):
        cfg.hid.jiggle = bool(state["hid"]["jiggle"])


def save_state(cfg, data_dir):
    state = {"video": {k: getattr(cfg.video, k) for k in VIDEO_STATE_KEYS},
             "hid": {"jiggle": cfg.hid.jiggle}}
    (data_dir / "state.json").write_text(json.dumps(state, indent=2))
