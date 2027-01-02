"""
XUAN 3+1 BingX 訊號掃描網站 (狀態持久化版)
"""

import os
import memwatch   # 越早越好：限制記憶體池
import time
import datetime
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, render_template, jsonify, request, send_from_directory, Response
from apscheduler.schedulers.background import BackgroundScheduler

import database
import exchange_client
import notifier
import cmc_client
import strategy
import lookup
import scoring
import xuan_scoring
import liepao_scan
import binance_data
import snapshot
import liquidity
import push
import bot
import stocks
import data_sop
import dirrule
import json
import hmac
import re

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

TIMEFRAME = os.environ.get('SCAN_TIMEFRAME', '5m')          # 主要週期（舊資料、TV 警報預設都是這個）
# 要掃的週期：預設 5m＋15m 一起掃，紀錄和績效分開算
SCAN_TIMEFRAMES = [t.strip() for t in os.environ.get('SCAN_TIMEFRAMES', f'{TIMEFRAME},15m').split(',') if t.strip()]
if TIMEFRAME not in SCAN_TIMEFRAMES:
    SCAN_TIMEFRAMES.insert(0, TIMEFRAME)
# 哪些週期要發 Telegram：15m 先測試、不發；績效好再加進來（Render 環境變數 NOTIFY_TIMEFRAMES=5m,15m）
NOTIFY_TIMEFRAMES = {t.strip() for t in os.environ.get('NOTIFY_TIMEFRAMES', TIMEFRAME).split(',') if t.strip()}
TF_MS = {'1m': 60_000, '3m': 180_000, '5m': 300_000, '15m': 900_000, '30m': 1_800_000, '1h': 3_600_000}
SCAN_INTERVAL_MINUTES = int(os.environ.get('SCAN_INTERVAL_MINUTES', '5'))
SWING_LENGTH = int(os.environ.get('SWING_LENGTH', '5'))
BOOTSTRAP_CANDLE_LIMIT = int(os.environ.get('BOOTSTRAP_CANDLE_LIMIT', '1000'))
MAX_WORKERS = int(os.environ.get('SCAN_MAX_WORKERS', '5'))
TP_RR = float(os.environ.get('TP_RR', '1.0'))
# 流動性策略：跟 3+1 掃同一批幣、同樣的週期；先只記錄不發通知（要發就在 Render 設 LIQ_NOTIFY_TIMEFRAMES=5m 之類）
LIQ_NOTIFY_TIMEFRAMES = {t.strip() for t in os.environ.get('LIQ_NOTIFY_TIMEFRAMES', '').split(',') if t.strip()}

STABLECOIN_SYMBOLS = {
    'USDT', 'USDC', 'DAI', 'BUSD', 'TUSD', 'USDD',
    'USDP', 'FDUSD', 'PYUSD', 'USDE', 'FRAX', 'GUSD'
}

# 不掃的幣：3+1 和流動性兩邊勝率都差（2026-12-04 統計後拿掉；2026-12-12 再拿掉 CC ONDO M XLM MNT PIEVERSE ALGO）。
# 要再加可在 Render 設 SCAN_EXCLUDE=AAA,BBB
EXCLUDED_SYMBOLS = {'PAXG', 'TAO', 'BCH', 'AVAX', 'TRX', 'UNI', 'CC', 'ONDO', 'M', 'XLM', 'MNT', 'PIEVERSE', 'ALGO'} | {
    t.strip().upper() for t in os.environ.get('SCAN_EXCLUDE', '').split(',') if t.strip()}
database.STATS_EXCLUDE = EXCLUDED_SYMBOLS   # 拿掉的幣，統計頁、績效分析也不算
# 一定要掃的幣（不在 CMC 名單裡也掃）。要再加可在 Render 設 SCAN_INCLUDE=AAA,BBB
INCLUDED_SYMBOLS = ['XAUT'] + [t.strip().upper() for t in os.environ.get('SCAN_INCLUDE', '').split(',') if t.strip()]

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))

app = Flask(__name__)


def time_ago_str(ms: int, now_ms: int) -> str:
    delta_sec = max(0, (now_ms - ms) / 1000)
    if delta_sec < 60:
        return '剛剛'
    minutes = int(delta_sec / 60)
    if minutes < 60:
        return f'{minutes}分鐘前'
    hours = int(minutes / 60)
    if hours < 24:
        return f'{hours}小時前'
    days = int(hours / 24)
    return f'{days}天前'


def build_bingx_symbol_map(exchange) -> dict:
    perp_symbols = exchange_client.get_perpetual_symbols(exchange)
    mapping = {}
    for s in perp_symbols:
        base = s.split('/')[0]
        mapping[base] = s
    return mapping


def get_scan_symbols() -> list:
    exchange = exchange_client.get_exchange()
    cmc_symbols = cmc_client.get_top_symbols()
    if not cmc_symbols:
        logger.warning('CMC名單目前是空的(可能API Key未設定或第一次呼叫失敗)')
        return []
    bingx_map = build_bingx_symbol_map(exchange)
    scan_list = [
        bingx_map[sym] for sym in cmc_symbols
        if sym in bingx_map and sym.upper() not in STABLECOIN_SYMBOLS and sym.upper() not in EXCLUDED_SYMBOLS
    ]
    scan_list += [bingx_map[b] for b in INCLUDED_SYMBOLS if b in bingx_map and bingx_map[b] not in scan_list]
    # 美股、美國指數（BingX 股票／指數合約，名單在 stocks.py）
    scan_list += [bingx_map[raw] for raw in stocks.STOCKS if raw in bingx_map and bingx_map[raw] not in scan_list]
    database.save_scan_symbols(scan_list, int(time.time() * 1000))
    return scan_list


# ==================== XUAN 3+1 ====================

def _state_key(symbol: str, tf: str) -> str:
    # 主要週期沿用舊的 key（幣種本身），其他週期加上 |週期，例如 'BTC/USDT:USDT|15m'
    return symbol if tf == TIMEFRAME else f'{symbol}|{tf}'


def _scan_one_symbol_stateful_impl(symbol: str, tf: str = None, force: bool = False):
    tf = tf or TIMEFRAME
    TIMEFRAME_ = tf
    try:
        key = _state_key(symbol, tf)
        state_row = database.get_symbol_state(key)
        is_new = state_row is None
        if not is_new and not force:
            # 還不可能有新的收盤 K 棒就不去問 BingX（15m 每 15 分鐘才需要抓一次，省一半以上的請求）
            step = TF_MS.get(tf)
            if step and time.time() * 1000 < state_row[1] + 2 * step + 3000:
                return symbol, [], []
        exchange = exchange_client.get_exchange()

        if is_new:
            candles = exchange_client.fetch_closed_candles(
                exchange, symbol, timeframe=TIMEFRAME_, limit=BOOTSTRAP_CANDLE_LIMIT
            )
            if len(candles) < SWING_LENGTH * 3:
                return symbol, [], []
            state = strategy.new_state(swing_len=SWING_LENGTH)
            if LEGACY_SCAN:
                state, _bootstrap_signals = strategy.advance_state(state, candles, rr=TP_RR)
            last_candle_time = candles[-1][0]
            logger.info(f'[XUAN] {symbol} {tf} 新幣種初始化完成，用了 {len(candles)} 根歷史K棒補記憶')
            result_signals = []
            new_candles = candles
        else:
            state_json, last_candle_time = state_row
            new_candles = exchange_client.fetch_new_closed_candles(
                exchange, symbol, timeframe=TIMEFRAME_, since_ms=last_candle_time
            )
            if not new_candles:
                return symbol, [], []
            last_candle_time = new_candles[-1][0]
            if LEGACY_SCAN:
                state = strategy.state_from_json(state_json)
                state, result_signals = strategy.advance_state(state, new_candles, rr=TP_RR)
                # 保險：有出訊號、或超過 1 小時沒校正 → 用最新 1000 根完整 K 線從頭重算一次，以重算的結果為準
                #（網站存著的狀態萬一跟 TradingView 跑歪了，錯的訊號會被擋掉、漏掉的會補出來）
                if result_signals or time.time() * 1000 - state.get('_rebuilt_at', 0) > REBUILD_MS:
                    state, result_signals = _rebuild_state(exchange, symbol, tf, state, new_candles, result_signals)
            else:   # 舊策略停掉了：狀態原樣留著，只記「看到哪一根 K 棒」，給下面的 3+1獵豹 抓新 K 棒用
                state = None
                result_signals = []

        database.save_symbol_state(
            key, strategy.state_to_json(state) if state is not None else state_json, last_candle_time, int(time.time() * 1000)
        )
        liq_signals = _advance_liquidity(exchange, symbol, tf, new_candles, bootstrap=is_new) if LEGACY_SCAN else []
        if tf == liepao_scan.TF:   # 網站自己跑 3+1獵豹（只統計，不發通知）
            try:
                lp = liepao_scan.advance(symbol, new_candles, lambda: new_candles if is_new else exchange_client.fetch_closed_candles(
                    exchange, symbol, timeframe=tf, limit=BOOTSTRAP_CANDLE_LIMIT))
                if lp:
                    process_lp_signals(symbol, lp)
            except Exception as e:
                logger.warning(f'[3+1獵豹 網站] {symbol} 失敗: {e}')
        return symbol, result_signals, liq_signals
    except Exception as e:
        logger.warning(f'[XUAN] 掃描 {symbol} {tf} 失敗: {e}')
        return symbol, [], []


REBUILD_MS = 3_600_000
# 舊的「3+1」「流動性」兩個網站策略已經停掉（2026/12），要再打開就在 Render 設 LEGACY_SCAN=1
LEGACY_SCAN = os.environ.get('LEGACY_SCAN', '0') == '1'


def _rebuild_state(exchange, symbol, tf, state, new_candles, signals):
    """用最新的完整 K 線重建 3+1 狀態，回傳 (新狀態, 這批新 K 棒裡的訊號)。抓不到資料就沿用原本的。"""
    try:
        candles = exchange_client.fetch_closed_candles(exchange, symbol, timeframe=tf, limit=BOOTSTRAP_CANDLE_LIMIT)
        first_new, last_new = new_candles[0][0], new_candles[-1][0]
        if len(candles) < SWING_LENGTH * 30 or candles[-1][0] < last_new or candles[0][0] >= first_new:
            return state, signals
        hist = [c for c in candles if c[0] < first_new]
        fresh = [c for c in candles if first_new <= c[0] <= last_new]
        st2 = strategy.new_state(swing_len=SWING_LENGTH)
        st2, _ = strategy.advance_state(st2, hist, rr=TP_RR)
        st2, sigs2 = strategy.advance_state(st2, fresh, rr=TP_RR)
        st2['_rebuilt_at'] = int(time.time() * 1000)
        old = {(x.candle_time, x.direction) for x in signals}
        new = {(x.candle_time, x.direction) for x in sigs2}
        if old != new:
            logger.warning(f'[XUAN 驗算] {symbol} {tf} 重算結果不同：原本 {sorted(old)} → 重算 {sorted(new)}（以重算為準）')
        return st2, sigs2
    except Exception as e:
        logger.info(f'[XUAN 驗算] {symbol} {tf} 重算失敗，沿用原本狀態: {e}')
        return state, signals


def _advance_liquidity(exchange, symbol: str, tf: str, new_candles: list, bootstrap: bool) -> list:
    """流動性策略：跟 3+1 共用同一批新 K 棒（不多打 BingX）。第一次遇到這個幣時用歷史 K 棒補記憶，不出訊號。"""
    key = f'liq|{symbol}|{tf}'
    try:
        row = database.get_symbol_state(key)
        if row is None:
            candles = new_candles if bootstrap else exchange_client.fetch_closed_candles(
                exchange, symbol, timeframe=tf, limit=BOOTSTRAP_CANDLE_LIMIT)
            if not candles:
                return []
            st, _ = liquidity.advance(liquidity.new_state(SWING_LENGTH), candles, rr=TP_RR)
            sigs = []
        else:
            st, sigs = liquidity.advance(liquidity.state_from_json(row[0]), new_candles, rr=TP_RR)
        if st.get('last_time'):
            database.save_symbol_state(key, liquidity.state_to_json(st), st['last_time'], int(time.time() * 1000))
        return sigs
    except Exception as e:
        logger.warning(f'[流動性] 掃描 {symbol} {tf} 失敗: {e}')
        return []


# ==================== 每個幣種一把鎖 (排程掃描 和 TV 警報觸發 不會同時改同一個幣種的狀態) ====================

_symbol_locks = {}
_symbol_locks_guard = threading.Lock()
_signal_lock = threading.Lock()   # 讓『檢查有沒有重複 -> 記錄訊號』不會被兩個執行緒同時搶先


def _lock_for(key: str):
    with _symbol_locks_guard:
        if key not in _symbol_locks:
            _symbol_locks[key] = threading.Lock()
        return _symbol_locks[key]


def scan_one_symbol_stateful(symbol: str, tf: str = None, force: bool = False):
    tf = tf or TIMEFRAME
    with _lock_for(_state_key(symbol, tf)):
        return _scan_one_symbol_stateful_impl(symbol, tf, force)


def _px(v) -> str:
    try:
        return f'{float(v):.6g}'
    except (TypeError, ValueError):
        return '-'


def _push_new(strategy, symbol, signal, timeframe, score=None):
    """手機推播：新訊號。"""
    try:
        base = stocks.display(symbol)
        side = '做多' if signal.direction == 'long' else '做空'
        sc = (score or {}).get('total') if isinstance(score, dict) else None
        title = f'{tf_label(timeframe, strategy)}｜{base} {side}' + (f'（{sc} 分）' if sc is not None else '')
        body = f'進場 {_px(signal.entry_price)}　止損 {_px(signal.sl_price)}　止盈 {_px(signal.tp_price)}'
        push.notify('new', strategy, timeframe, sc, title, body, phase='orig' if strategy == 'xuan' else None)
    except Exception as e:
        logger.warning(f'[推播] 新訊號通知失敗: {e}')


def tf_label(tf, strategy: str = 'xuan') -> str:
    name = {'liq': '流動性', 'ict': '3+1', 'lict': '獵豹', 'w31': '3+1（全）', 'wlp': '獵豹（全）'}.get(strategy, 'XUAN 3+1')
    return f'{name} · {tf or TIMEFRAME}'


# ==================== 未平倉檢查 ====================

def check_open_signal(row: dict):
    symbol = row['symbol']
    tf = row.get('timeframe') or TIMEFRAME
    strategy_label = tf_label(tf, row.get('strategy') or 'xuan')
    try:
        exchange = exchange_client.get_exchange()
        candles = exchange_client.fetch_closed_candles(exchange, symbol, timeframe=TIMEFRAME, limit=2)
        if not candles:
            return
        last_high, last_low = candles[-1][2], candles[-1][3]

        direction = row['direction']
        sl = row['sl_price']
        tp = row['tp_price']

        # 進場後最大有利／不利幅度（以 R 計，1R＝進場到止損的距離），只算訊號之後的 K 棒
        try:
            risk = abs(row['entry_price'] - sl)
            if risk > 0 and candles[-1][0] >= row['candle_time'] + snapshot.TF_MS.get(tf, 300_000):
                fav = (last_high - row['entry_price']) if direction == 'long' else (row['entry_price'] - last_low)
                adv = (row['entry_price'] - last_low) if direction == 'long' else (last_high - row['entry_price'])
                mfe = max(row.get('mfe_r') or 0.0, round(fav / risk, 3))
                mae = max(row.get('mae_r') or 0.0, round(min(adv / risk, 1.0), 3))
                if mfe != (row.get('mfe_r') or 0.0) or mae != (row.get('mae_r') or 0.0):
                    database.update_excursion(row['id'], mfe, mae)
        except Exception as e:
            logger.debug(f'[最大幅度] {symbol} 更新失敗: {e}')

        hit_sl = hit_tp = False
        if direction == 'long':
            if last_low <= sl:
                hit_sl = True
            elif tp is not None and last_high >= tp:
                hit_tp = True
        else:
            if last_high >= sl:
                hit_sl = True
            elif tp is not None and last_low <= tp:
                hit_tp = True

        if hit_sl or hit_tp:
            status = 'tp_hit' if hit_tp else 'sl_hit'
            exit_price = tp if hit_tp else sl
            closed_at = int(time.time() * 1000)
            database.close_signal(row['id'], status, closed_at)
            try:   # 手機推播：止盈／止損
                base = stocks.display(symbol)
                side = '做多' if direction == 'long' else '做空'
                result = '已止盈 ✅ +1R' if hit_tp else '已止損 ❌ −1R'
                mx = database.mix_for_row(row)
                push.notify('close', row.get('strategy') or 'xuan', tf, row.get('total_score'),
                            f'{strategy_label}｜{base} {side} {result}',
                            f'進場 {_px(row["entry_price"])} → 出場 {_px(exit_price)}',
                            score_mix=mx['total'] if mx else None)
            except Exception as e:
                logger.warning(f'[推播] 結單通知失敗: {e}')
            snapshot.capture_exit(row['id'], symbol, tf, row['candle_time'], closed_at)
            # Telegram 只發 TradingView 傳來的訊號；網站自己的止盈／止損結果不發（手機推播照舊）
            logger.info(f'[{strategy_label}] {symbol} {direction} 已{"止盈" if hit_tp else "止損"}')
    except Exception as e:
        logger.warning(f'檢查未平倉訊號 {symbol} 失敗: {e}')


def check_open_signals():
    open_signals = [r for r in database.get_open_signals() if (r.get('strategy') or 'xuan') in ('xuan', 'liq', 'ict', 'lict', 'w31', 'wlp')]
    if not open_signals:
        return
    logger.info(f'檢查 {len(open_signals)} 筆未平倉訊號...')
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        list(pool.map(check_open_signal, open_signals))


# ==================== XUAN 評分（結構＋時段，100 分）====================

def score_and_filter(symbol: str, direction: str, timeframe: str, candle_time: int = 0):
    """
    回傳 (通過嗎, 分數dict或None)。XUAN 100 分制 (偏見、結構、偏見未完成、4H 流動性、時段)，門檻 SCORE_MIN (預設 0 = 全過)。
    - 資料抓不到 (幣安被擋、BingX K線失敗)：直接放行，不會因為抓不到資料而把訊號全擋掉。
    - 總分低於門檻：不通過 (不發 Telegram、不記錄)。
    """
    try:
        result = xuan_scoring.evaluate_xuan(symbol, direction, candle_time, timeframe)
        if result.get('incomplete'):
            logger.warning(f'[評分] {symbol} 部分資料抓不到，訊號放行 (目前總分 {result["total"]})')
            return True, result
    except Exception as e:
        logger.warning(f'[評分] {symbol} 計分發生錯誤，訊號放行且不計分: {e}')
        return True, None

    threshold = scoring.SCORE_MIN
    if result['total'] < threshold:
        logger.info(f'[評分] {symbol} {direction} {timeframe} 總分 {result["total"]}/{result["max"]} < 門檻 {threshold}，擋下')
        return False, result
    return True, result


def process_signals(symbol: str, signals: list, timeframe: str, source: str = 'site') -> dict:
    """
    把一個幣種新算出來的訊號：去重複 -> 打分數 -> 記錄 -> 發 Telegram。
    排程掃描和 TV 警報觸發都用這個函式，規則完全一樣。
    回傳 {'found','skipped_open','blocked'}。
    """
    strategy = 'xuan'
    counts = {'found': 0, 'skipped_open': 0, 'blocked': 0}
    for signal in signals:
        with _signal_lock:
            if database.has_open_signal(symbol, strategy=strategy, timeframe=timeframe):
                counts['skipped_open'] += 1
                continue
            if database.signal_already_recorded(symbol, signal.direction, signal.candle_time, strategy=strategy, timeframe=timeframe):
                continue
            passed, score = score_and_filter(symbol, signal.direction, timeframe, candle_time=signal.candle_time)
            if not passed:
                counts['blocked'] += 1
                continue
            signal_id = database.record_signal(
                symbol, signal.direction, signal.entry_price, signal.sl_price, signal.tp_price,
                signal.candle_time, int(time.time() * 1000), strategy=strategy, timeframe=timeframe,
                score=score, source=source,
                retest=getattr(signal, 'retest', None), wait_bars=getattr(signal, 'wait_bars', None)
            )
        snapshot.capture_entry(signal_id, symbol, timeframe, signal.candle_time)
        counts['found'] += 1
        _push_new('xuan', symbol, signal, timeframe, score)
        # 自動下單改成只用 TradingView「3+1獵豹」指標的訊號（handle_ict_alert），網站自己掃到的不送
        score_text = (str(score['total']) + '/' + str(score['max'])) if score else '無'
        logger.info(f'[{tf_label(timeframe)}] 新訊號({source}): {symbol} {signal.direction} @ {signal.entry_price} 分數={score_text}')
        if timeframe not in NOTIFY_TIMEFRAMES:
            continue   # 測試中的週期（例如 15m）：只記錄、算績效，不發通知也不進交易日誌
        try:   # 交易日誌的紙上驗證：當作有下單，之後自動用 K 線結算
            import journal.paper as _paper
            _paper.record_signal(symbol, signal.direction, signal.entry_price, signal.sl_price, signal.tp_price,
                                 signal.candle_time, timeframe, origin=('tv' if source == 'tv' else 'site'), score=score)
        except Exception as e:
            logger.warning(f'[紙上] 記錄失敗: {e}')
        # Telegram 只發 TradingView 傳來的訊號：網站自己掃到的 3+1 不發 Telegram，也不送自動下單
    return counts


def _daily_bias(symbol: str, ref_ms: int):
    """日偏見（跟紅綠燈的 D 同一套），回傳 'long' / 'short' / None。"""
    v = snapshot.compute_lights(symbol, ref_ms, tfs=('1d',)).get('1d')
    return 'long' if v == 1 else 'short' if v == -1 else None


def process_liq_signals(symbol: str, signals: list, timeframe: str) -> dict:
    """
    流動性訊號：日偏見順勢才記錄（逆勢的丟掉）-> 記錄 -> 盤面／紅綠燈。
    沒有分數、同一隻幣可以同時有好幾筆（照流動性策略的設定，不限同時單數）。
    """
    counts = {'found': 0, 'against_bias': 0}
    step = TF_MS.get(timeframe, 300_000)
    for signal in signals:
        if database.signal_already_recorded(symbol, signal.direction, signal.candle_time, strategy='liq', timeframe=timeframe):
            continue
        try:
            bias_dir = _daily_bias(symbol, signal.candle_time + step)
        except Exception as e:
            logger.warning(f'[流動性] {symbol} 日偏見抓不到，這筆不記: {e}')
            continue
        if bias_dir != signal.direction:
            counts['against_bias'] += 1
            continue
        with _signal_lock:
            signal_id = database.record_signal(
                symbol, signal.direction, signal.entry_price, signal.sl_price, signal.tp_price,
                signal.candle_time, int(time.time() * 1000), strategy='liq', timeframe=timeframe, source='site')
        if not signal_id:
            continue
        snapshot.capture_entry(signal_id, symbol, timeframe, signal.candle_time)
        counts['found'] += 1
        _push_new('liq', symbol, signal, timeframe)
        logger.info(f'[{tf_label(timeframe, "liq")}] 新訊號: {symbol} {signal.direction} @ {signal.entry_price} SL {signal.sl_price}')
        # 網站自己掃到的流動性訊號不發 Telegram（Telegram 只發 TradingView 傳來的訊號）
    return counts


def process_lp_signals(symbol: str, signals: list) -> int:
    """
    網站自己跑的 3+1獵豹：記成紙上單（3+1→'w31'、獵豹→'wlp'），打技術分數，只統計勝率。
    不發 Telegram、不送自動下單；手機推播照設定頁「手機通知」有勾的策略發。
    """
    found = 0
    tf = liepao_scan.TF
    for s in signals:
        if database.signal_already_recorded(symbol, s.direction, s.candle_time, strategy=s.strat, timeframe=tf):
            continue
        score = None
        try:
            score = xuan_scoring.evaluate_xuan(symbol, s.direction, s.candle_time, tf)
        except Exception as e:
            logger.warning(f'[3+1獵豹 網站] {symbol} 技術評分失敗: {e}')
        with _signal_lock:
            signal_id = database.record_signal(symbol, s.direction, s.entry_price, s.sl_price, s.tp_price, s.candle_time,
                                               int(time.time() * 1000), strategy=s.strat, timeframe=tf, score=score, source='site')
        if not signal_id:
            continue
        found += 1
        try:
            snapshot.capture_entry(signal_id, symbol, tf, s.candle_time)
        except Exception as e:
            logger.warning(f'[3+1獵豹 網站] {symbol} 盤面紀錄失敗: {e}')
        logger.info(f'[{tf_label(tf, s.strat)}] 新訊號: {symbol} {s.direction} @ {s.entry_price} SL {s.sl_price}')
        _push_new(s.strat, symbol, s, tf, score)
    return found


# ==================== 主掃描流程 ====================

def scan_market():
    start_time = time.time()
    logger.info('開始掃描市場...')

    check_open_signals()
    t_check = time.time() - start_time

    try:
        symbols = get_scan_symbols()
    except Exception as e:
        logger.error(f'取得幣種清單失敗: {e}')
        return

    if not symbols:
        logger.warning('這次掃描沒有可用的幣種清單，跳過本輪')
        return

    logger.info(f'共 {len(symbols)} 個幣種 (CMC前{cmc_client.TOP_N}大 ∩ BingX永續，已排除穩定幣)，週期 {"＋".join(SCAN_TIMEFRAMES)}，開始逐一掃描 (併發數: {MAX_WORKERS})')

    found_count = 0
    skipped_already_open = 0
    blocked_by_score = 0
    liq_found = 0

    t_scan0 = time.time()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        tfs = SCAN_TIMEFRAMES if LEGACY_SCAN else [liepao_scan.TF]   # 舊策略停掉後只剩 3+1獵豹（5 分鐘）要掃
        futures = {pool.submit(scan_one_symbol_stateful, s, tf): tf for s in symbols for tf in tfs}
        for future in as_completed(futures):
            symbol, signals, liq_signals = future.result()
            c = process_signals(symbol, signals, futures[future])
            if liq_signals:
                lc = process_liq_signals(symbol, liq_signals, futures[future])
                liq_found += lc['found']
            found_count += c['found']
            skipped_already_open += c['skipped_open']
            blocked_by_score += c['blocked']

    elapsed = time.time() - start_time
    logger.info(f'掃描完成，總耗時 {elapsed:.1f} 秒 (檢查未平倉 {t_check:.1f} 秒＋掃描幣種 {time.time() - t_scan0:.1f} 秒)，'
                f'共 {found_count} 個新訊號，{skipped_already_open} 個因已有未平倉訊號被跳過，'
                f'{blocked_by_score} 個因分數低於門檻被擋下 (門檻 {scoring.SCORE_MIN})；流動性新訊號 {liq_found} 個')


# ==================== 資料整理 (給前端用) ====================

DAY_MS = 24 * 3600 * 1000


def resolve_time_range(args):
    range_param = args.get('range', 'today')
    now = datetime.datetime.now(tz=TW_TZ)
    now_ms = int(now.timestamp() * 1000)

    # 一天＝台灣早上 08:00 到隔天 08:00（剛好是 UTC 的一天）
    if range_param == 'today':
        return now_ms - now_ms % DAY_MS, now_ms
    if range_param == '7d':
        return now_ms - 7 * 24 * 3600 * 1000, now_ms
    if range_param == '30d':
        return now_ms - 30 * 24 * 3600 * 1000, now_ms
    if range_param == 'custom':
        start_str = args.get('start')
        end_str = args.get('end')
        start_ms = end_ms = None
        if start_str:
            start_dt = datetime.datetime.strptime(start_str, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
            start_ms = int(start_dt.timestamp() * 1000)
        if end_str:
            end_dt = datetime.datetime.strptime(end_str, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
            end_ms = int(end_dt.timestamp() * 1000) + DAY_MS - 1
        return start_ms, end_ms
    return None, None


def _prepare_signals(signals, now_ms):
    for s in signals:
        dt = datetime.datetime.fromtimestamp(s['candle_time'] / 1000, tz=datetime.timezone.utc)
        dt_local = dt.astimezone()
        s['time_str'] = dt_local.strftime('%Y-%m-%d %H:%M')
        s['ago_str'] = time_ago_str(s['detected_at'], now_ms)
        s['base_symbol'] = stocks.display(s['symbol'])
        raw_detail = s.get('score_detail')
        try:
            s['score_detail'] = json.loads(raw_detail) if raw_detail else []
        except Exception:
            s['score_detail'] = []
        s['score_max'] = s.get('score_max') or 40
        try:
            s['lights'] = json.loads(s['lights']) if s.get('lights') else None
        except Exception:
            s['lights'] = None
        try:
            s['data_brief'] = json.loads(s['data_brief']) if s.get('data_brief') else None
        except Exception:
            s['data_brief'] = None
        # 分數含數據（測試）
        try:
            b = s['data_brief']
            ok = bool(b and not b.get('na') and 'v' in b)
            votes = [{'k': v[0], 'name': v[1], 'pts': v[2], 'st': v[3], 'why': v[4]} for v in (b.get('v') or [])] if ok else []
            s['mix'] = data_sop.mix_score(s.get('total_score'), s.get('score_max'), s['score_detail'], votes, s['direction'], ok,
                                          b.get('fl') if ok else None, v2=(b or {}).get('v2'), stock=stocks.is_stock(s.get('symbol') or ''))
        except Exception:
            s['mix'] = None
    return signals


PRICE_TTL = 30
_price_cache = {}                 # symbol -> (抓取時間, 價格)
_price_lock = threading.Lock()


def _get_prices_cached(symbols):
    """即時價格：30 秒內抓過的直接用快取，只去抓缺的 (大幅減少對 BingX 的請求)。"""
    now = time.time()
    result, missing = {}, []
    with _price_lock:
        for s in symbols:
            hit = _price_cache.get(s)
            if hit and now - hit[0] < PRICE_TTL:
                result[s] = hit[1]
            else:
                missing.append(s)
    if missing:
        try:
            fresh = exchange_client.get_last_prices(exchange_client.get_exchange(), missing)
        except Exception as e:
            logger.warning(f'抓取即時價格失敗: {e}')
            fresh = {}
        with _price_lock:
            for s, p in fresh.items():
                _price_cache[s] = (now, p)
        result.update(fresh)
    return result


def _attach_live_pct(open_signals):
    if not open_signals:
        return
    last_prices = _get_prices_cached(list({s['symbol'] for s in open_signals}))
    for s in open_signals:
        last_price = last_prices.get(s['symbol'])
        if last_price is not None:
            entry = s['entry_price']
            if s['direction'] == 'long':
                s['live_pct'] = (last_price - entry) / entry * 100
            else:
                s['live_pct'] = (entry - last_price) / entry * 100
        else:
            s['live_pct'] = None


STATS_TTL = 30
_stats_cache = {}                 # (start, end) -> (時間, overall, per_symbol)
_stats_lock = threading.Lock()


def _get_stats_cached(start_ms, end_ms, tf=None, strat='xuan'):
    """統計：同樣的時間範圍 30 秒內不重算。起訖時間取到『分鐘』，這樣『今天』這種範圍才會命中快取。"""
    key = (None if start_ms is None else start_ms // 60000, None if end_ms is None else end_ms // 60000, tf, strat)
    now = time.time()
    with _stats_lock:
        hit = _stats_cache.get(key)
        if hit and now - hit[0] < STATS_TTL:
            return hit[1], hit[2]
    overall, per_symbol = database.get_stats(start_ms, end_ms, strategy=strat, timeframe=tf)
    with _stats_lock:
        _stats_cache[key] = (now, overall, per_symbol)
        if len(_stats_cache) > 50:
            for k in sorted(_stats_cache, key=lambda k: _stats_cache[k][0])[:25]:
                _stats_cache.pop(k, None)
    return overall, per_symbol


def build_dashboard_data(start_ms=None, end_ms=None, tf=None, strat='xuan') -> dict:
    """strat：'xuan'（3+1）或 'liq'（流動性）。回傳的欄位名稱沿用 xuan_*，內容是選到的策略。"""
    t0 = time.time()
    now_ms = int(t0 * 1000)
    timing = {}

    xuan_signals = _prepare_signals(database.get_recent_signals(limit=200, strategy=strat), now_ms)
    xuan_open = [s for s in xuan_signals if s['status'] == 'open']
    xuan_closed = [s for s in xuan_signals if s['status'] != 'open']
    timing['signals'] = int((time.time() - t0) * 1000)

    t1 = time.time()
    _attach_live_pct(xuan_open)
    timing['prices'] = int((time.time() - t1) * 1000)

    scan_symbols_raw, symbols_updated_at = database.get_scan_symbols_cached()
    scan_symbols = [stocks.display(s) for s in scan_symbols_raw]
    tv_symbol_map = {stocks.display(s): database.symbol_to_tradingview(s) for s in scan_symbols_raw}
    symbols_updated_str = None
    if symbols_updated_at:
        dt = datetime.datetime.fromtimestamp(symbols_updated_at / 1000, tz=datetime.timezone.utc)
        symbols_updated_str = dt.astimezone().strftime('%Y-%m-%d %H:%M')

    t2 = time.time()
    xuan_overall, xuan_per_symbol = _get_stats_cached(start_ms, end_ms, tf, strat)
    timing['stats'] = int((time.time() - t2) * 1000)
    timing['total'] = int((time.time() - t0) * 1000)
    logger.info(f'[載入速度] /api/data 共 {timing["total"]} ms (訊號 {timing["signals"]}／即時價 {timing["prices"]}／統計 {timing["stats"]})')

    return {
        'xuan_open_signals': xuan_open,
        'xuan_closed_signals': xuan_closed,
        'scan_symbols': scan_symbols,
        'tv_symbol_map': tv_symbol_map,
        'symbols_count': len(scan_symbols),
        'symbols_updated_str': symbols_updated_str,
        'xuan_overall_stats': xuan_overall,
        'xuan_per_symbol_stats': xuan_per_symbol,
        'timeframe': TIMEFRAME,
        'timeframes': SCAN_TIMEFRAMES,
        'notify_timeframes': sorted(NOTIFY_TIMEFRAMES),
        'stats_tf': tf or 'all',
        'strategy': strat,
        'timing_ms': timing,
    }


# ==================== TV 警報 (Webhook) ====================

TV_WEBHOOK_SECRET = os.environ.get('TV_WEBHOOK_SECRET', '')
_tv_pool = ThreadPoolExecutor(max_workers=4)

TV_INTERVAL_MAP = {
    '1': '1m', '3': '3m', '5': '5m', '15': '15m', '30': '30m',
    '60': '1h', '120': '2h', '240': '4h', '1D': '1d', 'D': '1d',
}


def normalize_tv_symbol(raw: str):
    """'BINGX:BTCUSDT.P' / 'BTCUSDT.P' / 'BTCUSDT' -> 'BTC/USDT:USDT'；看不懂回傳 None。"""
    if not raw:
        return None
    t = str(raw).upper().split(':')[-1]
    t = re.sub(r'\.P$', '', t)
    t = re.sub(r'(USDT|USDC|USD)$', '', t)
    t = re.sub(r'[^A-Z0-9]', '', t)
    return f'{t}/USDT:USDT' if t else None


def normalize_tv_timeframe(raw: str):
    r = str(raw or '').strip()
    if r in TV_INTERVAL_MAP:
        return TV_INTERVAL_MAP[r]
    if r.lower() in ('1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '1d'):
        return r.lower()
    return None


def handle_tv_alert(alert_id: int, symbol: str, timeframe: str, direction: str):
    """
    TV 警報來了：立刻對這個幣種跑一次掃描 (用網站自己的演算法算出進場/止損/止盈)，
    有訊號就記錄+打分+發 Telegram；已經有就只標記『TV ✓』。
    BingX 的K線偶爾會晚幾秒才出現，所以最多重試 3 次。
    """
    note = ''
    matched = False
    try:
        for attempt in range(3):
            _, signals, liq_signals = scan_one_symbol_stateful(symbol, timeframe, force=True)
            process_signals(symbol, signals, timeframe, source='tv')
            if liq_signals:
                process_liq_signals(symbol, liq_signals, timeframe)
            n = database.mark_tv_confirmed(symbol, 'xuan', timeframe, direction,
                                            since_ms=int(time.time() * 1000) - 20 * 60 * 1000)
            if n:
                matched = True
                break
            time.sleep(20)
        if not matched:
            note = '網站沒算出同方向訊號 (可能被分數門檻擋下，或演算法判斷不同)'
            logger.warning(f'[TV警報] {symbol} {timeframe} {direction}: {note}')
    except Exception as e:
        note = f'處理失敗: {e}'
        logger.warning(f'[TV警報] 處理 {symbol} 失敗: {e}')
    database.update_tv_alert(alert_id, matched, note)


@app.route('/webhook/tv', methods=['POST'])
def webhook_tv():
    """
    TradingView 警報訊息範例 (JSON)：
    {"secret":"你的密碼","symbol":"{{ticker}}","tf":"{{interval}}","dir":"long"}
    """
    if not TV_WEBHOOK_SECRET:
        return jsonify({'ok': False, 'error': 'server secret not configured'}), 503
    data = request.get_json(force=True, silent=True) or {}
    given = str(data.get('secret', ''))
    if not hmac.compare_digest(given.encode(), TV_WEBHOOK_SECRET.encode()):
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401

    symbol = normalize_tv_symbol(data.get('symbol'))
    timeframe = normalize_tv_timeframe(data.get('tf'))
    direction = str(data.get('dir', '')).lower()
    direction = {'buy': 'long', 'sell': 'short'}.get(direction, direction)

    if not symbol or not timeframe or direction not in ('long', 'short'):
        return jsonify({'ok': False, 'error': 'bad payload'}), 400
    if timeframe not in SCAN_TIMEFRAMES:
        return jsonify({'ok': False, 'error': f'only {",".join(SCAN_TIMEFRAMES)} are scanned'}), 400

    scan_list, _ = database.get_scan_symbols_cached()
    alert_id = database.record_tv_alert(symbol, 'xuan', timeframe, direction, int(time.time() * 1000))
    if symbol not in scan_list:
        database.update_tv_alert(alert_id, False, '這個幣不在網站的掃描名單 (CMC前150 ∩ BingX)，已忽略')
        return jsonify({'ok': True, 'ignored': 'symbol not in scan list'}), 200

    _tv_pool.submit(handle_tv_alert, alert_id, symbol, timeframe, direction)
    return jsonify({'ok': True}), 200


def handle_liq_alert(symbol, timeframe, direction, entry, sl, tp1, candle_time):
    """流動性策略：TradingView 已經算好進場／停損／止盈，直接記成紙上單＋發 Telegram。"""
    try:
        import journal.paper as _paper
        added = _paper.record_liquidity(symbol, direction, entry, sl, tp1, candle_time, timeframe)
        if added and stocks.display(symbol).upper() in bot.symbol_names():   # Telegram 只發自動下單頁清單裡的商品
            msg = notifier.format_signal_message(symbol, direction, entry, sl, tp1, timeframe,
                                                 strategy_label='流動性策略', source='tv')
            notifier.send_telegram_message(msg, share=True)
    except Exception as e:
        logger.warning(f'[流動性警報] 處理 {symbol} 失敗: {e}')


@app.route('/webhook/tv-liq', methods=['POST'])
def webhook_tv_liq():
    """
    TradingView「XUAN 流動性」指標的 alert() 訊息（JSON），網址：/webhook/tv-liq?key=你的密碼
    {"strategy":"liquidity","symbol":"BINGX:BTCUSDT.P","tf":"5","dir":"long","entry":74000,"sl":73500,"tp1":74500,"time":1762900000000}
    """
    if not TV_WEBHOOK_SECRET:
        return jsonify({'ok': False, 'error': 'server secret not configured'}), 503
    data = request.get_json(force=True, silent=True) or {}
    given = str(request.args.get('key') or data.get('secret') or '')
    if not hmac.compare_digest(given.encode(), TV_WEBHOOK_SECRET.encode()):
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    symbol = normalize_tv_symbol(data.get('symbol'))
    timeframe = normalize_tv_timeframe(data.get('tf'))
    direction = str(data.get('dir', '')).lower()
    try:
        entry, sl, tp1 = float(data.get('entry')), float(data.get('sl')), float(data.get('tp1'))
        candle_time = int(float(data.get('time')))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'bad numbers'}), 400
    if not symbol or not timeframe or direction not in ('long', 'short'):
        return jsonify({'ok': False, 'error': 'bad payload'}), 400
    if (direction == 'long' and not sl < entry < tp1) or (direction == 'short' and not tp1 < entry < sl):
        return jsonify({'ok': False, 'error': 'sl/tp on wrong side'}), 400
    _tv_pool.submit(handle_liq_alert, symbol, timeframe, direction, entry, sl, tp1, candle_time)
    return jsonify({'ok': True}), 200


def _ict_ccxt_symbol(raw):
    """'BINGX:BNBUSDT.P' → 'BNB/USDT:USDT'；美股 'BINGX:SP500USDT.P' → 'NCSISP5002USD/USDT:USDT'。"""
    sym = normalize_tv_symbol(raw)
    if not sym:
        return None
    base = sym.split('/')[0]
    return f"{stocks.raw_base(base) or base}/USDT:USDT"


def handle_ict_alert(symbol, timeframe, direction, entry, sl, tps, candle_time, strat='ict'):
    """3+1 ICT：TradingView 已經算好進場／止損 → 記成「3+1 ICT」策略（統計頁可以切換看）＋發 Telegram。
    只記自動下單那 10 個商品；另外記一筆紙上單，用來比較抱到 TP1／TP2／TP3 的成績。"""
    try:
        name = stocks.display(symbol)
        if name.upper() not in bot.symbol_names():
            logger.info(f'[3+1 ICT 警報] {name} 不在自動下單頁的商品清單裡，略過')
            return
        if database.signal_already_recorded(symbol, direction, candle_time, strategy=strat, timeframe=timeframe):
            return
        ok, why = dirrule.check(name, symbol, direction)   # 方向規則（大開關跟著偏見／今日換偏見、每個商品只做多…）
        if not ok:
            dirrule.log_block(name, strat, direction, why, candle_time)
            logger.info(f'[方向規則] 擋掉 {name} {strat} {direction}：{why}')
            return
        score = None
        try:   # 技術分數（XUAN 100 分：偏見、結構、4H 流動性、時段），只看技術、不含數據
            score = xuan_scoring.evaluate_xuan(symbol, direction, candle_time, timeframe)
        except Exception as e:
            logger.warning(f'[3+1 ICT 警報] {name} 技術評分失敗: {e}')
        with _signal_lock:
            signal_id = database.record_signal(symbol, direction, entry, sl, tps[0], candle_time, int(time.time() * 1000),
                                               strategy=strat, timeframe=timeframe, score=score, source='tv')
        if not signal_id:
            return
        try:
            snapshot.capture_entry(signal_id, symbol, timeframe, candle_time)
        except Exception as e:
            logger.warning(f'[3+1 ICT 警報] {name} 盤面紀錄失敗: {e}')
        try:
            import journal.paper as _paper
            _paper.record_ict(symbol, direction, entry, sl, tps, candle_time, timeframe, origin=strat)
        except Exception as e:
            logger.warning(f'[3+1 ICT 警報] {name} 紙上單紀錄失敗: {e}')
        try:   # 自動下單：TV「3+1獵豹」的 3+1 和獵豹訊號，推播問要不要下單（止盈用 TP1）
            bot.on_signal(symbol, direction, entry, sl, tps[0], candle_time, timeframe, None, strategy=strat)
        except Exception as e:
            logger.warning(f'[自動下單] TV 訊號處理失敗: {e}')
        side = '🟢 做多' if direction == 'long' else '🔴 做空'
        risk_pct = abs(entry - sl) / entry * 100
        fmt = lambda v: f'{v:,.6g}'
        title = '獵豹' if strat == 'lict' else '3+1'
        lines = [f'{title} {side}｜{name} {timeframe}', f'進場：{fmt(entry)}', f'止損：{fmt(sl)}（{risk_pct:.2f}%）']
        lines += [f'TP{i + 1}：{fmt(tp)}' for i, tp in enumerate(tps)]
        notifier.send_telegram_message('\n'.join(lines), share=True)
        try:   # 手機推播（設定頁「手機通知」有勾這個策略的裝置）
            sc = score.get('total') if isinstance(score, dict) else None
            push.notify('new', strat, timeframe, sc, f'{tf_label(timeframe, strat)}｜{name} {side[2:]}' + (f'（{sc} 分）' if sc is not None else ''),
                        f'進場 {_px(entry)}　止損 {_px(sl)}　TP1 {_px(tps[0])}')
        except Exception as e:
            logger.warning(f'[推播] 3+1 ICT 新訊號通知失敗: {e}')
    except Exception as e:
        logger.warning(f'[3+1 ICT 警報] 處理 {symbol} 失敗: {e}')


_ICT_NUM = r'([-+]?\d[\d,]*\.?\d*(?:[eE][-+]?\d+)?)'


def _parse_ict_text(text):
    """解析指標 alert() 的文字：3+1 做多｜BINGX:BNBUSDT.P 5｜進場 612.3｜止損 605.1｜TP1 619.5｜TP2 623.1｜TP3 626.7"""
    t = str(text or '')
    m = re.search(r'(3\+1|流動性)\s*(做多|做空)\s*[｜|]\s*([^\s｜|]+)\s+([0-9A-Za-z]+)', t)
    if not m:
        return None
    num = lambda key: (lambda mm: float(mm.group(1).replace(',', '')) if mm else None)(re.search(key + r'\s*' + _ICT_NUM, t))
    tps = [num(f'TP{i}') for i in (1, 2, 3)]
    return {'strat': 'lict' if m.group(1) == '流動性' else 'ict',
            'dir': 'long' if m.group(2) == '做多' else 'short', 'symbol': m.group(3), 'tf': m.group(4),
            'entry': num('進場'), 'sl': num('止損'), 'tps': [x for x in tps if x]}


@app.route('/webhook/tv-ict', methods=['POST'])
def webhook_tv_ict():
    """
    TradingView「3+1 ICT」和「XUAN 流動性」指標的 alert() 訊息，網址：/webhook/tv-ict?key=你的密碼
    （開頭是「3+1」記成 3+1 ICT；開頭是「流動性」記成「流動性 TV」）
    訊息就是指標寫好的那行文字（建立警報時條件選「任何 alert() 函數呼叫」），例如：
    3+1 做多｜BNBUSDT.P 5｜進場 612.3｜止損 605.1
    （有寫 TP1～TP3 就用寫的；沒寫就照 1R／1.5R／2R 自己算）
    """
    if not TV_WEBHOOK_SECRET:
        return jsonify({'ok': False, 'error': 'server secret not configured'}), 503
    given = str(request.args.get('key') or '')
    if not hmac.compare_digest(given.encode(), TV_WEBHOOK_SECRET.encode()):
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    d = _parse_ict_text(request.get_data(as_text=True))
    if not d:
        return jsonify({'ok': False, 'error': 'bad message'}), 400
    symbol = _ict_ccxt_symbol(d['symbol'])
    timeframe = normalize_tv_timeframe(d['tf'])
    entry, sl, tps, direction = d['entry'], d['sl'], d['tps'], d['dir']
    if entry and sl and not tps:     # 訊息裡沒寫止盈：照指標預設 1R／1.5R／2R 自己算
        sign = 1 if direction == 'long' else -1
        tps = [entry + sign * abs(entry - sl) * rr for rr in (1.0, 1.5, 2.0)]
    if not symbol or not timeframe or not entry or not sl or not tps:
        return jsonify({'ok': False, 'error': 'bad payload'}), 400
    if (direction == 'long' and not (sl < entry < tps[0])) or (direction == 'short' and not (tps[0] < entry < sl)):
        return jsonify({'ok': False, 'error': 'sl/tp on wrong side'}), 400
    tf_ms = TF_MS.get(timeframe, 300_000)
    candle_time = int(time.time() * 1000) // tf_ms * tf_ms - tf_ms      # 警報在 K 棒收盤時響：訊號那根＝剛收盤的那根
    _tv_pool.submit(handle_ict_alert, symbol, timeframe, direction, entry, sl, tps, candle_time, d['strat'])
    return jsonify({'ok': True}), 200


@app.route('/api/tv-alerts')
def api_tv_alerts():
    """最近收到的 TV 警報，以及網站有沒有對上 (用來檢查兩邊判斷是否一致)。"""
    return jsonify(database.get_recent_tv_alerts(50))


def _journal_logged_in() -> bool:
    """這個瀏覽器有沒有登入交易日誌（跟 /journal 的登入檢查一樣）。沒登入的人看不到「交易日誌」按鈕。"""
    from flask import session
    if not session.get('journal_ok'):
        return False
    try:
        from journal import notify as _jnotify
        return int(session.get('journal_ver') or 0) == _jnotify.session_ver()
    except Exception:
        return False


@app.route('/')
def index():
    return render_template('index.html', timeframe='＋'.join(SCAN_TIMEFRAMES), show_journal=_journal_logged_in(),
                           cmc_ids=cmc_client.logo_ids())


@app.route('/api/data')
def api_data():
    start_ms, end_ms = resolve_time_range(request.args)
    tf = request.args.get('tf')
    tf = tf if tf in SCAN_TIMEFRAMES else None
    strat = request.args.get('strat') if request.args.get('strat') in ('liq', 'ict', 'lict', 'w31', 'wlp') else 'xuan'
    return jsonify(build_dashboard_data(start_ms, end_ms, tf, strat))


@app.route('/api/closed')
def api_closed():
    """首頁「已結單」：照選的日期（結單時間）抓，start／end 是毫秒，沒給就是全部（最多 500 筆）。"""
    strat = request.args.get('strat') if request.args.get('strat') in ('liq', 'ict', 'lict', 'w31', 'wlp') else 'xuan'
    def _ms(k):
        try:
            return int(request.args.get(k)) if request.args.get(k) not in (None, '') else None
        except ValueError:
            return None
    rows = database.get_closed_signals(strat, _ms('start'), _ms('end'), limit=500)
    return jsonify({'strategy': strat, 'signals': _prepare_signals(rows, int(time.time() * 1000))})


@app.route('/api/signal/<int:signal_id>/snapshot')
def api_signal_snapshot(signal_id):
    """盤面紀錄：訊號前 60 根 K 棒、出場前的 K 棒、當下數據。"""
    row = database.get_signal(signal_id)
    if not row:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    try:
        snap = json.loads(row.get('snapshot') or 'null')
    except Exception:
        snap = None
    keep = ('id', 'symbol', 'direction', 'entry_price', 'sl_price', 'tp_price', 'candle_time', 'detected_at',
            'status', 'closed_at', 'timeframe', 'total_score', 'score_max', 'score_note')
    # 盤面要用白話講 OI 在變多還是變少：從訊號當下記的數據分析拿 1 小時的 OI、價格變化
    oi_move = None
    try:
        sop = json.loads(row.get('data_sop') or 'null') or {}
        oi, pc = sop.get('oi') or {}, sop.get('price_chg') or {}
        if oi.get('chg_1h') is not None:
            oi_move = {'oi_1h': oi.get('chg_1h'), 'oi_4h': oi.get('chg_4h'), 'px_1h': pc.get('1h')}
    except Exception:
        pass
    sig = {k: row.get(k) for k in keep}
    sig['oi_move'] = oi_move
    return jsonify({'ok': True, 'signal': sig, 'snapshot': snap})


@app.route('/api/signal/<int:signal_id>/data_sop')
def api_signal_data_sop(signal_id):
    """這筆訊號當下的完整數據分析。"""
    row = database.get_signal(signal_id)
    if not row:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    try:
        a = data_sop.rescore(json.loads(row.get('data_sop') or 'null'))
    except Exception:
        a = None
    return jsonify({'ok': True, 'direction': row.get('direction'), 'analysis': a})


@app.route('/api/coin_trades')
def api_coin_trades():
    """統計頁「幣種進出場」：某個幣的每一筆（跟著策略／週期／時間範圍切換）。"""
    base = re.sub(r'[^A-Z0-9]', '', (request.args.get('symbol') or '').upper())
    if not base:
        return jsonify({'ok': False, 'error': '缺少幣種'}), 400
    start_ms, end_ms = resolve_time_range(request.args)
    tf = request.args.get('tf')
    tf = tf if tf in SCAN_TIMEFRAMES else None
    strat = request.args.get('strat') if request.args.get('strat') in ('liq', 'ict', 'lict', 'w31', 'wlp') else 'xuan'
    raw = stocks.raw_base(base) or base      # 美股：SP500 → NCSISP5002USD
    return jsonify({'ok': True, 'base': base, 'trades': database.get_symbol_trades(raw, strat, tf, start_ms, end_ms)})


_candle_cache = {}


@app.route('/api/candles')
def api_candles():
    """畫「幣種進出場」K 線圖用：?symbol=SOL&tf=5m&start=毫秒&end=毫秒（最多 400 根）。"""
    base = re.sub(r'[^A-Z0-9]', '', (request.args.get('symbol') or '').upper())
    base = stocks.raw_base(base) or base     # 美股：SP500 → NCSISP5002USD
    tf = request.args.get('tf') if request.args.get('tf') in ('5m', '15m', '1h') else '5m'
    try:
        start = int(request.args.get('start'))
        end = int(request.args.get('end'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '時間錯誤'}), 400
    step = snapshot.TF_MS.get(tf, 300_000)
    start = start // step * step
    end = min(end, int(time.time() * 1000))
    if end <= start:
        return jsonify({'ok': False, 'error': '時間錯誤'}), 400
    if (end - start) // step > 400:
        start = end - 400 * step
    key = (base, tf, start, end // 60_000)
    hit = _candle_cache.get(key)
    if hit and time.time() - hit[0] < 120:
        return jsonify(hit[1])
    try:
        ex = exchange_client.get_exchange()
        raw = ex.fetch_ohlcv(f'{base}/USDT:USDT', timeframe=tf, since=start, limit=min(1000, (end - start) // step + 2)) or []
        candles = [[int(c[0]), c[1], c[2], c[3], c[4]] for c in raw if start <= c[0] <= end]
    except Exception as e:
        logger.warning(f'[幣種進出場] {base} K 線抓不到: {e}')
        return jsonify({'ok': False, 'error': 'K 線暫時抓不到'}), 502
    res = {'ok': True, 'tf': tf, 'candles': candles}
    if len(_candle_cache) > 100:
        _candle_cache.clear()
    _candle_cache[key] = (time.time(), res)
    return jsonify(res)


@app.route('/api/analysis/meta')
def api_analysis_meta():
    """績效分析：可選的幣種、資料範圍、AI 有沒有開。大家都能看（AI 問答另外只給登入的人）。"""
    import analysis
    return jsonify({'ok': True, **analysis.meta()})


@app.route('/api/analysis/query', methods=['POST'])
def api_analysis_query():
    """績效分析篩選器：{filters, group_by} → 筆數、勝率、總 R、回撤、資金曲線、分組、明細。大家都能看。"""
    import analysis
    body = request.get_json(silent=True) or {}
    try:
        res = analysis.query(body.get('filters') or {}, body.get('group_by') or None, trades=300, scope=body.get('scope') or None)
    except Exception as e:
        logger.warning(f'[績效分析] 篩選失敗: {e}')
        return jsonify({'ok': False, 'error': '算不出來，條件可能有誤'}), 400
    return jsonify({'ok': True, **res})


@app.route('/api/analysis/ask', methods=['POST'])
def api_analysis_ask():
    """績效分析 AI 問答。"""
    if not _journal_logged_in():
        return jsonify({'ok': False, 'error': '請先登入'}), 403
    import analysis
    body = request.get_json(silent=True) or {}
    try:
        res = analysis.ask(body.get('question'), body.get('history') or [])
    except Exception as e:
        logger.warning(f'[績效分析] AI 問答失敗: {e}')
        res = {'ok': False, 'error': str(e)[:200] or 'AI 暫時沒有回應'}
    res['ai'] = analysis.ai_status()
    return jsonify(res)


@app.route('/api/flow')
def api_flow():
    """數據流（視覺篩選器）：每個掃描幣種 1H／4H／24H 的 OI 變化跟價格變化。"""
    import flow
    return jsonify(flow.get())


@app.route('/api/flow/events')
def api_flow_events():
    """數據流：幣進入主力建倉區／某個象限後 24 小時的表現（總表＋最近紀錄），附現在價格算「目前漲跌」。"""
    import flow
    rep = database.flow_events_report(300)
    rep['now'] = {c['base']: c.get('price') for c in flow.get().get('coins') or [] if c.get('price')}
    rep['ok'] = True
    return jsonify(rep)


# ==================== 自動下單（測試，BingX 模擬盤） ====================
def _bot_guard():
    if not _journal_logged_in():
        return jsonify({'ok': False, 'error': '請先登入交易日誌', 'login': True}), 401
    return None


@app.route('/bot')
@app.route('/bot/confirm/<tok>')
def bot_page(tok=None):
    return render_template('bot.html', tok=tok or '', logged_in=_journal_logged_in(), cmc_ids=cmc_client.logo_ids())


@app.route('/api/bot/state')
def api_bot_state():
    return _bot_guard() or jsonify(bot.report())


@app.route('/api/bot/toggle', methods=['POST'])
def api_bot_toggle():
    g = _bot_guard()
    if g:
        return g
    bot.set_enabled(bool((request.get_json(force=True, silent=True) or {}).get('enabled')))
    return jsonify({'ok': True, 'enabled': bot.enabled()})


@app.route('/api/bot/filters', methods=['GET', 'PUT'])
def api_bot_filters():
    """要跳「要下單嗎？」的訊號：策略、商品×方向（商品清單也決定網站收哪些 TV 訊號）。"""
    g = _bot_guard()
    if g:
        return g
    if request.method == 'PUT':
        return jsonify({'ok': True, 'filters': bot.set_filters(request.get_json(force=True, silent=True) or {})})
    return jsonify({'ok': True, 'filters': bot.filters()})


@app.route('/api/bot/dirrule', methods=['GET', 'PUT'])
def api_bot_dirrule():
    """方向規則：大開關（跟著偏見／今日換偏見）、每個商品的規則、今日偏見、最近被擋掉的訊號。"""
    g = _bot_guard()
    if g:
        return g
    if request.method == 'PUT':
        dirrule.save(request.get_json(force=True, silent=True) or {})
    names = [x['name'] for x in bot.filters()['symbols']]
    return jsonify({'ok': True, **dirrule.status(names)})


@app.route('/api/bot/sizing', methods=['GET', 'PUT'])
def api_bot_sizing():
    """下單設定：固定賠多少／固定保證金、金額、槓桿、全倉／逐倉。"""
    g = _bot_guard()
    if g:
        return g
    if request.method == 'PUT':
        return jsonify({'ok': True, 'sizing': bot.set_sizing(request.get_json(force=True, silent=True) or {})})
    return jsonify({'ok': True, 'sizing': bot.sizing()})


@app.route('/api/bot/test', methods=['POST'])
def api_bot_test():
    return _bot_guard() or jsonify(bot.test_connection())


@app.route('/api/bot/order/<tok>')
def api_bot_order(tok):
    return _bot_guard() or jsonify(bot.order_view(tok))


@app.route('/api/bot/order/<tok>/confirm', methods=['POST'])
def api_bot_confirm(tok):
    return _bot_guard() or jsonify(bot.confirm(tok, request.get_json(force=True, silent=True) or {}))


@app.route('/api/bot/order/<tok>/reject', methods=['POST'])
def api_bot_reject(tok):
    return _bot_guard() or jsonify(bot.reject(tok))


@app.route('/chart/<path:symbol>')
def chart(symbol):
    tv_symbol = database.symbol_to_tradingview(symbol)
    return render_template('chart.html', symbol=symbol, tv_symbol=tv_symbol)


@app.route('/api/score-check')
def api_score_check():
    """檢查幣安資料連線是否正常 (部署到 Render 後打開這個網址就能確認有沒有被擋)。"""
    status = binance_data.ping()
    sample = None
    if status.get('ok'):
        sample = scoring.evaluate('BTC', 'long', '5m')
    xuan_sample = None
    try:
        xuan_sample = xuan_scoring.evaluate_xuan('BTC/USDT:USDT', 'long', int(time.time() * 1000), TIMEFRAME)
    except Exception as e:
        xuan_sample = {'error': str(e)}
    return jsonify({'binance': status, 'sample_btc_long_5m': sample, 'xuan_sample_btc_long': xuan_sample,
                    'score_min': scoring.SCORE_MIN})


@app.route('/api/lookup')
def api_lookup():
    """查幣：/api/lookup?symbol=SOL"""
    return jsonify(lookup.lookup(request.args.get('symbol', '')))


# ==================== 手機推播 ====================
SW_JS = '''// 訊號掃描：手機推播用的背景程式（網頁關掉也能收到通知）
self.addEventListener('install', function (e) { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('push', function (e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { title: '訊號掃描', body: e.data ? e.data.text() : '' }; }
  e.waitUntil(self.registration.showNotification(d.title || '訊號掃描', {
    body: d.body || '', tag: d.tag || undefined, icon: '/icon-192.png', badge: '/icon-192.png',
    data: { url: d.url || '/' }
  }));
});
self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
    for (var i = 0; i < list.length; i++) { if ('focus' in list[i]) { list[i].navigate(url); return list[i].focus(); } }
    return self.clients.openWindow(url);
  }));
});
'''

MANIFEST = {
    'name': '訊號掃描', 'short_name': '訊號掃描', 'start_url': '/', 'scope': '/', 'display': 'standalone',
    'background_color': '#0A0E15', 'theme_color': '#0A0E15', 'lang': 'zh-Hant',
    'icons': [{'src': '/icon-192.png', 'sizes': '192x192', 'type': 'image/png'},
              {'src': '/icon-512.png', 'sizes': '512x512', 'type': 'image/png'}],
}


@app.route('/sw.js')
def service_worker():
    return Response(SW_JS, mimetype='application/javascript', headers={'Cache-Control': 'no-cache', 'Service-Worker-Allowed': '/'})


@app.route('/icon-<int:size>.png')
def app_icon(size):
    import app_icons
    data = {192: app_icons.ICON_192, 512: app_icons.ICON_512}.get(size)
    if data is None:
        return Response(status=404)
    return Response(data, mimetype='image/png', headers={'Cache-Control': 'public, max-age=86400'})


@app.route('/manifest.webmanifest')
def web_manifest():
    return Response(json.dumps(MANIFEST, ensure_ascii=False), mimetype='application/manifest+json')


@app.route('/api/push/key')
def push_key():
    try:
        return jsonify({'ok': True, 'key': push.public_key()})
    except Exception as e:
        logger.warning(f'[推播] 取金鑰失敗: {e}')
        return jsonify({'ok': False, 'error': '推播暫時不能用'}), 503


@app.route('/api/push/subscribe', methods=['POST'])
def push_subscribe():
    data = request.get_json(force=True, silent=True) or {}
    try:
        p = dict(data.get('prefs') or {})
        if not _journal_logged_in():
            p['bot'] = False          # 「下單確認」只有登入交易日誌的裝置能開
        prefs = push.subscribe(data.get('subscription') or {}, p)
        return jsonify({'ok': True, 'prefs': prefs})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.route('/api/push/unsubscribe', methods=['POST'])
def push_unsubscribe():
    data = request.get_json(force=True, silent=True) or {}
    push.unsubscribe(str(data.get('endpoint') or ''))
    return jsonify({'ok': True})


@app.route('/api/push/prefs', methods=['POST'])
def push_prefs():
    data = request.get_json(force=True, silent=True) or {}
    return jsonify({'ok': True, 'prefs': push.get_prefs(str(data.get('endpoint') or ''))})


@app.route('/api/push/test', methods=['POST'])
def push_test():
    data = request.get_json(force=True, silent=True) or {}
    ok = push.send_test(str(data.get('endpoint') or ''))
    return jsonify({'ok': ok, 'error': None if ok else '找不到這台裝置的訂閱，請重新開啟通知'})


@app.route('/api/signal-audit')
def api_signal_audit():
    """訊號驗算的進度，和被判定無效的訊號清單。"""
    import audit_signals
    return jsonify({'status': audit_signals.read_status(), 'summary': audit_signals.summary()})


@app.route('/api/retest-backfill')
def api_retest_backfill():
    """舊訊號補算回採的進度。"""
    import backfill_retest
    return jsonify(backfill_retest.status)


@app.route('/health')
def health():
    return {'status': 'ok'}


@app.route('/api/mem')
def api_mem():
    """目前記憶體用量（Render 免費方案上限 512MB）＋最近 4 小時的紀錄。"""
    return jsonify(memwatch.status())


@app.after_request
def _mem_after(resp):
    # 比較吃記憶體的網址跑完：整理一次並記下用量
    p = request.path
    if p.startswith('/api/analysis') or (p == '/api/data' and request.args.get('range') not in (None, 'today')):
        try:
            memwatch.trim()
            memwatch.note(p + ('?' + request.query_string.decode()[:60] if request.query_string else ''))
        except Exception:
            pass
    return resp


def start_scheduler():
    scheduler = BackgroundScheduler()
    scheduler.add_job(scan_market, 'interval', minutes=SCAN_INTERVAL_MINUTES, id='scan_market_job')
    scheduler.start()
    logger.info(f'排程已啟動，每 {SCAN_INTERVAL_MINUTES} 分鐘掃描一次')
    return scheduler


def _startup_binance_check():
    status = binance_data.ping()
    if status.get('ok'):
        logger.info('[幣安] 連線測試成功，資料評分可正常使用')
    else:
        logger.warning(f'[幣安] 連線測試失敗: {status}。評分功能會自動略過 (訊號照常放行)。若是 451，代表這台伺服器的 IP 被幣安擋住')


database.init_db()


def _restore_signals():
    # Render 免費方案重新部署會清空 signals.db：開機先把 Supabase 的備份抓回來，失敗就每分鐘再試，最多 30 次
    for attempt in range(30):
        try:
            res = database.restore_from_cloud()
            if res.get('enabled'):
                logger.info(f'[雲端備份] 已從 Supabase 抓回訊號紀錄: {res}')
            else:
                logger.warning('[雲端備份] 沒有設定 SUPABASE_URL / SUPABASE_SERVICE_KEY，訊號紀錄只存在本機，重新部署會不見')
            return
        except Exception as e:
            logger.warning(f'[雲端備份] 抓回訊號紀錄失敗（第 {attempt + 1} 次）: {e}')
            time.sleep(60)


try:
    _restore_signals_first = database.restore_from_cloud()
    if _restore_signals_first.get('enabled'):
        logger.info(f'[雲端備份] 已從 Supabase 抓回訊號紀錄: {_restore_signals_first}')
except Exception as _e:
    logger.warning(f'[雲端備份] 開機抓回訊號紀錄失敗，背景重試: {_e}')
    threading.Thread(target=_restore_signals, daemon=True).start()
try:   # 自動下單（測試）：資料表＋雲端紀錄
    bot.init()
except Exception as _e:
    logger.warning(f'[自動下單] 初始化失敗: {_e}')
_scheduler = start_scheduler()

# 交易日誌（/journal）：BingX API 同步 + Supabase
import journal
journal.init_app(app, _scheduler)
threading.Thread(target=_startup_binance_check, daemon=True).start()

# 數據流（視覺篩選器）：背景每 5 分鐘更新各幣的 OI／價格變化
import flow
threading.Thread(target=flow.loop, daemon=True, name='flow').start()
# 舊的 3+1 訊號補算「回採／突破當根」：開機 5 分鐘後背景跑一次（只處理還沒填的）
import backfill_retest
backfill_retest.start_later(300)
# 以前記下來的 3+1 訊號用完整 K 線驗算一次，對不上的標成無效（開機 7 分鐘後背景跑）
import audit_signals
audit_signals.start_later(420)
# 記憶體看門狗：每 2 分鐘整理一次、記下用量（/api/mem 看得到）
threading.Thread(target=memwatch.loop, daemon=True, name='memwatch').start()
# 盤面紀錄補做：伺服器重開時排隊中的紀錄會不見，開機 90 秒後補一次，之後每 10 分鐘檢查
threading.Thread(target=snapshot.repair_loop, daemon=True, name='snapshot-repair').start()
# 訂單簿變化：自動下單清單的商品每 2 分鐘記一次訂單簿深度差（數據 SOP 看 30 分鐘變化用）
import sop2
sop2.start_depth_loop()


@app.before_request
def _depth_in_worker():
    # gunicorn 複製出來的程序裡，主程序開的背景紀錄不會跟過來 → 第一個請求進來時在這裡補開
    sop2.start_depth_loop(5)
# 自動下單：背景每分鐘檢查結單／作廢（開機 150 秒後才開始，避開 gunicorn 複製程序）
threading.Thread(target=bot.loop, daemon=True, name='bot').start()
# 舊數據紀錄改用計分制：等 2 分鐘再跑。開機時 gunicorn 會複製程序，這時如果剛好拿著資料庫的鎖，
# 網頁那邊的程序會一直卡住（健康檢查逾時、一直重開），所以要等複製完再做
threading.Thread(target=lambda: (time.sleep(120), database.rebrief_old()), daemon=True).start()

if __name__ == '__main__':
    scan_market()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
