"""
查幣功能：輸入任何一個 BingX USDT 永續合約的代號 (例如 SOL)，
回傳這隻幣『現在』的狀況：價格、各週期偏見、15m/5m 結構、時段、偏見完成了沒、4H 流動性獵取，
以及『如果現在做多／做空』會拿幾分 (只是試算，不會發訊號、不會記錄)。

一次查詢大約 6 次資料請求 (5 組 BingX K線 + 行情)，同時進行；
同一隻幣 60 秒內重複查會直接用快取，不再重抓。
"""

import re
import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import exchange_client
import xuan_scoring
import smc_structure
import bias
import database
import snapshot
import okx_data
import stocks

logger = logging.getLogger(__name__)

CACHE_TTL = 60
_cache = {}          # base -> (時間, 結果)
_cache_lock = threading.Lock()

_DIR_WORD = {'long': '偏多', 'short': '偏空', None: '不明'}


# 常見幣的中文叫法（打中文也查得到）
COIN_ZH = {
    '川普': 'TRUMP', '川普幣': 'TRUMP', '川普币': 'TRUMP', '特朗普': 'TRUMP', '特朗普币': 'TRUMP',
    '比特幣': 'BTC', '比特币': 'BTC', '大餅': 'BTC', '大饼': 'BTC',
    '以太坊': 'ETH', '以太幣': 'ETH', '以太币': 'ETH', '姨太': 'ETH',
    '狗狗幣': 'DOGE', '狗狗币': 'DOGE', '瑞波幣': 'XRP', '瑞波币': 'XRP',
    '幣安幣': 'BNB', '币安币': 'BNB', '索拉納': 'SOL', '索拉纳': 'SOL', '艾達幣': 'ADA', '艾达币': 'ADA',
}


def sanitize(raw: str) -> str:
    """'  sol/usdt ' -> 'SOL'。只留英數。"""
    t = str(raw or '').upper().strip()
    t = re.sub(r'[^A-Z0-9/:.]', '', t)
    t = t.split(':')[0].split('/')[0]
    t = re.sub(r'\.P$', '', t)
    if t.endswith('USDT') and len(t) > 4:
        t = t[:-4]
    return re.sub(r'[^A-Z0-9]', '', t)[:20]


def find_symbol(base: str):
    """回傳 (完整交易對或None, 相似的代號清單)。"""
    ex = exchange_client.get_exchange()
    bases = {}
    for s in exchange_client.get_perpetual_symbols(ex):
        bases[s.split('/')[0]] = s
    if base in bases:
        return bases[base], []
    import data_sop
    for bx, common in data_sop.BINGX_ALT.items():       # 例如打 TRUMP → BingX 叫 TRUMPSOL
        if base == common and bx in bases:
            return bases[bx], []
    rb = stocks.raw_base(base, bases)       # 美股、指數：SP500／NASDAQ／NVDA／SPACEX… → BingX 的長代號
    if rb and rb in bases:
        return bases[rb], []
    names = {stocks.display(b): b for b in bases}
    similar = sorted(n for n in names if n.startswith(base) or (len(base) >= 3 and base in n))[:8]
    return None, similar


def _struct_view(candles):
    st = smc_structure.structure_state(candles) if candles else None
    if st is None:
        return None
    return {'break_dir': st['break_dir'], 'arrangement': st['arrangement']}


def lookup(raw_symbol: str) -> dict:
    t0 = time.time()
    zh = str(raw_symbol or '').strip()
    base = stocks.ALIASES.get(zh) or COIN_ZH.get(zh) or sanitize(raw_symbol)   # 中文別名（道瓊、輝達、川普…）先對
    if not base:
        return {'ok': False, 'error': '找不到這個名稱，請改打英文代號，例如 SOL、TRUMP'}

    with _cache_lock:
        hit = _cache.get(base)
        if hit and time.time() - hit[0] < CACHE_TTL:
            out = dict(hit[1])
            out['cached'] = True
            return out

    try:
        symbol, similar = find_symbol(base)
    except Exception as e:
        logger.warning(f'[查幣] 取得市場清單失敗: {e}')
        return {'ok': False, 'error': '暫時連不上 BingX，請稍後再試'}
    if not symbol:
        return {'ok': False, 'error': f'BingX 找不到 {base} 的 USDT 永續合約', 'similar': similar}

    def job_ticker():
        try:
            return exchange_client.get_ticker_info(exchange_client.get_exchange(), symbol)
        except Exception as e:
            logger.warning(f'[查幣] {symbol} 行情失敗: {e}')
            return {'price': None, 'change_24h': None}

    def job_lights():   # 偏見紅綠燈（15m/30m/1h/4h/1d），跟訊號卡片同一套
        try:
            return snapshot.compute_lights(symbol, int(time.time() * 1000))
        except Exception as e:
            logger.warning(f'[查幣] {symbol} 紅綠燈失敗: {e}')
            return None

    def job_6h():   # 6H 偏見用（評分本身沒有用到 6H，這裡另外抓）
        try:
            return exchange_client.fetch_closed_candles(exchange_client.get_exchange(), symbol, timeframe='6h', limit=6)
        except Exception as e:
            logger.warning(f'[查幣] {symbol} 6H K線失敗: {e}')
            return None

    def job_market():   # BingX 資金費率、持倉量
        try:
            return snapshot.market_data(symbol)
        except Exception as e:
            logger.warning(f'[查幣] {symbol} 合約數據失敗: {e}')
            return {}

    def job_okx():      # OKX 多空人數比、CVD（15 分鐘）
        if stocks.is_stock(symbol):
            return {'ok': False, 'error': '美股／指數沒有多空比、CVD'}
        try:
            return okx_data.flow(base)
        except Exception as e:
            logger.warning(f'[查幣] {base} OKX 失敗: {e}')
            return {'ok': False, 'error': '數據暫時抓不到'}

    def job_sop():      # 數據 SOP 分析（照講義，OKX 15 分鐘）
        try:
            import data_sop
            return data_sop.analyze(stocks.base_of(symbol) if stocks.is_stock(symbol) else base)
        except Exception as e:
            logger.warning(f'[查幣] {base} 數據SOP 失敗: {e}')
            return {'ok': False, 'error': '數據分析暫時抓不到'}

    with ThreadPoolExecutor(max_workers=7) as pool:
        f_market = pool.submit(job_market)
        f_ticker = pool.submit(job_ticker)
        f_gather = pool.submit(xuan_scoring.gather, symbol, '5m')
        f_lights = pool.submit(job_lights)
        f_6h = pool.submit(job_6h)
        ticker = f_ticker.result()
        inputs = f_gather.result()
        lights = f_lights.result()
        c6h = f_6h.result()
        market = f_market.result() or {}
        okx = None      # 舊版 OKX 15 分鐘多空比、CVD 12/31 停用
        sop = None      # 舊版 15 分鐘數據分析 12/31 停用

    sop2v = None
    try:   # 新版數據 SOP（跟訊號一樣的 5 項，看最近一根資料齊的 5 分 K）
        import sop2
        sop2v = sop2.lookup_view(symbol)
    except Exception as e:
        logger.warning(f'[查幣] {base} 新版數據 SOP 失敗: {e}')

    now_ms = int(time.time() * 1000)
    candles = inputs['candles']
    hour = bias.tw_hour(now_ms)
    sess_code, sess_label = bias.day_session(hour)
    h4 = bias.hour_in_4h(hour)

    biases = {}
    for tf in ('1d', '6h', '4h', '1h'):
        c = c6h if tf == '6h' else candles.get(tf)
        biases[tf] = bias.bias_direction(c) if c and len(c) >= 2 else None

    # 斐波那契 0.5：昨天日 K（台灣早上 8 點開盤那根，已收盤）的 (高＋低) ÷ 2，跟 3+1 指標的 FIB 0.5 一樣
    fib = None
    c1d = candles.get('1d')
    if c1d:
        day_open = now_ms // 86_400_000 * 86_400_000
        prev = [c for c in c1d if c[0] < day_open]
        if prev:
            hi, lo = prev[-1][2], prev[-1][3]
            level = (hi + lo) / 2
            price = ticker.get('price')
            fib = {'level': level, 'high': hi, 'low': lo,
                   'side': None if price is None else ('above' if price > level else 'below' if price < level else 'at'),
                   'dist_pct': None if price is None or not level else (price - level) / level * 100}

    flip = xuan_scoring.flip_for(symbol)
    score_long = xuan_scoring.score(inputs, 'long', now_ms, flip_daily=flip)
    score_short = xuan_scoring.score(inputs, 'short', now_ms, flip_daily=flip)
    note_of = lambda sc, key: next((i['n'] for i in sc['detail'] if i['k'] == key), '無資料')

    result = {
        'ok': True,
        'symbol': symbol,
        'base': stocks.display(symbol),
        'tv_symbol': database.symbol_to_tradingview(symbol),
        'price': ticker['price'],
        'change_24h': ticker['change_24h'],
        'bias': {tf: {'dir': d, 'text': _DIR_WORD[d]} for tf, d in biases.items()},
        'structure': {'15m': _struct_view(candles.get('15m')), '5m': _struct_view(candles.get('5m'))},
        'session': {'code': sess_code, 'label': sess_label, 'hour_in_4h': h4,
                    'good_4h': h4 == 3, 'tw_hour': hour},
        'pending': {'long': xuan_scoring.bias_progress(candles, 'long', now_ms)[1],
                    'short': xuan_scoring.bias_progress(candles, 'short', now_ms)[1]},
        'sweep': {'long': note_of(score_long, 'liq_4h'), 'short': note_of(score_short, 'liq_4h')},
        'score_long': score_long,
        'score_short': score_short,
        'open_signal': database.get_open_signal_for_symbol(symbol),
        'lights': lights,
        'fib': fib,
        'market': {'funding_rate': market.get('funding_rate'), 'open_interest': market.get('open_interest')},
        'okx': okx,
        'data_sop': sop,
        'sop2': sop2v,
        'incomplete': inputs['incomplete'],
        'cached': False,
        'ts': now_ms,
    }
    result['took_ms'] = int((time.time() - t0) * 1000)
    logger.info(f'[查幣] {symbol} 完成，耗時 {result["took_ms"]} ms')

    incomplete = result['incomplete'] or not lights or any(v is None for v in lights.values())
    result['incomplete'] = incomplete
    if incomplete:      # 有資料沒抓到：不放快取，下一次按查詢就會重抓
        return result
    with _cache_lock:
        _cache[base] = (time.time(), result)
        if len(_cache) > 200:
            oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[:50]
            for k, _ in oldest:
                _cache.pop(k, None)
    return result
