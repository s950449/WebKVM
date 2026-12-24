"""以瀏覽器回報的 ack 估算網路排隊延遲，並據此決定何時送、何時調整位元率。

WebSocket 走 TCP，網路變慢時資料會無聲地堆在核心與代理的緩衝區裡，只看佇列長度看不出來。
瀏覽器每收到一個影格就回報它的時間戳，伺服器便能知道有多少資料還在路上、已經等了多久。
"""
import collections
import time

INFLIGHT_BUDGET = 0.15   # 最舊的未確認影格比基準 RTT 多等這麼久，就先不再送
RATE_WINDOW = 1.0
RTT_WINDOW = 0.5


class FlowControl:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._unacked = collections.deque()  # (id, 送出時間, 位元組, 是否關鍵影格)
        self._acked = collections.deque()    # (時間, 位元組)
        self._rtts = collections.deque()     # (時間, rtt)
        self._base = collections.deque(maxlen=3)
        self._probe_at = None

    @property
    def base_rtt(self):
        """線路空閒時的往返時間；還沒量到時為 None。"""
        return min(self._base) if self._base else None

    @property
    def idle(self):
        return not self._unacked

    def probe_sent(self):
        self._probe_at = self._clock()

    def probe_acked(self):
        """探測訊息很小，而且只在線路清空時送出，量到的就是不含排隊的往返時間。

        影格的 rtt 含有自己的傳輸時間，慢速網路上會高估，不能拿來提高基準；
        取最近三次探測，路徑改變後基準才會跟著上升。
        """
        if self._probe_at is not None:
            self._base.append(self._clock() - self._probe_at)
            self._probe_at = None

    @property
    def key_in_flight(self):
        return any(u[3] for u in self._unacked)

    def sent(self, id_, size, key):
        self._unacked.append((id_, self._clock(), size, key))

    def ack(self, id_):
        now = self._clock()
        t_sent, size = None, 0
        while self._unacked and self._unacked[0][0] <= id_:
            _, t_sent, n, _ = self._unacked.popleft()
            size += n
        if t_sent is None:
            return
        rtt = now - t_sent
        if self._base and rtt < min(self._base):
            self._base.append(rtt)
        self._rtts.append((now, rtt))
        self._acked.append((now, size))
        self._prune(now)

    def _prune(self, now):
        for dq, window in ((self._rtts, RTT_WINDOW), (self._acked, RATE_WINDOW)):
            while dq and now - dq[0][0] > window:
                dq.popleft()

    def ready(self):
        """網路還跟得上、可以再送一個影格。"""
        if not self._unacked:
            return True
        base = self.base_rtt
        return base is not None and self._clock() - self._unacked[0][1] < base + INFLIGHT_BUDGET

    def queue_delay(self):
        """目前的排隊延遲（秒）。取短時間內的最小值，單一大影格不會被誤認為壅塞。"""
        base = self.base_rtt
        if base is None:
            return 0.0
        now = self._clock()
        self._prune(now)
        if self._rtts:
            cur = min(r for _, r in self._rtts)
        elif self._unacked:
            cur = now - self._unacked[0][1]
        else:
            return 0.0
        return max(0.0, cur - base)

    def delivered_kbps(self):
        self._prune(self._clock())
        return sum(n for _, n in self._acked) * 8 / 1000 / RATE_WINDOW


# blocked：還有影格送不出去，或正在等網路清空
Sample = collections.namedtuple("Sample", "queue_delay kbps skips blocked", defaults=(False,))


class BitrateLadder:
    """自動位元率：壅塞時快速降階，持續順暢才慢慢升階。

    ffmpeg 無法在執行中改位元率，每次調整都要重啟編碼器，所以只用少數幾階並限制頻率。
    編碼器由所有觀看者共用，因此以狀況最好的觀看者為準；較慢的人靠略過影格跟上。
    """

    STEPS = (1000, 2000, 4000, 8000, 12000, 20000, 30000)
    BAD_DELAY = 0.1
    GOOD_DELAY = 0.05
    COOLDOWN = 3.0          # 調整後先等新位元率生效
    HOLD_MIN, HOLD_MAX = 20.0, 300.0
    PROBE_WINDOW = 60.0     # 升階後這段時間內又壅塞就算升階失敗，下次等久一點

    def __init__(self):
        self._history = collections.deque(maxlen=5)  # 最近幾次取樣：True 壅塞 / False 順暢 / None 之間
        self._changed_at = None
        self._before_up = None  # 上次是升階時，記住升階前的位元率
        self._hold = self.HOLD_MIN

    def update(self, now, samples, rate, ceiling):
        """每秒呼叫一次；需要調整時回傳新的位元率（kbps），否則回傳 None。"""
        if self._changed_at is None:
            self._changed_at = now
        verdicts = [self._congested(s, rate) for s in samples]
        self._history.append(False if False in verdicts else None if None in verdicts else True)
        kbps = max(s.kbps for s in samples)
        since = now - self._changed_at

        if self._history.count(True) >= 2 and since >= self.COOLDOWN:
            lower = [s for s in self.STEPS if s < rate][-2:]  # 一次最多降兩階
            if not lower:
                return None
            if since >= self.PROBE_WINDOW:
                self._hold = self.HOLD_MIN
            elif self._before_up:  # 升階失敗：回到剛才還順暢的位元率
                self._hold = min(self._hold * 2, self.HOLD_MAX)
                return self._change(now, self._before_up)
            fits = [s for s in lower if s <= kbps * 0.8]
            return self._change(now, fits[-1] if fits else lower[0])

        clean = len(self._history) == self._history.maxlen and not any(h is not False for h in self._history)
        if clean and rate < ceiling and since >= self._hold:
            return self._change(now, min([s for s in self.STEPS if s > rate] + [ceiling]), before_up=rate)
        return None

    def _congested(self, s, rate):
        """True 壅塞 / False 順暢 / None 之間。"""
        # 畫面靜止時送出的量很少，偶發的延遲不代表頻寬不足
        if s.skips or s.blocked or (s.queue_delay > self.BAD_DELAY and s.kbps >= rate * 0.5):
            return True
        return False if s.queue_delay < self.GOOD_DELAY else None

    def _change(self, now, rate, before_up=None):
        self._changed_at, self._before_up = now, before_up
        self._history.clear()
        return rate
