"""
數據流（視覺篩選器）：每個掃描幣種 1H／4H／24H 的「OI 變化 %」和「價格變化 %」。
照數據獵手 Day6：橫軸 OI 變化、直軸價格變化，四個象限
  Q1 多頭建倉（OI↑ 價↑）  Q2 空頭平倉（OI↓ 價↑）  Q3 多頭平倉（OI↓ 價↓）  Q4 空頭建倉（OI↑ 價↓）
主力建倉區＝OI 漲很多、價格幾乎沒動（門檻在網頁上自己拉）。
背景每 5 分鐘更新一次（OKX 15 分鐘資料，抓不到的幣跳過），網頁讀快取，不會等。
"""

import json
import logging
import os
import tempfile
import threading
import time

import data_sop
import database

logger = logging.getLogger(__name__)

REFRESH_SEC = 300
_lock = threading.Lock()
_state = {'updated_at': None, 'coins': [], 'running': False, 'took_s': None}
# 背景更新的執行緒跟回應網頁的可能不是同一個程序（gunicorn），所以結果寫到檔案共用
CACHE_FILE = os.path.join(tempfile.gettempdir(), 'xuan_flow_cache.json')
_file_cache = {'mtime': None, 'data': None}


def _one(base: str):
    obase, mult = data_sop.okx_base(base)
    inst = f'{obase}-USDT-SWAP'
    cut = int(time.time() * 1000) // data_sop.BAR_MS * data_sop.BAR_MS
    cs = data_sop._get('/api/v5/market/candles', {'instId': inst, 'bar': '15m', 'limit': '98'})
    closes = {int(c[0]): float(c[4]) for c in cs if int(c[0]) < cut}
    oi = data_sop._get('/api/v5/rubik/stat/contracts/open-interest-history',
                       {'instId': inst, 'period': '15m', 'limit': '98'}, True)
    ois = {int(r[0]): float(r[3] if len(r) > 3 else r[1]) for r in oi if int(r[0]) < cut}
    times = sorted(t for t in closes if t in ois)
    if len(times) < 5:
        return None
    out = {'base': base}
    for key, n in (('1h', 4), ('4h', 16), ('24h', 96)):
        if len(times) > n:
            a, b = times[-1], times[-1 - n]
            out[key] = {'oi': round((ois[a] - ois[b]) / ois[b] * 100, 3) if ois[b] else None,
                        'px': round((closes[a] - closes[b]) / closes[b] * 100, 3) if closes[b] else None}
    out['oi_usd'] = ois[times[-1]]
    out['price'] = closes[times[-1]] * mult      # 換回 BingX 的價格（1000PEPE 之類）
    out['bar'] = times[-1]                        # 最後一根已收盤 K 棒的開盤時間
    return out


def refresh():
    with _lock:
        if _state['running']:
            return
        _state['running'] = True
    t0 = time.time()
    try:
        symbols, _ = database.get_scan_symbols_cached()
        bases = []
        for s in symbols or []:
            b = s.split('/')[0]
            if b.startswith('NCSI') or b.startswith('NCSK'):   # 美股、指數：OKX 沒有 OI，數據流不放
                continue
            if b not in bases:
                bases.append(b)
        coins = []
        for b in bases:
            try:
                r = _one(b)
                if r:
                    coins.append(r)
            except Exception as e:
                logger.debug(f'[數據流] {b} 跳過: {e}')
        try:
            _track(coins)
        except Exception as e:
            logger.warning(f'[數據流] 出現紀錄失敗: {e}')
        try:
            _complete(coins)
        except Exception as e:
            logger.warning(f'[數據流] 24 小時結算失敗: {e}')
        with _lock:
            _state['coins'] = coins
            _state['updated_at'] = int(time.time() * 1000)
            _state['took_s'] = round(time.time() - t0, 1)
            snap = {'updated_at': _state['updated_at'], 'coins': coins, 'took_s': _state['took_s']}
        try:
            tmp = CACHE_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(snap, f)
            os.replace(tmp, CACHE_FILE)
        except Exception as e:
            logger.warning(f'[數據流] 寫入快取失敗: {e}')
        logger.info(f'[數據流] 更新 {len(coins)}/{len(bases)} 個幣，耗時 {time.time() - t0:.0f} 秒')
    finally:
        with _lock:
            _state['running'] = False


# ---------------------------------------------------------------- 幣出現後 24 小時的表現
EV_OI_MIN, EV_PX_MIN = 1.0, 0.5     # 象限：OI 變化 ≥1%、價格變化 ≥0.5% 才算「進入」（0 附近跳來跳去不算）
DAY_MS = 24 * 3600 * 1000
_prev = {}                          # 幣 → {'zone': 上次在不在建倉區, 'q': 上次明確的象限}


def _quad(o, p):
    return 'Q1' if o >= 0 and p >= 0 else 'Q2' if o < 0 and p >= 0 else 'Q3' if o < 0 else 'Q4'


def _track(coins):
    """用 4H 數據看：剛進入主力建倉區、或從別的象限換進來的幣，記一筆。開機後第一次只記住狀態、不記錄。"""
    n = 0
    for c in coins:
        w = c.get('4h') or {}
        o, p = w.get('oi'), w.get('px')
        if o is None or p is None or not c.get('price') or not c.get('bar'):
            continue
        base = c['base']
        zone = o >= data_sop.ZONE_OI and abs(p) <= data_sop.ZONE_PX
        q = _quad(o, p) if abs(o) >= EV_OI_MIN and abs(p) >= EV_PX_MIN else None
        pv = _prev.get(base)
        ts = c['bar'] + data_sop.BAR_MS          # 出現時間＝那根 K 棒收盤
        if pv is not None:
            evs = []
            if zone and not pv['zone']:
                evs.append('zone')
            if q and q != pv['q']:
                evs.append(q)
            for ev in evs:
                if database.add_flow_event(base, ev, ts, c['price'], o, p):
                    n += 1
        _prev[base] = {'zone': zone, 'q': q or (pv['q'] if pv else None)}
    if n:
        logger.info(f'[數據流] 新增出現紀錄 {n} 筆')


def _complete(coins):
    """滿 24 小時的紀錄：抓那 24 小時的 15 分 K，算 24H 後漲跌、中間最高、中間最低；同期大盤＝現在所有幣 24H 漲跌的平均。"""
    now = int(time.time() * 1000)
    pend = database.flow_pending(now - DAY_MS - 60_000)
    if not pend:
        return
    mk = [c['24h']['px'] for c in coins if (c.get('24h') or {}).get('px') is not None]
    mkt = round(sum(mk) / len(mk), 3) if mk else None
    for e in pend:
        try:
            obase, mult = data_sop.okx_base(e['base'])
            end_t = e['ts'] + DAY_MS
            cs = data_sop._get('/api/v5/market/history-candles',
                               {'instId': f'{obase}-USDT-SWAP', 'bar': '15m', 'after': str(end_t), 'limit': '100'})
            bars = sorted((int(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in cs if e['ts'] <= int(x[0]) < end_t)
            late = now - end_t > 2 * 3600 * 1000
            if len(bars) < 90 and not late:
                continue                                  # 資料還不齊，下次再試
            if not bars or not e['price']:
                database.finish_flow_event(e['id'], None, None, None, None)
                continue
            ref = e['price'] / mult
            pct = lambda v: round((v - ref) / ref * 100, 3)
            database.finish_flow_event(e['id'], pct(bars[-1][3]), pct(max(b[1] for b in bars)), pct(min(b[2] for b in bars)),
                                       mkt if not late else None)    # 太晚才結算（網站停過），同期大盤就不準了，不填
        except Exception as ex:
            logger.debug(f"[數據流] {e['base']} 結算跳過: {ex}")


def loop(first_delay=90):
    time.sleep(first_delay)
    while True:
        try:
            refresh()
        except Exception as e:
            logger.warning(f'[數據流] 更新失敗: {e}')
        time.sleep(REFRESH_SEC)


def _read_file():
    try:
        mt = os.path.getmtime(CACHE_FILE)
    except OSError:
        return None
    if _file_cache['mtime'] != mt:
        try:
            with open(CACHE_FILE, encoding='utf-8') as f:
                _file_cache['data'] = json.load(f)
            _file_cache['mtime'] = mt
        except Exception:
            return _file_cache['data']
    return _file_cache['data']


def get() -> dict:
    with _lock:
        mem = {'updated_at': _state['updated_at'], 'coins': list(_state['coins']), 'took_s': _state['took_s']}
        running = _state['running']
    disk = _read_file()
    src = disk if disk and (disk.get('updated_at') or 0) >= (mem['updated_at'] or 0) else mem
    return {'ok': True, 'updated_at': src.get('updated_at'), 'coins': src.get('coins') or [],
            'updating': running, 'took_s': src.get('took_s')}
