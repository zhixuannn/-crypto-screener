"""
XUAN 3+1 專用的 100 分評分（只看結構和時段；數據另外在「含數據」分數裡佔 20 分）。

2026-12-28 改版（用網站 3,738 筆歷史訊號找出來的配分）：
  日線偏見 34                              -> 順勢才給分（最有用的一項）
  4H＋1H 搭配 22                           -> 4H 順＋1H 回調 22、都逆 14、都順 6（容易追高）、4H 逆＋1H 順 5
  大一級結構 6                             -> 5m 訊號看 15m、15m 訊號看 1H：BOS/CHoCH方向 60% + 高低點排列 40%
  4H流動性獵取 16                          -> 只算「上一根已收盤 4H」刺破前一根又收回；這根 4H 掃的不給分（統計沒比較好）
  4H內時段 6                               -> 第1小時6、第3小時3、第2、4小時0
  日內時段 16                              -> A段(8-12)、D段(16-20) 16，半夜(0-8) 9，M段(12-16) 5，X段(20-24) 0（台灣時間）
  6H偏見                                   -> 只記錄、不給分（前後兩段結果不一致，先觀察）

舊版（11/29～12/27）：日線22、4H18、1H10、結構25、流動性10（這根或上一根都算）、4H時段10、日內5。

警告（不擋訊號，只標記）：
  1. 訊號落在 4H K棒的第 4 個小時（回調段）
  2. 日線偏見跟訊號方向相反（逆勢）
  3. 偏見已完成（已經碰到昨天高／低點）

資料抓不到（BingX K線）時：該項給 0 分並標註『無資料』，整筆訊號照樣放行 (incomplete=True)。

結構：
  gather(symbol, tf)   -> 『同時』去抓 5 組 K 線
  score(inputs, direction, candle_time_ms) -> 純計算，不連網路
  evaluate_xuan(...)   = gather + score  (訊號打分用)
  查幣功能：gather 一次，做多、做空各 score 一次
"""

import logging
from concurrent.futures import ThreadPoolExecutor

import exchange_client
import bias
import smc_structure

logger = logging.getLogger(__name__)

W_BIAS_DAY = 34
W_BIAS_MIX = 22
W_STRUCT_UP = 6
W_SWEEP_4H = 16
W_SESSION_4H, W_SESSION_DAY = 6, 16
MAX_TOTAL = W_BIAS_DAY + W_BIAS_MIX + W_STRUCT_UP + W_SWEEP_4H + W_SESSION_4H + W_SESSION_DAY   # = 100

# 4H＋1H 搭配：(4H 順勢?, 1H 順勢?) → 分數。無偏見當作「不順」
BIAS_MIX_POINTS = {(True, False): 22, (False, False): 14, (True, True): 6, (False, True): 5}
BIAS_MIX_NOTE = {(True, False): '4H順＋1H回調', (False, False): '4H、1H都逆', (True, True): '4H、1H都順（容易追高）',
                 (False, True): '4H逆＋1H順'}
DAY_SESSION_POINTS = {'D': 16, 'A': 16, 'N': 9, 'M': 5, 'X': 0}
UP_TF = {'5m': '15m', '15m': '1h'}      # 大一級結構看哪個週期
H4_SESSION_POINTS = {1: 6, 3: 3, 2: 0, 4: 0}

DAY_MS = 86_400_000
H4_MS = 14_400_000

# 方便測試時替換
fetch_closed = exchange_client.fetch_closed_candles

_CANDLE_JOBS = (('1d', 6), ('6h', 6), ('4h', 6), ('1h', 300), ('15m', 300), ('5m', 300))
RECORD_ONLY_TF = ('6h',)   # 只記錄、不給分，抓不到也不算資料不完整


def _item(key, label, score, max_points, note):
    return {'k': key, 'l': label, 's': score, 'm': max_points, 'n': note}


def gather(symbol: str, signal_timeframe: str = '5m') -> dict:
    """
    同時抓齊評分需要的 K 線。回傳：
      {'candles': {'1d': [...]|None, ...}, 'incomplete': bool}
    抓不到的項目是 None，並把 incomplete 設 True。
    """
    def job_candles(tf, limit):
        try:
            ex = exchange_client.get_exchange()   # 每個執行緒自己一個連線物件，但共用市場清單快取
            return fetch_closed(ex, symbol, tf, limit)
        except Exception as e:
            logger.warning(f'[XUAN評分] 抓 {symbol} {tf} K線失敗: {e}')
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {tf: pool.submit(job_candles, tf, lim) for tf, lim in _CANDLE_JOBS}
        candles = {tf: f.result() for tf, f in futs.items()}

    incomplete = any(v is None for tf, v in candles.items() if tf not in RECORD_ONLY_TF)
    return {'candles': candles, 'incomplete': incomplete, 'signal_tf': signal_timeframe or '5m'}


def bias_progress(candles: dict, direction: str, signal_ms: int):
    """
    偏見完成了沒：比較『今天到訊號為止的最高／最低』和『昨天的最高／最低』。
    今天＝BingX 日K（UTC 0 點＝台灣早上 8 點開盤）。
    回傳 (done: True/False/None, 說明文字)。
    """
    c1d, c15 = candles.get('1d'), candles.get('15m')
    if not c1d or not c15:
        return None, '無資料'
    day_open = signal_ms // DAY_MS * DAY_MS
    prev = [c for c in c1d if c[0] < day_open]
    if not prev:
        return None, '無資料'
    prev_high, prev_low = prev[-1][2], prev[-1][3]
    today = [c for c in c15 if day_open <= c[0] <= signal_ms]
    if not today:
        return False, '今天剛開盤'
    hi, lo = max(c[2] for c in today), min(c[3] for c in today)
    if direction == 'long':
        return (hi >= prev_high), ('已碰到昨天高點' if hi >= prev_high else '還沒碰到昨天高點')
    return (lo <= prev_low), ('已碰到昨天低點' if lo <= prev_low else '還沒碰到昨天低點')


def sweep_4h(candles: dict, direction: str, signal_ms: int):
    """
    4H 流動性獵取：刺破前一根 4H 的低點（做多）／高點（做空）又收回來。
    看兩種情況，有一種成立就算：
      1. 訊號所在這根 4H（到訊號為止，用 5 分 K 拼出來）刺破上一根 4H，而且訊號收盤已經收回
      2. 上一根已收盤的 4H 刺破它前一根，並且收盤收回
    回傳 (hit: True/False/None, 說明文字)。
    """
    c4, c5 = candles.get('4h'), candles.get('5m')
    if not c4 or not c5:
        return None, '無資料'
    cur_open = signal_ms // H4_MS * H4_MS
    closed = [c for c in c4 if c[0] < cur_open]
    if not closed:
        return None, '無資料'
    prev = closed[-1]
    if len(closed) >= 2:   # 先看上一根（只有這種有給分），再看這根
        a, b = closed[-2], closed[-1]
        if direction == 'long' and b[3] < a[3] and b[4] > a[3]:
            return True, '上一根4H掃前低後收回'
        if direction == 'short' and b[2] > a[2] and b[4] < a[2]:
            return True, '上一根4H掃前高後收回'
    cur = [c for c in c5 if cur_open <= c[0] <= signal_ms]
    if cur:
        hi, lo, close = max(c[2] for c in cur), min(c[3] for c in cur), cur[-1][4]
        if direction == 'long' and lo < prev[3] and close > prev[3]:
            return True, '這根4H掃前低後收回'
        if direction == 'short' and hi > prev[2] and close < prev[2]:
            return True, '這根4H掃前高後收回'
    return False, '沒有掃流動性'


def score(inputs: dict, direction: str, candle_time_ms: int, signal_timeframe: str = None) -> dict:
    """用 gather() 抓好的資料算出 100 分。回傳 dict：
      total / max / oi_score / cvd_score(固定0，相容舊欄位) / detail(list) / note / warning / incomplete / daily_bias
    """
    candles = inputs['candles']
    incomplete = inputs['incomplete']
    items = []
    daily_bias = None

    sig_tf = signal_timeframe or inputs.get('signal_tf') or '5m'

    # ---- 偏見 (日 / 6H / 4H / 1H)：日線自己給分；4H、1H 看搭配給分；6H 只記錄 ----
    rel = {}
    for tf, key in (('1d', 'bias_d'), ('6h', 'bias_6h'), ('4h', 'bias_4h'), ('1h', 'bias_1h')):
        c = candles.get(tf)
        if c is None or len(c) < 2:
            rel[key] = '無資料'
            continue
        b = bias.bias_direction(c)
        if key == 'bias_d':
            daily_bias = b
        rel[key] = '無偏見' if b is None else ('順勢' if b == direction else '逆勢')
    items.append(_item('bias_d', '日線偏見', W_BIAS_DAY if rel['bias_d'] == '順勢' else 0, W_BIAS_DAY, rel['bias_d']))
    if '無資料' in (rel['bias_4h'], rel['bias_1h']):
        items.append(_item('bias_mix', '4H＋1H', 0, W_BIAS_MIX, '無資料'))
    else:
        mk = (rel['bias_4h'] == '順勢', rel['bias_1h'] == '順勢')
        items.append(_item('bias_mix', '4H＋1H', BIAS_MIX_POINTS[mk], W_BIAS_MIX, BIAS_MIX_NOTE[mk]))
    for key, label in (('bias_6h', '6H偏見'), ('bias_4h', '4H偏見'), ('bias_1h', '1H偏見')):   # 只記錄（0 分），統計頁用
        items.append(_item(key, label, 0, 0, rel[key]))

    # ---- 偏見完成了沒（不給分，只當警告）----
    done, done_note = bias_progress(candles, direction, candle_time_ms)

    # ---- 大一級結構：5m 訊號看 15m、15m 訊號看 1H ----
    up = UP_TF.get(sig_tf, '15m')
    c = candles.get(up)
    res = smc_structure.score_structure(direction, c, W_STRUCT_UP) if c and len(c) >= 20 else None
    up_label = ('1H' if up == '1h' else up.replace('m', '分')) + '結構'
    if res is None:
        items.append(_item('st_up', up_label, 0, W_STRUCT_UP, '無資料'))
    else:
        items.append(_item('st_up', up_label, res[0], W_STRUCT_UP, res[1]))

    # ---- 4H 流動性獵取 ----
    hit, sweep_note = sweep_4h(candles, direction, candle_time_ms)
    items.append(_item('liq_4h', '4H流動性獵取', W_SWEEP_4H if hit and sweep_note.startswith('上一根') else 0, W_SWEEP_4H, sweep_note))

    # ---- 時段 ----
    hour = bias.tw_hour(candle_time_ms)
    h4 = bias.hour_in_4h(hour)
    items.append(_item('sess_4h', '4H內時段', H4_SESSION_POINTS.get(h4, 0), W_SESSION_4H, f'第{h4}小時'))
    sess_code, sess_label = bias.day_session(hour)
    items.append(_item('sess_day', '日內時段', DAY_SESSION_POINTS[sess_code], W_SESSION_DAY, sess_label))

    total = sum(i['s'] for i in items)

    # ---- 警告 ----
    reasons = []
    if h4 == 4:
        reasons.append('訊號在 4H 最後 1 小時 (回調段)')
    if daily_bias is not None and daily_bias != direction:
        reasons.append('日線偏見逆勢')
    if done:
        reasons.append('偏見已完成，要注意（' + done_note + '）')
    warning = '；'.join(reasons) if reasons else None

    note = ' ｜ '.join(f"{i['l']}{i['s']}/{i['m']}({i['n']})" for i in items)
    return {
        'total': total,
        'max': MAX_TOTAL,
        'oi_score': 0,
        'cvd_score': 0,
        'detail': items,
        'note': note,
        'warning': warning,
        'incomplete': incomplete,
        'daily_bias': daily_bias,
        'bias_done': done,
        'sweep_4h': hit,
    }


def evaluate_xuan(symbol: str, direction: str, candle_time_ms: int, signal_timeframe: str = '5m') -> dict:
    """symbol 例如 'BTC/USDT:USDT'。"""
    return score(gather(symbol, signal_timeframe), direction, candle_time_ms)
