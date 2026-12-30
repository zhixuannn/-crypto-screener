"""
盤面紀錄：訊號出現時把「當下的盤面」存起來，之後在網站點開那筆訊號就看得到。

存的東西（放在 signals.snapshot，JSON）：
  before : 訊號那根（含）往前 60 根 K 棒   [[時間, 開, 高, 低, 收], ...]
  after  : 單子結束時補存：訊號之後到出場的 K 棒（最多 150 根）
  data   : 當下數據 — 價格、24h 漲跌%、24h 成交額(USDT)、資金費率、持倉量 OI(USDT)、標記價格
           （多空比 BingX 沒有提供，所以沒有）
都在背景抓，抓不到就留空，不會影響訊號本身。
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import bias
import database
import exchange_client

logger = logging.getLogger(__name__)

BINGX = 'https://open-api.bingx.com'
BEFORE_BARS = 60
AFTER_MAX_BARS = 150
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='snapshot')

TF_MS = {'1m': 60_000, '3m': 180_000, '5m': 300_000, '15m': 900_000, '30m': 1_800_000,
         '1h': 3_600_000, '2h': 7_200_000, '4h': 14_400_000, '1d': 86_400_000}


def _bingx_symbol(symbol: str) -> str:
    # 'BTC/USDT:USDT' -> 'BTC-USDT'
    base, rest = symbol.split('/', 1)
    quote = rest.split(':')[0]
    return f'{base}-{quote}'


def _get(path, sym):
    r = requests.get(BINGX + path, params={'symbol': sym}, timeout=10)
    j = r.json()
    if j.get('code') != 0:
        raise RuntimeError(j.get('msg') or str(j)[:120])
    return j.get('data') or {}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def market_data(symbol: str) -> dict:
    sym = _bingx_symbol(symbol)
    out = {}
    for path, fn in (
        ('/openApi/swap/v2/quote/ticker', lambda d: {'price': _num(d.get('lastPrice')), 'change_24h': _num(d.get('priceChangePercent')),
                                                     'quote_volume_24h': _num(d.get('quoteVolume'))}),
        ('/openApi/swap/v2/quote/premiumIndex', lambda d: {'funding_rate': _num(d.get('lastFundingRate')), 'mark_price': _num(d.get('markPrice'))}),
        ('/openApi/swap/v2/quote/openInterest', lambda d: {'open_interest': _num(d.get('openInterest'))}),
    ):
        try:
            out.update(fn(_get(path, sym)))
        except Exception as e:
            logger.info(f'[盤面] {symbol} {path.rsplit("/", 1)[-1]} 抓不到: {e}')
    return out


def _candles(symbol: str, tf: str, since_ms: int, until_ms: int, limit: int) -> list:
    ex = exchange_client.get_exchange()
    raw = ex.fetch_ohlcv(symbol, timeframe=tf, since=since_ms, limit=limit) or []
    return [[int(c[0]), c[1], c[2], c[3], c[4]] for c in raw if since_ms <= c[0] <= until_ms]


LIGHT_MS = {'15m': 900_000, '30m': 1_800_000, '1h': 3_600_000, '4h': 14_400_000, '1d': 86_400_000}


def compute_lights(symbol: str, ref_ms: int, tfs=None) -> dict:
    """
    偏見紅綠燈（跟 TradingView 指標同一套）：每個時區用自己「已收盤」的最後兩根 K 棒判斷
    1 = 多（綠燈）、-1 = 空（紅燈）。K1 是十字線判斷不出來時，往前找上一次的燈號（沿用）。
    ref_ms = 訊號那根 K 棒收盤的時間；抓不到資料的時區記 None。日線用 UTC 0 點 = 台灣早上 8 點開盤。
    """
    ex = exchange_client.get_exchange()
    out = {}
    for tf, ms in LIGHT_MS.items():
        if tfs and tf not in tfs:
            continue
        try:
            raw = exchange_client.fetch_ohlcv_retry(ex, symbol, tf, 40) or []
            closed = [c for c in raw if c[0] + ms <= ref_ms]
            d = None
            for j in range(len(closed), 1, -1):
                d = bias.bias_direction(closed[:j])
                if d:
                    break
            out[tf] = 1 if d == 'long' else -1 if d == 'short' else 0
        except Exception as e:
            logger.info(f'[紅綠燈] {symbol} {tf} 抓不到: {e}')
            out[tf] = None
    return out


def _capture_entry(signal_id: int, symbol: str, tf: str, candle_time: int,
                   lights=True, data=True, late_min=0, repaired=False):
    step0 = TF_MS.get(tf, 300_000)
    if lights:
        try:
            database.set_lights(signal_id, compute_lights(symbol, candle_time + step0))
        except Exception as e:
            logger.warning(f'[紅綠燈] {symbol} 紀錄失敗: {e}')
    if data:
        try:   # 數據 SOP 分析（照講義，幣安 15 分鐘，抓不到改 OKX）；每個策略都記，美股／指數沒有合約數據就不記
            import data_sop
            import stocks
            is_stock = stocks.is_stock(symbol)
            a = None if is_stock else data_sop.analyze(symbol.split('/')[0])
            if not isinstance(a, dict):
                a = {'ok': False, 'error': '美股／指數沒有合約數據'} if is_stock else {'ok': False, 'error': '抓不到'}
            if late_min:
                a['late_min'] = late_min      # 補抓的：比訊號晚幾分鐘才抓到
            try:   # 新版數據 SOP（1 分 K 聚合 CVD／OI、超級趨勢、訂單簿、資金費率）：1 分 K 要等收盤後約 1 分鐘才抓得到
                import sop2
                wait = candle_time + TF_MS.get(tf, 300_000) + 70_000 - int(time.time() * 1000)
                if 0 < wait < 120_000:
                    time.sleep(wait / 1000)
                a['v2'] = sop2.collect(symbol, candle_time, tf, funding=a.get('funding') if a.get('ok') else None,
                                       live=late_min <= 5)
            except Exception as e:
                logger.warning(f'[數據新版] {symbol} 紀錄失敗: {e}')
            database.set_data_sop(signal_id, a)
        except Exception as e:
            logger.warning(f'[數據分析] {symbol} 紀錄失敗: {e}')
    try:   # 手機推播：設定「看含數據分數」的人，等數據抓完才發（分數才算得出來）
        row = None if repaired else database.get_signal(signal_id)
        if row and (row.get('strategy') or 'xuan') == 'xuan':
            import push
            mx = database.mix_for_row(row)
            sc = mx['total'] if mx else None
            base = __import__('stocks').display(symbol)
            side = '做多' if row['direction'] == 'long' else '做空'
            label = f'XUAN 3+1 · {tf}'
            push.notify('new', 'xuan', tf, row.get('total_score'),
                        f'{label}｜{base} {side}' + (f'（含數據 {sc} 分）' if sc is not None else ''),
                        f'進場 {row["entry_price"]:.6g}　止損 {row["sl_price"]:.6g}　止盈 {row["tp_price"]:.6g}',
                        score_mix=sc, phase='mix')
    except Exception as e:
        logger.warning(f'[推播] 含數據分數通知失敗: {e}')
    snap = {'tf': tf, 'taken_at': int(time.time() * 1000)}
    step = TF_MS.get(tf, 300_000)
    try:
        snap['before'] = _candles(symbol, tf, candle_time - (BEFORE_BARS - 1) * step, candle_time, BEFORE_BARS + 5)
    except Exception as e:
        logger.warning(f'[盤面] {symbol} {tf} K 線抓不到: {e}')
    snap['data'] = market_data(symbol)
    if repaired:
        snap['repaired'] = True
        if late_min:
            snap['late_min'] = late_min
    database.set_snapshot(signal_id, snap)


def _capture_exit(signal_id: int, symbol: str, tf: str, candle_time: int, closed_at: int):
    step = TF_MS.get(tf, 300_000)
    try:
        after = _candles(symbol, tf, candle_time + step, closed_at, AFTER_MAX_BARS)
    except Exception as e:
        logger.warning(f'[盤面] {symbol} {tf} 出場 K 線抓不到: {e}')
        return
    database.set_snapshot(signal_id, {'after': after, 'closed_at': closed_at})


def capture_entry(signal_id, symbol, tf, candle_time):
    if signal_id:
        _pool.submit(_safe, _capture_entry, signal_id, symbol, tf or '5m', candle_time)


def capture_exit(signal_id, symbol, tf, candle_time, closed_at):
    if signal_id:
        _pool.submit(_safe, _capture_exit, signal_id, symbol, tf or '5m', candle_time, closed_at)


# ---- 補紀錄：伺服器重開（免費方案記憶體不夠會被重開）時，排隊中的盤面紀錄會不見 → 開機後、之後每 10 分鐘補一次
REPAIR_LOOKBACK_MS = 6 * 3_600_000      # 只補 6 小時內的訊號
REPAIR_DATA_MAX_MS = 30 * 60_000        # 數據（OI／CVD…）只在訊號後 30 分鐘內補，太晚抓的不是當下的數據，寧可留空
REPAIR_MIN_AGE_MS = 3 * 60_000          # 剛出 3 分鐘內的不碰（正常流程還在跑）
_repair_tried = {}


def repair_missing():
    now = int(time.time() * 1000)
    try:
        rows = database.signals_missing_snapshot(now - REPAIR_LOOKBACK_MS, now - REPAIR_MIN_AGE_MS)
    except Exception as e:
        logger.warning(f'[盤面補紀錄] 查詢失敗: {e}')
        return 0
    n = 0
    for r in rows:
        sid = r['id']
        if _repair_tried.get(sid, 0) >= 2:   # 補過兩次還是不行就算了
            continue
        _repair_tried[sid] = _repair_tried.get(sid, 0) + 1
        late = now - int(r.get('detected_at') or now)
        need_data = not r.get('data_sop') and late <= REPAIR_DATA_MAX_MS
        logger.info(f'[盤面補紀錄] #{sid} {r["symbol"]}（晚了 {late // 60000} 分鐘，數據{"要補" if need_data else "不補"}）')
        _pool.submit(_safe, _capture_entry, sid, r['symbol'], r.get('timeframe') or '5m', r['candle_time'],
                     not r.get('lights'), need_data, max(1, late // 60000), True)
        n += 1
    return n


def repair_loop(first_delay=90, every=600):
    time.sleep(first_delay)
    while True:
        try:
            repair_missing()
        except Exception as e:
            logger.warning(f'[盤面補紀錄] 失敗: {e}')
        time.sleep(every)


def _safe(fn, *args):
    try:
        fn(*args)
    except Exception as e:
        logger.warning(f'[盤面] 紀錄失敗: {e}')
