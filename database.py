"""
SQLite 資料庫模組。
"""

import sqlite3
import os
import json
import threading
import time

import cloud_backup
import data_sop
import logging

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get('DATABASE_PATH', 'signals.db')
_lock = threading.Lock()


def get_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = get_connection()
        conn.execute('''
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                tp_price REAL,
                candle_time INTEGER NOT NULL,
                detected_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                closed_at INTEGER,
                strategy TEXT NOT NULL DEFAULT 'xuan',
                timeframe TEXT,
                UNIQUE(symbol, direction, candle_time, strategy, timeframe)
            )
        ''')
        for col_name, col_type in [
            ('tp_price', 'REAL'),
            ('status', "TEXT NOT NULL DEFAULT 'open'"),
            ('closed_at', 'INTEGER'),
            ('strategy', "TEXT NOT NULL DEFAULT 'xuan'"),
            ('timeframe', 'TEXT'),
            ('oi_score', 'INTEGER'),
            ('cvd_score', 'INTEGER'),
            ('total_score', 'INTEGER'),
            ('score_note', 'TEXT'),
            ('score_max', 'INTEGER'),
            ('score_detail', 'TEXT'),
            ('warning', 'TEXT'),
            ('tv_confirmed', 'INTEGER NOT NULL DEFAULT 0'),
            ('source', 'TEXT'),
            ('snapshot', 'TEXT'),   # 盤面紀錄（K 棒＋當下數據，JSON）
            ('lights', 'TEXT'),     # 偏見紅綠燈：訊號當下 15m/30m/1h/4h/1d 的偏見，JSON {"15m": 1 多 / -1 空 / 0 看不出來}
            ('data_sop', 'TEXT'),   # 數據分析（訊號當下：OI／CVD／多空比／資金費率／象限），完整 JSON
            ('data_brief', 'TEXT'), # 上面那包的精簡版（卡片用）：{"b": 偏見, "h": 標題, "s": [三行], "sc": 現貨確認}
            ('mfe_r', 'REAL'),      # 進場後最多往有利方向走了幾 R
            ('mae_r', 'REAL'),      # 進場後最多往不利方向走了幾 R
            ('retest', 'INTEGER'),  # 3+1：1＝回採進場、0＝突破當根（BOS 同一根）、NULL＝上線前／不知道
            ('wait_bars', 'INTEGER'),  # 3+1：BOS 之後等了幾根K棒才進場
            ('audit_note', 'TEXT'),  # 驗算結果：ok＝用完整K線重算也有這筆；invalid 的單會寫原本的結果和原因
        ]:
            try:
                conn.execute(f'ALTER TABLE signals ADD COLUMN {col_name} {col_type}')
            except sqlite3.OperationalError:
                pass

        # 舊表的「不能重複」只看 幣種＋方向＋K棒時間，5m 和 15m（或 3+1 和流動性）同一根時間會撞在一起存不進去。
        # 改成連策略、週期一起看：整張表照原樣複製一份新的（資料全部保留）再換掉。
        old_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'signals'").fetchone()[0]
        if 'UNIQUE(symbol, direction, candle_time)' in old_sql:
            new_sql = old_sql.replace('CREATE TABLE signals', 'CREATE TABLE signals_new', 1).replace(
                'UNIQUE(symbol, direction, candle_time)', 'UNIQUE(symbol, direction, candle_time, strategy, timeframe)')
            cols = ', '.join(r[1] for r in conn.execute('PRAGMA table_info(signals)'))
            conn.execute('DROP TABLE IF EXISTS signals_new')
            conn.execute(new_sql)
            conn.execute(f'INSERT INTO signals_new ({cols}) SELECT {cols} FROM signals')
            conn.execute('DROP TABLE signals')
            conn.execute('ALTER TABLE signals_new RENAME TO signals')
            conn.commit()

        conn.execute('''
            CREATE TABLE IF NOT EXISTS symbol_state (
                symbol TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                last_candle_time INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
        ''')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS tv_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                strategy TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                direction TEXT NOT NULL,
                received_at INTEGER NOT NULL,
                matched INTEGER NOT NULL DEFAULT 0,
                note TEXT
            )
        ''')

        conn.execute('''
            CREATE TABLE IF NOT EXISTS scan_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                symbols_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
        ''')

        # 數據流：幣進入主力建倉區／某個象限的紀錄，24 小時後回頭算漲跌
        conn.execute('''
            CREATE TABLE IF NOT EXISTS flow_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                base TEXT NOT NULL,
                ev TEXT NOT NULL,
                ts INTEGER NOT NULL,
                price REAL,
                oi4 REAL,
                px4 REAL,
                done INTEGER NOT NULL DEFAULT 0,
                end_pct REAL,
                max_pct REAL,
                min_pct REAL,
                mkt_pct REAL,
                done_at INTEGER,
                UNIQUE(base, ev, ts)
            )
        ''')

        # 索引：讓『查未平倉、查統計、查重複』不用整張表掃，資料多了也快
        for idx_sql in (
            'CREATE INDEX IF NOT EXISTS idx_sig_strategy_status ON signals(strategy, status, detected_at)',
            'CREATE INDEX IF NOT EXISTS idx_sig_open_lookup ON signals(symbol, strategy, timeframe, status)',
            'CREATE INDEX IF NOT EXISTS idx_sig_detected ON signals(detected_at)',
            'CREATE INDEX IF NOT EXISTS idx_tv_received ON tv_alerts(received_at)',
            'CREATE INDEX IF NOT EXISTS idx_flow_ev ON flow_events(base, ev, ts)',
            'CREATE INDEX IF NOT EXISTS idx_flow_done ON flow_events(done, ts)',
        ):
            conn.execute(idx_sql)
        try:   # 從雲端抓回 TV 警報時用來避免重複
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_tv_alert ON tv_alerts(received_at, symbol, strategy, timeframe, direction)')
        except sqlite3.Error:
            pass

        conn.commit()
        conn.close()


def signal_already_recorded(symbol: str, direction: str, candle_time: int, strategy: str = 'xuan', timeframe: str = None) -> bool:
    with _lock:
        conn = get_connection()
        row = conn.execute(
            'SELECT 1 FROM signals WHERE symbol = ? AND direction = ? AND candle_time = ? AND strategy = ? AND (timeframe = ? OR (timeframe IS NULL AND ? IS NULL))',
            (symbol, direction, candle_time, strategy, timeframe, timeframe)
        ).fetchone()
        conn.close()
        return row is not None


def has_open_signal(symbol: str, strategy: str = 'xuan', timeframe: str = None) -> bool:
    """檢查這個幣種+策略+時區，目前是否已經有一筆『還沒結束』的訊號，用來避免同一段行情被重複開單。"""
    with _lock:
        conn = get_connection()
        row = conn.execute(
            "SELECT 1 FROM signals WHERE symbol = ? AND strategy = ? AND (timeframe = ? OR (timeframe IS NULL AND ? IS NULL)) AND status = 'open'",
            (symbol, strategy, timeframe, timeframe)
        ).fetchone()
        conn.close()
        return row is not None


def record_signal(symbol: str, direction: str, entry_price: float, sl_price: float, tp_price: float,
                   candle_time: int, detected_at: int, strategy: str = 'xuan', timeframe: str = None,
                   score: dict = None, source: str = 'site', retest=None, wait_bars=None):
    """score 是 scoring.evaluate() 的結果 (oi_score/cvd_score/total/note)，沒有分數就傳 None。"""
    oi_score = score['oi_score'] if score else None
    cvd_score = score['cvd_score'] if score else None
    total_score = score['total'] if score else None
    score_note = score['note'] if score else None
    score_max = score.get('max', 40) if score else None
    score_detail = json.dumps(score.get('detail') or [], ensure_ascii=False) if score else None
    warning = score.get('warning') if score else None
    with _lock:
        conn = get_connection()
        try:
            conn.execute(
                'INSERT INTO signals (symbol, direction, entry_price, sl_price, tp_price, candle_time, detected_at, status, strategy, timeframe, '
                'oi_score, cvd_score, total_score, score_note, score_max, score_detail, warning, source, retest, wait_bars) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (symbol, direction, entry_price, sl_price, tp_price, candle_time, detected_at, 'open', strategy, timeframe,
                 oi_score, cvd_score, total_score, score_note, score_max, score_detail, warning, source,
                 None if retest is None else int(bool(retest)), wait_bars)
            )
            conn.commit()
            row = conn.execute("SELECT * FROM signals WHERE symbol = ? AND direction = ? AND candle_time = ? "
                               "AND strategy = ? AND COALESCE(timeframe, '') = COALESCE(?, '')",
                               (symbol, direction, candle_time, strategy, timeframe)).fetchone()
            if row:
                cloud_backup.push('signal', [dict(row)])
                return row['id']
        except sqlite3.IntegrityError:
            pass
        finally:
            conn.close()
    return None


def record_tv_alert(symbol: str, strategy: str, timeframe: str, direction: str, received_at: int) -> int:
    with _lock:
        conn = get_connection()
        cur = conn.execute(
            'INSERT INTO tv_alerts (symbol, strategy, timeframe, direction, received_at) VALUES (?, ?, ?, ?, ?)',
            (symbol, strategy, timeframe, direction, received_at)
        )
        conn.commit()
        alert_id = cur.lastrowid
        row = conn.execute('SELECT * FROM tv_alerts WHERE id = ?', (alert_id,)).fetchone()
        conn.close()
        if row:
            cloud_backup.push('tv_alert', [dict(row)])
        return alert_id


def update_tv_alert(alert_id: int, matched: bool, note: str = None):
    with _lock:
        conn = get_connection()
        conn.execute('UPDATE tv_alerts SET matched = ?, note = ? WHERE id = ?', (1 if matched else 0, note, alert_id))
        conn.commit()
        row = conn.execute('SELECT * FROM tv_alerts WHERE id = ?', (alert_id,)).fetchone()
        conn.close()
        if row:
            cloud_backup.push('tv_alert', [dict(row)])


def get_recent_tv_alerts(limit: int = 50) -> list:
    with _lock:
        conn = get_connection()
        rows = conn.execute('SELECT * FROM tv_alerts ORDER BY received_at DESC LIMIT ?', (limit,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def mark_tv_confirmed(symbol: str, strategy: str, timeframe: str, direction: str, since_ms: int) -> int:
    """把『最近一段時間內、同幣種同策略同週期同方向』的訊號標記成 TV 也確認過。回傳標記了幾筆。"""
    with _lock:
        conn = get_connection()
        cur = conn.execute(
            'UPDATE signals SET tv_confirmed = 1 WHERE symbol = ? AND strategy = ? AND direction = ? '
            'AND (timeframe = ? OR (timeframe IS NULL AND ? IS NULL)) AND detected_at >= ?',
            (symbol, strategy, direction, timeframe, timeframe, since_ms)
        )
        conn.commit()
        n = cur.rowcount
        rows = []
        if n:
            rows = conn.execute(
                'SELECT * FROM signals WHERE symbol = ? AND strategy = ? AND direction = ? '
                'AND (timeframe = ? OR (timeframe IS NULL AND ? IS NULL)) AND detected_at >= ?',
                (symbol, strategy, direction, timeframe, timeframe, since_ms)).fetchall()
        conn.close()
        cloud_backup.push('signal', [dict(r) for r in rows])
        return n


def get_open_signals() -> list:
    with _lock:
        conn = get_connection()
        rows = conn.execute(
            "SELECT * FROM signals WHERE status = 'open'"
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]


def close_signal(signal_id: int, status: str, closed_at: int):
    with _lock:
        conn = get_connection()
        conn.execute(
            'UPDATE signals SET status = ?, closed_at = ? WHERE id = ?',
            (status, closed_at, signal_id)
        )
        conn.commit()
        row = conn.execute('SELECT * FROM signals WHERE id = ?', (signal_id,)).fetchone()
        conn.close()
        if row:
            cloud_backup.push('signal', [dict(row)])


def _list_cols(conn) -> str:
    # 列表不帶整包盤面（很大），只帶「有沒有盤面」
    cols = [r[1] for r in conn.execute('PRAGMA table_info(signals)') if r[1] not in ('snapshot', 'data_sop')]
    return ', '.join(cols) + ', (snapshot IS NOT NULL) AS has_snapshot'


def get_closed_signals(strategy: str, start_ms: int = None, end_ms: int = None, limit: int = 500) -> list:
    """已結單（照結單時間 closed_at 篩日期）：首頁「已結單」選日期用。"""
    with _lock:
        conn = get_connection()
        cols = _list_cols(conn)
        q = f"SELECT {cols} FROM signals WHERE strategy = ? AND status NOT IN ('open', 'invalid')"
        args = [strategy]
        if start_ms is not None:
            q += " AND COALESCE(closed_at, detected_at) >= ?"
            args.append(int(start_ms))
        if end_ms is not None:
            q += " AND COALESCE(closed_at, detected_at) < ?"
            args.append(int(end_ms))
        q += " ORDER BY COALESCE(closed_at, detected_at) DESC LIMIT ?"
        args.append(int(limit))
        rows = conn.execute(q, args).fetchall()
        conn.close()
    return [dict(r) for r in rows]


def get_recent_signals(limit: int = 100, strategy: str = None) -> list:
    with _lock:
        conn = get_connection()
        cols = _list_cols(conn)
        if strategy:
            rows = conn.execute(
                f"SELECT {cols} FROM signals WHERE strategy = ? AND status != 'invalid' ORDER BY detected_at DESC LIMIT ?", (strategy, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {cols} FROM signals WHERE status != 'invalid' ORDER BY detected_at DESC LIMIT ?", (limit,)
            ).fetchall()
        conn.close()
        return [dict(row) for row in rows]


def get_symbol_trades(symbol_base: str, strategy: str = None, timeframe: str = None,
                      start_ms: int = None, end_ms: int = None, limit: int = 300) -> list:
    """某個幣的訊號（統計頁「幣種進出場」用），新到舊。symbol_base 例如 'SOL'。"""
    q = ("SELECT id, symbol, direction, entry_price, sl_price, tp_price, status, candle_time, detected_at, closed_at, "
         "timeframe, total_score, score_max, lights, data_brief, mfe_r, mae_r, warning FROM signals WHERE symbol LIKE ? "
         "AND status != 'invalid'")
    params = [symbol_base + '/%']
    if strategy:
        q += ' AND strategy = ?'
        params.append(strategy)
    if timeframe:
        q += ' AND (timeframe = ? OR timeframe IS NULL)' if timeframe == '5m' else ' AND timeframe = ?'
        params.append(timeframe)
    if start_ms is not None:
        q += ' AND detected_at >= ?'
        params.append(start_ms)
    if end_ms is not None:
        q += ' AND detected_at <= ?'
        params.append(end_ms)
    q += ' ORDER BY candle_time DESC LIMIT ?'
    params.append(limit)
    with _lock:
        conn = get_connection()
        rows = conn.execute(q, params).fetchall()
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        for k in ('lights', 'data_brief'):
            try:
                d[k] = json.loads(d[k]) if d.get(k) else None
            except Exception:
                d[k] = None
        d['r'] = round(_row_r_multiple(d), 2) if d['status'] in ('tp_hit', 'sl_hit') else None
        out.append(d)
    return out


def get_signal(signal_id: int):
    with _lock:
        conn = get_connection()
        row = conn.execute('SELECT * FROM signals WHERE id = ?', (signal_id,)).fetchone()
        conn.close()
        return dict(row) if row else None


def signals_missing_snapshot(since_ms: int, until_ms: int) -> list:
    """這段時間出現、但還沒有盤面紀錄的訊號（例如伺服器剛好重開，背景紀錄沒做完）。"""
    with _lock:
        conn = get_connection()
        rows = conn.execute('SELECT id, symbol, timeframe, candle_time, detected_at, lights, data_sop FROM signals '
                            'WHERE snapshot IS NULL AND detected_at >= ? AND detected_at <= ? ORDER BY id',
                            (since_ms, until_ms)).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def set_snapshot(signal_id: int, part: dict):
    """把盤面紀錄合併進這筆訊號（新的欄位蓋掉舊的），並備份到雲端。"""
    with _lock:
        conn = get_connection()
        row = conn.execute('SELECT snapshot FROM signals WHERE id = ?', (signal_id,)).fetchone()
        if row is None:
            conn.close()
            return
        try:
            cur = json.loads(row['snapshot']) if row['snapshot'] else {}
        except Exception:
            cur = {}
        cur.update(part)
        conn.execute('UPDATE signals SET snapshot = ? WHERE id = ?', (json.dumps(cur, ensure_ascii=False), signal_id))
        conn.commit()
        full = conn.execute('SELECT * FROM signals WHERE id = ?', (signal_id,)).fetchone()
        conn.close()
    if full:
        cloud_backup.push('signal', [dict(full)])


def set_lights(signal_id: int, lights: dict):
    """記下這筆訊號當下的偏見紅綠燈，並備份到雲端。"""
    with _lock:
        conn = get_connection()
        conn.execute('UPDATE signals SET lights = ? WHERE id = ?', (json.dumps(lights), signal_id))
        conn.commit()
        full = conn.execute('SELECT * FROM signals WHERE id = ?', (signal_id,)).fetchone()
        conn.close()
    if full:
        cloud_backup.push('signal', [dict(full)])


def set_data_sop(signal_id: int, analysis: dict):
    """記下這筆訊號當下的數據分析（完整＋精簡），並備份到雲端。"""
    brief = None
    if analysis and analysis.get('ok'):
        t = analysis.get('text') or {}
        brief = {'b': analysis.get('bias'), 'st': analysis.get('strength'), 'p': analysis.get('score'),
                 'h': t.get('head'), 's': t.get('short'), 'sc': analysis.get('spot_confirm'), 'rv': analysis.get('rule'),
                 'fl': analysis.get('flags'),
                 'v': [[v.get('k'), v.get('name'), v.get('pts'), v.get('st') or '', v.get('why') or ''] for v in analysis.get('votes') or []]}
    elif analysis:
        brief = {'b': None, 'h': '數據無資料', 's': [analysis.get('error') or '抓不到'], 'na': True}
    if brief is not None and analysis and isinstance(analysis.get('v2'), dict):
        brief['v2'] = analysis['v2']      # 新版數據 SOP 的狀態（分數每次重算）
    with _lock:
        conn = get_connection()
        conn.execute('UPDATE signals SET data_sop = ?, data_brief = ? WHERE id = ?',
                     (json.dumps(analysis, ensure_ascii=False), json.dumps(brief, ensure_ascii=False), signal_id))
        conn.commit()
        full = conn.execute('SELECT * FROM signals WHERE id = ?', (signal_id,)).fetchone()
        conn.close()
    if full:
        cloud_backup.push('signal', [dict(full)])


def rebrief_old():
    """把舊規則存下來的數據分析，改用目前的計分規則重算一次（開機跑一次；規則版本不一樣的才重算）。"""
    try:
        with _lock:
            conn = get_connection()
            rows = conn.execute("SELECT id, data_sop FROM signals WHERE data_sop IS NOT NULL "
                                "AND (data_brief IS NULL OR data_brief NOT LIKE ?)", (f'%"rv": {data_sop.RULE_VER}%',)).fetchall()
            conn.close()
        n = 0
        for r in rows:
            try:
                a = json.loads(r['data_sop'])
            except Exception:
                continue
            if a and a.get('ok'):
                set_data_sop(r['id'], data_sop.rescore(a))
                n += 1
        if n:
            logger.info(f'[數據分析] 舊紀錄改用計分制重算 {n} 筆')
    except Exception as e:
        logger.warning(f'[數據分析] 舊紀錄重算失敗: {e}')


def update_excursion(signal_id: int, mfe_r: float, mae_r: float):
    """更新進場後最大有利／不利幅度（R）。只在變大時才寫，結單時會跟著備份。"""
    with _lock:
        conn = get_connection()
        conn.execute('UPDATE signals SET mfe_r = ?, mae_r = ? WHERE id = ?', (mfe_r, mae_r, signal_id))
        conn.commit()
        conn.close()


LIGHT_TFS = ('15m', '30m', '1h', '4h', '1d')
LIGHT_NAMES = {'15m': '15m', '30m': '30m', '1h': '1H', '4h': '4H', '1d': 'D'}


def _lights_stats(rows) -> dict:
    """紅綠燈統計：順勢燈數 0~5 各自的勝率，以及每個時區順勢／逆勢的勝率。只算有記錄燈號的訊號。"""
    by_count = {}
    by_tf = {tf: {'with': [0, 0, 0.0], 'against': [0, 0, 0.0]} for tf in LIGHT_TFS}
    n = 0
    for r in rows:
        try:
            lights = json.loads(r['lights']) if r['lights'] else None
        except Exception:
            lights = None
        if not lights:
            continue
        n += 1
        want = 1 if r['direction'] == 'long' else -1
        win = r['status'] == 'tp_hit'
        rm = _row_r_multiple(r)
        aligned = 0
        for tf in LIGHT_TFS:
            v = lights.get(tf)
            if v not in (1, -1):
                continue
            key = 'with' if v == want else 'against'
            if v == want:
                aligned += 1
            b = by_tf[tf][key]
            b[0] += 1
            b[1] += 1 if win else 0
            b[2] += rm
        c = by_count.setdefault(aligned, [0, 0, 0.0])
        c[0] += 1
        c[1] += 1 if win else 0
        c[2] += rm

    def pack(b):
        return {'total': b[0], 'win_rate': (b[1] / b[0] * 100) if b[0] else 0.0, 'r': b[2]}

    return {
        'n': n,
        'by_count': [dict(pack(by_count[k]), label=f'{k} 顆順勢') for k in sorted(by_count, reverse=True)],
        'by_tf': [{'tf': LIGHT_NAMES[tf], 'with': pack(by_tf[tf]['with']), 'against': pack(by_tf[tf]['against'])}
                  for tf in LIGHT_TFS],
    }


def symbol_to_tradingview(symbol: str) -> str:
    import stocks
    tv = stocks.tv_symbol(symbol)
    if tv:
        return tv
    base_quote = symbol.split(':')[0]
    compact = base_quote.replace('/', '')
    return f'BINGX:{compact}.P'


def get_symbol_state(symbol: str):
    with _lock:
        conn = get_connection()
        row = conn.execute(
            'SELECT state_json, last_candle_time FROM symbol_state WHERE symbol = ?',
            (symbol,)
        ).fetchone()
        conn.close()
        if row is None:
            return None
        return row['state_json'], row['last_candle_time']


def save_symbol_state(symbol: str, state_json: str, last_candle_time: int, updated_at: int):
    with _lock:
        conn = get_connection()
        conn.execute('''
            INSERT INTO symbol_state (symbol, state_json, last_candle_time, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                state_json = excluded.state_json,
                last_candle_time = excluded.last_candle_time,
                updated_at = excluded.updated_at
        ''', (symbol, state_json, last_candle_time, updated_at))
        conn.commit()
        conn.close()


def save_scan_symbols(symbols: list, updated_at: int):
    with _lock:
        conn = get_connection()
        conn.execute('''
            INSERT INTO scan_state (id, symbols_json, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                symbols_json = excluded.symbols_json,
                updated_at = excluded.updated_at
        ''', (json.dumps(symbols), updated_at))
        conn.commit()
        conn.close()


def get_scan_symbols_cached():
    with _lock:
        conn = get_connection()
        row = conn.execute('SELECT symbols_json, updated_at FROM scan_state WHERE id = 1').fetchone()
        conn.close()
        if row is None:
            return [], None
        return json.loads(row['symbols_json']), row['updated_at']


# ==================== 進階統計（統計頁第二批）====================
_WEEK = ['一', '二', '三', '四', '五', '六', '日']
_SESS = [('A', 'A段 8-12'), ('M', 'M段 12-16'), ('D', 'D段 16-20'), ('X', 'X段 20-24'), ('N1', '半夜 0-4'), ('N2', '凌晨 4-8')]
_HOLD = [(30, '30 分內'), (60, '30 分～1 小時'), (120, '1～2 小時'), (240, '2～4 小時'), (480, '4～8 小時'), (None, '8 小時以上')]


def _tw_hour(ms):
    return int((ms // 3_600_000 + 8) % 24)


WARN_TYPES = [('done', '偏見已完成'), ('daily', '日線偏見逆勢'), ('h4last', '4H 最後 1 小時（回調段）'), ('other', '其他警示')]
WARN_NAME = dict(WARN_TYPES)


def warn_types(text) -> list:
    """把訊號的警示文字拆成種類代號：done 偏見已完成、daily 日線偏見逆勢、h4last 4H 最後 1 小時、other 其他（舊版字樣）。"""
    if not text:
        return []
    out = set()
    for part in str(text).replace(';', '；').split('；'):
        part = part.strip()
        if not part:
            continue
        if '偏見已完成' in part:
            out.add('done')
        elif '日線偏見逆勢' in part:
            out.add('daily')
        elif '最後 1 小時' in part or '最後1小時' in part:
            out.add('h4last')
        else:
            out.add('other')
    return [k for k, _ in WARN_TYPES if k in out]


def _sess_code(h):
    return 'A' if 8 <= h < 12 else 'M' if 12 <= h < 16 else 'D' if 16 <= h < 20 else 'X' if 20 <= h < 24 else 'N1' if h < 4 else 'N2'


class _G:
    """一個分組：筆數、贏幾筆、總 R。"""
    __slots__ = ('n', 'w', 'r')

    def __init__(self):
        self.n, self.w, self.r = 0, 0, 0.0

    def add(self, win, rm):
        self.n += 1
        self.w += 1 if win else 0
        self.r += rm

    def out(self, label=None):
        d = {'n': self.n, 'win_rate': (self.w / self.n * 100) if self.n else None, 'r': round(self.r, 2)}
        if label is not None:
            d['label'] = label
        return d


def _dir_table(groups, order):
    """[{label, long:{...}, short:{...}, all:{...}}]，只列有資料的列。"""
    out = []
    for key, label in order:
        g = groups.get(key)
        if not g:
            continue
        row = {'label': label, 'long': g['long'].out(), 'short': g['short'].out(), 'all': g['all'].out()}
        if row['all']['n']:
            out.append(row)
    return out


def _dir_add(groups, key, direction, win, rm):
    g = groups.setdefault(key, {'long': _G(), 'short': _G(), 'all': _G()})
    g[direction if direction in ('long', 'short') else 'long'].add(win, rm)
    g['all'].add(win, rm)


def _score_label(ts, smax):
    if ts is None:
        return '無分數'
    if (smax or 40) != 100:
        return '舊版分數'
    return '70-100' if ts >= 70 else '50-69' if ts >= 50 else '30-49' if ts >= 30 else '0-29'


def mix_for_row(r):
    """一筆訊號的「分數含數據」（測試）。要有 3+1 新版分數（滿分 100）才算；沒有數據的，數據部分給中間分。"""
    try:
        if r['total_score'] is None or (r['score_max'] or 0) != 100:
            return None
        detail = json.loads(r['score_detail']) if r['score_detail'] else []
        a = json.loads(r['data_sop']) if r['data_sop'] else None
        ok = bool(a and a.get('ok'))
        sv = data_sop.score_votes(a) if ok else {}
        try:
            import stocks
            stk = stocks.is_stock(r['symbol'])
        except Exception:
            stk = False
        return data_sop.mix_score(r['total_score'], r['score_max'], detail, sv.get('votes') or [], r['direction'], ok, sv.get('flags'),
                                  v2=a.get('v2') if a else None, stock=stk)
    except Exception:
        return None


def _extra_stats(rows) -> dict:
    ls = {'long': _G(), 'short': _G()}
    sess, hours, week = {}, {}, {}
    hold = {'win': {}, 'loss': {}}
    hold_min = {'win': [], 'loss': []}
    rel = {}
    oi_state, ls_read, funding = {}, {}, {}
    cvd_type = {'new': {}, 'old': {}}     # 背離分新規則（左右 4 根）、舊規則（左右 2 根）
    cvd_align = {'new': {}, 'old': {}}    # 背離跟訊號同方向／反方向／沒背離
    cvd_tr = {}
    quad = {'1h': {}, '4h': {}, '24h': {}}
    zone = {'1h': {}, '4h': {}, '24h': {}}
    divdown = {}
    lights_x = {}
    score_x = {}
    bias_done = {}
    bias_d_tbl = {}                      # 日線偏見：順勢／逆勢／無偏見
    retest_tbl = {}                      # 回採進場／突破當根
    warn_any, warn_by, warn_n = {}, {k: {} for k, _ in WARN_TYPES}, {}
    cmp_o, cmp_m = {}, {}
    mfe_loss, mae_win = {}, {}
    mfe_vals, mae_vals = [], []
    streak = {'win_max': 0, 'loss_max': 0, 'cur': 0, 'cur_type': None}
    peak = dd = acc = 0.0
    run_type, run_len = None, 0
    n_data = 0

    for r in rows:
        win = r['status'] == 'tp_hit'
        rm = _row_r_multiple(r)
        d = r['direction']
        ls.setdefault(d, _G()).add(win, rm)

        # 分數含數據（測試）：跟原本的分數同一批單子比
        mx = mix_for_row(r)
        if mx is not None:
            cmp_o.setdefault(_score_label(r['total_score'], r['score_max']), _G()).add(win, rm)
            cmp_m.setdefault(_score_label(mx['total'], 100), _G()).add(win, rm)

        # 連勝連敗、最大回撤
        t = 'win' if win else 'loss'
        run_len = run_len + 1 if t == run_type else 1
        run_type = t
        streak[t + '_max'] = max(streak[t + '_max'], run_len)
        acc += rm
        peak = max(peak, acc)
        dd = max(dd, peak - acc)

        ct = r['candle_time'] or r['detected_at']
        h = _tw_hour(ct)
        sess.setdefault(_sess_code(h), _G()).add(win, rm)
        hours.setdefault(h, _G()).add(win, rm)
        wd = int(((ct + 8 * 3_600_000) // 86_400_000 + 3) % 7)   # 台灣日期的星期（0＝週一；1970/1/1 是週四）
        week.setdefault(wd, _G()).add(win, rm)

        if r['closed_at'] and r['detected_at']:
            mins = max(0, (r['closed_at'] - r['detected_at']) / 60_000)
            hold_min[t].append(mins)
            for lim, lab in _HOLD:
                if lim is None or mins < lim:
                    hold[t][lab] = hold[t].get(lab, 0) + 1
                    break

        try:   # 日線偏見順勢還是逆勢（從評分明細）
            bd = next((it.get('n') for it in (json.loads(r['score_detail']) if r['score_detail'] else [])
                       if isinstance(it, dict) and it.get('k') == 'bias_d'), None)
        except Exception:
            bd = None
        bdk = {'順勢': 'with', '逆勢': 'against', '無偏見': 'none'}.get(bd)
        if bdk:
            _dir_add(bias_d_tbl, bdk, d, win, rm)
        rt = r['retest'] if 'retest' in r.keys() else None
        if rt is not None:
            _dir_add(retest_tbl, 'retest' if rt else 'break', d, win, rm)

        done = bool(r['warning'] and '偏見已完成' in r['warning'])
        bias_done.setdefault('已完成' if done else '未完成', _G()).add(win, rm)
        wt = warn_types(r['warning'])
        warn_any.setdefault(bool(wt), _G()).add(win, rm)
        for k, _ in WARN_TYPES:
            warn_by[k].setdefault(k in wt, _G()).add(win, rm)
        warn_n.setdefault(min(len(wt), 3), _G()).add(win, rm)

        # 進場後最大有利／不利幅度
        if r['mfe_r'] is not None and not win:
            v = r['mfe_r']
            lab = '0～0.25R' if v < 0.25 else '0.25～0.5R' if v < 0.5 else '0.5～0.75R' if v < 0.75 else '0.75R 以上（差一點止盈）'
            mfe_loss[lab] = mfe_loss.get(lab, 0) + 1
            mfe_vals.append(v)
        if r['mae_r'] is not None and win:
            v = r['mae_r']
            lab = '0～0.25R' if v < 0.25 else '0.25～0.5R' if v < 0.5 else '0.5～0.75R' if v < 0.75 else '0.75R 以上（差一點止損）'
            mae_win[lab] = mae_win.get(lab, 0) + 1
            mae_vals.append(v)

        # 紅綠燈順勢燈數
        lg = None
        try:
            lights = json.loads(r['lights']) if r['lights'] else None
        except Exception:
            lights = None
        if lights:
            want = 1 if d == 'long' else -1
            k = sum(1 for tf in LIGHT_TFS if lights.get(tf) == want)
            lg = '順勢 4-5 顆' if k >= 4 else '2-3 顆' if k >= 2 else '逆勢 0-1 顆'

        # 數據
        a = None
        try:
            a = json.loads(r['data_sop']) if r['data_sop'] else None
        except Exception:
            a = None
        if not a:
            continue
        if not a.get('ok'):
            rel.setdefault('na', _G()).add(win, rm)
            continue
        n_data += 1
        if True:                         # 一律用目前的計分規則重算（只算分數，出錯就照舊）
            try:
                a = {**a, **data_sop.score_votes(a)}
            except Exception:
                pass
        b = a.get('bias')
        rk = 'none' if not b else ('support' if b == d else 'oppose')
        rel.setdefault(rk + ('_' + (a.get('strength') or 'weak') if b else ''), _G()).add(win, rm)
        _dir_add(oi_state, (a.get('oi') or {}).get('state') or 'na', d, win, rm)
        c = (a.get('cvd') or {}).get('contract')
        dvk = 'new' if data_sop.div_ver(a) >= 2 else 'old'
        _dir_add(cvd_type[dvk], c['key'] if c else 'none', d, win, rm)
        cvd_align[dvk].setdefault('none' if not c else ('same' if c.get('dir') == d else 'opp'), _G()).add(win, rm)
        ctk = (a.get('cvd_trend') or {}).get('key')
        if ctk:
            _dir_add(cvd_tr, ctk, d, win, rm)
        lsr = a.get('ls') or {}
        _dir_add(ls_read, ('na' if lsr.get('now') is None else ('with' if lsr.get('favors') == d else 'against' if lsr.get('favors') else 'neutral')), d, win, rm)
        fr = a.get('funding')
        _dir_add(funding, 'na' if fr is None else ('pos' if fr > 0 else 'neg' if fr < 0 else 'zero'), d, win, rm)
        for w in ('1h', '4h', '24h'):
            q = (a.get('quadrant') or {}).get(w)
            if q:
                _dir_add(quad[w], q, d, win, rm)
            z = (a.get('zone') or {}).get(w)
            if z is not None:
                _dir_add(zone[w], 'in' if z else 'out', d, win, rm)
        if c:
            _dir_add(divdown, 'yes' if a.get('div_but_oi_down') else 'no', d, win, rm)
        if lg:
            lights_x.setdefault((lg, rk), _G()).add(win, rm)
        score_x.setdefault((_score_label(r['total_score'], r['score_max']), rk), _G()).add(win, rm)

    rel_order = [('support_strong', '數據支持（強）'), ('support_weak', '數據支持（弱）'), ('none', '數據無偏見'),
                 ('oppose_weak', '數據反方向（弱）'), ('oppose_strong', '數據反方向（強）'), ('na', '無數據')]
    cols = [('support', '支持'), ('none', '無偏見'), ('oppose', '反方向')]

    def cross(store, row_labels):
        out = []
        for rl in row_labels:
            cells = {ck: (store[(rl, ck)].out() if (rl, ck) in store else {'n': 0, 'win_rate': None, 'r': 0}) for ck, _ in cols}
            if any(cells[ck]['n'] for ck, _ in cols):
                out.append({'label': rl, 'cells': cells})
        return out

    def med(v):
        if not v:
            return None
        v = sorted(v)
        return round(v[len(v) // 2], 1)

    q_order = [('Q1', 'Q1 多頭建倉（OI↑ 價↑）'), ('Q2', 'Q2 空頭平倉（OI↓ 價↑）'), ('Q3', 'Q3 多頭平倉（OI↓ 價↓）'), ('Q4', 'Q4 空頭建倉（OI↑ 價↓）')]
    return {
        'n_data': n_data,
        'long_short': [ls['long'].out('做多'), ls['short'].out('做空')],
        'streak': {'win_max': streak['win_max'], 'loss_max': streak['loss_max'],
                   'current': run_len, 'current_type': run_type, 'max_dd': round(dd, 2)},
        'session': [sess[k].out(lab) for k, lab in _SESS if k in sess],
        'hours': [hours[h].out(f'{h:02d}點') for h in range(24) if h in hours],
        'weekday': [week[i].out('週' + _WEEK[i]) for i in range(7) if i in week],
        'hold': {'win': [{'label': lab, 'n': hold['win'].get(lab, 0)} for _, lab in _HOLD],
                 'loss': [{'label': lab, 'n': hold['loss'].get(lab, 0)} for _, lab in _HOLD],
                 'win_median': med(hold_min['win']), 'loss_median': med(hold_min['loss'])},
        'bias_done': [bias_done[k].out(k) for k in ('未完成', '已完成') if k in bias_done],
        'bias_d': _dir_table(bias_d_tbl, [('with', '順勢'), ('against', '逆勢'), ('none', '無偏見')]),
        'retest': _dir_table(retest_tbl, [('retest', '🔁 回採進場'), ('break', '⚡ 突破當根')]),
        'score_cmp': [{'label': k, 'orig': cmp_o[k].out() if k in cmp_o else {'n': 0, 'win_rate': None, 'r': 0},
                       'mix': cmp_m[k].out() if k in cmp_m else {'n': 0, 'win_rate': None, 'r': 0}}
                      for k in ('70-100', '50-69', '30-49', '0-29') if k in cmp_o or k in cmp_m],
        'warn': [{'label': lab, 'with': g[True].out() if True in g else {'n': 0, 'win_rate': None, 'r': 0},
                  'without': g[False].out() if False in g else {'n': 0, 'win_rate': None, 'r': 0}}
                 for lab, g in [('任何一種警示', warn_any)] + [(WARN_NAME[k], warn_by[k]) for k, _ in WARN_TYPES]
                 if g.get(True)],
        'warn_n': [warn_n[k].out(('沒有警示' if k == 0 else f'{k} 個警示' if k < 3 else '3 個以上')) for k in range(4) if k in warn_n],
        'excursion': {
            'loss_mfe': [{'label': k, 'n': mfe_loss.get(k, 0)} for k in ('0～0.25R', '0.25～0.5R', '0.5～0.75R', '0.75R 以上（差一點止盈）')],
            'win_mae': [{'label': k, 'n': mae_win.get(k, 0)} for k in ('0～0.25R', '0.25～0.5R', '0.5～0.75R', '0.75R 以上（差一點止損）')],
            'loss_mfe_avg': round(sum(mfe_vals) / len(mfe_vals), 2) if mfe_vals else None,
            'win_mae_avg': round(sum(mae_vals) / len(mae_vals), 2) if mae_vals else None,
        },
        'data_rel': [rel[k].out(lab) for k, lab in rel_order if k in rel],
        'oi_state': _dir_table(oi_state, [('rising', 'OI 持續上升'), ('flat', 'OI 沒什麼變化'), ('falling', 'OI 下降'), ('na', '無資料')]),
        'cvd_type': {v: _dir_table(cvd_type[v], [('sell_absorb', '賣單被吸收（偏多）'), ('buy_absorb', '買單被吸收（偏空）'),
                                                 ('sell_exhaust', '賣方疲乏（偏多）'), ('buy_exhaust', '買方疲乏（偏空）'), ('none', '沒有背離')])
                     for v in ('new', 'old')},
        'cvd_align': {v: {k: (cvd_align[v][k].out() if k in cvd_align[v] else {'n': 0, 'win_rate': None, 'r': 0})
                          for k in ('same', 'opp', 'none')} for v in ('new', 'old')},
        'div_need': 30,
        'cvd_trend': _dir_table(cvd_tr, [('up_ok', '同步上漲（健康）'), ('down_ok', '同步下跌（健康）'), ('up_weak', '價漲、CVD 沒跟'),
                                         ('down_weak', '價跌、CVD 沒跟'), ('flat_sell_absorb', '橫盤、賣單被吸收'),
                                         ('flat_buy_absorb', '橫盤、買單被吸收'), ('none', '沒有明顯方向')]),
        'div_oi_down': _dir_table(divdown, [('yes', '有背離但 OI 下降'), ('no', '有背離、OI 沒下降')]),
        'ls_read': _dir_table(ls_read, [('with', '多空比對訊號有利'), ('neutral', '多空比中性'), ('against', '多空比對訊號不利'), ('na', '無資料')]),
        'funding': _dir_table(funding, [('pos', '資金費率正（多付空）'), ('neg', '資金費率負（空付多）'), ('zero', '資金費率 0'), ('na', '無資料')]),
        'quadrant': {w: _dir_table(quad[w], q_order) for w in ('1h', '4h', '24h')},
        'zone': {w: _dir_table(zone[w], [('in', '在主力建倉區'), ('out', '不在')]) for w in ('1h', '4h', '24h')},
        'lights_x': cross(lights_x, ['順勢 4-5 顆', '2-3 顆', '逆勢 0-1 顆']),
        'score_x': cross(score_x, ['70-100', '50-69', '30-49', '0-29', '舊版分數', '無分數']),
    }


def _row_r_multiple(r) -> float:
    entry = r['entry_price']
    sl = r['sl_price']
    tp = r['tp_price']
    direction = r['direction']
    is_win = r['status'] == 'tp_hit'
    exit_price = tp if is_win else sl
    if exit_price is None:
        return 0.0
    if direction == 'long':
        risk = entry - sl
        reward = exit_price - entry
    else:
        risk = sl - entry
        reward = entry - exit_price
    if risk == 0:
        return 0.0
    return reward / risk


# 統計不算的幣（跟掃描拿掉的幣同一份，app.py 開機時設定）：這些幣以前的單也不算進統計頁、績效分析
STATS_EXCLUDE = set()


def stats_excluded(symbol) -> bool:
    return bool(symbol) and symbol.split('/')[0].upper() in STATS_EXCLUDE


def get_stats(start_ms: int = None, end_ms: int = None, strategy: str = None, timeframe: str = None):
    # 只取算統計需要的欄位 (不抓很長的 score_detail 文字，比較快)
    query = ("SELECT id, symbol, direction, entry_price, sl_price, tp_price, status, total_score, score_max, lights, "
             "candle_time, detected_at, closed_at, warning, data_sop, mfe_r, mae_r, timeframe, score_detail, retest "
             "FROM signals WHERE status IN ('tp_hit', 'sl_hit')")
    params = []
    if strategy:
        query += " AND strategy = ?"
        params.append(strategy)
    if timeframe:
        if timeframe == '5m':   # 很早期的訊號沒有記週期，那時只掃 5m
            query += " AND (timeframe = ? OR timeframe IS NULL)"
        else:
            query += " AND timeframe = ?"
        params.append(timeframe)
    if start_ms is not None:
        query += " AND detected_at >= ?"
        params.append(start_ms)
    if end_ms is not None:
        query += " AND detected_at <= ?"
        params.append(end_ms)

    query += " ORDER BY COALESCE(closed_at, detected_at) ASC, id ASC"

    with _lock:
        conn = get_connection()
        rows = conn.execute(query, params).fetchall()
        conn.close()
    rows = [r for r in rows if not stats_excluded(r['symbol'])]

    if not rows:
        return {'total': 0, 'wins': 0, 'losses': 0, 'win_rate': 0.0, 'total_r': 0.0,
                'curve': [], 'by_score': [], 'by_lights': {'n': 0, 'by_count': [], 'by_tf': []},
                'extra': _extra_stats([])}, []

    by_symbol = {}
    total_r = 0.0
    wins = 0
    curve = []
    buckets = {}   # 分數區間 -> {'total','wins','r'}
    trades = []    # 統計頁視覺化用：每筆 [訊號時間(分鐘), 做多1/做空0, 贏1/輸0, R, 最多賺R, 最多賠R, 幣]
    _disp = __import__('stocks').display

    for r in rows:
        r_mult = _row_r_multiple(r)
        is_win = r['status'] == 'tp_hit'
        total_r += r_mult
        curve.append(round(total_r, 3))
        trades.append([int((r['candle_time'] or r['detected_at'] or 0) // 60000), 1 if r['direction'] == 'long' else 0,
                       1 if is_win else 0, round(r_mult, 2),
                       None if r['mfe_r'] is None else round(r['mfe_r'], 2), None if r['mae_r'] is None else round(r['mae_r'], 2),
                       _disp(r['symbol'])])
        if is_win:
            wins += 1

        ts = r['total_score']
        smax = r['score_max'] or 40
        if ts is None:
            label = '無分數'
        elif smax == 100:
            if ts >= 70:
                label = '70-100'
            elif ts >= 50:
                label = '50-69'
            elif ts >= 30:
                label = '30-49'
            else:
                label = '0-29'
        else:
            if ts >= 30:
                label = '30-40'
            elif ts >= 20:
                label = '20-29'
            elif ts >= 10:
                label = '10-19'
            else:
                label = '0-9'
        b = buckets.setdefault(label, {'total': 0, 'wins': 0, 'r': 0.0})
        b['total'] += 1
        b['wins'] += 1 if is_win else 0
        b['r'] += r_mult

        sym = r['symbol']
        if sym not in by_symbol:
            by_symbol[sym] = {'total': 0, 'wins': 0, 'r': 0.0}
        by_symbol[sym]['total'] += 1
        by_symbol[sym]['wins'] += 1 if is_win else 0
        by_symbol[sym]['r'] += r_mult

    total = len(rows)
    order = ['70-100', '50-69', '30-49', '0-29', '30-40', '20-29', '10-19', '0-9', '無分數']
    by_score = [
        {'label': k, 'total': buckets[k]['total'],
         'win_rate': buckets[k]['wins'] / buckets[k]['total'] * 100,
         'r': buckets[k]['r']}
        for k in order if k in buckets
    ]
    overall = {
        'total': total,
        'wins': wins,
        'losses': total - wins,
        'win_rate': (wins / total * 100) if total else 0.0,
        'total_r': total_r,
        'curve': curve[-300:],
        'by_score': by_score,
        'by_lights': _lights_stats(rows),
        'extra': _extra_stats(rows),
        'trades': trades[-3000:],
    }

    per_symbol = []
    for sym, d in by_symbol.items():
        per_symbol.append({
            'symbol': __import__('stocks').display(sym),
            'total': d['total'],
            'win_rate': (d['wins'] / d['total'] * 100) if d['total'] else 0.0,
            'r': d['r'],
        })
    per_symbol.sort(key=lambda x: x['r'], reverse=True)

    return overall, per_symbol


def get_open_signal_for_symbol(symbol: str, strategy: str = 'xuan'):
    """這個幣目前有沒有未平倉訊號 (查幣功能用)，沒有回傳 None。"""
    with _lock:
        conn = get_connection()
        row = conn.execute(
            "SELECT symbol, direction, entry_price, sl_price, tp_price, detected_at, total_score, score_max "
            "FROM signals WHERE symbol = ? AND strategy = ? AND status = 'open' "
            "ORDER BY detected_at DESC LIMIT 1", (symbol, strategy)
        ).fetchone()
        conn.close()
        return dict(row) if row else None


# ---------------------------------------------------------------- 開機時從雲端（Supabase）抓回訊號紀錄
def restore_from_cloud() -> dict:
    """把雲端備份的訊號、TV 警報放回本機 SQLite。本機已經有的不重複加；雲端已結束的單會把本機狀態更新成結束。"""
    if not cloud_backup.enabled():
        return {'enabled': False}
    sigs = cloud_backup.fetch_all('signal')
    tvs = cloud_backup.fetch_all('tv_alert')
    added_s = added_t = 0
    with _lock:
        conn = get_connection()
        s_cols = [r[1] for r in conn.execute('PRAGMA table_info(signals)') if r[1] != 'id']
        t_cols = [r[1] for r in conn.execute('PRAGMA table_info(tv_alerts)') if r[1] != 'id']
        for d in sorted(sigs, key=lambda x: x.get('detected_at') or 0):
            cols = [c for c in s_cols if c in d]
            cur = conn.execute(f'INSERT OR IGNORE INTO signals ({",".join(cols)}) VALUES ({",".join("?" * len(cols))})',
                               [d[c] for c in cols])
            if cur.rowcount:
                added_s += 1
            elif d.get('status') and d.get('status') != 'open':
                conn.execute("UPDATE signals SET status = ?, closed_at = ? WHERE symbol = ? AND direction = ? AND candle_time = ? "
                             "AND strategy = ? AND COALESCE(timeframe, '') = COALESCE(?, '') AND status = 'open'",
                             (d['status'], d.get('closed_at'), d['symbol'], d['direction'], d['candle_time'],
                              d.get('strategy') or 'xuan', d.get('timeframe')))
            if d.get('tv_confirmed'):
                conn.execute("UPDATE signals SET tv_confirmed = 1 WHERE symbol = ? AND direction = ? AND candle_time = ? "
                             "AND strategy = ? AND COALESCE(timeframe, '') = COALESCE(?, '')",
                             (d['symbol'], d['direction'], d['candle_time'], d.get('strategy') or 'xuan', d.get('timeframe')))
        for d in sorted(tvs, key=lambda x: x.get('received_at') or 0):
            cols = [c for c in t_cols if c in d]
            cur = conn.execute(f'INSERT OR IGNORE INTO tv_alerts ({",".join(cols)}) VALUES ({",".join("?" * len(cols))})',
                               [d[c] for c in cols])
            added_t += cur.rowcount
        conn.commit()
        conn.close()
    added_f = _restore_flow_events()
    return {'enabled': True, 'signals': len(sigs), 'tv_alerts': len(tvs), 'added_signals': added_s, 'added_tv_alerts': added_t,
            'flow_events': added_f}


def _restore_flow_events():
    """數據流的出現紀錄也從雲端抓回來（失敗不影響訊號紀錄）。"""
    try:
        evs = cloud_backup.fetch_all('flow_event')
    except Exception as e:
        logger.warning(f'[數據流] 雲端紀錄抓回失敗: {e}')
        return None
    added = 0
    with _lock:
        conn = get_connection()
        cols = [r[1] for r in conn.execute('PRAGMA table_info(flow_events)') if r[1] != 'id']
        for d in evs:
            cs = [c for c in cols if c in d]
            cur = conn.execute(f'INSERT OR IGNORE INTO flow_events ({",".join(cs)}) VALUES ({",".join("?" * len(cs))})',
                               [d[c] for c in cs])
            added += cur.rowcount
            if not cur.rowcount and d.get('done'):
                conn.execute('UPDATE flow_events SET done = 1, end_pct = ?, max_pct = ?, min_pct = ?, mkt_pct = ?, done_at = ? '
                             'WHERE base = ? AND ev = ? AND ts = ? AND done = 0',
                             (d.get('end_pct'), d.get('max_pct'), d.get('min_pct'), d.get('mkt_pct'), d.get('done_at'),
                              d['base'], d['ev'], d['ts']))
        conn.commit()
        conn.close()
    return added


# ---------------------------------------------------------------- 數據流：幣出現後 24 小時的表現
FLOW_COOLDOWN_MS = 24 * 3600 * 1000
FLOW_EVS = ('zone', 'Q1', 'Q2', 'Q3', 'Q4')


def add_flow_event(base, ev, ts, price, oi4, px4) -> bool:
    """記一筆「幣進入主力建倉區／某個象限」。同一個幣同一種情況 24 小時內只記一次。"""
    with _lock:
        conn = get_connection()
        hit = conn.execute('SELECT 1 FROM flow_events WHERE base = ? AND ev = ? AND ts > ? LIMIT 1',
                           (base, ev, ts - FLOW_COOLDOWN_MS)).fetchone()
        if hit:
            conn.close()
            return False
        conn.execute('INSERT OR IGNORE INTO flow_events (base, ev, ts, price, oi4, px4) VALUES (?, ?, ?, ?, ?, ?)',
                     (base, ev, ts, price, oi4, px4))
        conn.commit()
        row = conn.execute('SELECT * FROM flow_events WHERE base = ? AND ev = ? AND ts = ?', (base, ev, ts)).fetchone()
        conn.close()
    if row:
        cloud_backup.push('flow_event', [dict(row)])
    return True


def flow_pending(before_ts: int, limit: int = 15) -> list:
    with _lock:
        conn = get_connection()
        rows = conn.execute('SELECT * FROM flow_events WHERE done = 0 AND ts <= ? ORDER BY ts LIMIT ?', (before_ts, limit)).fetchall()
        conn.close()
    return [dict(r) for r in rows]


def finish_flow_event(eid, end_pct, max_pct, min_pct, mkt_pct):
    now = int(time.time() * 1000)
    with _lock:
        conn = get_connection()
        conn.execute('UPDATE flow_events SET done = 1, end_pct = ?, max_pct = ?, min_pct = ?, mkt_pct = ?, done_at = ? WHERE id = ?',
                     (end_pct, max_pct, min_pct, mkt_pct, now, eid))
        conn.commit()
        row = conn.execute('SELECT * FROM flow_events WHERE id = ?', (eid,)).fetchone()
        conn.close()
    if row:
        cloud_backup.push('flow_event', [dict(row)])


def flow_events_report(limit: int = 300) -> dict:
    """總表（每種情況一列）＋最近紀錄。"""
    with _lock:
        conn = get_connection()
        rows = [dict(r) for r in conn.execute('SELECT * FROM flow_events ORDER BY ts DESC').fetchall()]
        conn.close()
    summ = []
    for ev in FLOW_EVS:
        rs = [r for r in rows if r['ev'] == ev]
        dn = [r for r in rs if r['done'] and r['end_pct'] is not None]
        mk = [r for r in dn if r['mkt_pct'] is not None]
        avg = lambda xs: round(sum(xs) / len(xs), 3) if xs else None
        summ.append({'ev': ev, 'done': len(dn), 'pending': len(rs) - len([r for r in rs if r['done']]),
                     'up_rate': round(sum(1 for r in dn if r['end_pct'] > 0) / len(dn) * 100, 1) if dn else None,
                     'avg_end': avg([r['end_pct'] for r in dn]), 'avg_max': avg([r['max_pct'] for r in dn if r['max_pct'] is not None]),
                     'avg_min': avg([r['min_pct'] for r in dn if r['min_pct'] is not None]),
                     'avg_mkt': avg([r['mkt_pct'] for r in mk]), 'excess': avg([r['end_pct'] - r['mkt_pct'] for r in mk])})
    return {'summary': summ, 'recent': rows[:limit]}
