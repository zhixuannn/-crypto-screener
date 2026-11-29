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
    obase, _ = data_sop.okx_base(base)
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
