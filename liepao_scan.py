"""
網站自己跑「3+1獵豹」指標（跟 TradingView 上的 3+1獵豹 同一套規則），只做統計用：
  - 只看 5 分 K、網站正在掃的全部幣種
  - 3+1 記成策略 'w31'（3+1 全）、獵豹記成 'wlp'（獵豹 全）
  - 方向跟著日線偏見（K1/K2 規則，台灣 08:00 換日）
  - 止損＝過去 12 小時高低差的一半，止盈 1R
  - 不發 Telegram、不送自動下單、不推播，只記紙上單算勝率

做法：每個幣在記憶體裡留最近 1300 根 5 分 K，每次掃描把新收盤的 K 棒接上去，
整段從頭重算一次（1300 根很快），只把「這次新收盤的 K 棒」上出現的訊號交出去。
網站重開後第一次看到這個幣：先抓 1000 根補記憶，這一次不出訊號。
"""
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

TF = '5m'
BUF_MAX = 1300
SWING = 5
SL_BARS = 144          # 12 小時 ÷ 5 分
OB_CAP = 5
DAY_MS = 86_400_000

_buffers = {}          # symbol -> list of [t, o, h, l, c, v]


@dataclass
class LpSignal:
    strat: str          # 'w31' 或 'wlp'
    direction: str      # 'long' / 'short'
    entry_price: float
    sl_price: float
    tp_price: float
    candle_time: int


def _daily_bias_map(T, O, H, L, C):
    """回傳 {UTC 日序號: 偏見 1/-1/0}；跟指標一樣：K1＝前天、K2＝昨天。"""
    days = {}
    for t, o, h, l, c in zip(T, O, H, L, C):
        d = t // DAY_MS
        if d not in days:
            days[d] = [o, h, l, c]
        else:
            x = days[d]
            x[1] = max(x[1], h); x[2] = min(x[2], l); x[3] = c
    out = {}
    for d in days:
        k1, k2 = days.get(d - 2), days.get(d - 1)
        if not k1 or not k2:
            out[d] = 0
            continue
        bull = k1[3] >= k1[0]
        out[d] = 1 if (bull and k2[3] > k1[1]) or ((not bull) and not (k2[3] < k1[2])) else -1
    return out


class _Htf:
    def __init__(self, ms):
        self.ms = ms; self.key = None
        self.prevH = self.prevL = self.runH = self.runL = self.o = None
        self.reset()

    def reset(self):
        self.sS = self.sO = self.sC = self.sF = False
        self.lS = self.lO = self.lC = self.lF = False


def evaluate(candles):
    """跑整段 K 棒，回傳 [(index, LpSignal), ...]（全部的訊號，呼叫的人自己挑新的）。"""
    n = len(candles)
    if n < 300:
        return []
    T = [int(c[0]) for c in candles]
    O = [float(c[1]) for c in candles]
    H = [float(c[2]) for c in candles]
    L = [float(c[3]) for c in candles]
    C = [float(c[4]) for c in candles]

    # ATR(200)（RMA），大 K 棒（高低差 ≥ 2 倍 ATR）把高低價對調，不會被選成訂單塊
    tr = [H[0] - L[0]] + [max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1])) for i in range(1, n)]
    atr = [None] * n
    if n >= 200:
        a = sum(tr[:200]) / 200
        atr[199] = a
        for i in range(200, n):
            a = (a * 199 + tr[i]) / 200
            atr[i] = a
    pH, pL = [], []
    for i in range(n):
        big = atr[i] is not None and (H[i] - L[i]) >= 2 * atr[i]
        pH.append(L[i] if big else H[i]); pL.append(H[i] if big else L[i])

    bias = _daily_bias_map(T, O, H, L, C)
    out = []
    leg = prevleg = 0
    swH = {'lvl': None, 'idx': 0, 'cr': True}
    swL = {'lvl': None, 'idx': 0, 'cr': True}
    trend = 0
    bullF = [False, False, False]; bearF = [False, False, False]   # CHoCH, FVG, BOS
    bullOB, bearOB = [], []
    bullTouch = bearTouch = None
    hts = [_Htf(3_600_000), _Htf(14_400_000)]

    def store(piv, i, bull):
        st = piv['idx'] + 1 if piv['idx'] + 1 < i else piv['idx']
        rng = range(st, i)
        k = min(rng, key=lambda j: pL[j]) if bull else max(rng, key=lambda j: pH[j])
        return {'top': max(pH[k], pL[k]), 'bot': min(pH[k], pL[k]), 'bar': i, 'used': False}

    for i in range(n):
        if i >= SWING:
            hs = max(H[i - SWING + 1:i + 1]); ls = min(L[i - SWING + 1:i + 1])
            if H[i - SWING] > hs:
                leg = 0
            elif L[i - SWING] < ls:
                leg = 1
            if i > SWING and leg != prevleg:
                if leg == 1:
                    swL = {'lvl': L[i - SWING], 'idx': i - SWING, 'cr': False}
                else:
                    swH = {'lvl': H[i - SWING], 'idx': i - SWING, 'cr': False}
            prevleg = leg
        bCh = bBos = sCh = sBos = False
        if i > 0:
            if swH['lvl'] is not None and not swH['cr'] and C[i] > swH['lvl'] and C[i - 1] <= swH['lvl']:
                if trend == -1: bCh = True
                else: bBos = True
                swH['cr'] = True; trend = 1
                bullOB.insert(0, store(swH, i, True)); del bullOB[OB_CAP:]
            if swL['lvl'] is not None and not swL['cr'] and C[i] < swL['lvl'] and C[i - 1] >= swL['lvl']:
                if trend == 1: sCh = True
                else: sBos = True
                swL['cr'] = True; trend = -1
                bearOB.insert(0, store(swL, i, False)); del bearOB[OB_CAP:]
        bF = i >= 2 and L[i] > H[i - 2] and C[i - 1] > H[i - 2]
        sF = i >= 2 and H[i] < L[i - 2] and C[i - 1] < L[i - 2]
        if sCh: bullF = [False, False, False]; bullOB = []
        if bCh: bearF = [False, False, False]; bearOB = []
        if bCh: bullF[0] = True
        if bF: bullF[1] = True
        if bBos: bullF[2] = True
        if sCh: bearF[0] = True
        if sF: bearF[1] = True
        if sBos: bearF[2] = True

        b = bias.get(T[i] // DAY_MS, 0)
        lo12 = min(L[max(0, i - SL_BARS + 1):i + 1]); hi12 = max(H[max(0, i - SL_BARS + 1):i + 1])
        dist = C[i] * ((hi12 - lo12) / lo12) * 0.5 if lo12 > 0 else 0

        def make(strat, d):
            sl = C[i] - dist if d == 'long' else C[i] + dist
            tp = C[i] + dist if d == 'long' else C[i] - dist
            return LpSignal(strat, d, C[i], sl, tp, T[i])

        # ---- 3+1：影線碰到最新訂單塊算回踩，回踩過之後收盤收在訂單塊外面 ----
        if bullOB and i > bullOB[0]['bar'] and L[i] <= bullOB[0]['top']:
            bullTouch = bullOB[0]['bar']
        if bearOB and i > bearOB[0]['bar'] and H[i] >= bearOB[0]['bot']:
            bearTouch = bearOB[0]['bar']
        if all(bullF) and b >= 0 and bullOB:
            ob = bullOB[0]
            if not ob['used'] and i > ob['bar'] and bullTouch == ob['bar'] and C[i] > ob['top'] and dist > 0:
                ob['used'] = True; out.append((i, make('w31', 'long')))
        if all(bearF) and b <= 0 and bearOB:
            ob = bearOB[0]
            if not ob['used'] and i > ob['bar'] and bearTouch == ob['bar'] and C[i] < ob['bot'] and dist > 0:
                ob['used'] = True; out.append((i, make('w31', 'short')))

        # ---- 獵豹：1H／4H 掃（碰到也算）→ 收盤站回開盤＋同方向 CHoCH 或 BOS（不分先後）＋FVG ----
        lsig = 0
        for h in hts:
            key = T[i] // h.ms
            if key != h.key:
                h.key = key; h.prevH, h.prevL = h.runH, h.runL
                h.runH, h.runL, h.o = H[i], L[i], O[i]; h.reset()
            else:
                h.runH = max(h.runH, H[i]); h.runL = min(h.runL, L[i])
            if h.prevH is None:
                continue
            if H[i] >= h.prevH: h.sS = True
            if h.sS and C[i] < h.o: h.sO = True
            if h.sS and (sCh or sBos): h.sC = True
            if sF: h.sF = True
            if h.sS and h.sO and h.sC and h.sF:
                lsig |= 2; h.sS = h.sO = h.sC = h.sF = False
            if L[i] <= h.prevL: h.lS = True
            if h.lS and C[i] > h.o: h.lO = True
            if h.lS and (bCh or bBos): h.lC = True
            if bF: h.lF = True
            if h.lS and h.lO and h.lC and h.lF:
                lsig |= 1; h.lS = h.lO = h.lC = h.lF = False
        if lsig & 1 and b >= 0 and dist > 0:
            out.append((i, make('wlp', 'long')))
        if lsig & 2 and b <= 0 and dist > 0:
            out.append((i, make('wlp', 'short')))
    return out


def advance(symbol, new_candles, fetch_history):
    """把新收盤的 5 分 K 接上去，回傳這批新 K 棒上的訊號。fetch_history() 只有第一次（補記憶）才會叫。"""
    buf = _buffers.get(symbol)
    if buf is None:
        hist = fetch_history() or []
        _buffers[symbol] = [list(c) for c in hist][-BUF_MAX:]
        return []          # 補記憶這一次不出訊號
    last_t = buf[-1][0] if buf else 0
    fresh = [list(c) for c in (new_candles or []) if c[0] > last_t]
    if not fresh:
        return []
    buf.extend(fresh)
    del buf[:-BUF_MAX]
    first_new = fresh[0][0]
    try:
        return [s for _, s in evaluate(buf) if s.candle_time >= first_new]
    except Exception as e:
        logger.warning(f'[3+1獵豹 網站] {symbol} 計算失敗: {e}')
        return []
