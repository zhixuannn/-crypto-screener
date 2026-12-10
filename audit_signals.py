"""
3+1 訊號驗算：用 BingX「已經定案」的完整 K 線，照網站一模一樣的 3+1 程式從頭重跑，
檢查以前記下來的每一筆訊號，重跑時同一根 K、同方向是不是也有。

- 有：audit_note 記 ok。
- 沒有：代表當時網站抓到還沒定案的 K 線、或狀態跑歪（例如 12/9 19:25 DOWJONES 做多），
  這筆改成 status = 'invalid'，audit_note 記下原本的結果，之後不算進統計、也不顯示在清單。
- 重跑有、但網站當時沒記到的（漏掉的訊號）：只計數，不補記。

開機 7 分鐘後在背景跑一次（只處理還沒驗算過的）。結果會備份到雲端，重新部署不會不見。
進度與被判定無效的清單：/api/signal-audit
"""

import os
import json
import time
import logging
import threading
import datetime

import database
import exchange_client
import strategy
import cloud_backup

logger = logging.getLogger(__name__)

SWING_LENGTH = int(os.environ.get('SWING_LENGTH', '5'))
WARM_BARS = 1500
TF_MS = {'5m': 300_000, '15m': 900_000}
TW = datetime.timezone(datetime.timedelta(hours=8))

status = {'state': 'idle', 'groups': 0, 'done': 0, 'ok': 0, 'invalid': 0, 'missed': 0, 'errors': 0,
          'started_at': None, 'finished_at': None, 'last_error': None}
_lock = threading.Lock()
# 網站有好幾個程序（gunicorn），進度寫到資料庫旁邊的檔案，每個程序都讀得到
STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(database.DB_PATH)), 'audit_status.json')


def _write_status():
    try:
        with open(STATUS_FILE, 'w') as f:
            json.dump(status, f)
    except Exception:
        pass


def read_status():
    try:
        with open(STATUS_FILE) as f:
            return json.load(f)
    except Exception:
        return dict(status)


def _pending():
    with database._lock:
        conn = database.get_connection()
        rows = conn.execute(
            "SELECT id, symbol, direction, candle_time, status, COALESCE(timeframe, '5m') AS tf FROM signals "
            "WHERE strategy = 'xuan' AND audit_note IS NULL AND status IN ('open', 'tp_hit', 'sl_hit') "
            "ORDER BY candle_time").fetchall()
        conn.close()
    groups = {}
    for r in rows:
        if r['tf'] in TF_MS:
            groups.setdefault((r['symbol'], r['tf']), []).append(dict(r))
    return groups


def candles_between(ex, symbol, tf, start, end):
    """start～end（毫秒）之間、已經收盤而且定案的 K 線，一段一段抓。"""
    step = TF_MS[tf]
    out, since = {}, start
    now = int(time.time() * 1000)
    while since <= end:
        raw = exchange_client.fetch_ohlcv_retry(ex, symbol, tf, 1000, since=since) or []
        raw = [c for c in raw if since <= c[0] <= end and c[0] + step + exchange_client.SETTLE_MS <= now]
        if not raw:
            break
        for c in raw:
            out[c[0]] = c
        nxt = raw[-1][0] + step
        if nxt <= since:
            break
        since = nxt
        time.sleep(0.25)
    return [out[k] for k in sorted(out)]


def _tw(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, TW).strftime('%m/%d %H:%M')


def run():
    with _lock:
        if status['state'] == 'running':
            return
        status.update(state='running', started_at=int(time.time() * 1000), finished_at=None,
                      done=0, ok=0, invalid=0, missed=0, errors=0, last_error=None)
    try:
        groups = _pending()
        status['groups'] = len(groups)
        logger.info(f'[訊號驗算] 開始：{len(groups)} 組，{sum(len(v) for v in groups.values())} 筆')
        ex = exchange_client.get_exchange()
        for (symbol, tf), sigs in groups.items():
            try:
                step = TF_MS[tf]
                start = sigs[0]['candle_time'] - WARM_BARS * step
                end = int(time.time() * 1000)
                candles = candles_between(ex, symbol, tf, start, end)
                if len(candles) < WARM_BARS // 2:
                    raise RuntimeError(f'K 線不夠（{len(candles)} 根）')
                st = strategy.new_state(SWING_LENGTH)
                _, replay = strategy.advance_state(st, candles)
                found = {(s.candle_time, s.direction): s for s in replay}
                mine = {(r['candle_time'], r['direction']) for r in sigs}
                first_t = sigs[0]['candle_time']
                status['missed'] += sum(1 for k in found if k[0] >= first_t and k not in mine)
                updates = []
                for r in sigs:
                    s = found.get((r['candle_time'], r['direction']))
                    if s is not None:
                        updates.append((r['id'], r['status'], 'ok', s))
                        status['ok'] += 1
                    else:
                        was = {'tp_hit': '止盈', 'sl_hit': '止損', 'open': '追蹤中'}.get(r['status'], r['status'])
                        note = f"invalid|{r['status']}|用完整K線重算沒有這筆（原本{was}）"
                        updates.append((r['id'], 'invalid', note, None))
                        status['invalid'] += 1
                        logger.info(f"[訊號驗算] 無效：{symbol} {tf} {_tw(r['candle_time'])} {r['direction']}（原本{was}）")
                _save(updates)
            except Exception as e:
                status['errors'] += 1
                status['last_error'] = f'{symbol} {tf}: {e}'[:200]
                logger.warning(f'[訊號驗算] {symbol} {tf} 失敗: {e}')
            status['done'] += 1
            _write_status()
            time.sleep(0.5)
        logger.info(f"[訊號驗算] 完成：正確 {status['ok']}、無效 {status['invalid']}、漏記 {status['missed']}、失敗 {status['errors']} 組")
    finally:
        status['state'] = 'finished'
        status['finished_at'] = int(time.time() * 1000)
        _write_status()


def _save(updates):
    if not updates:
        return
    with database._lock:
        conn = database.get_connection()
        for sid, st, note, s in updates:
            if s is not None and s.retest is not None:
                conn.execute('UPDATE signals SET status = ?, audit_note = ?, retest = COALESCE(retest, ?), '
                             'wait_bars = CASE WHEN retest IS NULL THEN ? ELSE wait_bars END WHERE id = ?',
                             (st, note, int(bool(s.retest)), s.wait_bars, sid))
            else:
                conn.execute('UPDATE signals SET status = ?, audit_note = ? WHERE id = ?', (st, note, sid))
        conn.commit()
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM signals WHERE id IN ({','.join('?' * len(updates))})", [u[0] for u in updates]).fetchall()]
        conn.close()
    try:
        cloud_backup.push('signal', rows)
    except Exception as e:
        logger.warning(f'[訊號驗算] 雲端備份失敗: {e}')


def invalid_list(limit=200):
    with database._lock:
        conn = database.get_connection()
        rows = conn.execute("SELECT id, symbol, direction, timeframe, candle_time, audit_note FROM signals "
                            "WHERE status = 'invalid' ORDER BY candle_time DESC LIMIT ?", (limit,)).fetchall()
        conn.close()
    import stocks
    out = []
    for r in rows:
        parts = (r['audit_note'] or '').split('|')
        orig = parts[1] if len(parts) >= 3 else None
        out.append({'id': r['id'], 'symbol': stocks.display(r['symbol']), 'dir': r['direction'], 'tf': r['timeframe'] or '5m',
                    'time': _tw(r['candle_time']), 'orig': {'tp_hit': '止盈', 'sl_hit': '止損', 'open': '追蹤中'}.get(orig, orig or '')})
    return out


def summary():
    """驗算前後的成績比較（只算 3+1 已結束的單）：修正前＝把無效的單用原本的結果算回去。"""
    with database._lock:
        conn = database.get_connection()
        rows = [dict(r) for r in conn.execute(
            "SELECT direction, entry_price, sl_price, tp_price, status, audit_note FROM signals "
            "WHERE strategy = 'xuan' AND (status IN ('tp_hit', 'sl_hit') OR status = 'invalid')").fetchall()]
        cnt = {r[0] or 'none': r[1] for r in conn.execute(
            "SELECT CASE WHEN status = 'invalid' THEN 'invalid' WHEN audit_note = 'ok' THEN 'ok' ELSE 'none' END, COUNT(*) "
            "FROM signals WHERE strategy = 'xuan' GROUP BY 1").fetchall()}
        conn.close()

    def stat(rs):
        n = len(rs)
        w = sum(1 for r in rs if r['status'] == 'tp_hit')
        return {'n': n, 'win_rate': (w / n * 100) if n else None, 'r': round(sum(database._row_r_multiple(r) for r in rs), 2)}

    after = [r for r in rows if r['status'] in ('tp_hit', 'sl_hit')]
    before = list(after)
    bad = []
    for r in rows:
        if r['status'] == 'invalid':
            parts = (r['audit_note'] or '').split('|')
            if len(parts) >= 3 and parts[1] in ('tp_hit', 'sl_hit'):
                rr = dict(r, status=parts[1])
                before.append(rr)
                bad.append(rr)
    return {'before': stat(before), 'after': stat(after), 'invalid_closed': stat(bad),
            'ok': cnt.get('ok', 0), 'invalid': cnt.get('invalid', 0), 'unchecked': cnt.get('none', 0)}


def start_later(delay=420):
    def _go():
        time.sleep(delay)
        try:
            run()
        except Exception as e:
            logger.warning(f'[訊號驗算] 中斷: {e}')
    threading.Thread(target=_go, daemon=True, name='signal-audit').start()
