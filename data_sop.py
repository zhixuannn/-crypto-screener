"""
數據 SOP 分析：照「數據獵手」講義（Day2～Day5）用 OKX 15 分鐘資料判讀一個幣。

順序跟講義一樣：
  ① OI（先看這個）：近 1 小時有沒有「持續上升」；OI 跟價格一起看是哪一種（Day3 資金注入／退出）
  ② CVD 背離（Day2）：拿最近兩個高點（或低點），比價格跟 CVD 有沒有走反方向
        價格高點更高、CVD 高點更低 → 買方疲乏（偏空）
        價格低點更低、CVD 低點更高 → 賣方疲乏（偏多）
        價格高點更低、CVD 高點更高 → 買單被吸收（偏空）
        價格低點更高、CVD 低點更低 → 賣單被吸收（偏多）
     合約 CVD 為主，現貨 CVD 同方向是加分（現貨確認）
  ③ 多空人數比（Day4，輔助）：跟價格反著看——價格漲、多空比降＝散戶在空，上漲比較健康
  結論（Day5 SOP）：OI 持續上升＋合約 CVD「吸收」背離 → 數據偏多／偏空；其他 → 無偏見

另外記下：資金費率、1H／4H／24H 的 OI 跟價格變化（四象限、主力建倉區），給統計頁用。
全部是固定規則，不是 AI 臨時判斷，所以每次標準一樣，可以拿來算勝率。
OKX 沒上架的幣回傳 {'ok': False, 'error': ...}。
"""

import logging
import threading
import time

import requests

logger = logging.getLogger(__name__)

OKX = 'https://www.okx.com'
BAR_MS = 900_000            # 15 分鐘
BARS = 100                  # 抓 100 根（25 小時），夠算 24H 變化
DIV_WINDOW = 48             # 背離只看最近 48 根（12 小時）
PIVOT_K = 2                 # 高低點：左右各 2 根都比它低（高）

OI_RISE_1H = 0.3            # OI 近 1 小時漲超過 0.3%（而且 4 小時也是正的）才算「持續上升」
OI_FALL_1H = -0.3
PX_FLAT = 0.2               # 價格 1 小時變化在 ±0.2% 內算沒動
LS_TOL = 0.01               # 多空比變化 1% 內算持平
ZONE_OI, ZONE_PX = 3.0, 1.0 # 主力建倉區預設：OI 漲 ≥3%、價格變化在 ±1% 內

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
def okx_base(base: str):
    """BingX 的 1000PEPE 在 OKX 叫 PEPE：回傳 (OKX 的名稱, 價格倍數)。"""
    for pre, mult in (('1000000', 1_000_000), ('1000', 1000)):
        if base.startswith(pre) and len(base) > len(pre):
            return base[len(pre):], mult
    return base, 1


def fetch(base: str) -> dict:
    """抓一個幣的 OKX 15 分鐘資料，全部轉成「舊到新、只留已收盤」。"""
    obase, mult = okx_base(base)
    inst = f'{obase}-USDT-SWAP'
    cut = int(time.time() * 1000) // BAR_MS * BAR_MS     # 還沒收盤那根不要
    out = {'inst': inst}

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
        logger.info(f'[數據SOP] {base} 多空比抓不到: {e}')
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
        logger.info(f'[數據SOP] {base} 現貨 CVD 抓不到: {e}')
        out['spot'] = {}

    try:
        fr = _get('/api/v5/public/funding-rate', {'instId': inst})
        out['funding'] = _f(fr[0].get('fundingRate')) if fr else None
    except Exception:
        out['funding'] = None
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
    """回傳轉折點的位置。kind='high' 找高點、'low' 找低點。最後一根如果是最近 5 根的極值也算（還在走的波段）。"""
    n, k, idx = len(vals), PIVOT_K, []
    better = (lambda a, b: a >= b) if kind == 'high' else (lambda a, b: a <= b)
    for i in range(k, n - k):
        if all(better(vals[i], vals[j]) for j in range(i - k, i + k + 1) if j != i):
            idx.append(i)
    last = n - 1
    if n >= 5 and all(better(vals[last], vals[j]) for j in range(n - 5, n - 1)):
        if not idx or last - idx[-1] >= 3:
            idx.append(last)
    return idx


DIV_INFO = {
    'buy_exhaust':  ('買方疲乏', 'short', '價格高點更高、CVD 高點更低'),
    'sell_exhaust': ('賣方疲乏', 'long', '價格低點更低、CVD 低點更高'),
    'buy_absorb':   ('買單被吸收', 'short', '價格高點更低、CVD 高點更高'),
    'sell_absorb':  ('賣單被吸收', 'long', '價格低點更高、CVD 低點更低'),
}


def divergence(highs, lows, cvd):
    """最近兩個高點、兩個低點，比價格跟 CVD。回傳最近發生的那個背離，或 None。"""
    if len(cvd) < 10:
        return None
    rng = (max(cvd) - min(cvd)) or 1.0
    found = []
    for kind, px in (('high', highs), ('low', lows)):
        pv = _pivots(px, kind)
        if len(pv) < 2:
            continue
        a, b = pv[-2], pv[-1]
        if b - a < 3:
            continue
        dp = (px[b] - px[a]) / px[a] * 100
        dc = (cvd[b] - cvd[a]) / rng
        if abs(dp) < 0.03 or abs(dc) < 0.03:     # 差太少算一樣，不算背離
            continue
        key = None
        if kind == 'high':
            if dp > 0 and dc < 0:
                key = 'buy_exhaust'
            elif dp < 0 and dc > 0:
                key = 'buy_absorb'
        else:
            if dp < 0 and dc > 0:
                key = 'sell_exhaust'
            elif dp > 0 and dc < 0:
                key = 'sell_absorb'
        if key:
            found.append({'key': key, 'name': DIV_INFO[key][0], 'dir': DIV_INFO[key][1], 'how': DIV_INFO[key][2],
                          'at': b, 'px_a': px[a], 'px_b': px[b], 'kind': kind})
    if not found:
        return None
    return max(found, key=lambda d: d['at'])


# ---------------------------------------------------------------- 分析
def analyze(base: str, raw: dict = None) -> dict:
    try:
        raw = raw or fetch(base)
    except Exception as e:
        msg = str(e)
        logger.info(f'[數據SOP] {base} 抓不到: {msg}')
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
    ls_read = None      # 照講義反著看：對哪一邊有利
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

    # 結論（Day5 SOP）
    bias = None
    if oi_state == 'rising' and div_c and div_c['key'] in ('buy_absorb', 'sell_absorb'):
        bias = div_c['dir']
    spot_confirm = bool(bias and div_s and div_s['dir'] == bias)
    div_but_oi_down = bool(div_c and oi_state == 'falling')

    def quad(o, p):
        if o is None or p is None:
            return None
        return 'Q1' if o >= 0 and p >= 0 else 'Q2' if o < 0 and p >= 0 else 'Q3' if o < 0 else 'Q4'

    def r2(v):
        return None if v is None else round(v, 3)

    res = {
        'ok': True, 'source': 'OKX', 'tf': '15m', 'ts': times[-1] + BAR_MS, 'price': closes[-1],
        'oi': {'state': oi_state, 'chg_1h': r2(oi1), 'chg_4h': r2(oi4), 'chg_24h': r2(oi24), 'mode': oi_mode},
        'price_chg': {'1h': r2(px1), '4h': r2(px4), '24h': r2(px24), 'dir_1h': px_dir},
        'cvd': {'contract': div_c, 'spot': div_s, 'spot_ok': bool(raw.get('spot'))},
        'ls': {'now': ls_now, 'before_1h': ls_1h, 'trend': ls_trend, 'favors': ls_read[0] if ls_read else None,
               'read': ls_read[1] if ls_read else None},
        'funding': raw.get('funding'),
        'bias': bias, 'spot_confirm': spot_confirm, 'div_but_oi_down': div_but_oi_down,
        'quadrant': {'1h': quad(oi1, px1), '4h': quad(oi4, px4), '24h': quad(oi24, px24)},
        'zone': {k: (o is not None and p is not None and o >= ZONE_OI and abs(p) <= ZONE_PX)
                 for k, o, p in (('1h', oi1, px1), ('4h', oi4, px4), ('24h', oi24, px24))},
    }
    res['text'] = explain(res)
    return res


# ---------------------------------------------------------------- 白話說明
def _fmt(v, digits=2):
    return '—' if v is None else f'{v:+.{digits}f}%'


def _fmt_px(v):
    if v is None:
        return '—'
    return f'{v:,.2f}' if v >= 100 else f'{v:.4f}' if v >= 1 else f'{v:.6g}'


def explain(a: dict) -> dict:
    """產生白話說明：steps（三步）、conclusion、caution、flip。"""
    oi, cv, ls, pc = a['oi'], a['cvd'], a['ls'], a['price_chg']
    state_word = {'rising': '持續上升 ✓', 'falling': '下降', 'flat': '沒什麼變化', 'na': '無資料'}[oi['state']]
    s1 = (f"近 1 小時 {_fmt(oi['chg_1h'])}、4 小時 {_fmt(oi['chg_4h'])}、24 小時 {_fmt(oi['chg_24h'])}；"
          f"同時價格 1 小時 {_fmt(pc['1h'])}。{oi['mode'] or ''}。")
    if oi['state'] == 'falling':
        s1 += '照 SOP，OI 在降的時候不參與。'

    def div_line(d, label):
        if d is None:
            return f'{label}：沒有明顯背離'
        return f"{label}：「{d['name']}」（{d['how']}）→ {'偏多' if d['dir'] == 'long' else '偏空'}"
    s2 = div_line(cv['contract'], '合約')
    s2 += '；' + (div_line(cv['spot'], '現貨') if cv.get('spot_ok') else '現貨：無資料')

    if ls['now'] is None:
        s3 = '無資料'
    else:
        s3 = f"{ls['now']:.2f}（1 小時前 {ls['before_1h']:.2f}）" if ls['before_1h'] else f"{ls['now']:.2f}"
        if ls['now'] >= 2:
            s3 += '，做多帳戶明顯比較多'
        elif ls['now'] <= 0.8:
            s3 += '，做空帳戶明顯比較多'
        s3 += '。' + (ls['read'] or '')

    b = a['bias']
    if b:
        head = '數據偏多' if b == 'long' else '數據偏空'
        conclusion = f"{head}：OI 持續上升，合約 CVD 出現「{cv['contract']['name']}」" + ('，現貨也同方向（現貨確認）' if a['spot_confirm'] else '')
        d = cv['contract']
        level = _fmt_px(d['px_b'])
        caution = (f"守住 {level} 這個{'低' if b == 'long' else '高'}點；"
                   f"{'跌破' if b == 'long' else '站上'}代表吸收失敗。")
        if ls.get('favors') and ls['favors'] != b:
            caution += '多空比顯示散戶也擠在同一邊，要小心。'
        flip = 'OI 開始下降，或 CVD 出現反方向的吸收背離，偏見就失效。'
    else:
        head = '數據無偏見'
        if oi['state'] == 'falling':
            conclusion = '數據無偏見：OI 在下降，照 SOP 先不參與' + ('（CVD 雖然有背離，但沒有新資金，常常是假的）' if a['div_but_oi_down'] else '')
            flip = '等 OI 開始持續上升，再看 CVD 有沒有吸收背離。'
        elif oi['state'] == 'rising':
            conclusion = '數據無偏見：OI 有在加，但合約 CVD 還沒出現 SOP 要的吸收背離'
            flip = '偏多要等：回測低點時合約 CVD 破低、價格沒破低（賣單被吸收）；偏空反過來。'
        else:
            conclusion = '數據無偏見：OI 沒有持續上升，照 SOP 先不參與'
            flip = '等 OI 開始持續上升，再看 CVD 有沒有吸收背離。'
        caution = ls['read'] if ls.get('favors') else ''
    if a.get('funding') is not None:
        fr = a['funding'] * 100
        if fr <= -0.01:
            caution = (caution + ' ' if caution else '') + f'資金費率 {fr:+.4f}% 偏負，做空的人在付錢，有軋空的燃料。'
        elif fr >= 0.05:
            caution = (caution + ' ' if caution else '') + f'資金費率 {fr:+.4f}% 偏高，做多太擁擠。'

    short = [
        f"OI 近 1 小時 {_fmt(oi['chg_1h'])}，{state_word.replace(' ✓', '')}",
        ('合約 CVD「' + cv['contract']['name'] + '」') if cv['contract'] else 'CVD 沒有明顯背離',
        ('多空比 ' + f"{ls['now']:.2f}" + ('，' + ls['read'].split('→')[-1].strip() if ls.get('read') and '→' in ls['read'] else '')) if ls['now'] is not None else '多空比無資料',
    ]
    return {'head': head, 'steps': [{'t': '① OI（先看這個）', 'state': state_word, 'text': s1},
                                    {'t': '② CVD 背離', 'state': (cv['contract']['name'] if cv['contract'] else '沒有明顯背離'), 'text': s2},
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
