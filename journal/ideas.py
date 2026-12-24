"""
我的分析：記下自己對台股／美股的看法（看漲／看跌／盤整＋理由＋截圖），網站自己去抓後來的股價對答案。

- 資料存在 journal_kv 的 'ideas'（一個清單），不用另外開資料表
- 價格：Yahoo Finance 的日 K（台股 2330.TW／上櫃 xxxx.TWO、美股 NVDA），台股中文名稱用證交所／櫃買中心的公開資料
- 記錄時的價格由使用者自己填（預設帶目前價格，可以改）
- 對答案：分析那天之後的第 5、第 20 個交易日收盤價 vs 記錄時的價格
    看漲 → 漲了算對；看跌 → 跌了算對；盤整 → 漲跌在 ±FLAT_PCT% 以內算對
  使用者可以自己改成「對／錯」（override5／override20）
- 股票、看法、價格、日期記下去就鎖住不能改；理由、截圖、標籤可以補
"""

import re
import time
import uuid
import logging
import datetime
import threading
from zoneinfo import ZoneInfo

import requests

from .store import get_store, now_iso, StoreError

logger = logging.getLogger(__name__)

KV_KEY = 'ideas'
DAYS = (5, 20)
FLAT_PCT = 2.0
MAX_SHOTS = 3
VIEWS = ('up', 'down', 'flat')
TAGS = ['均線', 'KD', 'MACD', 'RSI', 'K線型態', '支撐壓力', '成交量', '趨勢線', '其他']

_UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36'}
_lock = threading.Lock()
_px_cache = {}        # yahoo 代號 -> (抓的時間, 資料)
_PX_TTL = 15 * 60
_names = {'t': 0, 'map': {}}   # 台股代號 -> (中文名稱, 'TW' 或 'TWO')
_NAMES_TTL = 12 * 3600


# ---------------------------------------------------------------- 台股名稱（證交所＋櫃買中心）
def _tw_names():
    if _names['map'] and time.time() - _names['t'] < _NAMES_TTL:
        return _names['map']
    m = {}
    try:
        r = requests.get('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL', headers=_UA, timeout=15)
        for x in r.json():
            if x.get('Code'):
                m[str(x['Code']).strip().upper()] = (str(x.get('Name') or '').strip(), 'TW')
    except Exception as e:
        logger.warning(f'[我的分析] 證交所名稱抓不到: {e}')
    try:
        r = requests.get('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes', headers=_UA, timeout=15)
        for x in r.json():
            c = str(x.get('SecuritiesCompanyCode') or '').strip().upper()
            if c and c not in m:
                m[c] = (str(x.get('CompanyName') or '').strip(), 'TWO')
    except Exception as e:
        logger.warning(f'[我的分析] 櫃買中心名稱抓不到: {e}')
    if m:
        _names.update(t=time.time(), map=m)
    return _names['map']


# ---------------------------------------------------------------- Yahoo 日 K
def _yahoo(sym):
    """回傳 {'name','price','tz','bars':[(交易所當地日期 'YYYY-MM-DD', 收盤價), ...]}；抓不到回 None。"""
    now = time.time()
    hit = _px_cache.get(sym)
    if hit and now - hit[0] < _PX_TTL:
        return hit[1]
    data = None
    for host in ('query1', 'query2'):
        try:
            r = requests.get(f'https://{host}.finance.yahoo.com/v8/finance/chart/{sym}',
                             params={'range': '2y', 'interval': '1d'}, headers=_UA, timeout=15)
            j = r.json()
            res = ((j.get('chart') or {}).get('result') or [None])[0]
            if not res:
                continue
            meta = res.get('meta') or {}
            tzname = meta.get('exchangeTimezoneName') or 'UTC'
            tz = ZoneInfo(tzname)
            ts = res.get('timestamp') or []
            closes = (((res.get('indicators') or {}).get('quote') or [{}])[0]).get('close') or []
            bars = []
            for t, c in zip(ts, closes):
                if c is None:
                    continue
                d = datetime.datetime.fromtimestamp(t, tz).strftime('%Y-%m-%d')
                if bars and bars[-1][0] == d:
                    bars[-1] = (d, float(c))
                else:
                    bars.append((d, float(c)))
            price = meta.get('regularMarketPrice')
            data = {'name': meta.get('longName') or meta.get('shortName') or '', 'price': float(price) if price else (bars[-1][1] if bars else None),
                    'tz': tzname, 'bars': bars}
            break
        except Exception as e:
            logger.warning(f'[我的分析] Yahoo {sym} 抓不到（{host}）: {e}')
    if data:
        _px_cache[sym] = (now, data)
    return data


def lookup(code):
    """使用者打的代號 → {market, code, yahoo, name, price}。找不到丟 StoreError。"""
    raw = str(code or '').strip().upper().replace('.TW', '').replace('.TWO', '')
    if not raw or not re.fullmatch(r'[0-9A-Z.\-]{1,12}', raw):
        raise StoreError('股票代號格式不對（台股打數字，例如 2330；美股打英文，例如 NVDA）')
    if re.match(r'^\d', raw):   # 台股（上市、上櫃、ETF 例如 0050、00631L）
        names = _tw_names()
        nm, ex = names.get(raw, ('', None))
        order = [ex] if ex else ['TW', 'TWO']
        for suf in order + [s for s in ('TW', 'TWO') if s not in order]:
            d = _yahoo(f'{raw}.{suf}')
            if d and d['bars']:
                return {'market': 'tw', 'code': raw, 'yahoo': f'{raw}.{suf}', 'name': nm or d['name'], 'price': d['price']}
        raise StoreError(f'找不到台股 {raw}')
    d = _yahoo(raw)
    if d and d['bars']:
        return {'market': 'us', 'code': raw, 'yahoo': raw, 'name': d['name'], 'price': d['price']}
    raise StoreError(f'找不到美股 {raw}')


# ---------------------------------------------------------------- 存取
def _load():
    return list(get_store().get_kv(KV_KEY, []) or [])


def _save(items):
    get_store().put_kv(KV_KEY, items)


def _local_date(iso, tzname):
    ms = datetime.datetime.fromisoformat(iso.replace('Z', '+00:00'))
    return ms.astimezone(ZoneInfo(tzname)).strftime('%Y-%m-%d')


def create(body):
    info = lookup(body.get('code'))
    view = body.get('view')
    if view not in VIEWS:
        raise StoreError('請選看漲、看跌或盤整')
    try:
        price = float(str(body.get('price') if body.get('price') not in (None, '') else info['price']).replace(',', ''))
    except Exception:
        raise StoreError('價格要填數字')
    if not price > 0:
        raise StoreError('價格要大於 0')
    tzname = 'Asia/Taipei' if info['market'] == 'tw' else 'America/New_York'
    created = now_iso()
    item = {
        'id': uuid.uuid4().hex[:12], 'market': info['market'], 'code': info['code'], 'yahoo': info['yahoo'],
        'name': info['name'], 'view': view, 'price': price, 'created_at': created,
        'date': _local_date(created, tzname),        # 交易所當地日期（美股用美東日期）
        'reason': str(body.get('reason') or '')[:4000],
        'shots': [str(x) for x in (body.get('shots') or [])][:MAX_SHOTS],
        'tags': [t for t in (body.get('tags') or []) if t in TAGS],
        'override5': None, 'override20': None,
    }
    with _lock:
        items = _load()
        items.append(item)
        _save(items)
    return enrich(item)


def update(iid, body):
    with _lock:
        items = _load()
        for it in items:
            if it.get('id') == iid:
                if 'reason' in body:
                    it['reason'] = str(body.get('reason') or '')[:4000]
                if 'shots' in body:
                    it['shots'] = [str(x) for x in (body.get('shots') or [])][:MAX_SHOTS]
                if 'tags' in body:
                    it['tags'] = [t for t in (body.get('tags') or []) if t in TAGS]
                for k in ('override5', 'override20'):
                    if k in body:
                        v = body.get(k)
                        it[k] = v if v in (True, False) else None
                _save(items)
                return enrich(it)
    raise StoreError('找不到這筆分析')


def delete(iid):
    with _lock:
        items = _load()
        left = [x for x in items if x.get('id') != iid]
        if len(left) == len(items):
            raise StoreError('找不到這筆分析')
        _save(left)


# ---------------------------------------------------------------- 對答案
def judge(view, chg):
    if chg is None:
        return None
    if view == 'up':
        return chg > 0
    if view == 'down':
        return chg < 0
    return abs(chg) <= FLAT_PCT


def enrich(it, px=None):
    """幫一筆分析算：到今天、5 天後、20 天後。"""
    out = dict(it)
    px = px if px is not None else _yahoo(it.get('yahoo'))
    p0 = it.get('price')
    out['now'] = None
    out['r'] = {}
    if px and p0:
        if px.get('price'):
            out['now'] = {'price': px['price'], 'chg': (px['price'] - p0) / p0 * 100}
        after = [b for b in px['bars'] if b[0] > it.get('date', '')]
        for n in DAYS:
            if len(after) >= n:
                d, c = after[n - 1]
                chg = (c - p0) / p0 * 100
                auto = judge(it.get('view'), chg)
                ov = it.get(f'override{n}')
                out['r'][str(n)] = {'date': d, 'close': c, 'chg': chg, 'auto': auto, 'ok': ov if ov in (True, False) else auto, 'manual': ov in (True, False)}
            else:
                out['r'][str(n)] = {'left': n - len(after)}   # 還差幾個交易日
    return out


def list_all():
    items = _load()
    syms = {x.get('yahoo') for x in items if x.get('yahoo')}
    pxs = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        for s, d in zip(syms, ex.map(_yahoo, syms)):
            pxs[s] = d
    out = [enrich(x, pxs.get(x.get('yahoo')) or {}) for x in items]
    out.sort(key=lambda x: x.get('created_at') or '', reverse=True)
    return {'ideas': out, 'days': list(DAYS), 'flat_pct': FLAT_PCT, 'tags': TAGS, 'max_shots': MAX_SHOTS}
