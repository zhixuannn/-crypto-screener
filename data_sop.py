"""
數據分析：用幣安 15 分鐘資料判讀一個幣（幣安沒有這個幣、或連不上 → 改用 OKX）。

看的東西：
  ① OI（先看這個）：近 1 小時有沒有「持續上升」；OI 跟價格一起看是哪一種（Day3 資金注入／退出）
  ② CVD 背離（Day2）：拿最近兩個高點（或低點），比價格跟 CVD 有沒有走反方向
        價格高點更高、CVD 高點更低 → 買方疲乏（偏空）
        價格低點更低、CVD 低點更高 → 賣方疲乏（偏多）
        價格高點更低、CVD 高點更高 → 買單被吸收（偏空）
        價格低點更高、CVD 低點更低 → 賣單被吸收（偏多）
     合約 CVD 為主，現貨 CVD 同方向是加分（現貨確認）
  ③ 多空人數比（Day4，輔助）：跟價格反著看——價格漲、多空比降＝散戶在空，上漲比較健康
  結論（計分制）：每項數據各自投票加減分，加總決定偏多／偏空（強／弱）
        合約 CVD 吸收背離 ±2、疲乏背離 ±1；雙吸收 ±1；先疲乏後吸收（假突破）±1；現貨 CVD 背離 ±1；
        OI 上升＋價格漲／跌 ±1（健康）；OI 下降＋價格漲／跌 ∓1（不健康，反著算）；
        多空比（反著看）±1；資金費率太極端（反著看）±1
        總分 ≥ +3 偏多（強）、+1～+2 偏多（弱）、0 無偏見，負分同理

另外記下：資金費率、1H／4H／24H 的 OI 跟價格變化（四象限、主力建倉區），給統計頁用。
全部是固定規則，不是 AI 臨時判斷，所以每次標準一樣，可以拿來算勝率。
OKX 沒上架的幣回傳 {'ok': False, 'error': ...}。
"""

import logging
import math
import os
import threading
import time

import requests

logger = logging.getLogger(__name__)

OKX = 'https://www.okx.com'
BAR_MS = 900_000            # 15 分鐘
BARS = 100                  # 抓 100 根（25 小時），夠算 24H 變化
DIV_WINDOW = 48             # 背離只看最近 48 根（12 小時）
PIVOT_K = 4                 # 高低點：左右各 4 根都比它低（高）（舊規則是 2 根，太敏感）
DIV_VER = 2                 # 背離規則版本：1＝舊（左右 2 根）、2＝新（左右 4 根、門檻更嚴）
DIV_LAST_N = 9              # 最後一根還在走：要是最近 9 根的最高（低）才算高（低）點
DIV_GAP = 6                 # 兩個高（低）點至少隔 6 根（1.5 小時）
DIV_PX_MIN = 0.1            # 兩個高（低）點價格要差 0.1% 以上
DIV_CVD_MIN = 0.10          # CVD 要差 12 小時波動範圍的 10% 以上

OI_RISE_1H = 0.3            # OI 近 1 小時漲超過 0.3%（而且 4 小時也是正的）才算「持續上升」
OI_FALL_1H = -0.3
PX_FLAT = 0.2               # 價格 1 小時變化在 ±0.2% 內算沒動
LS_TOL = 0.01               # 多空比變化 1% 內算持平
ZONE_OI, ZONE_PX = 3.0, 1.0 # 主力建倉區預設：OI 漲 ≥3%、價格變化在 ±1% 內
FUND_HOT = 0.0005           # 資金費率超過 ±0.05% 算太極端
LS_HIST_BARS = 96 * 7       # 多空比抓 7 天（15 分鐘一根），看現在在自己歷史的哪個位置
STRONG = 2                  # 總分絕對值 ≥ 2 算強（OI 不投票之後票變少）
TR_PX_MOVE, TR_PX_FLAT = 0.5, 0.3   # CVD 趨勢確認：4 小時價格漲跌 ≥0.5% 算有動、±0.3% 內算橫盤
TR_CVD_SIG = 0.25           # CVD 4 小時變化 ≥ 最近 12 小時波動範圍的 25% 才算「有跟上／有大動」
CVD_TREND_INFO = {
    'up_ok': ('同步上漲（健康）', '價格漲、CVD 也漲：有人一直追高買，上漲是真的有買盤推'),
    'down_ok': ('同步下跌（健康）', '價格跌、CVD 也跌：有人一直恐慌賣，下跌是真的有賣盤推'),
    'up_weak': ('價漲、CVD 沒跟', '價格漲但沒有主動買盤跟上，可能只是賣單撤掉，力道存疑'),
    'down_weak': ('價跌、CVD 沒跟', '價格跌但沒有主動賣盤跟上，可能只是買單撤掉，力道存疑'),
    'flat_sell_absorb': ('橫盤、賣單被吸收', '大家拚命賣卻賣不下去：下面有大單在接'),
    'flat_buy_absorb': ('橫盤、買單被吸收', '大家拚命買卻買不上去：上面有大單在壓'),
    'none': ('沒有明顯方向', '價格跟 CVD 都沒什麼特別的動作'),
}

_session = requests.Session()
_rl_lock = threading.Lock()
_rl_last = [0.0]


def _get(path, params, rubik=False):
    if rubik:   # OKX 統計資料限制 5 次／2 秒，排隊慢慢抓
        with _rl_lock:
            wait = 0.45 - (time.time() - _rl_last[0])
            if wait > 0:
                time.sleep(wait)
            _rl_last[0] = time.time()
    r = _session.get(OKX + path, params=params, timeout=8)
    j = r.json()
    if str(j.get('code')) != '0':
        raise RuntimeError(f"{j.get('code')} {j.get('msg')}")
    return j.get('data') or []


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 抓資料
# BingX 自己取的名字 → 其他交易所（幣安、OKX、Coinalyze）用的名字
BINGX_ALT = {'TRUMPSOL': 'TRUMP'}


def okx_base(base: str):
    """BingX 的 1000PEPE 在 OKX 叫 PEPE：回傳 (OKX 的名稱, 價格倍數)。"""
    if base in BINGX_ALT:
        return BINGX_ALT[base], 1
    for pre, mult in (('1000000', 1_000_000), ('1000', 1000)):
        if base.startswith(pre) and len(base) > len(pre):
            return base[len(pre):], mult
    return base, 1


_bn_sym_cache = {}   # BingX base -> ((幣安合約代號, 價格倍數) 或 None, 時間)
BN_SPOT = 'https://api.binance.com'


def _bn_symbol(base: str):
    """BingX 的 BTC → 幣安 BTCUSDT；1000PEPE → 幣安 1000PEPEUSDT（找不到就試 PEPEUSDT）。回傳 (代號, 倍數) 或 None。"""
    import binance_data
    hit = _bn_sym_cache.get(base)
    if hit and time.time() - hit[1] < 6 * 3600:
        return hit[0]
    plain, mult = okx_base(base)
    cands = [(base + 'USDT', 1)]
    if plain != base:
        cands.append((plain + 'USDT', mult))
    cands.append(('1000' + plain + 'USDT', mult / 1000))
    found = None
    for sym, m in cands:
        try:
            binance_data._get('/fapi/v1/klines', {'symbol': sym, 'interval': '15m', 'limit': 1})
            found = (sym, m)
            break
        except binance_data.SymbolNotFound:
            continue
    _bn_sym_cache[base] = (found, time.time())
    return found


def fetch_binance(base: str) -> dict:
    """抓一個幣的幣安 15 分鐘資料，格式跟 OKX 版一樣（舊到新、只留已收盤）。"""
    import binance_data
    hit = _bn_symbol(base)
    if not hit:
        raise LookupError(f'{base} 幣安沒有合約')
    sym, mult = hit
    plain, _ = okx_base(base)
    cut = int(time.time() * 1000) // BAR_MS * BAR_MS
    out = {'inst': sym, 'src': 'binance'}
    ks = binance_data._get('/fapi/v1/klines', {'symbol': sym, 'interval': '15m', 'limit': BARS + 1})
    ks = [k for k in ks if int(k[0]) < cut]
    out['candles'] = [[int(k[0]), _f(k[1]) * mult, _f(k[2]) * mult, _f(k[3]) * mult, _f(k[4]) * mult] for k in ks]
    # 合約 CVD：主動買（USDT）− 主動賣＝ 2×主動買 − 總成交額
    out['taker'] = {int(k[0]): 2 * (_f(k[10]) or 0) - (_f(k[7]) or 0) for k in ks}
    oi = binance_data._get('/futures/data/openInterestHist', {'symbol': sym, 'period': '15m', 'limit': BARS + 1})
    out['oi'] = {int(r['timestamp']): _f(r.get('sumOpenInterestValue')) for r in oi if int(r['timestamp']) < cut}
    try:
        ls = binance_data._get('/futures/data/globalLongShortAccountRatio', {'symbol': sym, 'period': '15m', 'limit': 500})
        out['ls'] = {int(r['timestamp']): _f(r.get('longShortRatio')) for r in ls if int(r['timestamp']) < cut}
    except Exception as e:
        logger.info(f'[數據分析] {base} 幣安多空比抓不到: {e}')
        out['ls'] = {}
    try:   # 現貨 CVD（現貨沒有 1000 開頭的代號）
        r = _session.get(BN_SPOT + '/api/v3/klines', params={'symbol': plain + 'USDT', 'interval': '15m', 'limit': BARS + 1}, timeout=8)
        sp = r.json() if r.status_code == 200 else []
        out['spot'] = {int(k[0]): 2 * (_f(k[10]) or 0) - (_f(k[7]) or 0) for k in sp if int(k[0]) < cut}
    except Exception as e:
        logger.info(f'[數據分析] {base} 幣安現貨 CVD 抓不到: {e}')
        out['spot'] = {}
    try:
        fr = binance_data._get('/fapi/v1/premiumIndex', {'symbol': sym})
        out['funding'] = _f(fr.get('lastFundingRate'))
    except Exception:
        out['funding'] = None
    try:
        fh = binance_data._get('/fapi/v1/fundingRate', {'symbol': sym, 'limit': 3})
        out['funding_hist'] = [_f(x.get('fundingRate')) for x in fh]
    except Exception:
        pass
    return out


# ---------------- Coinalyze（幫我們抓好的幣安數據；Render 的 IP 直接連幣安常被封鎖）
CZ = 'https://api.coinalyze.net/v1'
CZ_KEY = os.environ.get('COINALYZE_API_KEY', '').strip()
_cz_lock = threading.Lock()
_cz_block = [0.0, '']          # 暫停到幾點、原因（429 照 Retry-After 等；金鑰錯就停 1 小時）
_cz_mk = {'t': 0, 'fut': {}, 'spot': {}}   # 幣安市場清單：交易所代號 → Coinalyze 代號


_cz_calls = []                 # 最近 60 秒每次呼叫的時間（一個代號算一次）
CZ_PER_MIN = 36                # 官方上限 40 次／分鐘，留一點餘裕


def _cz_wait(n):
    """排隊：最近 60 秒已經用掉的次數＋這次要用的，超過上限就等（最多等 60 秒）。"""
    for _ in range(120):
        with _cz_lock:
            now = time.time()
            while _cz_calls and now - _cz_calls[0] > 60:
                _cz_calls.pop(0)
            if len(_cz_calls) + n <= CZ_PER_MIN:
                _cz_calls.extend([now] * n)
                return
            wait = 60 - (now - _cz_calls[0]) + 0.2
        time.sleep(min(max(wait, 0.5), 5))


def _cz_get(path, params):
    if not CZ_KEY:
        raise RuntimeError('沒有設定 COINALYZE_API_KEY')
    with _cz_lock:
        if time.time() < _cz_block[0]:
            raise RuntimeError(f'Coinalyze 暫停中：{_cz_block[1]}')
    _cz_wait(max(1, len(str((params or {}).get('symbols') or 'x').split(','))))
    r = _session.get(CZ + path, params=params, headers={'api_key': CZ_KEY}, timeout=10)
    if r.status_code == 429:
        try:
            ra = int(r.headers.get('Retry-After') or 0)
        except ValueError:
            ra = 0
        with _cz_lock:
            _cz_block[0], _cz_block[1] = time.time() + max(ra, 5), '429 次數用完'
        raise RuntimeError('Coinalyze 429 次數用完')
    if r.status_code == 401:
        with _cz_lock:
            _cz_block[0], _cz_block[1] = time.time() + 3600, '401 金鑰錯誤'
        raise RuntimeError('Coinalyze 401 金鑰錯誤或沒填')
    if r.status_code != 200:
        raise RuntimeError(f'Coinalyze HTTP {r.status_code}')
    return r.json()


def _cz_markets():
    """幣安的永續合約、現貨在 Coinalyze 叫什麼（半天更新一次）。"""
    if time.time() - _cz_mk['t'] < 12 * 3600 and _cz_mk['fut']:
        return _cz_mk
    codes = {(x.get('name') or '').lower(): x.get('code') for x in _cz_get('/exchanges', {})}
    bn = codes.get('binance')
    if not bn:
        raise RuntimeError('Coinalyze 交易所清單裡找不到 Binance')
    fut = {m['symbol_on_exchange'].upper(): m['symbol'] for m in _cz_get('/future-markets', {})
           if m.get('exchange') == bn and m.get('is_perpetual') and m.get('symbol_on_exchange')}
    spot = {}
    try:
        spot = {m['symbol_on_exchange'].upper(): m['symbol'] for m in _cz_get('/spot-markets', {})
                if m.get('exchange') == bn and m.get('symbol_on_exchange')}
    except Exception as e:
        logger.info(f'[數據分析] Coinalyze 現貨清單抓不到: {e}')
    _cz_mk.update(t=time.time(), fut=fut, spot=spot)
    return _cz_mk


def _cz_hist(path, sym, extra=None, bars=None, interval='15min'):
    cut = int(time.time() * 1000) // BAR_MS * BAR_MS
    p = {'symbols': sym, 'interval': interval, 'from': cut // 1000 - ((bars or BARS) + 2) * 900, 'to': cut // 1000 - 1}
    p.update(extra or {})
    rows = _cz_get(path, p) or []
    hist = rows[0].get('history') if rows else []
    return [h for h in (hist or []) if int(h['t']) * 1000 < cut]


def fetch_coinalyze(base: str) -> dict:
    """幣安 15 分鐘數據（經 Coinalyze），格式跟 OKX 版一樣。"""
    mk = _cz_markets()
    plain, m0 = okx_base(base)
    sym = mult = None
    for name, m in ((base + 'USDT', 1), (plain + 'USDT', m0), ('1000' + plain + 'USDT', m0 / 1000)):
        if name in mk['fut']:
            sym, mult = mk['fut'][name], m
            break
    if not sym:
        raise LookupError(f'{base} 幣安沒有合約')
    out = {'inst': sym, 'src': 'binance'}
    k = _cz_hist('/ohlcv-history', sym)
    out['candles'] = [[int(h['t']) * 1000, _f(h['o']) * mult, _f(h['h']) * mult, _f(h['l']) * mult, _f(h['c']) * mult] for h in k]
    out['taker'] = {int(h['t']) * 1000: 2 * (_f(h.get('bv')) or 0) - (_f(h.get('v')) or 0) for h in k if h.get('bv') is not None}
    oi = _cz_hist('/open-interest-history', sym, {'convert_to_usd': 'true'})
    out['oi'] = {int(h['t']) * 1000: _f(h.get('c')) for h in oi}
    try:
        ls = _cz_hist('/long-short-ratio-history', sym, bars=LS_HIST_BARS)   # 抓 7 天，算「現在在自己歷史的哪裡」
        out['ls'] = {int(h['t']) * 1000: _f(h.get('r')) for h in ls}
    except Exception as e:
        logger.info(f'[數據分析] {base} Coinalyze 多空比抓不到: {e}')
        out['ls'] = {}
    out['spot'] = {}
    ss = mk['spot'].get(plain + 'USDT')
    if ss:
        try:
            sp = _cz_hist('/ohlcv-history', ss)
            out['spot'] = {int(h['t']) * 1000: 2 * (_f(h.get('bv')) or 0) - (_f(h.get('v')) or 0) for h in sp if h.get('bv') is not None}
        except Exception as e:
            logger.info(f'[數據分析] {base} Coinalyze 現貨 CVD 抓不到: {e}')
    try:
        fr = _cz_get('/funding-rate', {'symbols': sym})
        v = _f(fr[0].get('value')) if fr else None
        out['funding'] = v / 100 if v is not None else None   # Coinalyze 給的是 %，換成小數（0.01% → 0.0001）
    except Exception:
        out['funding'] = None
    try:   # 資金費率歷史：每 8 小時一個點（看最近幾次是不是連續負的）
        fh = _cz_hist('/funding-rate-history', sym, bars=4 * 26, interval='1hour')
        pts = [(int(h['t']), _f(h.get('c'))) for h in fh if h.get('c') is not None]
        out['funding_hist'] = [v / 100 for t, v in pts if t % 28800 == 0][-3:] or [v / 100 for _, v in pts[-17::8]]
    except Exception as e:
        logger.info(f'[數據分析] {base} Coinalyze 資金費率歷史抓不到: {e}')
    try:   # 爆倉（只記錄）
        lq = _cz_hist('/liquidation-history', sym, {'convert_to_usd': 'true'}, bars=20)
        out['liq'] = {int(h['t']) * 1000: (_f(h.get('l')) or 0, _f(h.get('s')) or 0) for h in lq}
    except Exception as e:
        logger.info(f'[數據分析] {base} Coinalyze 爆倉抓不到: {e}')
    return out


def fetch(base: str) -> dict:
    """幣安數據：先走 Coinalyze，不行再直接連幣安；都不行就改抓 OKX。"""
    errs = []
    for name, fn in (('coinalyze', fetch_coinalyze), ('binance', fetch_binance)):
        if name == 'coinalyze' and not CZ_KEY:
            continue
        try:
            out = fn(base)
            if len(out.get('candles') or []) >= 20:
                out['via'] = name
                return out
            errs.append(f'{name}: 資料不足')
        except Exception as e:
            errs.append(f'{name}: {type(e).__name__}: {e}'[:160])
    err = '｜'.join(errs)
    logger.info(f'[數據分析] {base} 幣安數據抓不到，改用 OKX: {err}')
    out = fetch_okx(base)
    out['bn_err'] = err
    return out


def fetch_okx(base: str) -> dict:
    """抓一個幣的 OKX 15 分鐘資料，全部轉成「舊到新、只留已收盤」。"""
    obase, mult = okx_base(base)
    inst = f'{obase}-USDT-SWAP'
    cut = int(time.time() * 1000) // BAR_MS * BAR_MS     # 還沒收盤那根不要
    out = {'inst': inst, 'src': 'okx'}

    candles = _get('/api/v5/market/candles', {'instId': inst, 'bar': '15m', 'limit': str(BARS + 1)})
    out['candles'] = sorted([[int(c[0]), _f(c[1]) * mult, _f(c[2]) * mult, _f(c[3]) * mult, _f(c[4]) * mult]
                             for c in candles if int(c[0]) < cut])

    oi = _get('/api/v5/rubik/stat/contracts/open-interest-history', {'instId': inst, 'period': '15m', 'limit': str(BARS + 1)}, True)
    out['oi'] = {int(r[0]): _f(r[3] if len(r) > 3 else r[1]) for r in oi if int(r[0]) < cut}

    tv = _get('/api/v5/rubik/stat/taker-volume-contract', {'instId': inst, 'period': '15m', 'unit': '2', 'limit': str(BARS + 1)}, True)
    out['taker'] = {int(r[0]): (_f(r[2]) or 0) - (_f(r[1]) or 0) for r in tv if int(r[0]) < cut}

    try:
        ls = _get('/api/v5/rubik/stat/contracts/long-short-account-ratio-contract', {'instId': inst, 'period': '15m', 'limit': str(BARS + 1)}, True)
        out['ls'] = {int(r[0]): _f(r[1]) for r in ls if int(r[0]) < cut}
    except Exception as e:
        logger.info(f'[數據分析] {base} 多空比抓不到: {e}')
        out['ls'] = {}

    try:   # 現貨主動買賣量只有 5 分鐘，三根併成一根 15 分鐘
        sp = _get('/api/v5/rubik/stat/taker-volume', {'ccy': obase, 'instType': 'SPOT', 'period': '5m'}, True)
        agg = {}
        for r in sp:
            t = int(r[0]) // BAR_MS * BAR_MS
            if t < cut:
                agg[t] = agg.get(t, 0.0) + (_f(r[2]) or 0) - (_f(r[1]) or 0)
        out['spot'] = agg
    except Exception as e:
        logger.info(f'[數據分析] {base} 現貨 CVD 抓不到: {e}')
        out['spot'] = {}

    try:
        fr = _get('/api/v5/public/funding-rate', {'instId': inst})
        out['funding'] = _f(fr[0].get('fundingRate')) if fr else None
    except Exception:
        out['funding'] = None
    try:
        fh = _get('/api/v5/public/funding-rate-history', {'instId': inst, 'limit': '3'})
        out['funding_hist'] = [_f(x.get('realizedRate') or x.get('fundingRate')) for x in reversed(fh)]
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 小工具
def _pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a - b) / abs(b) * 100


def _cum(times, deltas):
    acc, out = 0.0, []
    for t in times:
        acc += deltas.get(t, 0.0)
        out.append(acc)
    return out


def _pivots(vals, kind):
    """回傳轉折點的位置。kind='high' 找高點、'low' 找低點。最後一根如果是最近 DIV_LAST_N 根的極值也算（還在走的波段）。"""
    n, k, idx = len(vals), PIVOT_K, []
    better = (lambda a, b: a >= b) if kind == 'high' else (lambda a, b: a <= b)
    for i in range(k, n - k):
        if all(better(vals[i], vals[j]) for j in range(i - k, i + k + 1) if j != i):
            idx.append(i)
    last = n - 1
    if n >= DIV_LAST_N and all(better(vals[last], vals[j]) for j in range(n - DIV_LAST_N, n - 1)):
        if not idx or last - idx[-1] >= DIV_GAP:
            idx.append(last)
    return idx


DIV_INFO = {
    'buy_exhaust':  ('買方疲乏', 'short', '價格高點更高、CVD 高點更低'),
    'sell_exhaust': ('賣方疲乏', 'long', '價格低點更低、CVD 低點更高'),
    'buy_absorb':   ('買單被吸收', 'short', '價格高點更低、CVD 高點更高'),
    'sell_absorb':  ('賣單被吸收', 'long', '價格低點更高、CVD 低點更低'),
}


def _pair_key(kind, px, cvd, rng, a, b):
    """兩個高點（或低點）之間是哪一種背離，沒有就回傳 None。"""
    if b - a < DIV_GAP:
        return None
    dp = (px[b] - px[a]) / px[a] * 100
    dc = (cvd[b] - cvd[a]) / rng
    if abs(dp) < DIV_PX_MIN or abs(dc) < DIV_CVD_MIN:     # 差太少算一樣，不算背離
        return None
    if kind == 'high':
        if dp > 0 and dc < 0:
            return 'buy_exhaust'
        if dp < 0 and dc > 0:
            return 'buy_absorb'
    else:
        if dp < 0 and dc > 0:
            return 'sell_exhaust'
        if dp > 0 and dc < 0:
            return 'sell_absorb'
    return None


def divergence(highs, lows, cvd):
    """最近兩個高點、兩個低點，比價格跟 CVD。回傳最近發生的那個背離，或 None。
    prev_key＝再前一組高點（或低點）的背離種類，用來認「雙吸收」和「先疲乏、後吸收」。"""
    if len(cvd) < 10:
        return None
    rng = (max(cvd) - min(cvd)) or 1.0
    found = []
    for kind, px in (('high', highs), ('low', lows)):
        pv = _pivots(px, kind)
        if len(pv) < 2:
            continue
        a, b = pv[-2], pv[-1]
        key = _pair_key(kind, px, cvd, rng, a, b)
        if key:
            prev = _pair_key(kind, px, cvd, rng, pv[-3], a) if len(pv) >= 3 else None
            found.append({'key': key, 'name': DIV_INFO[key][0], 'dir': DIV_INFO[key][1], 'how': DIV_INFO[key][2],
                          'at': b, 'px_a': px[a], 'px_b': px[b], 'kind': kind, 'prev_key': prev})
    if not found:
        return None
    return max(found, key=lambda d: d['at'])


# ---------------------------------------------------------------- 分析
def analyze(base: str, raw: dict = None) -> dict:
    import stocks
    if stocks.is_stock(base):   # 美股、指數：幣安／OKX 都沒有這種合約，直接回沒有數據（不浪費 OKX 的請求額度）
        return {'ok': False, 'error': '美股／指數沒有合約數據（OI、CVD、多空比）'}
    try:
        raw = raw or fetch(base)
    except Exception as e:
        msg = str(e)
        logger.info(f'[數據分析] {base} 抓不到: {msg}')
        if '51001' in msg or 'exist' in msg.lower():
            return {'ok': False, 'error': f'{base} 目前沒有合約數據'}
        return {'ok': False, 'error': '數據暫時抓不到'}

    cs = raw.get('candles') or []
    if len(cs) < 20:
        return {'ok': False, 'error': '數據不足'}
    times = [c[0] for c in cs]
    closes = [c[4] for c in cs]
    oi = [raw['oi'].get(t) for t in times]

    def chg(series, n):
        if len(series) <= n:
            return None
        return _pct(series[-1], series[-1 - n])

    oi1, oi4, oi24 = chg(oi, 4), chg(oi, 16), chg(oi, 96)
    px1, px4, px24 = chg(closes, 4), chg(closes, 16), chg(closes, 96)

    # ① OI
    if oi1 is None:
        oi_state = 'na'
    elif oi1 >= OI_RISE_1H and (oi4 is None or oi4 > 0):
        oi_state = 'rising'
    elif oi1 <= OI_FALL_1H:
        oi_state = 'falling'
    else:
        oi_state = 'flat'
    px_dir = None if px1 is None else ('up' if px1 > PX_FLAT else 'down' if px1 < -PX_FLAT else 'flat')
    if oi_state == 'rising':
        oi_mode = {'up': '資金注入，多頭主導', 'down': '資金注入，空頭主導', 'flat': '資金在進場、價格還沒動（主力建倉味道）'}.get(px_dir)
    elif oi_state == 'falling':
        oi_mode = {'up': '資金退出，空頭回補（空單被迫平倉）', 'down': '資金退出，多頭回補（多單被迫平倉）',
                   'flat': '資金在退場'}.get(px_dir)
    else:
        oi_mode = '持倉沒什麼變化'

    # ② CVD 背離（最近 12 小時）
    w = slice(-DIV_WINDOW, None)
    highs = [c[2] for c in cs][w]
    lows = [c[3] for c in cs][w]
    cvd_c = _cum(times, raw.get('taker') or {})[w]
    div_c = divergence(highs, lows, cvd_c)
    # CVD 趨勢確認（最近 4 小時）：價格跟合約 CVD 有沒有一起走；橫盤時 CVD 大動＝有一方被吸收
    cvd_trend = None
    if px4 is not None and len(cvd_c) > 16:
        rng = (max(cvd_c) - min(cvd_c)) or 1.0
        rel = (cvd_c[-1] - cvd_c[-17]) / rng
        if px4 >= TR_PX_MOVE:
            k = 'up_ok' if rel >= TR_CVD_SIG else 'up_weak'
        elif px4 <= -TR_PX_MOVE:
            k = 'down_ok' if rel <= -TR_CVD_SIG else 'down_weak'
        elif abs(px4) <= TR_PX_FLAT and abs(rel) >= TR_CVD_SIG:
            k = 'flat_sell_absorb' if rel < 0 else 'flat_buy_absorb'
        else:
            k = 'none'
        cvd_trend = {'key': k, 'name': CVD_TREND_INFO[k][0], 'how': CVD_TREND_INFO[k][1],
                     'px4': round(px4, 3), 'cvd_rel': round(rel, 3)}
    div_s = None
    if raw.get('spot'):
        div_s = divergence(highs, lows, _cum(times, raw['spot'])[w])

    # ③ 多空比
    ls_vals = [raw['ls'].get(t) for t in times if raw['ls'].get(t) is not None]
    ls_now = ls_vals[-1] if ls_vals else None
    ls_1h = ls_vals[-5] if len(ls_vals) >= 5 else None
    ls_trend = None
    if ls_now is not None and ls_1h:
        d = (ls_now - ls_1h) / ls_1h
        ls_trend = 'up' if d > LS_TOL else 'down' if d < -LS_TOL else 'flat'
    ls_read = None      # 反著看：對哪一邊有利
    if ls_trend and px_dir:
        if px_dir == 'up' and ls_trend == 'down':
            ls_read = ('long', '價格漲、多空比降 → 散戶邊漲邊空，上漲比較健康')
        elif px_dir == 'up' and ls_trend == 'up':
            ls_read = ('short', '價格漲、多空比也升 → 散戶在追多，要小心')
        elif px_dir == 'down' and ls_trend == 'up':
            ls_read = ('short', '價格跌、多空比升 → 散戶邊跌邊接，下跌比較健康')
        elif px_dir == 'down' and ls_trend == 'down':
            ls_read = ('long', '價格跌、多空比也降 → 散戶在追空，要小心')
        elif px_dir == 'flat' and ls_trend == 'up':
            ls_read = ('short', '價格沒漲、做多的人變多 → 散戶擠在多方')
        elif px_dir == 'flat' and ls_trend == 'down':
            ls_read = ('long', '價格沒跌、做空的人變多 → 散戶擠在空方')
    if ls_read is None and ls_now is not None:
        ls_read = (None, '多空比變化不大')

    div_but_oi_down = bool(div_c and oi_state == 'falling')

    def quad(o, p):
        if o is None or p is None:
            return None
        return 'Q1' if o >= 0 and p >= 0 else 'Q2' if o < 0 and p >= 0 else 'Q3' if o < 0 else 'Q4'

    def r2(v):
        return None if v is None else round(v, 3)

    res = {
        'ok': True, 'source': 'binance' if raw.get('src') == 'binance' else 'OKX', 'tf': '15m', 'ts': times[-1] + BAR_MS, 'price': closes[-1],
        'oi': {'state': oi_state, 'chg_1h': r2(oi1), 'chg_4h': r2(oi4), 'chg_24h': r2(oi24), 'mode': oi_mode},
        'price_chg': {'1h': r2(px1), '4h': r2(px4), '24h': r2(px24), 'dir_1h': px_dir},
        'cvd': {'contract': div_c, 'spot': div_s, 'spot_ok': bool(raw.get('spot')), 'div_ver': DIV_VER},
        'cvd_trend': cvd_trend,
        'ls': {'now': ls_now, 'before_1h': ls_1h, 'trend': ls_trend, 'favors': ls_read[0] if ls_read else None,
               'read': ls_read[1] if ls_read else None},
        'funding': raw.get('funding'),
        'div_but_oi_down': div_but_oi_down,
        'quadrant': {'1h': quad(oi1, px1), '4h': quad(oi4, px4), '24h': quad(oi24, px24)},
        'zone': {k: (o is not None and p is not None and o >= ZONE_OI and abs(p) <= ZONE_PX)
                 for k, o, p in (('1h', oi1, px1), ('4h', oi4, px4), ('24h', oi24, px24))},
    }
    # ---- 只記錄、不算分（之後拿統計驗證）----
    fh = [v for v in (raw.get('funding_hist') or []) if v is not None]
    res['funding_hist'] = fh
    lsall = [v for t, v in sorted(raw['ls'].items()) if v is not None]
    if ls_now is not None and len(lsall) >= 96 * 3:   # 至少 3 天才算位置
        past = lsall[-1 - LS_HIST_BARS:-1]
        res['ls_pct'] = round(sum(1 for v in past if v < ls_now) / len(past), 3)   # 0＝7 天最低、1＝7 天最高
    lq = raw.get('liq') or {}
    if lq:
        ks = sorted(lq)
        sm = lambda n: [round(sum(lq[k][0] for k in ks[-n:])), round(sum(lq[k][1] for k in ks[-n:]))]
        res['liq'] = {'1h': sm(4), '4h': sm(16)}   # [多單爆倉, 空單爆倉]（美元）
    who = None   # 持倉量增加時是誰在加
    fr_now = raw.get('funding')
    if oi1 is not None and px1 is not None and oi1 > OI_RISE_1H:
        if px1 > PX_FLAT:
            who = 'up_short_add' if fr_now is not None and fr_now < 0.00005 else 'up_long_chase' if fr_now is not None and fr_now >= 0.0003 else 'up_normal'
        elif px1 < -PX_FLAT:
            who = 'down_dip_buyers' if fr_now is not None and fr_now > 0 and ls_trend == 'up' else 'down_other'
    res['who'] = who
    if raw.get('bn_err'):
        res['bn_err'] = raw['bn_err']   # 幣安為什麼沒抓到（查問題用）
    if raw.get('via'):
        res['via'] = raw['via']         # 幣安數據是從哪裡拿的（coinalyze／binance）
    res.update(score_votes(res))
    res['text'] = explain(res)
    return res


RULE_VER = 5                # 計分規則版本：5＝加「資金費率連續負、做空扣分」；4＝OI 不投票改扣分、多空比「邊漲邊空」不投票
RECENT_BARS = 16            # 背離要在最近 16 根（4 小時）內才算「最近發生」


def cvd_pick(a: dict):
    """合約 CVD 的計分只看同步／橫盤吸收（背離先觀察、不計分）。回傳 ('trend'|None, 資料)。"""
    ct = a.get('cvd_trend')
    if ct:
        return 'trend', ct
    return None, None


def div_ver(a: dict) -> int:
    """這筆紀錄的背離是用哪一版規則抓的：1＝舊（左右 2 根）、2＝新（左右 4 根）。"""
    return int((a.get('cvd') or {}).get('div_ver') or 1)


def cvd_obs(a: dict) -> list:
    """觀察中的背離（不計分）：合約、現貨各一筆，帶規則版本、離現在幾根。"""
    cv, out = a.get('cvd') or {}, []
    for k, name in (('contract', '合約 CVD'), ('spot', '現貨 CVD')):
        d = cv.get(k)
        if d:
            out.append({'k': k, 'name': name, 'div': d['name'], 'dir': d['dir'], 'how': d.get('how'),
                        'ago': max(0, DIV_WINDOW - 1 - d.get('at', DIV_WINDOW - 1)), 'ver': div_ver(a)})
    return out


def score_votes(a: dict) -> dict:
    """計分制：每項數據投票，加總決定偏見。只用分析結果裡的欄位，所以舊紀錄也能重算。
    每一票帶 st（現在的狀態，短）跟 why（白話原因）。"""
    votes = []

    def vote(key, name, pts, why, st=''):
        if pts:
            votes.append({'k': key, 'name': name, 'pts': pts, 'why': why, 'st': st})
    sign = lambda d: 1 if d == 'long' else -1 if d == 'short' else 0
    cv = a.get('cvd') or {}
    kind, x = cvd_pick(a)
    if kind == 'trend':
        k = x['key']
        if k in ('up_ok', 'down_ok'):
            vote('cvd', '合約 CVD', 1 if k == 'up_ok' else -1, CVD_TREND_INFO[k][1], CVD_TREND_INFO[k][0])
        elif k in ('flat_sell_absorb', 'flat_buy_absorb'):
            vote('cvd', '合約 CVD', 1 if k == 'flat_sell_absorb' else -1, CVD_TREND_INFO[k][1], CVD_TREND_INFO[k][0])
    sp = cv.get('spot')     # 現貨 CVD 背離：只觀察、不計分
    # OI 不再幫多空投票（統計：OI 漲＋價漲其實是在追；OI 降＋價跌多空都容易輸）→ 改成「環境」扣分，見 flags
    oi = a.get('oi') or {}
    pdir = (a.get('price_chg') or {}).get('dir_1h')
    ls = a.get('ls') or {}
    if ls.get('favors') and '邊漲邊空' not in (ls.get('read') or ''):   # 「散戶邊漲邊空＝健康」統計不準，不投票
        short = (ls.get('read') or '').split('→')[-1].strip()
        vote('ls', '多空比', sign(ls['favors']), short, short.split('，')[0])
    fr = a.get('funding')
    if fr is not None and abs(fr) >= FUND_HOT:
        vote('fund', '資金費率', -1 if fr > 0 else 1,
             f"{fr * 100:+.4f}% " + ('太高，做多太擁擠' if fr > 0 else '很負，做空太擁擠'), f"{fr * 100:+.3f}%")
    score = sum(v['pts'] for v in votes)
    bias = 'long' if score > 0 else 'short' if score < 0 else None
    strength = None if not bias else ('strong' if abs(score) >= STRONG else 'weak')
    fh = [v for v in (a.get('funding_hist') or []) if v is not None]
    flags = {'oi_drain': oi.get('state') == 'falling' and pdir == 'down',      # 持倉量下降＋價格下跌：錢在離場，多空都難做
             'cvd_flat': not any(v['k'] == 'cvd' for v in votes),             # 合約 CVD 沒有方向
             'fund_neg': len(fh) >= 2 and fh[-1] < 0 and fh[-2] < 0}          # 資金費率連續 2 次負的：空頭擁擠（做空扣分）
    return {'votes': votes, 'score': score, 'bias': bias, 'strength': strength, 'rule': RULE_VER, 'flags': flags,
            'spot_confirm': bool(bias and sp and sign(sp['dir']) == sign(bias)), 'obs': cvd_obs(a)}


def rescore(a: dict) -> dict:
    """用目前的計分規則重算（舊紀錄、舊規則都會更新，結論文字一起更新）。"""
    if not a or not a.get('ok'):
        return a
    a = dict(a)
    a.update(score_votes(a))
    try:
        a['text'] = explain(a)
    except Exception:
        pass
    return a


# ---------------------------------------------------------------- 分數含數據（測試）
MIX_BASE_W, MIX_DATA_W, MIX_DATA_BASE = 80, 20, 12   # 結構 80 分、數據 20 分（從 12 分開始加減）
MIX_SUPPORT, MIX_OPPOSE = 8, -12                     # 數據方向：支持 +8（滿 20）、反方向 −12（0 分）
MIX_OI_DRAIN, MIX_CVD_FLAT = -6, -4                  # 持倉量下降＋價跌 −6；CVD 沒方向 −4
MIX_FUND_NEG = -6                                    # 做空時資金費率連續 2 次負的 −6（回測：這種空單只贏 38.6%）


def _rnd(x):
    return int(math.floor(x + 0.5))


def mix_score(total, smax, detail, votes, direction, data_ok, flags=None, v2=None, stock=False) -> dict:
    """結構分（滿分 100）縮成 80 分＋數據 20 分＝滿分 100。votes 的分數是「偏多為正」。
    有新版數據 SOP（v2）的訊號，數據 20 分改用新版打（sop2.score）；舊訊號照舊規則。"""
    if total is None or (smax or 0) != 100:
        return None
    items, part = [], 0
    for it in detail or []:
        if not isinstance(it, dict) or 'k' not in it or not it.get('m'):
            continue
        p = _rnd((it.get('s') or 0) * MIX_BASE_W / 100)
        items.append({'l': it.get('l'), 'n': it.get('n'), 'p': p, 'm': _rnd((it.get('m') or 0) * MIX_BASE_W / 100)})
        part += p
    if not items:
        part = _rnd(total * MIX_BASE_W / 100)
    if isinstance(v2, dict):
        import sop2
        dv, dpart = sop2.score(v2, direction, stock)
        dpart = max(0, min(MIX_DATA_W, dpart or 0))
        return {'total': max(0, min(100, part + dpart)), 'base_part': part, 'data_part': dpart, 'data_base': 0,
                'items': items, 'data': dv, 'data_ok': True, 'v2': True, 'tips': sop2.advice(v2, direction)}
    sgn = 1 if direction == 'long' else -1
    dv, dpart = [], MIX_DATA_BASE
    if data_ok:
        rel = sum(v['pts'] for v in votes or []) * sgn
        if rel > 0:
            dv.append({'l': '數據方向', 'n': '跟訊號同方向', 'p': MIX_SUPPORT})
            dpart += MIX_SUPPORT
        elif rel < 0:
            dv.append({'l': '數據方向', 'n': '跟訊號反方向', 'p': MIX_OPPOSE})
            dpart += MIX_OPPOSE
        else:
            dv.append({'l': '數據方向', 'n': '沒有偏見', 'p': 0})
        fl = flags or {}
        if fl.get('oi_drain'):
            dv.append({'l': '持倉量', 'n': '下降＋價跌（錢在離場）', 'p': MIX_OI_DRAIN})
            dpart += MIX_OI_DRAIN
        if fl.get('cvd_flat'):
            dv.append({'l': 'CVD', 'n': '沒有方向', 'p': MIX_CVD_FLAT})
            dpart += MIX_CVD_FLAT
        if fl.get('fund_neg') and direction == 'short':
            dv.append({'l': '資金費率', 'n': '連續負的（空頭擁擠）', 'p': MIX_FUND_NEG})
            dpart += MIX_FUND_NEG
    dpart = max(0, min(MIX_DATA_W, dpart))
    return {'total': max(0, min(100, part + dpart)), 'base_part': part, 'data_part': dpart, 'data_base': MIX_DATA_BASE,
            'items': items, 'data': dv, 'data_ok': bool(data_ok)}
    a = dict(a)
    a.update(score_votes(a))
    a['text'] = explain(a)
    return a


# ---------------------------------------------------------------- 白話說明
def _fmt(v, digits=2):
    return '—' if v is None else f'{v:+.{digits}f}%'


def _fmt_px(v):
    if v is None:
        return '—'
    return f'{v:,.2f}' if v >= 100 else f'{v:.4f}' if v >= 1 else f'{v:.6g}'


def _cvd_short(a: dict) -> str:
    kind, x = cvd_pick(a)
    c = (a.get('cvd') or {}).get('contract')
    tail = ('（背離「' + c['name'] + '」觀察中）') if c else ''
    if kind == 'trend':
        return '合約 CVD ' + x['name'] + tail
    return '合約 CVD 沒有明顯方向' + tail


def explain(a: dict) -> dict:
    """產生白話說明：steps（三項）、conclusion、caution、flip。"""
    oi, cv, ls, pc = a['oi'], a['cvd'], a['ls'], a['price_chg']
    state_word = {'rising': '持續上升 ✓', 'falling': '下降', 'flat': '沒什麼變化', 'na': '無資料'}[oi['state']]
    s1 = (f"近 1 小時 {_fmt(oi['chg_1h'])}、4 小時 {_fmt(oi['chg_4h'])}、24 小時 {_fmt(oi['chg_24h'])}；"
          f"同時價格 1 小時 {_fmt(pc['1h'])}。{oi['mode'] or ''}。")
    if oi['state'] == 'falling':
        s1 += '數據的參考價值比較低。'

    def div_line(d, label):
        if d is None:
            return f'{label}：沒有明顯背離'
        return f"{label}：「{d['name']}」（{d['how']}）→ {'偏多' if d['dir'] == 'long' else '偏空'}（觀察中，不計分）"
    s2 = div_line(cv['contract'], '合約')
    s2 += '；' + (div_line(cv['spot'], '現貨') if cv.get('spot_ok') else '現貨：無資料')
    if a.get('cvd_trend'):
        s2 += '；4 小時趨勢：' + a['cvd_trend']['name']

    if ls['now'] is None:
        s3 = '無資料'
    else:
        s3 = f"{ls['now']:.2f}（1 小時前 {ls['before_1h']:.2f}）" if ls['before_1h'] else f"{ls['now']:.2f}"
        if ls['now'] >= 2:
            s3 += '，做多帳戶明顯比較多'
        elif ls['now'] <= 0.8:
            s3 += '，做空帳戶明顯比較多'
        s3 += '。' + (ls['read'] or '')

    b, votes, sc = a.get('bias'), a.get('votes') or [], a.get('score') or 0
    parts = '、'.join(f"{v['name']} {v['pts']:+d}" for v in votes)
    if b:
        head = ('數據偏多' if b == 'long' else '數據偏空') + ('（強）' if a.get('strength') == 'strong' else '（弱）')
        conclusion = f"{head}：總分 {sc:+d}（{parts}）"
    else:
        head = '數據無偏見'
        conclusion = ('數據無偏見：多空兩邊打平（' + parts + '）') if votes else '數據無偏見：每一項數據都沒有明顯方向'
    notes = []
    if b:
        against = [v['name'] for v in votes if (v['pts'] > 0) != (b == 'long')]
        if against:
            notes.append('、'.join(against) + ' 跟結論相反。')
    kind2, x2 = cvd_pick(a)
    ctk = x2.get('key') if kind2 == 'trend' and x2 else None
    if ctk in ('up_weak', 'down_weak'):
        notes.append(CVD_TREND_INFO[ctk][1] + '。')
    if oi['state'] == 'falling':
        notes.append('OI 在下降（資金在退場），' + ('偏見比較不可靠。' if b else '先觀望比較好。')
                     + ('CVD 雖然有背離，但沒有新資金撐，常常是假的。' if a.get('div_but_oi_down') else ''))
    if a.get('funding') is not None:
        fr = a['funding'] * 100
        if -0.05 < fr <= -0.01:
            notes.append(f'資金費率 {fr:+.4f}% 偏負，做空的人在付錢，有軋空的燃料。')
    caution = ' '.join(notes)
    flip = ('CVD 轉成反方向同步，或 OI 開始下降，偏見就會變弱或翻轉。' if b
            else '等 CVD 跟價格同步動起來，或 OI 帶著價格動，就會有方向。')

    short = [
        f"OI 近 1 小時 {_fmt(oi['chg_1h'])}，{state_word.replace(' ✓', '')}",
        _cvd_short(a),
        ('多空比 ' + f"{ls['now']:.2f}" + ('，' + ls['read'].split('→')[-1].strip() if ls.get('read') and '→' in ls['read'] else '')) if ls['now'] is not None else '多空比無資料',
    ]
    return {'head': head, 'steps': [{'t': '① OI', 'state': state_word, 'text': s1},
                                    {'t': '② CVD', 'state': (a['cvd_trend']['name'] if a.get('cvd_trend') else '沒有明顯方向'), 'text': s2},
                                    {'t': '③ 多空比（輔助）', 'state': ({'long': '對多單有利', 'short': '對空單有利'}.get(ls.get('favors')) or '中性'), 'text': s3}],
            'conclusion': conclusion, 'caution': caution, 'flip': flip, 'short': short}


def relation(analysis: dict, direction: str) -> str:
    """數據跟訊號的關係：support 支持／oppose 反方向／none 無偏見／na 無資料。"""
    if not analysis or not analysis.get('ok'):
        return 'na'
    b = analysis.get('bias')
    if not b:
        return 'none'
    return 'support' if b == direction else 'oppose'
