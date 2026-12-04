"""
補算舊的 3+1 訊號「回採進場／突破當根」（12/3 以前沒有記）。

做法：每個幣、每個週期，從最早那筆舊訊號往前多抓 1500 根 K 線當暖身，
用跟網站一模一樣的 3+1 程式（strategy.advance_state）從頭重跑一遍，
重跑出來「同一根 K、同方向」的訊號，就拿它的回採／等了幾根填回去。
重跑對不上的（例如當時的狀態不一樣），wait_bars 記 -1 代表「補不到」，之後不再重試。

開機 5 分鐘後在背景跑一次，只處理還沒填的舊單；補好的會備份到雲端，之後重新部署也不會不見。
進度：/api/retest-backfill
"""

import os
import time
import logging
import threading

import database
import exchange_client
import strategy
import cloud_backup

logger = logging.getLogger(__name__)

SWING_LENGTH = int(os.environ.get('SWING_LENGTH', '5'))
WARM_BARS = 1500
TF_MS = {'5m': 300_000, '15m': 900_000}
NOT_FOUND = -1          # wait_bars = -1：重跑對不上，補不到

status = {'state': 'idle', 'groups': 0, 'done': 0, 'filled': 0, 'not_found': 0, 'errors': 0,
          'started_at': None, 'finished_at': None, 'last_error': None}
_lock = threading.Lock()


def _pending():
    with database._lock:
        conn = database.get_connection()
        rows = conn.execute(
            "SELECT id, symbol, direction, candle_time, COALESCE(timeframe, '5m') AS tf FROM signals "
            "WHERE strategy = 'xuan' AND retest IS NULL AND (wait_bars IS NULL OR wait_bars != ?) "
            "ORDER BY candle_time", (NOT_FOUND,)).fetchall()
        conn.close()
    groups = {}
    for r in rows:
        if r['tf'] not in TF_MS:
            continue
        groups.setdefault((r['symbol'], r['tf']), []).append(dict(r))
    return groups


def _candles(ex, symbol, tf, start, end):
    step = TF_MS[tf]
    out, since = [], start
    now = int(time.time() * 1000)
    while since <= end:
        raw = ex.fetch_ohlcv(symbol, timeframe=tf, since=since, limit=1000) or []
        raw = [c for c in raw if c[0] >= since and c[0] + step <= now]   # 只要已收盤的
        if not raw:
            break
        out.extend(raw)
        nxt = raw[-1][0] + step
        if nxt <= since:
            break
        since = nxt
        time.sleep(0.25)
    dedup = {}
    for c in out:
        dedup[c[0]] = c
    return [dedup[k] for k in sorted(dedup)]


def _save(updates):
    """updates: [(id, retest(0/1/None), wait_bars)]"""
    if not updates:
        return
    with database._lock:
        conn = database.get_connection()
        for sid, rt, wb in updates:
            conn.execute('UPDATE signals SET retest = ?, wait_bars = ? WHERE id = ?', (rt, wb, sid))
        conn.commit()
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM signals WHERE id IN ({','.join('?' * len(updates))})", [u[0] for u in updates]).fetchall()]
        conn.close()
    try:
        cloud_backup.push('signal', rows)
    except Exception as e:
        logger.warning(f'[補算回採] 雲端備份失敗: {e}')


def run():
    with _lock:
        if status['state'] == 'running':
            return
        status.update(state='running', started_at=int(time.time() * 1000), finished_at=None,
                      done=0, filled=0, not_found=0, errors=0, last_error=None)
    try:
        groups = _pending()
        status['groups'] = len(groups)
        logger.info(f'[補算回採] 開始：{len(groups)} 組（幣×週期），{sum(len(v) for v in groups.values())} 筆舊訊號')
        ex = exchange_client.get_exchange()
        for (symbol, tf), sigs in groups.items():
            try:
                step = TF_MS[tf]
                start = sigs[0]['candle_time'] - WARM_BARS * step
                end = sigs[-1]['candle_time'] + step
                candles = _candles(ex, symbol, tf, start, end)
                found = {}
                if candles:
                    st = strategy.new_state(SWING_LENGTH)
                    _, new_sigs = strategy.advance_state(st, candles)
                    for s in new_sigs:
                        found[(s.candle_time, s.direction)] = s
                updates = []
                for r in sigs:
                    s = found.get((r['candle_time'], r['direction']))
                    if s is not None and s.retest is not None:
                        updates.append((r['id'], int(bool(s.retest)), s.wait_bars))
                        status['filled'] += 1
                    else:
                        updates.append((r['id'], None, NOT_FOUND))
                        status['not_found'] += 1
                _save(updates)
            except Exception as e:
                status['errors'] += 1
                status['last_error'] = f'{symbol} {tf}: {e}'[:200]
                logger.warning(f'[補算回採] {symbol} {tf} 失敗: {e}')
            status['done'] += 1
            time.sleep(0.5)
        logger.info(f"[補算回採] 完成：補到 {status['filled']} 筆、對不上 {status['not_found']} 筆、失敗 {status['errors']} 組")
    finally:
        status['state'] = 'finished'
        status['finished_at'] = int(time.time() * 1000)


def start_later(delay=300):
    def _go():
        time.sleep(delay)
        try:
            run()
        except Exception as e:
            logger.warning(f'[補算回採] 中斷: {e}')
    threading.Thread(target=_go, daemon=True, name='retest-backfill').start()
