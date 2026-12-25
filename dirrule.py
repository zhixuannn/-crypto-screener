"""
方向規則：TradingView 的 3+1獵豹 警報一律設「雙向」全部送來，由網站決定哪個方向的訊號要收。

- 大開關（全部商品共用）：跟著偏見／今日換偏見。按「今日換偏見」只管今天，台灣 08:00 換日後自動變回跟著偏見
- 每個商品的規則：跟大開關（預設）／只做多／只做空／雙向；美股預設只做多
- 今日偏見網站自己算（跟指標一樣的 K1/K2 規則：K1＝前天、K2＝昨天的日 K，UTC 換日＝台灣 08:00；K1 十字線當陽線）
- 沒通過的訊號：不記錄、不發 Telegram、不問下單；記在「最近被擋掉的訊號」（最多 30 筆）
- 設定存在 bot_kv：'dirrule'（大開關＋每個商品規則）、'dirrule_blocked'（被擋掉的清單）
"""

import json
import time
import logging
import threading

import database
import cloud_backup
import exchange_client
import stocks

logger = logging.getLogger(__name__)

DAY_MS = 86_400_000
MODES = ('global', 'long', 'short', 'both')
STOCK_NAMES = {v[0] for v in stocks.STOCKS.values()}   # SP500、NASDAQ100… 預設只做多
BLOCK_MAX = 30

_lock = threading.Lock()
_bias_cache = {}   # ccxt 代號 -> (UTC 日序號, 偏見 1/-1/0)


def _today():
    return int(time.time() * 1000) // DAY_MS


# ---------------------------------------------------------------- bot_kv 存取（跟 bot.py 同一張表，雲端備份也一樣）
def _get(key, default):
    with database._lock:
        conn = database.get_connection()
        conn.execute('CREATE TABLE IF NOT EXISTS bot_kv (k TEXT PRIMARY KEY, v TEXT)')
        r = conn.execute('SELECT v FROM bot_kv WHERE k = ?', (key,)).fetchone()
        conn.close()
    try:
        return json.loads(r[0]) if r and r[0] else default
    except Exception:
        return default


def _put(key, value):
    v = json.dumps(value, ensure_ascii=False)
    with database._lock:
        conn = database.get_connection()
        conn.execute('CREATE TABLE IF NOT EXISTS bot_kv (k TEXT PRIMARY KEY, v TEXT)')
        conn.execute('INSERT OR REPLACE INTO bot_kv (k, v) VALUES (?, ?)', (key, v))
        conn.commit()
        conn.close()
    try:
        cloud_backup.push('bot_kv', [{'k': key, 'v': v}])
    except Exception as e:
        logger.warning(f'[方向規則] 雲端備份失敗: {e}')


# ---------------------------------------------------------------- 設定
def default_mode(name):
    return 'long' if (name or '').upper() in STOCK_NAMES else 'global'


def config():
    c = _get('dirrule', {}) or {}
    modes = c.get('modes') if isinstance(c.get('modes'), dict) else {}
    flip_day = c.get('flip_day')
    return {'flip': flip_day == _today(), 'flip_day': flip_day, 'modes': {str(k).upper(): v for k, v in modes.items() if v in MODES}}


def mode_of(name, cfg=None):
    cfg = cfg or config()
    return cfg['modes'].get((name or '').upper()) or default_mode(name)


def save(body):
    """body: {'flip': bool（可省略）, 'modes': {名稱: 規則}（可省略）}"""
    with _lock:
        c = _get('dirrule', {}) or {}
        if 'flip' in body:
            c['flip_day'] = _today() if body.get('flip') else None
        if isinstance(body.get('modes'), dict):
            m = c.get('modes') if isinstance(c.get('modes'), dict) else {}
            for k, v in body['modes'].items():
                if v in MODES:
                    m[str(k).upper()[:20]] = v
            c['modes'] = m
        _put('dirrule', c)
    return config()


# ---------------------------------------------------------------- 今日偏見
def ccxt_symbol(name):
    n = (name or '').upper()
    return f'{stocks.raw_base(n) or n}/USDT:USDT'


def daily_bias(symbol):
    """1＝偏多、-1＝偏空、0＝抓不到。K1＝前天、K2＝昨天（UTC 日 K）。"""
    today = _today()
    hit = _bias_cache.get(symbol)
    if hit and hit[0] == today:
        return hit[1]
    b = 0
    try:
        ex = exchange_client.get_exchange()
        rows = ex.fetch_ohlcv(symbol, timeframe='1d', limit=6) or []
        days = {int(r[0]) // DAY_MS: r for r in rows}
        k1, k2 = days.get(today - 2), days.get(today - 1)
        if k1 and k2:
            o1, h1, l1, c1, c2 = float(k1[1]), float(k1[2]), float(k1[3]), float(k1[4]), float(k2[4])
            bull = c1 >= o1   # 十字線當陽線（跟指標一樣）
            b = 1 if (bull and c2 > h1) or ((not bull) and not (c2 < l1)) else -1
    except Exception as e:
        logger.warning(f'[方向規則] {symbol} 日線偏見抓不到: {e}')
    if b:
        _bias_cache[symbol] = (today, b)
    return b


def allowed(name, symbol=None, cfg=None):
    """回傳 (今天收哪些方向 set, 偏見 1/-1/0, 規則)。偏見抓不到又是跟偏見的規則 → 兩邊都收（寧可多收不要漏）。"""
    cfg = cfg or config()
    mode = mode_of(name, cfg)
    if mode == 'long':
        return {'long'}, None, mode
    if mode == 'short':
        return {'short'}, None, mode
    if mode == 'both':
        return {'long', 'short'}, None, mode
    b = daily_bias(symbol or ccxt_symbol(name))
    if not b:
        return {'long', 'short'}, 0, mode
    if cfg['flip']:
        b = -b
    return ({'long'} if b > 0 else {'short'}), b, mode


def check(name, symbol, direction):
    """這個訊號能不能進網站：(True, '') 或 (False, 原因)。"""
    cfg = config()
    ok_dirs, b, mode = allowed(name, symbol, cfg)
    if direction in ok_dirs:
        return True, ''
    if mode == 'long':
        return False, '設定只做多'
    if mode == 'short':
        return False, '設定只做空'
    raw = -b if cfg['flip'] else b
    why = f"今日偏見{'多' if raw > 0 else '空'}"
    return False, why + ('（今日換偏見）' if cfg['flip'] else '')


# ---------------------------------------------------------------- 被擋掉的訊號
def log_block(name, strat, direction, reason, candle_time):
    with _lock:
        lst = _get('dirrule_blocked', []) or []
        lst.insert(0, {'t': int(candle_time or time.time() * 1000), 'name': name, 'strat': strat, 'dir': direction, 'why': reason})
        _put('dirrule_blocked', lst[:BLOCK_MAX])


def status(names):
    """給 /bot 頁面：大開關、每個商品（今日偏見、規則、今天會收）、最近被擋掉的訊號。"""
    cfg = config()
    rows = []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=5) as ex:   # 第一次要抓日 K，一起抓比較快（之後當天都用快取）
        list(ex.map(lambda x: daily_bias(ccxt_symbol(x)), names))
    for n in names:
        ok_dirs, b, mode = allowed(n, None, cfg)
        raw = daily_bias(ccxt_symbol(n))
        rows.append({'name': n, 'bias': raw, 'mode': mode, 'stock': n.upper() in STOCK_NAMES,
                     'long': 'long' in ok_dirs, 'short': 'short' in ok_dirs})
    return {'flip': cfg['flip'], 'rows': rows, 'blocked': _get('dirrule_blocked', []) or []}
