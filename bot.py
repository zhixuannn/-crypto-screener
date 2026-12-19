"""
自動下單（測試）：3+1 訊號 → 推播問你 → 你在確認頁按「下單」才下單。只連 BingX 模擬盤（模擬金）。

- 金鑰只從環境變數讀：BOT_BINGX_API_KEY / BOT_BINGX_SECRET（BingX API 只開「交易」，不要開提幣）。
- 只連模擬盤地址 open-api-vst.bingx.com；程式裡沒有真倉的地址，不會下到真錢。
- 3+1 和流動性兩個策略的訊號都會問。
- 下單金額在 /bot 的「下單設定」改（存在 bot_kv 的 sizing）：
    固定每單最多賠幾塊（數量＝金額 ÷ 止損距離），或固定每單保證金幾塊（數量＝保證金 × 槓桿 ÷ 價格）；確認頁可改成設定的 0.5／1／2 倍。
  止盈倍數可選 1R／1.5R／2R。
- 進場預設掛限價單在訊號的入場價（等價格回來才成交），也可以選市價；網站那筆訊號結單前沒成交就自動撤單。
- 槓桿、全倉／逐倉也在「下單設定」改；槓桿超過該幣上限就用該幣上限。逐倉時止損比爆倉價還遠就不下。
- 本金：直接看交易所的模擬金餘額（你自己把模擬金轉到只剩 1000）。保證金不夠就不推播、不下單。
- 同一個幣同一個方向已經有倉位 → 不再推播。
- 確認沒有時間限制，但現價離入場價超過止損距離的一半、價格已碰到止損／止盈、或網站那筆訊號已結單 → 作廢。
- 每筆紀錄也備份到 Supabase（screener_records，kind='bot_order'），重新部署不會不見。
"""

import json
import logging
import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import ccxt

import cloud_backup
import database

logger = logging.getLogger(__name__)

RISK_USDT = 10.0          # 每筆止損時虧多少（模擬金），預設值
RISKS = (5.0, 10.0, 20.0)   # 確認頁可選的風險
RRS = (1.0, 1.5, 2.0)       # 確認頁可選的止盈倍數
MARGIN_MODE = 'cross'       # 預設全倉（實際用「下單設定」的 margin_mode）
LEV_MAX = 100             # 槓桿上限
SIZING_DEFAULT = {'mode': 'risk', 'risk': RISK_USDT, 'margin': 20.0, 'lev': 20, 'margin_mode': 'cross'}
AMOUNT_MULTS = (0.5, 1.0, 2.0)   # 確認頁可選：設定金額的幾倍
PRICE_DRIFT = 0.5         # 現價離入場價最多可以偏「止損距離 × 0.5」
TFS = ('5m', '15m')
HOURS = (8, 24)           # 台灣時間 8:00～24:00 才問
# 預設商品（網站顯示的名字）；之後在 /bot 頁面「要跳的訊號」可以自己新增／移除、勾方向（存在 bot_kv 的 filters）
# Render 的 BOT_SYMBOLS 只當「第一次還沒存過設定」時的預設值
DEFAULT_SYMBOLS = [t.strip().upper() for t in (os.environ.get('BOT_SYMBOLS') or
                   'BTC,ETH,SOL,BNB,XRP,NEAR,NASDAQ100,SP500,DOWJONES,RUSSELL2000').split(',') if t.strip()]
BOT_SYMBOLS = set(DEFAULT_SYMBOLS)   # 舊名字留著相容；現在要用 symbol_names()
STRATS = (('ict', '3+1'), ('lict', '獵豹'))
# 統計（已結單、勝率、累積盈虧、曲線）從這個時間開始重新算：2026-12-12 22:30 台灣時間（改成只做上面 10 個商品那天）
STATS_SINCE = int(os.environ.get('BOT_STATS_SINCE') or 1797085800000)
TW = timezone(timedelta(hours=8))
VST_HOST = 'open-api-vst'

_lock = threading.Lock()
_place_lock = threading.Lock()


# ---------------------------------------------------------------- 設定
def configured() -> bool:
    return bool(os.environ.get('BOT_BINGX_API_KEY') and os.environ.get('BOT_BINGX_SECRET'))


def _client():
    """只連模擬盤的 BingX 連線。市場清單借用全站共用的那份（模擬盤地址只有永續合約，不能自己載）。"""
    import exchange_client
    ex = ccxt.bingx({'apiKey': os.environ.get('BOT_BINGX_API_KEY', ''), 'secret': os.environ.get('BOT_BINGX_SECRET', ''),
                     'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
    ex.set_sandbox_mode(True)
    if VST_HOST not in json.dumps(ex.urls.get('api')):
        raise RuntimeError('不是模擬盤地址，停止')
    pub = exchange_client.get_exchange()
    if not pub.markets:
        pub.load_markets()
    ex.set_markets(pub.markets, getattr(pub, 'currencies', None))
    return ex


def _public():
    import exchange_client
    return exchange_client.get_exchange()


# ---------------------------------------------------------------- 資料表
def init():
    with database._lock:
        conn = database.get_connection()
        old = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'bot_orders'").fetchone()
        migrate = bool(old and 'strategy' not in old[0])
        if migrate:     # 舊表：換成新欄位（同一根 K 棒 3+1 跟流動性可以各一筆）
            conn.execute('ALTER TABLE bot_orders RENAME TO bot_orders_old')
            conn.commit()
        conn.execute('''
            CREATE TABLE IF NOT EXISTS bot_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tok TEXT NOT NULL UNIQUE,
                symbol TEXT NOT NULL, direction TEXT NOT NULL, timeframe TEXT, candle_time INTEGER NOT NULL,
                strategy TEXT NOT NULL DEFAULT 'xuan',
                entry REAL, sl REAL, tp REAL, score INTEGER,
                created_at INTEGER NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                qty REAL, leverage INTEGER, fill_price REAL, order_id TEXT,
                opened_at INTEGER, closed_at INTEGER, pnl REAL, result TEXT,
                entry_type TEXT, risk REAL, rr REAL, tp_used REAL, margin_mode TEXT,
                UNIQUE(symbol, direction, candle_time, timeframe, strategy)
            )''')
        if migrate:
            cols = [r[1] for r in conn.execute('PRAGMA table_info(bot_orders_old)') if r[1] != 'id']
            conn.execute(f'INSERT OR IGNORE INTO bot_orders ({",".join(cols)}) SELECT {",".join(cols)} FROM bot_orders_old')
            conn.execute('DROP TABLE bot_orders_old')
        conn.execute('CREATE TABLE IF NOT EXISTS bot_kv (k TEXT PRIMARY KEY, v TEXT)')
        conn.commit()
        conn.close()
    _restore()


def _restore():
    if not cloud_backup.enabled():
        return
    try:
        rows = cloud_backup.fetch_all('bot_order')
        kv = cloud_backup.fetch_all('bot_kv')
    except Exception as e:
        logger.warning(f'[自動下單] 雲端紀錄抓回失敗: {e}')
        return
    with database._lock:
        conn = database.get_connection()
        cols = [r[1] for r in conn.execute('PRAGMA table_info(bot_orders)') if r[1] != 'id']
        for d in rows:
            cs = [c for c in cols if c in d]
            conn.execute(f'INSERT OR IGNORE INTO bot_orders ({",".join(cs)}) VALUES ({",".join("?" * len(cs))})',
                         [d[c] for c in cs])
        for d in kv:
            conn.execute('INSERT OR IGNORE INTO bot_kv (k, v) VALUES (?, ?)', (d.get('k'), d.get('v')))
        conn.commit()
        conn.close()


def _uid(o):
    return f"{o['symbol']}|{o['direction']}|{o['candle_time']}|{o.get('timeframe') or ''}"


def _backup(o):
    if o:
        cloud_backup.push('bot_order', [o])


def _get(tok=None, oid=None):
    with database._lock:
        conn = database.get_connection()
        r = conn.execute('SELECT * FROM bot_orders WHERE ' + ('tok = ?' if tok else 'id = ?'), (tok or oid,)).fetchone()
        conn.close()
    return dict(r) if r else None


def _update(oid, **kw):
    if not kw:
        return _get(oid=oid)
    with database._lock:
        conn = database.get_connection()
        conn.execute(f'UPDATE bot_orders SET {", ".join(k + " = ?" for k in kw)} WHERE id = ?', list(kw.values()) + [oid])
        conn.commit()
        conn.close()
    o = _get(oid=oid)
    _backup(o)
    return o


def _list(where='1=1', args=()):
    with database._lock:
        conn = database.get_connection()
        rows = conn.execute(f'SELECT * FROM bot_orders WHERE {where} ORDER BY created_at DESC', args).fetchall()
        conn.close()
    return [dict(r) for r in rows]


def enabled() -> bool:
    with database._lock:
        conn = database.get_connection()
        r = conn.execute("SELECT v FROM bot_kv WHERE k = 'enabled'").fetchone()
        conn.close()
    return (r[0] if r else '1') == '1'


def set_enabled(on: bool):
    with database._lock:
        conn = database.get_connection()
        conn.execute("INSERT OR REPLACE INTO bot_kv (k, v) VALUES ('enabled', ?)", ('1' if on else '0',))
        conn.commit()
        conn.close()
    cloud_backup.push('bot_kv', [{'k': 'enabled', 'v': '1' if on else '0'}])


# ---------------------------------------------------------------- 下單設定（金額算法、槓桿、全倉／逐倉）
def sizing() -> dict:
    with database._lock:
        conn = database.get_connection()
        r = conn.execute("SELECT v FROM bot_kv WHERE k = 'sizing'").fetchone()
        conn.close()
    try:
        d = json.loads(r[0]) if r and r[0] else {}
    except Exception:
        d = {}
    return _clean_sizing(d)


def _clean_sizing(d: dict) -> dict:
    out = dict(SIZING_DEFAULT)
    def num(k, lo, hi):
        try:
            v = float(d.get(k))
            if lo <= v <= hi:
                out[k] = round(v, 2)
        except (TypeError, ValueError):
            pass
    if d.get('mode') in ('risk', 'margin'):
        out['mode'] = d['mode']
    num('risk', 0.5, 100000)
    num('margin', 1, 1000000)
    try:
        out['lev'] = max(1, min(LEV_MAX, int(float(d.get('lev')))))
    except (TypeError, ValueError):
        pass
    if d.get('margin_mode') in ('cross', 'isolated'):
        out['margin_mode'] = d['margin_mode']
    return out


def set_sizing(d: dict) -> dict:
    cfg = _clean_sizing(d or {})
    v = json.dumps(cfg)
    with database._lock:
        conn = database.get_connection()
        conn.execute("INSERT OR REPLACE INTO bot_kv (k, v) VALUES ('sizing', ?)", (v,))
        conn.commit()
        conn.close()
    cloud_backup.push('bot_kv', [{'k': 'sizing', 'v': v}])
    return cfg


def amounts(cfg=None):
    """確認頁可選的金額（設定值的 0.5／1／2 倍）。"""
    cfg = cfg or sizing()
    base = cfg['risk'] if cfg['mode'] == 'risk' else cfg['margin']
    return [round(base * m, 2) for m in AMOUNT_MULTS]


# ---------------------------------------------------------------- 要跳「要下單嗎？」的訊號（策略、商品×方向）
def _default_filters():
    return {'strategies': {k: True for k, _ in STRATS},
            'symbols': [{'name': n, 'long': True, 'short': True} for n in DEFAULT_SYMBOLS]}


def filters() -> dict:
    with database._lock:
        conn = database.get_connection()
        r = conn.execute("SELECT v FROM bot_kv WHERE k = 'filters'").fetchone()
        conn.close()
    try:
        f = json.loads(r[0]) if r and r[0] else None
    except Exception:
        f = None
    if not isinstance(f, dict) or not isinstance(f.get('symbols'), list):
        return _default_filters()
    st = f.get('strategies') or {}
    f['strategies'] = {k: bool(st.get(k, True)) for k, _ in STRATS}
    return f


def set_filters(d: dict) -> dict:
    """存設定：商品名稱大寫、去掉重複和怪字；最多 60 個。"""
    out, seen = [], set()
    for x in (d.get('symbols') or [])[:60]:
        n = re.sub(r'[^A-Z0-9]', '', str((x or {}).get('name') or '').upper())[:20]
        if n.endswith('USDT') and len(n) > 4:
            n = n[:-4]
        if not n or n in seen:
            continue
        seen.add(n)
        out.append({'name': n, 'long': bool(x.get('long')), 'short': bool(x.get('short'))})
    st = d.get('strategies') or {}
    f = {'strategies': {k: bool(st.get(k)) for k, _ in STRATS}, 'symbols': out}
    v = json.dumps(f, ensure_ascii=False)
    with database._lock:
        conn = database.get_connection()
        conn.execute("INSERT OR REPLACE INTO bot_kv (k, v) VALUES ('filters', ?)", (v,))
        conn.commit()
        conn.close()
    cloud_backup.push('bot_kv', [{'k': 'filters', 'v': v}])
    return f


def symbol_names() -> set:
    """網站接收 TV 訊號的商品（清單裡有的都收，不管有沒有勾方向）。"""
    return {x['name'] for x in filters()['symbols']}


def wants(name: str, strategy: str, direction: str) -> bool:
    """這個訊號要不要推播問「要下單嗎？」：策略有勾、商品在清單裡、那個方向有勾。"""
    f = filters()
    if not f['strategies'].get(strategy, False):
        return False
    for x in f['symbols']:
        if x['name'] == (name or '').upper():
            return bool(x.get('long' if direction == 'long' else 'short'))
    return False


# ---------------------------------------------------------------- 交易所小工具
def _pos_side(direction):
    return 'long' if direction == 'long' else 'short'


def _open_positions(ex):
    """[(symbol, 'long'|'short', 數量)]，只算有數量的倉位。"""
    out = []
    for p in ex.fetch_positions() or []:
        n = float(p.get('contracts') or 0)
        if n > 0 and p.get('symbol') and p.get('side'):
            out.append((p['symbol'], p['side'], n))
    return out


BAL_ASSETS = ('USDT', 'VST')   # 模擬盤的錢在 API 裡可能叫 VST


def _bal(ex):
    """(可用, 總共, 幣名)：先找 USDT，沒有再找 VST。"""
    b = ex.fetch_balance()
    for a in BAL_ASSETS:
        d = b.get(a) or {}
        if d.get('total') or d.get('free'):
            return float(d.get('free') or 0), float(d.get('total') or 0), a
    return 0.0, 0.0, None


def _free_usdt(ex):
    return _bal(ex)[0]


def _max_lev(ex, symbol, direction):
    try:
        r = ex.swapV2PrivateGetTradeLeverage({'symbol': ex.market(symbol)['id']})
        d = r.get('data') or {}
        v = d.get('maxLongLeverage' if direction == 'long' else 'maxShortLeverage')
        return int(float(v)) if v else LEV_MAX
    except Exception:
        return LEV_MAX


def plan(entry, sl, price=None, max_lev=LEV_MAX, amount=None, rr=1.0, direction=None, cfg=None):
    """照「下單設定」算數量：
    固定賠多少（mode=risk）：數量＝金額 ÷ 止損距離；固定保證金（mode=margin）：數量＝保證金 × 槓桿 ÷ 價格。
    槓桿＝設定的倍數，超過該幣上限（max_lev）就用上限。止盈＝進場價 ± 倍數 × 止損距離。
    price：用哪個價格當進場（限價單＝訊號入場價，市價單＝現價）；amount：這筆用的金額（沒給就用設定值）。"""
    cfg = cfg or sizing()
    p = price or entry
    dist = abs(p - sl)
    if not p or not dist:
        return None
    lev = max(1, min(LEV_MAX, int(cfg['lev']), int(max_lev or LEV_MAX)))
    amt = float(amount or (cfg['risk'] if cfg['mode'] == 'risk' else cfg['margin']))
    qty = amt / dist if cfg['mode'] == 'risk' else amt * lev / p
    notional = qty * p
    sign = 1 if (direction or ('long' if sl < p else 'short')) == 'long' else -1
    sl_pct = dist / p * 100
    liq_pct = 100.0 / lev    # 逐倉大約走這麼多 % 就爆倉（沒算維持保證金，實際會再早一點）
    return {'qty': qty, 'lev': lev, 'notional': notional, 'margin': notional / lev, 'sl_pct': sl_pct,
            'tp': p + sign * rr * dist, 'risk': qty * dist, 'rr': rr, 'price': p, 'mode': cfg['mode'], 'amount': amt,
            'margin_mode': cfg['margin_mode'], 'liq_pct': liq_pct,
            'liq_risk': cfg['margin_mode'] == 'isolated' and sl_pct >= liq_pct * 0.85}


def _in_hours(ms):
    h = datetime.fromtimestamp(ms / 1000, TW).hour
    return HOURS[0] <= h < HOURS[1]


def _signal_row(o):
    with database._lock:
        conn = database.get_connection()
        r = conn.execute("SELECT * FROM signals WHERE symbol = ? AND direction = ? AND candle_time = ? AND strategy = ? "
                         "AND COALESCE(timeframe, '') = COALESCE(?, '') ORDER BY id DESC LIMIT 1",
                         (o['symbol'], o['direction'], o['candle_time'], o.get('strategy') or 'xuan', o.get('timeframe'))).fetchone()
        conn.close()
    return dict(r) if r else None


def _busy(ex, symbol, direction, skip_id=None):
    """同一個幣同方向：交易所已經有倉位，或機器人已經有掛單／持倉 → True。"""
    if any(s == symbol and side == _pos_side(direction) for s, side, _ in _open_positions(ex)):
        return True
    return any(o['id'] != skip_id for o in _list("symbol = ? AND direction = ? AND status IN ('working', 'placed')", (symbol, direction)))


STRAT_NAME = {'xuan': '3+1', 'liq': '流動性', 'ict': '3+1 ICT', 'lict': '獵豹'}


# ---------------------------------------------------------------- 1. 新訊號 → 推播問你
def on_signal(symbol, direction, entry, sl, tp, candle_time, timeframe, score=None, strategy='xuan'):
    """TradingView「3+1獵豹」的新訊號進來時呼叫（在背景跑，不拖慢）。strategy：ict＝3+1、lict＝獵豹。"""
    if not configured() or timeframe not in TFS:
        return
    if not wants(__import__('stocks').display(symbol), strategy, direction):
        return
    now = int(time.time() * 1000)
    if not _in_hours(now) or not enabled():
        return
    threading.Thread(target=_on_signal, args=(symbol, direction, entry, sl, tp, candle_time, timeframe, score, now, strategy),
                     daemon=True, name='bot-signal').start()


def _on_signal(symbol, direction, entry, sl, tp, candle_time, timeframe, score, now, strategy='xuan'):
    o = {'tok': secrets.token_urlsafe(9), 'symbol': symbol, 'direction': direction, 'timeframe': timeframe,
         'candle_time': candle_time, 'strategy': strategy, 'entry': entry, 'sl': sl, 'tp': tp, 'score': score,
         'created_at': now, 'status': 'pending', 'reason': None}
    try:
        ex = _client()
        if _busy(ex, symbol, direction):
            o['status'], o['reason'] = 'expired', '同一個幣同方向已經有倉位或掛單'
        else:
            pl = plan(entry, sl, max_lev=_max_lev(ex, symbol, direction), direction=direction)
            free = _free_usdt(ex)
            if not pl:
                o['status'], o['reason'] = 'expired', '止損距離算不出來'
            elif pl['liq_risk']:
                o['status'], o['reason'] = 'expired', f"逐倉 {pl['lev']} 倍大約走 {pl['liq_pct']:.2f}% 就爆倉，止損 {pl['sl_pct']:.2f}% 比爆倉還遠，請降低槓桿"
            elif pl['margin'] * 1.05 > free:
                o['status'], o['reason'] = 'expired', f"保證金不夠（要 {pl['margin']:.1f}，剩 {free:.1f}）"
            else:
                o['qty'], o['leverage'] = pl['qty'], pl['lev']
    except Exception as e:
        o['status'], o['reason'] = 'expired', f'連不到交易所：{str(e)[:120]}'
    with database._lock:
        conn = database.get_connection()
        cols = list(o.keys())
        cur = conn.execute(f'INSERT OR IGNORE INTO bot_orders ({",".join(cols)}) VALUES ({",".join("?" * len(cols))})',
                           [o[c] for c in cols])
        conn.commit()
        new = cur.rowcount
        conn.close()
    if not new:
        return
    row = _get(tok=o['tok'])
    _backup(row)
    if row['status'] != 'pending':
        logger.info(f"[自動下單] {symbol} {direction} 不問：{row['reason']}")
        return
    import push
    base = __import__('stocks').display(symbol)
    side = '做多' if direction == 'long' else '做空'
    push.notify_bot(f'要下單嗎？{base} {side}（{STRAT_NAME.get(strategy, strategy)}・{timeframe}）',
                    f'入場 {entry:.6g}　止損 {sl:.6g}　止盈 {tp:.6g}\n打到止損約賠 {row["qty"] * abs(entry - sl):.4g} 模擬金・{row["leverage"]} 倍 → 約 {row["qty"]:.4g} 顆',
                    f'/bot/confirm/{row["tok"]}', f'bot-{row["tok"]}')


# ---------------------------------------------------------------- 2. 確認頁：檢查還能不能下
def check(o, ex=None, entry_type='limit'):
    """回傳 (能不能下, 原因, 現價)。不能下的話順便把狀態改成作廢。
    限價單：只要價格還沒碰到止損或止盈、訊號還沒結單就能掛；市價單另外要現價離入場價不超過止損距離的一半。"""
    if o['status'] != 'pending':
        return False, o.get('reason') or '', None
    sig = _signal_row(o)
    if sig and sig.get('status') != 'open':
        _update(o['id'], status='expired', reason='網站那筆訊號已經結單')
        return False, '網站那筆訊號已經結單', None
    try:
        t = _public().fetch_ticker(o['symbol'])
        px = float(t.get('last') or t.get('close'))
    except Exception as e:
        return False, f'抓不到現價：{str(e)[:80]}', None
    long_ = o['direction'] == 'long'
    if (long_ and (px <= o['sl'] or px >= o['tp'])) or (not long_ and (px >= o['sl'] or px <= o['tp'])):
        _update(o['id'], status='expired', reason='價格已經碰到止損或止盈')
        return False, '價格已經碰到止損或止盈', px
    allow = abs(o['entry'] - o['sl']) * PRICE_DRIFT
    if entry_type == 'market' and abs(px - o['entry']) > allow:
        return False, f'市價離入場價太遠（允許 ±{allow:.6g}），可以改用掛限價', px
    if entry_type == 'market':
        return True, f'現價離入場價 {abs(px - o["entry"]):.6g}，允許範圍 ±{allow:.6g}', px
    return True, f'會掛在 {o["entry"]:.6g} 等價格回來；網站這筆訊號結單前沒成交就自動撤單', px


# ---------------------------------------------------------------- 3. 按「掛單／下單」
def confirm(tok, opts=None):
    opts = opts or {}
    entry_type = 'market' if opts.get('entry_type') == 'market' else 'limit'
    cfg = sizing()
    allowed = amounts(cfg)
    try:
        amt = float(opts.get('amount') or opts.get('risk') or allowed[1])
        rr = float(opts.get('rr') or 1)
    except (TypeError, ValueError):
        amt, rr = allowed[1], 1.0
    if not any(abs(amt - a) < 1e-9 for a in allowed):
        amt = allowed[1]
    if rr not in RRS:
        rr = 1.0
    try:   # 確認頁可以改這筆的槓桿（1～100，超過該幣上限一樣用上限）
        if opts.get('lev'):
            cfg = dict(cfg, lev=max(1, min(LEV_MAX, int(float(opts['lev'])))))
    except (TypeError, ValueError):
        pass
    if opts.get('margin_mode') in ('cross', 'isolated'):   # 確認頁可以改這筆是全倉還是逐倉
        cfg = dict(cfg, margin_mode=opts['margin_mode'])
    o = _get(tok=tok)
    if not o:
        return {'ok': False, 'error': '找不到這筆'}
    with _place_lock:
        o = _get(tok=tok)
        if o['status'] != 'pending':
            return {'ok': False, 'error': '這筆已經處理過了', 'order': o}
        try:
            ex = _client()
            if _busy(ex, o['symbol'], o['direction'], o['id']):
                o = _update(o['id'], status='expired', reason='同一個幣同方向已經有倉位或掛單')
                return {'ok': False, 'error': o['reason'], 'order': o}
            ok, why, px = check(o, ex, entry_type)
            if not ok:
                return {'ok': False, 'error': why, 'order': _get(tok=tok)}
            sym = o['symbol']
            hedged = bool(ex.fetch_position_mode(sym).get('hedged'))
            pl = plan(o['entry'], o['sl'], px if entry_type == 'market' else o['entry'],
                      _max_lev(ex, sym, o['direction']), amt, rr, o['direction'], cfg)
            if pl['liq_risk']:
                return {'ok': False, 'error': f"逐倉 {pl['lev']} 倍大約走 {pl['liq_pct']:.2f}% 就爆倉，止損 {pl['sl_pct']:.2f}% 比爆倉還遠，請到下單設定降低槓桿",
                        'order': o}
            qty = float(ex.amount_to_precision(sym, pl['qty']))
            m = ex.market(sym)
            min_amt = ((m.get('limits') or {}).get('amount') or {}).get('min') or 0
            if qty <= 0 or qty < min_amt:
                o = _update(o['id'], status='failed', reason=f'數量 {pl["qty"]:.6g} 低於交易所最小單位 {min_amt}')
                return {'ok': False, 'error': o['reason'], 'order': o}
            try:
                ex.set_margin_mode(cfg['margin_mode'], sym)
            except Exception as e:
                logger.info(f'[自動下單] 全倉／逐倉設定略過: {e}')
            ex.set_leverage(pl['lev'], sym, {'side': ('LONG' if o['direction'] == 'long' else 'SHORT') if hedged else 'BOTH'})
            free = _free_usdt(ex)
            need = qty * pl['price'] / pl['lev']
            if need * 1.05 > free:
                o = _update(o['id'], status='failed', reason=f'保證金不夠（要 {need:.1f}，剩 {free:.1f}）')
                return {'ok': False, 'error': o['reason'], 'order': o}
            side = 'buy' if o['direction'] == 'long' else 'sell'
            params = {'hedged': hedged,
                      'stopLoss': {'triggerPrice': o['sl'], 'type': 'STOP_MARKET'},
                      'takeProfit': {'triggerPrice': pl['tp'], 'type': 'TAKE_PROFIT_MARKET'}}
            now = int(time.time() * 1000)
            common = dict(qty=qty, leverage=pl['lev'], entry_type=entry_type, risk=round(qty * abs(pl['price'] - o['sl']), 4), rr=rr,
                          tp_used=float(ex.price_to_precision(sym, pl['tp'])), margin_mode=cfg['margin_mode'])
            if entry_type == 'limit':
                res = ex.create_order(sym, 'limit', side, qty, o['entry'], params)
                o = _update(o['id'], status='working', reason=None, order_id=str(res.get('id') or ''), **common)
            else:
                res = ex.create_order(sym, 'market', side, qty, None, params)
                fill = res.get('average') or res.get('price')
                oid = str(res.get('id') or '')
                if not fill and oid:
                    try:
                        time.sleep(1)
                        od = ex.fetch_order(oid, sym)
                        fill = od.get('average') or od.get('price')
                    except Exception:
                        pass
                o = _update(o['id'], status='placed', reason=None, fill_price=float(fill or px), order_id=oid,
                            opened_at=now, **common)
        except Exception as e:
            logger.warning(f'[自動下單] 下單失敗: {e}')
            o = _update(o['id'], status='failed', reason=str(e)[:200])
            return {'ok': False, 'error': o['reason'], 'order': o}
    import push
    base = __import__('stocks').display(o['symbol'])
    sd = '做多' if o['direction'] == 'long' else '做空'
    if o['status'] == 'working':
        push.notify_bot(f"📌 已掛單：{base} {sd}（{o['timeframe']}）",
                        f"掛在 {o['entry']:.6g}・數量 {o['qty']:g}・{o['leverage']} 倍全倉・止盈 {o['rr']:g}R", '/bot', f'bot-done-{o["tok"]}')
    else:
        push.notify_bot(f"✅ 已下單：{base} {sd}（{o['timeframe']}）",
                        f"成交 {o['fill_price']:.6g}・數量 {o['qty']:g}・{o['leverage']} 倍全倉・止盈 {o['rr']:g}R", '/bot', f'bot-done-{o["tok"]}')
    return {'ok': True, 'order': o}


def reject(tok):
    o = _get(tok=tok)
    if not o:
        return {'ok': False, 'error': '找不到這筆'}
    if o['status'] != 'pending':
        return {'ok': False, 'error': '這筆已經處理過了', 'order': o}
    return {'ok': True, 'order': _update(o['id'], status='rejected', reason='你按了不要')}


# ---------------------------------------------------------------- 4. 背景：掛單成交／撤單、結單、作廢
def _check_working(ex, o, now):
    """掛單中：成交了就變持倉中；網站訊號結單了還沒成交就撤單（成交一部分的保留那部分）。"""
    sym = o['symbol']
    try:
        od = ex.fetch_order(o['order_id'], sym)
    except Exception as e:
        logger.info(f'[自動下單] 掛單狀態抓不到: {e}')
        return
    st = od.get('status')
    filled = float(od.get('filled') or 0)
    avg = od.get('average') or od.get('price') or o['entry']
    if st == 'closed' or (filled and filled >= float(o['qty'] or 0) * 0.999):
        _update(o['id'], status='placed', fill_price=float(avg), qty=filled or o['qty'], opened_at=now)
        try:
            import push
            push.notify_bot(f"✅ 掛單成交：{__import__('stocks').display(sym)}（{o['timeframe']}）", f"成交 {float(avg):.6g}・止損止盈已生效",
                            '/bot', f'bot-fill-{o["tok"]}')
        except Exception:
            pass
        return
    if st == 'canceled':
        _update(o['id'], status='expired' if not filled else 'placed', reason=None if filled else '掛單被取消',
                **({'qty': filled, 'fill_price': float(avg), 'opened_at': now} if filled else {}))
        return
    sig = _signal_row(o)
    if sig and sig.get('status') != 'open':
        try:
            ex.cancel_order(o['order_id'], sym)
        except Exception as e:
            logger.info(f'[自動下單] 撤單失敗（可能已成交）: {e}')
        if filled:
            _update(o['id'], status='placed', qty=filled, fill_price=float(avg), opened_at=now,
                    reason=f'只成交一部分（{filled:g}），剩下的已撤單')
        else:
            _update(o['id'], status='expired', reason='網站那筆訊號結單了還沒成交，已撤單')


def _close_info(ex, o):
    """這筆倉位結單的資料：(淨盈虧, 平倉價, 說明)。
    先看交易所的「倉位歷史」（有淨盈虧、平倉均價）；沒有再用收支明細，但一定要有「已實現盈虧」那一筆才算數
    （只有手續費的話代表交易所還沒記好，回傳 None 等下次再算）。"""
    sid = ex.market(o['symbol'])['id']
    t0, now = int(o['opened_at']) - 120_000, int(time.time() * 1000)
    want = 'LONG' if o['direction'] == 'long' else 'SHORT'
    try:
        r = ex.swapV1PrivateGetTradePositionHistory({'symbol': sid, 'startTs': t0, 'endTs': now})
        hist = ((r.get('data') or {}).get('positionHistory')) or []
        hist = [h for h in hist if (h.get('positionSide') in (want, 'BOTH')) and int(h.get('openTime') or 0) >= t0]
        if hist:
            h = max(hist, key=lambda x: int(x.get('updateTime') or 0))
            net = h.get('netProfit')
            if net is not None:
                exit_px = float(h.get('avgClosePrice') or 0) or None
                note = (f"平倉 {exit_px:.6g}・" if exit_px else '') + f"已實現 {float(h.get('realisedProfit') or 0):+.2f}・" \
                       f"手續費 {float(h.get('positionCommission') or 0):+.2f}・資金費 {float(h.get('totalFunding') or 0):+.2f}"
                return round(float(net), 4), exit_px, note
    except Exception as e:
        logger.info(f'[自動下單] 倉位歷史抓不到: {e}')
    try:
        r = ex.swapV2PrivateGetUserIncome({'symbol': sid, 'startTime': t0, 'endTime': now, 'limit': 1000})
        data = r.get('data') or []
        part = {k: sum(float(x.get('income') or 0) for x in data if x.get('incomeType') == k)
                for k in ('REALIZED_PNL', 'TRADING_FEE', 'FUNDING_FEE')}
        if not any(x.get('incomeType') == 'REALIZED_PNL' for x in data):
            return None, None, '交易所還沒記好已實現盈虧'
        note = f"已實現 {part['REALIZED_PNL']:+.2f}・手續費 {part['TRADING_FEE']:+.2f}・資金費 {part['FUNDING_FEE']:+.2f}"
        return round(sum(part.values()), 4), None, note
    except Exception as e:
        logger.info(f'[自動下單] 收支明細抓不到: {e}')
        return None, None, '盈虧抓不到'


def _result(o, pnl, exit_px):
    """止盈還是止損：有平倉價就看比較靠近止盈還是止損；沒有才看盈虧正負。"""
    tp = o.get('tp_used') or o.get('tp')
    if exit_px and tp and o.get('sl'):
        return 'tp' if abs(exit_px - tp) < abs(exit_px - o['sl']) else 'sl'
    if pnl is None:
        return None
    return 'tp' if pnl > 0 else 'sl'


WAIT_PNL_MS = 20 * 60_000   # 倉位不見後最多等 20 分鐘讓交易所記好盈虧


def tick():
    if not configured():
        return
    now = int(time.time() * 1000)
    for o in _list("status = 'pending'"):
        sig = _signal_row(o)
        if sig and sig.get('status') != 'open':
            _update(o['id'], status='expired', reason='網站那筆訊號已經結單')
    working = _list("status = 'working'")
    placed = [o for o in _list("status = 'placed'") if now - (o['opened_at'] or now) > 60_000]
    recheck = [o for o in _list("status = 'closed' AND (reason IS NULL OR reason = '') AND closed_at > ?",
                                (now - 3 * 86400_000,))]
    if not placed and not recheck and not working:
        return
    ex = _client()
    for o in working:
        _check_working(ex, o, now)
    for o in recheck:   # 舊版只看收支明細、可能把止盈算成止損：重新算一次（不推播）
        pnl, exit_px, note = _close_info(ex, o)
        if pnl is not None:
            _update(o['id'], pnl=pnl, result=_result(o, pnl, exit_px), reason=note)
    if not placed:
        return
    pos = _open_positions(ex)
    for o in placed:
        if any(s == o['symbol'] and side == _pos_side(o['direction']) for s, side, _ in pos):
            continue
        gone = o.get('closed_at') or now
        if not o.get('closed_at'):
            o = _update(o['id'], closed_at=now)          # 第一次發現倉位不見：先記時間
        pnl, exit_px, note = _close_info(ex, o)
        if pnl is None and now - gone < WAIT_PNL_MS:
            continue                                     # 交易所還沒記好，下一分鐘再算
        res = _result(o, pnl, exit_px)
        o = _update(o['id'], status='closed', closed_at=gone, pnl=pnl, result=res, reason=note)
        try:
            import push
            base = __import__('stocks').display(o['symbol'])
            push.notify_bot(f"{'🟢 止盈' if res == 'tp' else '🔴 止損' if res == 'sl' else '結單'}：{base}（自動下單）",
                            f"盈虧 {pnl:+.2f} 模擬金" if pnl is not None else '盈虧稍後在機器人頁面看', '/bot', f'bot-close-{o["tok"]}')
        except Exception:
            pass


def loop(first_delay=150):
    time.sleep(first_delay)
    while True:
        try:
            tick()
        except Exception as e:
            logger.warning(f'[自動下單] 背景檢查失敗: {e}')
        time.sleep(60)


# ---------------------------------------------------------------- 頁面資料
def test_connection():
    if not configured():
        return {'ok': False, 'error': '還沒設定 BOT_BINGX_API_KEY / BOT_BINGX_SECRET'}
    try:
        ex = _client()
        free, total, asset = _bal(ex)
        hedged = bool(ex.fetch_position_mode().get('hedged'))
        out = {'ok': True, 'free': round(free, 2), 'total': round(total, 2), 'asset': asset, 'hedged': hedged,
               'positions': len(_open_positions(ex))}
        if not asset:   # 讀不到餘額：把交易所回的原始內容（只有幣名跟數字）帶回來，方便找原因
            raw = ex.swapV2PrivateGetUserBalance()
            out['raw'] = json.dumps(raw.get('data'), ensure_ascii=False)[:400]
        return out
    except Exception as e:
        return {'ok': False, 'error': str(e)[:300]}


def report():
    rows = _list()
    for o in rows:
        sig = _signal_row(o)
        o['sig_status'] = sig.get('status') if sig else None
        o.pop('order_id', None)
    # 統計只算「重新統計之後下的單」，而且只算現在有在做的商品
    names = symbol_names()
    closed = sorted([o for o in rows if o['status'] == 'closed' and o['pnl'] is not None
                     and (o.get('created_at') or 0) >= STATS_SINCE
                     and __import__('stocks').display(o['symbol']).upper() in names], key=lambda x: x['closed_at'])
    cum, curve = 0.0, []
    for o in closed:
        cum += o['pnl']
        curve.append([o['closed_at'], round(cum, 2)])
    slip = [abs(o['fill_price'] - o['entry']) / o['entry'] * 100 for o in rows
            if o['status'] in ('placed', 'closed') and o['fill_price'] and o['entry']]
    cfg = sizing()
    return {'ok': True, 'configured': configured(), 'enabled': enabled(), 'risk': cfg['risk'], 'lev_max': LEV_MAX, 'sizing': cfg,
            'stats': {'pnl': round(cum, 2), 'closed': len(closed),
                      'win_rate': round(sum(1 for o in closed if o['pnl'] > 0) / len(closed) * 100, 1) if closed else None,
                      'open': sum(1 for o in rows if o['status'] == 'placed'),
                      'working': sum(1 for o in rows if o['status'] == 'working'),
                      'slip': round(sum(slip) / len(slip), 3) if slip else None},
            'curve': curve, 'orders': rows[:200], 'stats_since': STATS_SINCE, 'filters': filters()}


def order_view(tok):
    o = _get(tok=tok)
    if not o:
        return {'ok': False, 'error': '找不到這筆'}
    ok, why, px = check(o, None, 'limit') if o['status'] == 'pending' else (False, o.get('reason') or '', None)
    o = _get(tok=tok)
    mkt_ok, mkt_why = False, ''
    if o['status'] == 'pending' and px:
        allow = abs(o['entry'] - o['sl']) * PRICE_DRIFT
        mkt_ok = abs(px - o['entry']) <= allow
        mkt_why = (f'現價離入場價 {abs(px - o["entry"]):.6g}，允許範圍 ±{allow:.6g}' if mkt_ok
                   else f'現價離入場價太遠（允許 ±{allow:.6g}），只能掛限價')
    cfg = sizing()
    coin_max = None
    if o['status'] == 'pending' and configured():   # 這個幣最高能開幾倍（確認頁顯示用）
        try:
            coin_max = _max_lev(_client(), o['symbol'], o['direction'])
        except Exception:
            coin_max = None
    sig = _signal_row(o) or {}
    try:
        detail = json.loads(sig.get('score_detail') or '[]')
    except Exception:
        detail = []
    o.pop('order_id', None)
    return {'ok': True, 'order': o, 'can': ok, 'why': why, 'price': px, 'mkt_ok': mkt_ok, 'mkt_why': mkt_why,
            'max_lev': o.get('leverage') or LEV_MAX, 'coin_max': coin_max or LEV_MAX, 'sizing': cfg, 'amounts': amounts(cfg), 'rrs': RRS, 'margin_mode': cfg['margin_mode'],
            'score': {'total': sig.get('total_score'), 'max': sig.get('score_max'), 'detail': detail, 'warning': sig.get('warning')},
            'signal_status': sig.get('status')}
