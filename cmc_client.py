"""
跟 CoinMarketCap 要「市值前N大」幣種名單的模組 (N 預設 150，可用環境變數 CMC_TOP_N 調整)。
- 每天最多真正呼叫一次 API，其餘時間都用記憶體裡的快取，節省額度
- 回傳的是幣種代號 (例如 'BTC'、'ETH')，不含交易所或交易對格式
"""

import os
import time
import logging
import requests

logger = logging.getLogger(__name__)

CMC_API_KEY = os.environ.get('CMC_API_KEY', '')
CMC_URL = 'https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest'
TOP_N = int(os.environ.get('CMC_TOP_N', '150'))
CACHE_TTL_SECONDS = 24 * 60 * 60  # 24小時

_cache_symbols = []
_cache_time = 0
_cache_ids = {}      # 代號 → CMC 編號（幣種 logo 用：s2.coinmarketcap.com/static/img/coins/64x64/編號.png）


_ids_time = 0
LOGO_N = 500         # logo 另外抓前 500 名的編號（跟掃描幾個幣無關；一天抓一次）


def _fetch_ids():
    global _ids_time
    _ids_time = time.time()
    headers = {'X-CMC_PRO_API_KEY': CMC_API_KEY}
    params = {'start': 1, 'limit': LOGO_N, 'sort': 'market_cap', 'convert': 'USD'}
    resp = requests.get(CMC_URL, headers=headers, params=params, timeout=15)
    resp.raise_for_status()
    for item in resp.json().get('data', []):
        if item.get('symbol') and item.get('id'):
            _cache_ids.setdefault(str(item['symbol']).upper(), int(item['id']))
    logger.info(f'[CMC] logo 編號 {len(_cache_ids)} 個')


def logo_ids() -> dict:
    """給頁面用的 CMC 編號（前 500 名）。第一次用、或超過一天，就在背景去抓一次。"""
    if CMC_API_KEY and time.time() - _ids_time > CACHE_TTL_SECONDS:
        import threading
        def _go():
            try:
                _fetch_ids()
            except Exception as e:
                logger.info(f'[CMC] logo 編號抓不到: {e}')
        globals()['_ids_time'] = time.time()
        threading.Thread(target=_go, daemon=True).start()
    return dict(_cache_ids)


def get_top_symbols(force_refresh: bool = False) -> list:
    """
    回傳市值前 TOP_N 大幣種代號清單 (例如 ['BTC', 'ETH', 'SOL', ...])。
    24小時內重複呼叫會直接回傳快取，不會真的打API。
    """
    global _cache_symbols, _cache_time

    now = time.time()
    cache_is_fresh = (now - _cache_time) < CACHE_TTL_SECONDS

    if cache_is_fresh and not force_refresh and _cache_symbols:
        return _cache_symbols

    if not CMC_API_KEY:
        logger.error('CMC_API_KEY 未設定，無法取得名單')
        return _cache_symbols

    try:
        headers = {'X-CMC_PRO_API_KEY': CMC_API_KEY}
        params = {'start': 1, 'limit': TOP_N, 'sort': 'market_cap', 'convert': 'USD'}
        resp = requests.get(CMC_URL, headers=headers, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        symbols = [item['symbol'] for item in data.get('data', [])]
        if symbols:
            _cache_symbols = symbols
            for item in data.get('data', []):
                if item.get('symbol') and item.get('id'):
                    _cache_ids.setdefault(str(item['symbol']).upper(), int(item['id']))
            _cache_time = now
            logger.info(f'已更新CMC前{TOP_N}大名單，共 {len(symbols)} 個幣種')
        return _cache_symbols
    except Exception as e:
        logger.warning(f'取得CMC名單失敗: {e}，使用舊快取')
        return _cache_symbols


# 舊名稱保留，避免其他地方還在用
get_top100_symbols = get_top_symbols
