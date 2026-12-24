import asyncio
import json

import pytest

from webkvm import pipeline
from webkvm.config import VideoConfig
from webkvm.flow import BitrateLadder, FlowControl, Sample
from webkvm.pipeline import PROBE, Client
from webkvm.video import KEY_COMMAND, VideoPipeline, build_cmd


LOOP = asyncio.new_event_loop()  # Client 的 Event 會綁定第一次等待它的迴圈


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def drain(client):
    """取出目前可以送出的所有項目。"""
    out = []

    async def run():
        while True:
            try:
                async with asyncio.timeout(0.01):
                    out.append(await client.next())
            except TimeoutError:
                return

    LOOP.run_until_complete(run())
    return out


# ---------- FlowControl ----------

def probe(f, clock, rtt):
    f.probe_sent()
    clock.now += rtt
    f.probe_acked()


def test_flow_stops_when_acks_stall_and_resumes(clock):
    f = FlowControl(clock)
    f.sent(1, 1000, True)
    assert not f.ready()  # 還不知道往返時間，一次只送一個
    f.ack(1)
    probe(f, clock, 0.02)
    f.sent(2, 1000, False)
    clock.now += 0.1
    assert f.ready()
    clock.now += 0.1
    assert not f.ready()
    f.ack(2)
    assert f.ready()


def test_queue_delay_ignores_single_large_frame(clock):
    f = FlowControl(clock)
    probe(f, clock, 0.02)
    for i, rtt in enumerate([0.02, 0.02, 0.3, 0.02]):
        f.sent(i, 1000, False)
        clock.now += rtt
        f.ack(i)
    assert f.queue_delay() == pytest.approx(0, abs=1e-6)
    for i in range(10, 20):
        f.sent(i, 1000, False)
        clock.now += 0.2
        f.ack(i)
    assert f.queue_delay() == pytest.approx(0.18)


def test_base_rtt_only_rises_by_probe(clock):
    f = FlowControl(clock)
    probe(f, clock, 0.02)
    for i in range(300):  # 塞車時影格的 rtt 再久也不算基準
        f.sent(i, 1000, False)
        clock.now += 0.5
        f.ack(i)
    assert f.base_rtt == pytest.approx(0.02)
    for _ in range(3):  # 路徑真的改變
        probe(f, clock, 0.12)
    assert f.base_rtt == pytest.approx(0.12)


# ---------- Client ----------

def congested(clock):
    c = Client(gop=True, clock=clock)
    c.push(1, True, b"K1")
    assert drain(c) == [PROBE, b"K1"]
    clock.now += 0.02
    c.flow.probe_acked()
    c.ack(1)
    c.push(2, False, b"D2")
    assert drain(c) == [b"D2"]
    clock.now += 0.3  # D2 遲遲沒有 ack
    return c


def test_stale_frames_are_skipped_until_key(clock):
    c = congested(clock)
    c.send_text("info")
    c.push(3, False, b"D3")
    clock.now += 0.3
    c.push(4, False, b"D4")
    assert c.need_key and c.skips == 1
    assert not c.wants_key  # 網路還塞著，先不要求關鍵影格
    c.push(5, False, b"D5")
    assert drain(c) == ["info"]  # 文字訊息不受影響
    c.ack(2)
    assert c.wants_key
    c.push(6, True, b"K6")
    c.push(7, False, b"D7")
    assert drain(c) == [PROBE, b"K6", b"D7"]


def test_waiting_key_survives_skip_and_is_replaced_by_newer(clock):
    c = congested(clock)
    c.reset()
    c.push(3, True, b"K3")
    clock.now += 0.3
    c.push(4, False, b"D4")
    assert c.need_key and [p[3] for p in c._packets] == [b"K3"]
    c.push(5, True, b"K5")
    c.ack(2)
    assert drain(c) == [PROBE, b"K5"]


def test_audio_packets_are_bounded_without_acks(clock):
    c = Client(clock=clock)
    for i in range(pipeline.CLIENT_QUEUE + 1):
        c.push(i, True, bytes([i]))
    assert drain(c) == [bytes([pipeline.CLIENT_QUEUE])]


def test_paused_client_gets_nothing(clock):
    p = VideoPipeline(VideoConfig())
    c = Client(gop=True, clock=clock)
    c.push(1, True, b"K")

    async def scenario():
        p.on_message(c, {"t": "pause"})
        c.push(2, True, b"K")
        assert not c.wants_key
        p.on_message(c, {"t": "ping", "id": 5})

    asyncio.run(scenario())
    assert [json.loads(m) for m in drain(c)] == [{"t": "pong", "id": 5}, {"t": "probe"}]


# ---------- BitrateLadder ----------

def run_ladder(ladder, start, seconds, rate, ceiling, sample):
    changes = []
    for t in range(start, start + seconds):
        new = ladder.update(float(t), [sample(rate)] if callable(sample) else sample, rate, ceiling)
        if new:
            changes.append((t, new))
            rate = new
    return rate, changes


def test_ladder_steps_down_fast_and_up_slowly():
    ladder = BitrateLadder()
    thin = lambda rate: Sample(0.2, 3000, 1) if rate > 3000 else Sample(0.0, rate, 0)
    rate, changes = run_ladder(ladder, 0, 15, 20000, 20000, thin)
    assert rate == 2000
    assert changes[0][0] <= 4
    rate, changes = run_ladder(ladder, 15, 60, rate, 8000, lambda r: Sample(0.0, r, 0))
    assert [r for _, r in changes] == [4000, 8000]
    assert all(b - a >= 20 for (a, _), (b, _) in zip(changes, changes[1:]))


def test_ladder_backs_off_after_failed_probe():
    thin = lambda rate: Sample(0.2, 2500, 1) if rate > 2000 else Sample(0.0, rate, 0)
    _, changes = run_ladder(BitrateLadder(), 0, 600, 2000, 8000, thin)
    ups = [t for t, r in changes if r > 2000]
    gaps = [b - a for a, b in zip(ups, ups[1:])]
    assert gaps == sorted(gaps) and gaps[-1] > 2 * gaps[0]


def test_ladder_follows_best_viewer_and_ignores_idle_delay():
    good, bad = Sample(0.0, 8000, 0), Sample(0.5, 500, 2)
    assert run_ladder(BitrateLadder(), 0, 30, 8000, 8000, [bad, good])[1] == []
    assert run_ladder(BitrateLadder(), 0, 30, 8000, 8000, [Sample(0.2, 100, 0)])[1] == []


def test_ladder_steps_down_on_starved_link_despite_dead_viewer():
    # 關鍵影格要傳好幾秒：很少略過、送達量極低，但一直卡著
    starved, dead = Sample(5.0, 300, 0, True), Sample(30.0, 0, 0, True)
    assert run_ladder(BitrateLadder(), 0, 20, 8000, 8000, [starved, dead])[0] == 1000


def test_ladder_returns_to_last_good_rate_after_failed_probe():
    link = lambda rate: Sample(0.2, 5000, 1) if rate > 5000 else Sample(0.0, rate, 0)
    _, changes = run_ladder(BitrateLadder(), 0, 60, 4000, 8000, link)
    assert [r for _, r in changes][:2] == [8000, 4000]


# ---------- 關鍵影格要求 ----------

@pytest.mark.parametrize("encoder", ["qsv", "vaapi", "libx264"])
def test_key_on_demand_options(encoder):
    cfg = VideoConfig()
    cmd = build_cmd(cfg, "/dev/video0", encoder, 2000, True)
    assert cmd[cmd.index("-g") + 1] == "600"
    assert cmd[cmd.index("-vf") + 1].startswith("metadata@k=")
    assert "-nostdin" not in cmd  # 要從 stdin 收指令
    assert cmd[cmd.index("-b:v") + 1] == "2000k"
    plain = build_cmd(cfg, "/dev/video0", encoder)
    assert plain[plain.index("-g") + 1] == "60"
    assert "-nostdin" in plain and "-force_key_frames" not in plain


class FakeProc:
    returncode = None

    def __init__(self):
        self.stdin = self
        self.written = []
        self.terminated = False

    def is_closing(self):
        return False

    def write(self, data):
        self.written.append(data)

    def terminate(self):
        self.terminated = True


def test_key_requests_are_merged_and_fall_back(monkeypatch, clock):
    monkeypatch.setattr("webkvm.video.time.monotonic", clock)
    p = VideoPipeline(VideoConfig())
    p._proc = proc = FakeProc()
    p._t0 = 0
    p.clients = {Client(gop=True, clock=clock), Client(gop=True, clock=clock)}
    for _ in range(10):
        p._units += 1
        p._publish(b"d", False)
    assert proc.written == [KEY_COMMAND]
    p._publish(b"k", True)
    p._publish(b"d", False)
    assert proc.written == [KEY_COMMAND]  # 沒有人在等了

    for c in p.clients:
        c.reset()
    for _ in range(180):
        clock.now += 1 / 60
        p._units += 1
        p._publish(b"d", False)
    assert not p.key_on_demand and proc.terminated  # 一直沒有關鍵影格：改用固定間隔


def test_av1_falls_back_to_h264_for_old_browsers():
    async def scenario():
        p = VideoPipeline(VideoConfig())
        p._ensure_running = lambda: None
        modern = p.subscribe()
        modern.av1 = True
        assert p._pick_encoder() == "qsv"
        old = p.subscribe(av1=False)
        assert p._pick_encoder() in ("vaapi", "libx264")
        p.unsubscribe(old)
        assert p._pick_encoder() == "qsv"

    asyncio.run(scenario())


def test_returns_to_av1_after_old_browser_leaves(monkeypatch):
    monkeypatch.setattr("webkvm.video.AV1_RETURN_DELAY", 0)

    async def scenario():
        p = VideoPipeline(VideoConfig())
        p._ensure_running = lambda: None
        p.subscribe()
        old = p.subscribe(av1=False)
        p.running, p.encoder = True, "vaapi"
        p.unsubscribe(old)
        await asyncio.sleep(0.01)
        assert p._restart

    asyncio.run(scenario())


# ---------- 管線 ----------

class ShellPipeline(pipeline.FFmpegPipeline):
    stall_timeout = 0.1

    def __init__(self, script):
        super().__init__()
        self.script = script
        self.starts = 0

    def _command(self):
        self.starts += 1
        return ["sh", "-c", self.script]

    def _info(self):
        return {"n": self.starts}

    def _parser(self):
        return lambda chunk: [(chunk, True)]


def test_stalled_ffmpeg_is_restarted(monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_DELAY", 0.01)

    async def scenario():
        p = ShellPipeline("printf x; exec sleep 60")
        failures = []
        p._on_failure = lambda units, msg: failures.append(msg) or msg
        c = p.subscribe()
        async with asyncio.timeout(5):
            while p.starts < 3:
                await asyncio.sleep(0.01)
        texts = [json.loads(await c.next()) for _ in range(3)]
        assert [t["t"] for t in texts] == ["info", "error", "info"]
        assert not failures  # 沒有訊號不算編碼器失敗
        await p.shutdown()
        assert p._task.done()

    asyncio.run(scenario())


def test_viewer_joining_during_idle_stop_is_served(monkeypatch):
    monkeypatch.setattr(pipeline, "IDLE_STOP", 0.01)

    async def scenario():
        p = ShellPipeline("trap 'sleep 0.2; exit' TERM; while :; do printf x; sleep 0.02; done")
        c = p.subscribe()
        await c.next()
        p.unsubscribe(c)
        await asyncio.sleep(0.05)  # 正在等舊的程序結束
        c = p.subscribe()
        async with asyncio.timeout(5):
            while not isinstance(await c.next(), bytes):
                pass
        assert p.starts == 2
        await p.shutdown()

    asyncio.run(scenario())
