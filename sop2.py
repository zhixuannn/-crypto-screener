"""
數據 SOP 新版（2026/12/31 起）：照使用者的看盤 SOP 打數據分（20 分），取代舊的 15 分鐘數據規則。

  ① 聚合合約 CVD、聚合現貨 CVD（Coinalyze：幣安、OKX、Bybit… 加總，換成美元）
     2027/1/1 起改成「看線型」：把訊號前 8 小時的 5 分 K 接成一條 CVD 線，照看圖的方式判斷往上／往下：
       衝過前高又拐下來／跌破前低又拐上來 → 突破前高／跌破前低 → 高點越來越低、低點越來越高 → 最近一小時的斜率 → 都不是＝盤整
     兩條一起看（以做多為例，做空反過來）：
       只看有沒有跟訊號同方向（「馬刺」就是獵豹訊號本身，跟 CVD 無關）：
       現貨、合約兩條都同方向 8 分｜只有一條同方向 4 分｜都沒有 0 分
  ② 超級趨勢（5 分 K，ATR 10、倍數 3，跟 TradingView 一樣）：跟訊號同方向 9 分
  ③ 聚合 OI（訊號那根 5 分 K，1 分 K 資料）：增加（有人開倉）3 分
  ④ 訂單簿深度差值（BingX，現價上下 5% 內：買單 − 賣單）：自動下單清單的商品每 2 分鐘記一次，
     看「跟 30 分鐘前比」往哪邊變（1/1 起）；其他商品看當下哪邊多。只當參考、不計分（掛單常跟價格反著走）
  （資金費率 2027/1/1 拿掉；超級趨勢比 CVD 重要）
抓不到的項目給中間分。狀態存在 data_sop['v2']，分數每次用 score() 重算（之後改配分，舊紀錄也會跟著用新配分）。
"""
import logging
import time

import exchange_client
import stocks

logger = logging.getLogger(__name__)

VER = 2                         # 2：CVD 改看線型
ST_ATR, ST_MULT = 10, 3.0
BAR1 = 60_000
WIN_BARS = 5                    # 訊號那根 5 分 K＝5 根 1 分 K
CVD_FLAT = 0.05                 # （舊版 VER 1 用）CVD 變化不到這段成交量的 5% → 持平
LINE_BARS = 96                  # CVD 線型看訊號前 8 小時（96 根 5 分 K）
PIV = 3                         # 轉折高低點：左右各 3 根都比它低（高）
OI_FLAT = 0.0002                # OI 變化不到 0.02% → 持平
DEPTH_PCT = 0.05                # 訂單簿看現價上下 5%
DEPTH_FLAT = 0.05               # 買賣差不到 5% → 差不多
DEPTH_EVERY = 120               # 自動下單的商品：每 2 分鐘記一次訂單簿（看變化用）
DEPTH_BACK = 30 * 60_000        # 跟 30 分鐘前比
DEPTH_CHG_FLAT = 0.05           # 變化不到 5 個百分點 → 差不多
FUND_BASE = 0.0001              # 0.01%：一般正常的資金費率

FUT_EX = ('binance', 'okx', 'bybit', 'bitget')
SPOT_EX = ('binance', 'okx', 'bybit', 'coinbase')
_mk = {'t': 0, 'fut': {}, 'spot': {}}

# 配分（l 名稱、m 滿分、mid 抓不到時給的中間分）
W = {'cvd': (8, 4), 'st': (9, 5), 'oi': (3, 2), 'depth': (0, 0)}      # 共 20 分；超級趨勢 > CVD；訂單簿只當參考不計分（2027/1/1）


# ---------------------------------------------------------------- Coinalyze 市場清單（多家交易所）
# 注意：Coinalyze 一個代號算一次呼叫（每分鐘 40 次），所以每家交易所只挑一個市場（USDT 優先）
_QUOTE_RANK = {'USDT': 0, 'USDC': 1, 'USD': 2}


def _pick(lst, ex_names, want_ex, perp):
    out = {}      # base → {交易所: (排名, 代號, 成交量單位)}
    for m in lst or []:
        n = ex_names.get(m.get('exchange'), '')
        e = next((x for x in want_ex if n.startswith(x)), None)
        q = (m.get('quote_asset') or '').upper()
        if not e or q not in _QUOTE_RANK or m.get('has_buy_sell_data') is False:
            continue
        if perp and (not m.get('is_perpetual') or (m.get('margined') or 'STABLE') != 'STABLE'):
            continue
        base = (m.get('base_asset') or '').upper()
        cur = out.setdefault(base, {}).get(e)
        rank = _QUOTE_RANK[q]
        if cur is None or rank < cur[0]:
            out[base][e] = (rank, m['symbol'], (m.get('oi_lq_vol_denominated_in') or 'BASE_ASSET').upper())
    return {b: {e: (v[1], v[2]) for e, v in d.items()} for b, d in out.items()}


def _markets():
    import data_sop
    if time.time() - _mk['t'] < 12 * 3600 and _mk['fut']:
        return _mk
    ex = {x.get('code'): (x.get('name') or '').lower().replace(' ', '') for x in data_sop._cz_get('/exchanges', {}) or []}
    fut = _pick(data_sop._cz_get('/future-markets', {}), ex, FUT_EX, True)
    spot = {}
    try:
        spot = _pick(data_sop._cz_get('/spot-markets', {}), ex, SPOT_EX, False)
    except Exception as e:
        logger.info(f'[數據新版] 現貨清單抓不到: {e}')
    _mk.update(t=time.time(), fut=fut, spot=spot)
    return _mk


def _syms(lst, base):
    """→ {Coinalyze 代號: 成交量單位}，每家交易所一個。"""
    import data_sop
    plain = data_sop.okx_base(base)[0].upper()
    for k in (base.upper(), plain, '1000' + plain):
        if lst.get(k):
            return {sym: den for sym, den in lst[k].values()}
    return {}


def _cvd(syms, t0, t1):
    """t0～t1（毫秒，含頭不含尾）每根 1 分 K 的（2×主動買 − 總量）換成美元加總 → (CVD 變化美元, 總成交額美元, 有幾根)。"""
    import data_sop
    if not syms:
        return None
    rows = data_sop._cz_get('/ohlcv-history', {'symbols': ','.join(syms), 'interval': '1min',
                                                'from': t0 // 1000 - 60, 'to': t1 // 1000 + 60}) or []
    delta = vol = 0.0
    bars = set()
    for r in rows:
        usd = (syms.get(r.get('symbol')) or 'BASE_ASSET') != 'BASE_ASSET'    # 有的市場成交量本來就是美元
        for h in r.get('history') or []:
            t = int(h['t']) * 1000
            if not (t0 <= t < t1) or h.get('bv') is None:
                continue
            k = 1.0 if usd else (data_sop._f(h.get('c')) or 0)
            v = data_sop._f(h.get('v')) or 0
            bv = data_sop._f(h.get('bv')) or 0
            delta += (2 * bv - v) * k
            vol += v * k
            bars.add(t)
    if not bars:
        return None
    return delta, vol, len(bars)


def _cvd_line(syms, t_end):
    """訊號前 LINE_BARS 根 5 分 K（到 t_end 為止，不含）每根的 CVD 變化接成一條線 → (線, 每根平均成交額, 最後一根時間)。"""
    import data_sop
    if not syms:
        return None
    t_start = t_end - LINE_BARS * 300_000
    rows = data_sop._cz_get('/ohlcv-history', {'symbols': ','.join(syms), 'interval': '5min',
                                                'from': t_start // 1000 - 300, 'to': t_end // 1000 + 60}) or []
    d, vol = {}, {}
    for r in rows:
        usd = (syms.get(r.get('symbol')) or 'BASE_ASSET') != 'BASE_ASSET'
        for h in r.get('history') or []:
            t = int(h['t']) * 1000
            if not (t_start <= t < t_end) or h.get('bv') is None:
                continue
            k = 1.0 if usd else (data_sop._f(h.get('c')) or 0)
            v = data_sop._f(h.get('v')) or 0
            bv = data_sop._f(h.get('bv')) or 0
            d[t] = d.get(t, 0.0) + (2 * bv - v) * k
            vol[t] = vol.get(t, 0.0) + v * k
    if not d:
        return None
    line, acc = [], 0.0
    for t in sorted(d):
        acc += d[t]
        line.append(acc)
    return line, sum(vol.values()) / len(vol), max(d)


def line_trend(line, avg_vol):
    """照看線型圖的方式判斷 CVD 往上（1）、往下（-1）、盤整（0）→ (方向, 原因)。"""
    n = len(line or [])
    if n < 12:
        return None, '資料不夠'
    tol = max(avg_vol * 0.1, 1e-9)                  # 差不到一根平均成交額的 10% 當作一樣高
    P = PIV
    highs = [i for i in range(P, n - P) if line[i] == max(line[i - P:i + P + 1])]
    lows = [i for i in range(P, n - P) if line[i] == min(line[i - P:i + P + 1])]
    last = line[-1]
    hi0 = line[highs[-1]] if highs else None
    lo0 = line[lows[-1]] if lows else None
    # ① 衝過前高又拐下來（假突破）／跌破前低又拐上來：最近 6 根的高（低）點回頭超過最近 2 小時振幅的 4 成
    rng = max(line[-24:]) - min(line[-24:])
    if rng > tol * 3:
        rec = line[-6:]
        pk, tr = max(rec), min(rec)
        hp = [line[i] for i in highs if i < n - 6]      # 最近 6 根之前的前高、前低
        lp = [line[i] for i in lows if i < n - 6]
        if rec.index(pk) < len(rec) - 1 and pk - last > rng * 0.4 and (not hp or pk > hp[-1]):
            return -1, '衝高後往下拐'
        if rec.index(tr) < len(rec) - 1 and last - tr > rng * 0.4 and (not lp or tr < lp[-1]):
            return 1, '探底後往上拐'
    # ② 突破前高／跌破前低
    if hi0 is not None and last > hi0 + tol:
        return 1, '突破前高'
    if lo0 is not None and last < lo0 - tol:
        return -1, '跌破前低'
    # ③ 高點、低點的排列
    dh = line[highs[-1]] - line[highs[-2]] if len(highs) >= 2 else 0
    dl = line[lows[-1]] - line[lows[-2]] if len(lows) >= 2 else 0
    up_h, dn_h, up_l, dn_l = dh > tol, dh < -tol, dl > tol, dl < -tol
    if dn_h and dn_l:
        return -1, '高點、低點都越來越低'
    if up_h and up_l:
        return 1, '高點、低點都越來越高'
    if dn_h and not up_l:
        return -1, '高點越來越低'
    if up_l and not dn_h:
        return 1, '低點越來越高'
    if dn_l and not up_h:
        return -1, '低點越來越低'
    if up_h and not dn_l:
        return 1, '高點越來越高'
    # ④ 最近一小時的斜率
    ch = last - line[-13]
    if abs(ch) > tol * 3:
        return (1, '最近一小時往上') if ch > 0 else (-1, '最近一小時往下')
    return 0, '盤整'


def _oi(syms, t0, t1):
    """訊號前一根 1 分 K 收盤 → 訊號那根最後一根 1 分 K 收盤，OI（美元）加總的變化 %。"""
    import data_sop
    if not syms:
        return None
    rows = data_sop._cz_get('/open-interest-history', {'symbols': ','.join(syms), 'interval': '1min', 'convert_to_usd': 'true',
                                                        'from': t0 // 1000 - 180, 'to': t1 // 1000 + 60}) or []
    a = b = 0.0
    n = 0
    for r in rows:
        h = {int(x['t']) * 1000: data_sop._f(x.get('c')) for x in r.get('history') or []}
        va, vb = h.get(t0 - BAR1), h.get(t1 - BAR1)
        if va and vb:
            a += va
            b += vb
            n += 1
    if not n or a <= 0:
        return None
    return (b - a) / a, b, n


def _funding(base):
    """幣安永續的目前資金費率（經 Coinalyze，1 次呼叫）→ 小數（0.01% → 0.0001）。"""
    import data_sop
    mk = _markets()
    plain = data_sop.okx_base(base)[0].upper()
    for k in (base.upper(), plain, '1000' + plain):
        e = (mk['fut'].get(k) or {}).get('binance')
        if e:
            fr = data_sop._cz_get('/funding-rate', {'symbols': e[0]}) or []
            v = data_sop._f(fr[0].get('value')) if fr else None
            return v / 100 if v is not None else None
    return None


def _dir(x, flat):
    return 0 if x is None or abs(x) < flat else (1 if x > 0 else -1)


# ---------------------------------------------------------------- 超級趨勢（跟 TradingView ta.supertrend 一樣）
def supertrend_dir(candles, factor=ST_MULT, period=ST_ATR):
    """candles: [[t,o,h,l,c],...]（舊到新）→ 最後一根的方向：1＝綠線（多）、-1＝紅線（空）。"""
    if len(candles) < period + 2:
        return None
    atr = None
    trs = []
    up_prev = dn_prev = st_prev = None
    d = None
    prev_close = None
    for i, (t, o, h, l, c) in enumerate(candles):
        tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        if atr is None:
            if len(trs) == period:
                atr = sum(trs) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        if atr is None:
            prev_close = c
            continue
        src = (h + l) / 2
        up, dn = src - factor * atr, src + factor * atr
        if up_prev is not None:
            up = up if (up > up_prev or prev_close < up_prev) else up_prev
            dn = dn if (dn < dn_prev or prev_close > dn_prev) else dn_prev
        if st_prev is None:
            d = 1          # TradingView 第一根當空方
        elif st_prev == dn_prev:
            d = -1 if c > dn else 1
        else:
            d = 1 if c < up else -1
        st_prev = up if d == -1 else dn
        up_prev, dn_prev, prev_close = up, dn, c
    return None if d is None else (1 if d == -1 else -1)


def _supertrend(symbol, candle_time):
    ex = exchange_client.get_exchange()
    step = 300_000
    raw = ex.fetch_ohlcv(symbol, timeframe='5m', since=candle_time - 200 * step, limit=210) or []
    c = [[int(x[0]), x[1], x[2], x[3], x[4]] for x in raw if int(x[0]) <= candle_time]
    if not c or c[-1][0] != candle_time:
        return None
    return supertrend_dir(c)


# ---------------------------------------------------------------- 訂單簿深度差值（BingX，現價上下 5%）
def _depth(symbol):
    ex = exchange_client.get_exchange()
    ob = ex.fetch_order_book(symbol, limit=1000)
    bids, asks = ob.get('bids') or [], ob.get('asks') or []
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2
    try:
        cs = float((ex.market(symbol) or {}).get('contractSize') or 1)
    except Exception:
        cs = 1.0
    b = sum(p * q * cs for p, q, *_ in bids if p >= mid * (1 - DEPTH_PCT))
    a = sum(p * q * cs for p, q, *_ in asks if p <= mid * (1 + DEPTH_PCT))
    lo = min(p for p, *_ in bids) if bids else mid
    hi = max(p for p, *_ in asks) if asks else mid
    reach = min(mid - lo, hi - mid) / mid      # 實際抓到的深度（BingX 最多 1000 檔，可能不到 5%）
    if a + b <= 0:
        return None
    return {'bid': round(b), 'ask': round(a), 'r': round((b - a) / (a + b), 4), 'reach': round(min(reach, DEPTH_PCT) * 100, 2)}


# ---------------------------------------------------------------- 訂單簿歷史（只記自動下單清單的商品，放記憶體、保留 1 小時）
import threading
from collections import deque
_dhist = {}                 # ccxt 代號 → deque[(毫秒, r)]
_dlock = threading.Lock()


def _bot_ccxt_symbols():
    try:
        import bot
        names = bot.symbol_names()
    except Exception:
        names = set()
    out = []
    for n in names or []:
        raw = stocks.raw_base(n) or n
        out.append(f'{raw}/USDT:USDT')
    return out


def _depth_record(symbol, d):
    if not d:
        return
    with _dlock:
        q = _dhist.setdefault(symbol, deque(maxlen=40))
        q.append((int(time.time() * 1000), d['r']))


def depth_then(symbol, back_ms=DEPTH_BACK):
    """大約 back_ms 之前（前後 8 分鐘內最接近的一筆）的買賣差 r；沒有就 None。"""
    want = int(time.time() * 1000) - back_ms
    with _dlock:
        q = list(_dhist.get(symbol) or [])
    best = min(q, key=lambda x: abs(x[0] - want), default=None)
    if best and abs(best[0] - want) <= 8 * 60_000:
        return best[1]
    return None


_dpid = None   # 哪個程序已經在記訂單簿


def start_depth_loop(first_delay=60):
    """在「現在這個程序」開背景紀錄（每個程序只開一次）。
    gunicorn 開機時會先在主程序載入網站、再複製出真正回應網頁的程序；
    在主程序開的背景執行緒不會跟著複製過去，記下的紀錄網頁那邊也看不到，
    所以要在回應網頁的程序裡再開一次。"""
    global _dpid
    import os
    with _dlock:
        if _dpid == os.getpid():
            return
        _dpid = os.getpid()
    threading.Thread(target=depth_loop, args=(first_delay,), daemon=True, name='depth-hist').start()


def depth_loop(first_delay=60):
    """背景：每 2 分鐘幫自動下單清單的商品記一次訂單簿深度差。"""
    time.sleep(first_delay)
    while True:
        t0 = time.time()
        for sym in _bot_ccxt_symbols():
            try:
                _depth_record(sym, _depth(sym))
            except Exception as e:
                logger.debug(f'[訂單簿紀錄] {sym}: {e}')
            time.sleep(1)
        time.sleep(max(10, DEPTH_EVERY - (time.time() - t0)))


# ---------------------------------------------------------------- 收集（訊號出現後約 1 分鐘呼叫）
def collect(symbol, candle_time, tf='5m', funding=None, live=True, wait=True):
    """回傳狀態 dict；每一項抓不到就是 None。live=False（補抓太晚）就不抓訂單簿。"""
    base = symbol.split('/')[0]
    v = {'ver': VER, 'ts': int(time.time() * 1000)}
    tf_ms = {'1m': 60_000, '3m': 180_000, '5m': 300_000, '15m': 900_000}.get(tf, 300_000)
    nb = max(1, tf_ms // BAR1)                  # 5 分 K → 5 根 1 分 K
    t0 = candle_time
    t1 = candle_time + tf_ms
    try:   # 超級趨勢固定看 5 分 K：訊號那根結束時的那根 5 分 K
        v['st'] = _supertrend(symbol, t1 - 300_000)
    except Exception as e:
        logger.info(f'[數據新版] {base} 超級趨勢算不出來: {e}')
    if stocks.is_stock(symbol):
        v['stk'] = 1
    else:
        try:
            mk = _markets()
            fs, ss = _syms(mk['fut'], base), _syms(mk['spot'], base)
            v['n_fut'], v['n_spot'] = len(fs), len(ss)
            last_t = t1 - 300_000       # 訊號那根 5 分 K（線的最後一點）
            for _ in range(2):          # 剛收盤可能還沒進 Coinalyze：最後一根還沒有就等 30 秒再抓一次
                f = _cvd_line(fs, t1)
                s = _cvd_line(ss, t1)
                if not wait or ((f is None or f[2] >= last_t) and (s is None or s[2] >= last_t)):
                    break
                time.sleep(30)
            for key, x in (('cvd_f', f), ('cvd_s', s)):
                if x:
                    dr, why = line_trend(x[0], x[1])
                    if dr is not None:
                        v[key], v[key + '_why'] = dr, why
                        v[key + '_usd'] = round(x[0][-1] - x[0][-2]) if len(x[0]) > 1 else None
            o = _oi(fs, t0, t1)
            if o:
                v['oi'] = _dir(o[0], OI_FLAT)
                v['oi_pct'] = round(o[0] * 100, 3)
        except Exception as e:
            logger.info(f'[數據新版] {base} Coinalyze 抓不到: {e}')
    if live:
        try:
            v['depth'] = _depth(symbol)
            if v['depth']:
                prev = depth_then(symbol)
                with _dlock:
                    v['depth']['n'] = len(_dhist.get(symbol) or ())   # 這個程序記了幾筆（檢查用）
                if prev is not None:        # 有 30 分鐘前的紀錄 → 看變化
                    v['depth']['prev'] = prev
                    v['depth']['chg'] = round(v['depth']['r'] - prev, 4)
        except Exception as e:
            logger.info(f'[數據新版] {base} 訂單簿抓不到: {e}')
    return v


# ---------------------------------------------------------------- 打分數
STOCK_FULL = 20   # 美股／指數沒有 CVD、OI：只看超級趨勢，換算成滿分 20（2027/1/2）


def score(v, direction, stock=False):
    """→ (項目清單 [{'l','n','p','m'}], 總分 0～20)。v 是 collect() 存下來的狀態。
    stock=True（美股、指數）：沒有 CVD、OI，只看超級趨勢：順勢 20、逆勢 0、抓不到 11。"""
    if not isinstance(v, dict):
        return [], None
    s = 1 if direction == 'long' else -1
    up, dn = ('多', '空') if s > 0 else ('空', '多')
    items = []

    def add(k, n, p, m=None):
        items.append({'k': k, 'l': {'cvd': 'CVD', 'st': '超級趨勢', 'oi': '聚合OI', 'depth': '訂單簿'}[k],
                      'n': n, 'p': p, 'm': W[k][0] if m is None else m})

    if stock or v.get('stk'):
        st = v.get('st')
        full = STOCK_FULL
        if st is None:
            add('st', '抓不到（美股只看超級趨勢）', round(full * W['st'][1] / W['st'][0]), full)
        else:
            add('st', ('綠線（多）' if st > 0 else '紅線（空）') + ('，順勢' if st == s else '，逆勢') + '（美股沒有 CVD、OI，只看超級趨勢）',
                full if st == s else 0, full)
        d = v.get('depth')
        if d:
            add('depth', depth_side(d)[1], 0)
        return items, sum(it['p'] for it in items)

    # 順序照看盤 SOP：訊號跳出來 → ① 先看超級趨勢 → ② 再看 CVD 有沒有跟訊號同方向→ ③ OI → ④ 訂單簿
    st = v.get('st')
    if st is None:
        add('st', '抓不到', W['st'][1])
    else:
        add('st', ('綠線（多）' if st > 0 else '紅線（空）') + ('，順勢' if st == s else '，逆勢'), W['st'][0] if st == s else 0)

    cf, cs = v.get('cvd_f'), v.get('cvd_s')
    if cf is None or cs is None:
        add('cvd', '抓不到', W['cvd'][1])
    else:
        m = W['cvd'][0]
        why = ''
        if v.get('cvd_s_why') or v.get('cvd_f_why'):
            why = '：現貨' + (v.get('cvd_s_why') or '') + '、合約' + (v.get('cvd_f_why') or '')
        n_same = (cs == s) + (cf == s)          # 現貨、合約各自有沒有跟訊號同方向
        word = {2: '兩條都同方向', 1: ('只有現貨同方向' if cs == s else '只有合約同方向'), 0: '都沒有同方向'}[n_same]
        add('cvd', word + '（' + _word(cs, '現貨') + '、' + _word(cf, '合約') + why + '）', {2: m, 1: m // 2, 0: 0}[n_same])

    if v.get('oi') is None:
        add('oi', '抓不到', W['oi'][1])
    else:
        pct = v.get('oi_pct')
        txt = (f'{pct:+.2f}%' if pct is not None else '')
        add('oi', ('增加（有人開倉）' if v['oi'] > 0 else '減少' if v['oi'] < 0 else '持平') + ' ' + txt, 3 if v['oi'] > 0 else 0)

    d = v.get('depth')
    if not d:
        add('depth', '抓不到', 0)
    else:
        side, txt = depth_side(d)
        add('depth', txt, 0)          # 只當參考


    return items, sum(it['p'] for it in items)


def depth_side(d):
    """訂單簿：有 30 分鐘前的紀錄就看變化（往買單多變＝偏多），沒有就看現在買賣哪邊多。→ (1/0/-1, 說明)。"""
    r = d.get('r') or 0
    if d.get('chg') is not None:
        c = d['chg']
        side = 0 if abs(c) < DEPTH_CHG_FLAT else (1 if c > 0 else -1)
        word = '買單在增加' if side > 0 else '賣單在增加' if side < 0 else '30 分鐘來差不多'
        return side, f'{word}（30 分前 {d["prev"] * 100:+.0f}% → 現在 {r * 100:+.0f}%）'
    side = 0 if abs(r) < DEPTH_FLAT else (1 if r > 0 else -1)
    word = '買單多' if side > 0 else '賣單多' if side < 0 else '買賣差不多'
    return side, f'{word}（{r * 100:+.0f}%）'


def _word(x, name):
    return name + ('↑' if x == 1 else '↓' if x == -1 else '平')


def tags(v, direction):
    """績效分析用的分類標籤。"""
    if not isinstance(v, dict):
        return {}
    s = 1 if direction == 'long' else -1
    out = {}
    cf, cs = v.get('cvd_f'), v.get('cvd_s')
    if cf is not None and cs is not None:
        out['cvd2'] = ('both' if cs == s and cf == s else 'spot' if cs == s else 'fut' if cf == s else 'none')
    if v.get('st') is not None:
        out['st'] = 'with' if v['st'] == s else 'against'
    if v.get('oi') is not None:
        out['oi1m'] = 'up' if v['oi'] > 0 else 'down' if v['oi'] < 0 else 'flat'
    d = v.get('depth')
    if d:
        side, _ = depth_side(d)
        out['depth'] = 'with' if side == s else 'even' if side == 0 else 'against'
    return out


def advice(v, direction):
    """數據給的白話建議（幾句話）。"""
    if not isinstance(v, dict):
        return []
    s = 1 if direction == 'long' else -1
    up, dn = ('漲', '跌') if s > 0 else ('跌', '漲')
    tips = []
    st, cs, cf, oi, d = v.get('st'), v.get('cvd_s'), v.get('cvd_f'), v.get('oi'), v.get('depth')
    if st == s:
        tips.append('超級趨勢順勢：方向沒問題，照計畫做。')
    elif st == -s:
        tips.append('超級趨勢逆勢：這筆是逆著趨勢做，建議小倉位，或等超級趨勢翻色再進。')
    if cs is not None and cf is not None:
        if cs == s and cf == s:
            tips.append('現貨、合約 CVD 都在推：動能足，可以抱久一點。')
        elif cs == s:
            tips.append('只有現貨在推：真買盤在，但合約還沒跟，進場後可能先洗一下，止損別放太近。' if s > 0 else
                        '只有現貨在推：真賣盤在，但合約還沒跟，進場後可能先洗一下，止損別放太近。')
        elif cf == s:
            tips.append('只有合約在推：多半是槓桿在衝，容易急' + up + '急' + dn + '，到 TP1 可以先收一部分。')
        else:
            tips.append('兩條 CVD 都不支持：真正的買賣盤不在你這邊，要特別小心。')
    if oi is not None:
        if oi > 0:
            tips.append('OI 增加：有新倉位進場，行情比較走得出來。')
        elif oi < 0:
            tips.append('OI 減少：主要是平倉在推，衝完容易回測，別追在長 K 的尾巴。')
    if d:
        side, _ = depth_side(d)
        more = '變多' if d.get('chg') is not None else '比較多'
        if side == -s:
            tips.append('訂單簿（參考）：' + ('上面' if s > 0 else '下面') + '掛單' + more + '，有人在擋；如果價格' + up + '不動就要小心。')
        elif side == s:
            tips.append('訂單簿（參考）：' + ('下面' if s > 0 else '上面') + '掛單' + more + '，有人在幫忙撐。')
    if st == s and cs == s and cf == s and (oi or 0) > 0:
        tips.insert(0, '整體：數據全部同方向，是最好的情況。')
    return tips


def lookup_view(symbol, funding=None):
    """查幣用：看「最近一根資料已經齊的 5 分 K」（收盤超過 70 秒），做多、做空各打一次分。"""
    now = int(time.time() * 1000)
    ct = (now - 70_000) // 300_000 * 300_000 - 300_000
    v = collect(symbol, ct, '5m', funding=funding, live=True, wait=False)
    stk = stocks.is_stock(symbol)
    items_l, tot_l = score(v, 'long', stk)
    items_s, tot_s = score(v, 'short', stk)
    return {'candle_time': ct, 'v2': v, 'long': {'items': items_l, 'total': tot_l, 'tips': advice(v, 'long')},
            'short': {'items': items_s, 'total': tot_s, 'tips': advice(v, 'short')}}
