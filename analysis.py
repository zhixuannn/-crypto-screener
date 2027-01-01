"""
績效分析（統計頁，只有登入交易日誌的人看得到）：
  ① 篩選器：把每一筆已結束的訊號整理成好篩的欄位，勾條件馬上算勝率、總 R、回撤、資金曲線
  ② AI 問答：用一般的話問，AI 自己決定要篩什麼、比較什麼，網站算數字，AI 用白話回答
     AI 不會讀整份交易紀錄，只拿到網站算好的數字，所以很省 token。
     要在 Render 設 ANTHROPIC_API_KEY 才會開啟（金鑰自己貼，程式只讀環境變數）。
"""

import datetime
import json
import logging
import os
import threading
import time

import requests

import database
import data_sop
import stocks

logger = logging.getLogger(__name__)

TW = datetime.timezone(datetime.timedelta(hours=8))
WEEK = ['週一', '週二', '週三', '週四', '週五', '週六', '週日']
SESS_NAME = {'A': 'A段 8-12', 'M': 'M段 12-16', 'D': 'D段 16-20', 'X': 'X段 20-24', 'N1': '半夜 0-4', 'N2': '凌晨 4-8'}
LIGHT_TFS = ('15m', '30m', '1h', '4h', '1d')

AI_MODEL = os.environ.get('ANTHROPIC_MODEL', 'claude-haiku-5-5')
AI_DAILY_LIMIT = int(os.environ.get('AI_DAILY_LIMIT', '50'))
AI_MAX_ROUNDS = 5

_cache = {'t': 0.0, 'rows': None}
_cache_lock = threading.Lock()
_ai_count = {'day': None, 'n': 0}
_ai_lock = threading.Lock()


# ---------------------------------------------------------------- 把一筆訊號整理成好篩的欄位
def _sess(h):
    return 'A' if 8 <= h < 12 else 'M' if 12 <= h < 16 else 'D' if 16 <= h < 20 else 'X' if 20 <= h < 24 else 'N1' if h < 4 else 'N2'


def _score_bucket(s):
    if s is None:
        return None
    return '70-100' if s >= 70 else '50-69' if s >= 50 else '30-49' if s >= 30 else '0-29'


def _derive(r: dict) -> dict:
    d = r['direction']
    win = r['status'] == 'tp_hit'
    ct = r['candle_time'] or r['detected_at']
    tw = datetime.datetime.fromtimestamp(ct / 1000, tz=TW)
    row = {
        'id': r['id'], 'symbol': stocks.display(r['symbol'] or ''), 'strategy': r['strategy'] or 'xuan',
        'tf': r['timeframe'] or '5m', 'dir': d, 'win': win, 'result': 'win' if win else 'loss', 'r': round(database._row_r_multiple(r), 3),
        'candle_time': ct, 'closed_at': r['closed_at'], 'date': datetime.datetime.fromtimestamp(ct / 1000, tz=datetime.timezone.utc).strftime('%Y-%m-%d'),   # 一天＝台灣 08:00～隔天 08:00
        'hour': tw.hour, 'sess': _sess(tw.hour), 'weekday': tw.weekday(),
        'hold_min': round((r['closed_at'] - r['detected_at']) / 60000, 1) if r['closed_at'] and r['detected_at'] else None,
        'entry': r['entry_price'], 'mfe_r': r['mfe_r'], 'mae_r': r['mae_r'],
        'score': r['total_score'] if (r['score_max'] or 0) == 100 else None,
        'bias_done': bool(r['warning'] and '偏見已完成' in r['warning']),
        # 3+1 進場方式：回採（BOS 之後回到訂單塊才進場）／突破當根（BOS 那根就進場）；12/3 以前的沒有紀錄
        'retest': None if r.get('retest') is None else ('retest' if r['retest'] else 'break'),
    }
    wt = database.warn_types(r['warning'])
    row['warns'] = wt
    row['warn_n'] = len(wt)
    row['has_warn'] = bool(wt)
    row['warn_combo'] = '+'.join(wt) if wt else 'none'
    row['score_bucket'] = _score_bucket(row['score'])
    mx = database.mix_for_row(r)
    row['score_mix'] = mx['total'] if mx else None
    row['score_mix_bucket'] = _score_bucket(row['score_mix'])

    # 紅綠燈：幾顆跟訊號同方向
    try:
        lights = json.loads(r['lights']) if r['lights'] else None
    except Exception:
        lights = None
    want = 1 if d == 'long' else -1
    row['lights'] = sum(1 for tf in LIGHT_TFS if lights.get(tf) == want) if lights else None

    # 日線／4H／1H 偏見順勢還是逆勢（從評分明細）
    for k in ('bias_d', 'bias_6h', 'bias_4h', 'bias_1h'):
        row[k] = None
    try:
        items = json.loads(r['score_detail']) if r['score_detail'] else []
    except Exception:
        items = []
    for it in items or []:
        if isinstance(it, dict) and it.get('k') in ('bias_d', 'bias_6h', 'bias_4h', 'bias_1h'):
            row[it['k']] = {'順勢': 'with', '逆勢': 'against', '無偏見': 'none'}.get(it.get('n'))

    # 數據面（舊規則的紀錄改用計分制重算）
    a = None
    try:
        a = json.loads(r['data_sop']) if r['data_sop'] else None
    except Exception:
        a = None
    for k in ('data_rel', 'data_strength', 'data_score', 'oi', 'cvd', 'cvd_trend', 'ls', 'funding', 'quad4h', 'zone4h',
              'ls_pos', 'fund_neg', 'liq_dom', 'who'):
        row[k] = None
    if a is not None:
        if not a.get('ok'):
            row['data_rel'] = 'na'
        else:
            try:
                a = {**a, **data_sop.score_votes(a)}     # 一律用目前的計分規則
            except Exception:
                pass
            b = a.get('bias')
            row['data_rel'] = 'none' if not b else ('support' if b == d else 'oppose')
            row['data_strength'] = a.get('strength')
            row['data_score'] = a.get('score')
            row['oi'] = (a.get('oi') or {}).get('state')
            c = (a.get('cvd') or {}).get('contract')
            row['cvd'] = c['key'] if c else 'none'
            row['cvd_trend'] = (a.get('cvd_trend') or {}).get('key')
            lsr = a.get('ls') or {}
            row['ls'] = None if lsr.get('now') is None else ('with' if lsr.get('favors') == d else 'against' if lsr.get('favors') else 'neutral')
            fr = a.get('funding')
            row['funding'] = None if fr is None else ('pos' if fr > 0 else 'neg' if fr < 0 else 'zero')
            row['quad4h'] = (a.get('quadrant') or {}).get('4h')
            z = (a.get('zone') or {}).get('4h')
            row['zone4h'] = None if z is None else bool(z)
            # 只記錄的數據（12/28 起才有）
            lp = a.get('ls_pct')
            if lp is not None:   # 多空比在自己 7 天歷史的位置：高＝散戶擠多方
                crowd = 'long' if lp >= 0.9 else 'short' if lp <= 0.1 else None
                row['ls_pos'] = 'mid' if not crowd else ('same' if crowd == d else 'other')
            fh = [v for v in (a.get('funding_hist') or []) if v is not None]
            if len(fh) >= 2:
                row['fund_neg'] = 'yes' if fh[-1] < 0 and fh[-2] < 0 else 'no'
            lq = (a.get('liq') or {}).get('1h')
            if lq:
                lo_, sh_ = lq
                side = 'long' if lo_ > 2 * sh_ and lo_ > 0 else 'short' if sh_ > 2 * lo_ and sh_ > 0 else None
                row['liq_dom'] = 'even' if not side else ('same' if side == d else 'other')
            if 'who' in a:
                row['who'] = a.get('who') or 'none'
    # 新版數據 SOP（12/31 起）：1 分 K 聚合 CVD 組合、超級趨勢、聚合 OI、訂單簿、資金費率
    for k in ('cvd2', 'st', 'oi1m', 'depth', 'fund2'):
        row[k] = None
    if a is not None and isinstance(a.get('v2'), dict):
        import sop2
        row.update(sop2.tags(a['v2'], d))
    return row


def load_rows(max_age=60) -> list:
    """所有已結束的訊號（兩種策略、兩種週期都有），快取 60 秒。"""
    with _cache_lock:
        if _cache['rows'] is not None and time.time() - _cache['t'] < max_age:
            return _cache['rows']
    q = ("SELECT id, symbol, direction, entry_price, sl_price, tp_price, status, total_score, score_max, score_detail, "
         "lights, candle_time, detected_at, closed_at, warning, data_sop, mfe_r, mae_r, timeframe, strategy, retest "
         "FROM signals WHERE status IN ('tp_hit', 'sl_hit') ORDER BY closed_at")
    rows = []
    # 一筆一筆讀、讀完就整理成小資料（不要一次把幾千筆完整數據 JSON 全部載進記憶體）
    with database._lock:
        conn = database.get_connection()
        try:
            cur = conn.execute(q)
            while True:
                chunk = cur.fetchmany(200)
                if not chunk:
                    break
                for r in chunk:
                    if database.stats_excluded(r['symbol']):   # 已經拿掉的幣不算
                        continue
                    try:
                        rows.append(_derive(dict(r)))
                    except Exception as e:
                        logger.debug(f'[績效分析] 第 {r["id"]} 筆整理失敗: {e}')
                del chunk
        finally:
            conn.close()
    with _cache_lock:
        _cache['rows'], _cache['t'] = rows, time.time()
    return rows


# ---------------------------------------------------------------- 篩選
LIST_KEYS = ('result', 'retest', 'strategy', 'tf', 'dir', 'symbol', 'sess', 'weekday', 'hour', 'score_bucket', 'score_mix_bucket', 'bias_d', 'bias_6h', 'bias_4h', 'bias_1h',
             'data_rel', 'data_strength', 'oi', 'cvd', 'cvd_trend', 'ls', 'funding', 'quad4h', 'ls_pos', 'fund_neg', 'liq_dom', 'who',
             'cvd2', 'st', 'oi1m', 'depth', 'fund2')
BOOL_KEYS = ('bias_done', 'zone4h', 'has_warn')


def _list_ok(r, f, k):
    """清單條件：k＝只看這些；k_exc＝排除這些。"""
    v = f.get(k)
    if v:
        vals = v if isinstance(v, list) else [v]
        if r.get(k) not in vals:
            return False
    x = f.get(k + '_exc')
    if x and r.get(k) in (x if isinstance(x, list) else [x]):
        return False
    return True


def apply_filters(rows: list, f: dict, skip_lists=False) -> list:
    f = f or {}
    out = []
    for r in rows:
        ok = True
        if not skip_lists:
            for k in LIST_KEYS:
                if not _list_ok(r, f, k):
                    ok = False
                    break
        if not ok:
            continue
        for k in BOOL_KEYS:
            if f.get(k) is not None and r.get(k) != bool(f[k]):
                ok = False
                break
        if not ok:
            continue
        if f.get('date_from') and r['date'] < f['date_from']:
            continue
        if f.get('date_to') and r['date'] > f['date_to']:
            continue
        inc, exc = f.get('warn_inc') or [], f.get('warn_exc') or []
        if any(w not in r['warns'] for w in inc) or any(w in r['warns'] for w in exc):
            continue
        for k, col, cmp in (('score_min', 'score', 'ge'), ('score_max', 'score', 'le'),
                            ('lights_min', 'lights', 'ge'), ('lights_max', 'lights', 'le'),
                            ('score_mix_min', 'score_mix', 'ge'), ('score_mix_max', 'score_mix', 'le'),
                            ('warn_n_min', 'warn_n', 'ge'), ('warn_n_max', 'warn_n', 'le')):
            v = f.get(k)
            if v is None or v == '':
                continue
            x = r.get(col)
            if x is None or (cmp == 'ge' and x < float(v)) or (cmp == 'le' and x > float(v)):
                ok = False
                break
        if ok:
            out.append(r)
    return out


def summarize(rows: list, curve=True) -> dict:
    n = len(rows)
    w = sum(1 for r in rows if r['win'])
    tot = sum(r['r'] for r in rows)
    peak = cum = dd = 0.0
    win_max = loss_max = run = 0
    last = None
    pts = []
    for r in sorted(rows, key=lambda x: x['closed_at'] or 0):
        cum += r['r']
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        run = run + 1 if last == r['win'] else 1
        last = r['win']
        if r['win']:
            win_max = max(win_max, run)
        else:
            loss_max = max(loss_max, run)
        pts.append([r['closed_at'], round(cum, 2)])
    if len(pts) > 240:
        step = len(pts) / 240
        pts = [pts[int(i * step)] for i in range(240)] + [pts[-1]]

    def side(dname):
        s = [r for r in rows if r['dir'] == dname]
        sw = sum(1 for r in s if r['win'])
        return {'n': len(s), 'win_rate': round(sw / len(s) * 100, 1) if s else None, 'r': round(sum(r['r'] for r in s), 2)}
    out = {'n': n, 'wins': w, 'win_rate': round(w / n * 100, 1) if n else None, 'total_r': round(tot, 2),
           'avg_r': round(tot / n, 3) if n else None, 'max_dd': round(dd, 2), 'win_max': win_max, 'loss_max': loss_max,
           'long': side('long'), 'short': side('short')}
    if curve:
        out['curve'] = pts
    return out


GROUP_LABELS = {
    'result': {'win': '止盈', 'loss': '止損'},
    'retest': {'retest': '🔁 回採進場', 'break': '⚡ 突破當根'},
    'dir': {'long': '做多', 'short': '做空'},
    'sess': SESS_NAME,
    'weekday': dict(enumerate(WEEK)),
    'strategy': {'xuan': '3+1', 'liq': '流動性', 'ict': '3+1', 'lict': '獵豹', 'w31': '3+1（全）', 'wlp': '獵豹（全）'},
    'bias_d': {'with': '順勢', 'against': '逆勢', 'none': '無偏見'},
    'bias_6h': {'with': '順勢', 'against': '逆勢', 'none': '無偏見'},
    'bias_4h': {'with': '順勢', 'against': '逆勢', 'none': '無偏見'},
    'bias_1h': {'with': '順勢', 'against': '逆勢', 'none': '無偏見'},
    'bias_done': {True: '偏見已完成（有警示）', False: '偏見未完成'},
    'data_rel': {'support': '數據支持', 'oppose': '數據反方向', 'none': '數據無偏見', 'na': '數據抓不到'},
    'data_strength': {'strong': '強', 'weak': '弱'},
    'oi': {'rising': 'OI 上升', 'flat': 'OI 持平', 'falling': 'OI 下降', 'na': 'OI 無資料'},
    'cvd': {'sell_absorb': '賣單被吸收', 'buy_absorb': '買單被吸收', 'sell_exhaust': '賣方疲乏', 'buy_exhaust': '買方疲乏', 'none': '沒有背離'},
    'cvd_trend': {'up_ok': '同步上漲（健康）', 'down_ok': '同步下跌（健康）', 'up_weak': '價漲、CVD 沒跟', 'down_weak': '價跌、CVD 沒跟',
                  'flat_sell_absorb': '橫盤、賣單被吸收', 'flat_buy_absorb': '橫盤、買單被吸收', 'none': 'CVD 沒有明顯方向'},
    'ls': {'with': '多空比有利', 'against': '多空比不利', 'neutral': '多空比中性'},
    'funding': {'pos': '資金費率正', 'neg': '資金費率負', 'zero': '資金費率 0'},
    'zone4h': {True: '在主力建倉區', False: '不在'},
    'ls_pos': {'same': '散戶擠在同一邊（7天高／低檔）', 'other': '散戶擠在對面', 'mid': '多空比在中間'},
    'fund_neg': {'yes': '資金費率連續負', 'no': '資金費率沒有連續負'},
    'liq_dom': {'same': '最近 1 小時同方向爆倉多', 'other': '最近 1 小時反方向爆倉多', 'even': '爆倉差不多'},
    'who': {'up_short_add': '價漲OI增＋費率低（空頭加碼）', 'up_long_chase': '價漲OI增＋費率高（多頭在追）', 'up_normal': '價漲OI增',
            'down_dip_buyers': '價跌OI增＋散戶抄底', 'down_other': '價跌OI增', 'none': '沒有在加倉'},
    'has_warn': {True: '有警示', False: '沒有警示'},
    'cvd2': {'trend': '順勢馬刺（現貨、合約同向）', 'spur': '馬刺（現貨同向、合約反向）', 'against': 'CVD 逆勢', 'other': 'CVD 其他'},
    'st': {'with': '超級趨勢順勢', 'against': '超級趨勢逆勢'},
    'oi1m': {'up': '聚合 OI 增加', 'down': '聚合 OI 減少', 'flat': '聚合 OI 持平'},
    'depth': {'with': '訂單簿同方向', 'against': '訂單簿反方向', 'even': '訂單簿差不多'},
    'fund2': {'other': '費率：對面擁擠', 'same': '費率：同邊擁擠', 'normal': '費率正常'},
}
GROUP_KEYS = ('retest', 'dir', 'tf', 'strategy', 'symbol', 'sess', 'weekday', 'hour', 'score_bucket', 'score_mix_bucket', 'lights', 'bias_d', 'bias_6h', 'bias_4h',
              'bias_1h', 'bias_done', 'has_warn', 'warn_n', 'warn_combo', 'data_rel', 'data_strength', 'oi', 'cvd', 'cvd_trend',
              'ls', 'funding', 'quad4h', 'zone4h', 'ls_pos', 'fund_neg', 'liq_dom', 'who', 'cvd2', 'st', 'oi1m', 'depth', 'fund2')


def group_by(rows: list, key: str) -> list:
    if key not in GROUP_KEYS:
        return []
    g = {}
    for r in rows:
        v = r.get(key)
        if v is None:
            continue
        g.setdefault(v, []).append(r)
    labels = GROUP_LABELS.get(key, {})
    out = []
    for v, rs in g.items():
        s = summarize(rs, curve=False)
        lab = labels.get(v)
        if lab is None:
            if key == 'warn_combo':
                lab = '沒有警示' if v == 'none' else '＋'.join(database.WARN_NAME.get(x, x) for x in v.split('+'))
            elif key == 'warn_n':
                lab = '沒有警示' if v == 0 else f'{v} 個警示'
            else:
                lab = f'{v:02d}點' if key == 'hour' else f'{v} 顆順勢' if key == 'lights' else str(v)
        out.append({'value': v, 'label': lab, 'n': s['n'], 'win_rate': s['win_rate'], 'total_r': s['total_r'], 'avg_r': s['avg_r']})
    if key in ('hour', 'weekday', 'lights', 'warn_n'):
        out.sort(key=lambda x: x['value'])
    else:
        out.sort(key=lambda x: -x['n'])
    return out


def query(filters: dict, group: str = None, trades: int = 0, scope: dict = None) -> dict:
    rows = load_rows()
    if scope and (scope.get('date_from') or scope.get('date_to')):   # 統計頁上面的時間範圍（今天／近7天…），比對的「全部」也只算這段
        rows = apply_filters(rows, {k: scope.get(k) for k in ('date_from', 'date_to') if scope.get(k)})
    sel = apply_filters(rows, filters)
    base_f = {k: (filters or {}).get(k) for k in ('strategy', 'tf') if (filters or {}).get(k)}
    res = {'summary': summarize(sel), 'baseline': summarize(apply_filters(rows, base_f), curve=False),
           'baseline_filters': base_f}
    if group:
        res['groups'] = group_by(sel, group)
        res['group'] = group
    try:
        res['facets'] = facets(rows, filters or {})
    except Exception as e:
        logger.debug(f'[績效分析] 選項筆數算不出來: {e}')
    if trades:
        keep = ('id', 'symbol', 'strategy', 'tf', 'dir', 'win', 'r', 'candle_time', 'closed_at', 'sess', 'score', 'score_mix', 'lights',
                'bias_done', 'warns', 'data_rel', 'data_strength', 'hold_min', 'cvd2')
        res['trades'] = [{k: r.get(k) for k in keep} for r in sorted(sel, key=lambda x: -(x['candle_time'] or 0))[:trades]]
    return res


FACET_KEYS = ('strategy', 'tf', 'dir', 'result', 'symbol', 'sess', 'weekday', 'hour', 'retest', 'bias_d', 'bias_6h', 'bias_4h', 'bias_1h',
              'cvd2', 'st', 'oi1m', 'depth', 'fund2', 'data_rel', 'data_strength', 'oi', 'cvd', 'cvd_trend', 'ls', 'funding', 'fund_neg',
              'ls_pos', 'liq_dom', 'who', 'quad4h')


def facets(rows: list, f: dict) -> dict:
    """每個選項「加上去以後剩幾筆、勝率多少」：其他條件都照目前的，只有這一項換成這個選項。
    → {欄位: {選項: [筆數, 勝率]}}"""
    base = apply_filters(rows, f, skip_lists=True)          # 先套清單以外的條件（日期、分數、警示…）
    active = [k for k in LIST_KEYS if f.get(k) or f.get(k + '_exc')]
    acc = {k: {} for k in FACET_KEYS}
    for r in base:
        fails = [k for k in active if not _list_ok(r, f, k)]
        if len(fails) > 1:
            continue
        keys = FACET_KEYS if not fails else ((fails[0],) if fails[0] in acc else ())
        for k in keys:
            v = r.get(k)
            if v is None:
                continue
            g = acc[k].setdefault(str(v).lower() if isinstance(v, bool) else str(v), [0, 0])
            g[0] += 1
            g[1] += 1 if r.get('win') else 0
    return {k: {v: [n, round(w / n * 100)] for v, (n, w) in d.items()} for k, d in acc.items() if d}


def meta() -> dict:
    rows = load_rows()
    syms = {}
    for r in rows:
        syms[r['symbol']] = syms.get(r['symbol'], 0) + 1
    dates = [r['date'] for r in rows]
    return {'n': len(rows), 'symbols': sorted(syms, key=lambda s: -syms[s]),
            'first_date': min(dates) if dates else None, 'last_date': max(dates) if dates else None,
            'ai': ai_status()}


# ---------------------------------------------------------------- AI 問答
FILTER_DOC = """篩選條件（filters，全部可省略；陣列＝其中之一即可）：
- result: ["win"(止盈), "loss"(止損)]
- retest: ["retest"(3+1 回採進場：BOS 之後回到訂單塊才進場), "break"(突破當根：BOS 那根就進場)]（12/3 以後的 3+1 才有）
- 任何清單欄位加 _exc 就是「排除這些」，例如 sess_exc: ["X"]
- strategy: ["xuan"(3+1), "liq"(流動性), "ict"(3+1 ICT)]　tf: ["5m","15m"]　dir: ["long","short"]　symbol: ["SOL","BTC",...]
- date_from / date_to: "YYYY-MM-DD"（交易日：台灣早上 08:00 到隔天 08:00 算同一天，訊號 K 棒的日期）
- sess: ["A"(8-12),"M"(12-16),"D"(16-20),"X"(20-24),"N1"(0-4),"N2"(4-8)]　weekday: [0=週一 … 6=週日]　hour: [0-23]
- score_min / score_max: 3+1 分數（滿分 100）　score_bucket: ["70-100","50-69","30-49","0-29"]
- score_mix_min / score_mix_max: 「分數含數據」（測試版：3+1 縮成 65 分＋數據 35 分）　score_mix_bucket: 同上分區
- lights_min / lights_max: 紅綠燈 5 顆裡跟訊號同方向幾顆（0-5）
- 警示 ⚠（一筆可能有好幾種）：種類代號 done＝偏見已完成、daily＝日線偏見逆勢、h4last＝4H 最後 1 小時（回調段）、other＝其他舊版警示
  has_warn: true 有任何警示／false 沒有　warn_inc: [代號…] 必須都有　warn_exc: [代號…] 一個都不能有
  warn_n_min / warn_n_max: 警示數量　bias_done: true/false（＝warn_inc ["done"] / warn_exc ["done"]）
- bias_d / bias_6h / bias_4h / bias_1h（6H 從 12/28 起才有紀錄）: ["with"順勢,"against"逆勢,"none"無偏見]
- data_rel: ["support"數據支持,"oppose"數據反方向,"none"數據無偏見,"na"抓不到]　data_strength: ["strong","weak"]
- oi: ["rising","flat","falling"]　cvd: ["sell_absorb","buy_absorb","sell_exhaust","buy_exhaust","none"]
- cvd_trend（4 小時價格跟合約 CVD 有沒有一起走）: ["up_ok"同步上漲,"down_ok"同步下跌,"up_weak"價漲 CVD 沒跟,"down_weak"價跌 CVD 沒跟,
  "flat_sell_absorb"橫盤賣單被吸收,"flat_buy_absorb"橫盤買單被吸收,"none"]（只有新紀錄有）
- ls: ["with"多空比對訊號有利,"against"不利,"neutral"]　funding: ["pos","neg","zero"]
- quad4h: ["Q1","Q2","Q3","Q4"]　zone4h: true/false（4H 主力建倉區）
group_by（可省略）：dir, tf, strategy, symbol, sess, weekday, hour, score_bucket, score_mix_bucket, lights, bias_d, bias_6h, bias_4h, bias_1h, bias_done,
has_warn, warn_n（警示數量）, warn_combo（警示種類組合）, data_rel, data_strength, oi, cvd, cvd_trend, ls, funding, quad4h, zone4h"""

SYSTEM = f"""你是交易績效分析助理，幫使用者看自己網站記錄的交易訊號績效。一律用繁體中文、口氣親切，用小學生也聽得懂的白話。
每一筆訊號：止盈＝贏（大多 +1R），止損＝輸（-1R）。R 是以停損距離為 1 的盈虧單位。
你看不到原始交易，只能呼叫 query_performance 工具讓網站幫你算。需要比較時可以呼叫好幾次，或用 group_by 一次分組。
{FILTER_DOC}
回答規則：
1. 先直接回答問題，附上關鍵數字（筆數、勝率、總 R），必要時跟「全部」比較差多少。
2. 筆數少於 20 筆要提醒「樣本太少，先不要當真」。
3. 不要編造數字，只能用工具算出來的。工具沒有的資料就老實說沒有。
4. 不給投資建議，只描述過去紀錄。回答簡短，3～8 行，可以用簡單的條列。
5. 使用者沒指定策略、週期時，用全部的資料，並說明你用了哪些條件。"""

TOOLS = [{
    'name': 'query_performance',
    'description': '依條件篩選已結束的訊號，回傳筆數、勝率、總 R、平均 R、最大回撤、連贏連輸、做多做空分開，以及同策略同週期的全部基準。可加 group_by 分組。',
    'input_schema': {
        'type': 'object',
        'properties': {
            'filters': {'type': 'object', 'description': '篩選條件，格式見系統說明'},
            'group_by': {'type': 'string', 'enum': list(GROUP_KEYS)},
        },
    },
}]


def ai_status() -> dict:
    today = datetime.datetime.now(TW).strftime('%Y-%m-%d')
    used = _ai_count['n'] if _ai_count['day'] == today else 0
    return {'enabled': bool(os.environ.get('ANTHROPIC_API_KEY')), 'model': AI_MODEL, 'used_today': used, 'limit': AI_DAILY_LIMIT}


def _take_quota() -> bool:
    today = datetime.datetime.now(TW).strftime('%Y-%m-%d')
    with _ai_lock:
        if _ai_count['day'] != today:
            _ai_count['day'], _ai_count['n'] = today, 0
        if _ai_count['n'] >= AI_DAILY_LIMIT:
            return False
        _ai_count['n'] += 1
        return True


def _call_api(messages):
    r = requests.post('https://api.anthropic.com/v1/messages', timeout=60, headers={
        'x-api-key': os.environ.get('ANTHROPIC_API_KEY', ''),
        'anthropic-version': '2023-06-01',
        'content-type': 'application/json',
    }, json={'model': AI_MODEL, 'max_tokens': 1200, 'system': SYSTEM, 'tools': TOOLS, 'messages': messages})
    if r.status_code != 200:
        try:
            msg = r.json().get('error', {}).get('message', '')
        except Exception:
            msg = r.text[:200]
        raise RuntimeError(f'AI 服務回應錯誤（{r.status_code}）：{msg}')
    return r.json()


def _tool_result(inp: dict) -> dict:
    f = inp.get('filters') or {}
    res = query(f, inp.get('group_by'))
    s = res['summary']
    s.pop('curve', None)
    out = {'filters': f, 'summary': s, 'baseline': res['baseline']}
    if res.get('groups') is not None:
        out['groups'] = [{k: g[k] for k in ('label', 'n', 'win_rate', 'total_r')} for g in res['groups'][:30]]
    return out


def ask(question: str, history: list = None, call=None) -> dict:
    """回傳 {ok, answer, filters, group_by, tokens} 或 {ok: False, error}。call 是測試用的假 API。"""
    if not os.environ.get('ANTHROPIC_API_KEY') and call is None:
        return {'ok': False, 'error': '還沒設定 AI 金鑰（Render 環境變數 ANTHROPIC_API_KEY）'}
    question = (question or '').strip()[:500]
    if not question:
        return {'ok': False, 'error': '請輸入問題'}
    if call is None and not _take_quota():
        return {'ok': False, 'error': f'今天已經問了 {AI_DAILY_LIMIT} 題，明天再來'}
    call = call or _call_api
    messages = []
    for h in (history or [])[-6:]:
        if h.get('q') and h.get('a'):
            messages += [{'role': 'user', 'content': str(h['q'])[:500]}, {'role': 'assistant', 'content': str(h['a'])[:1500]}]
    messages.append({'role': 'user', 'content': question})
    last_f, last_g, tokens = None, None, {'in': 0, 'out': 0}
    for _ in range(AI_MAX_ROUNDS):
        resp = call(messages)
        u = resp.get('usage') or {}
        tokens['in'] += u.get('input_tokens', 0)
        tokens['out'] += u.get('output_tokens', 0)
        content = resp.get('content') or []
        uses = [c for c in content if c.get('type') == 'tool_use']
        if not uses:
            text = '\n'.join(c.get('text', '') for c in content if c.get('type') == 'text').strip()
            return {'ok': True, 'answer': text or '（AI 沒有回答，換個問法再試一次）', 'filters': last_f, 'group_by': last_g, 'tokens': tokens}
        messages.append({'role': 'assistant', 'content': content})
        results = []
        for u_ in uses:
            inp = u_.get('input') or {}
            try:
                out = _tool_result(inp)
                last_f, last_g = inp.get('filters') or {}, inp.get('group_by')
            except Exception as e:
                out = {'error': str(e)}
            results.append({'type': 'tool_result', 'tool_use_id': u_['id'], 'content': json.dumps(out, ensure_ascii=False)})
        messages.append({'role': 'user', 'content': results})
    return {'ok': True, 'answer': '這題有點複雜，我算了好幾次還沒整理完，可以把問題拆小一點再問一次嗎？',
            'filters': last_f, 'group_by': last_g, 'tokens': tokens}
