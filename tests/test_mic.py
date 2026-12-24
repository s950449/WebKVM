import asyncio

from webkvm import config, mic


class _Ws:
    """假的 WebSocket；stalled 時送出永遠不會完成，如同對方不讀取。"""

    def __init__(self, stalled=False):
        self.stalled, self.calls = stalled, []

    async def send_json(self, data):
        self.calls.append(data["t"])
        if self.stalled:
            await asyncio.Event().wait()

    async def close(self):
        self.calls.append("close")


def _run(monkeypatch, scenario):
    monkeypatch.setattr(mic, "build_cmd", lambda cfg: ["cat"])  # 不使用音效裝置
    monkeypatch.setattr(mic, "DISMISS_TIMEOUT", 0.2)

    async def main():
        sink = mic.MicSink(config.MicConfig(device="test"))
        try:
            await asyncio.wait_for(scenario(sink), 10)
        finally:
            await sink.shutdown()

    asyncio.run(main())


def test_stalled_holder_does_not_block_takeover(monkeypatch):
    async def scenario(sink):
        await sink.open(_Ws(stalled=True))
        for _ in range(2):
            new = await asyncio.wait_for(sink.open(_Ws(stalled=True)), 5)
            assert sink.session is new
        await asyncio.sleep(0.4)
        assert not sink._dismissing

    _run(monkeypatch, scenario)


def test_replaced_holder_is_told_and_closed(monkeypatch):
    async def scenario(sink):
        old = _Ws()
        first = await sink.open(old)
        second = await sink.open(_Ws())
        await asyncio.gather(*sink._dismissing)
        assert old.calls == ["error", "close"]
        assert first.closing and first.proc.returncode is not None
        assert sink.session is second

    _run(monkeypatch, scenario)
