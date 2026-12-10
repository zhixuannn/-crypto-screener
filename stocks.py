"""
美股、美國指數（BingX 的股票／指數永續合約）。

BingX 上的代號很長（例如 S&P500 叫 NCSISP5002USD-USDT），網站一律顯示好讀的名字，
查詢時打 SP500、NASDAQ、NVDA、SPACEX 之類的都找得到。
這些合約沒有 OKX 的 OI／CVD／多空比，數據分析那塊會顯示「沒有數據」；BingX 的資金費率、持倉量照樣有。
"""

import re

# BingX 代號 → (網站顯示的名字, TradingView 看圖用的代號：TV 上 BingX 的美股合約叫 BINGX:名字USDT.P，跟網站同一份 K 線)
STOCKS = {
    'NCSISP5002USD': ('SP500', 'BINGX:SP500USDT.P'),
    'NCSINASDAQ1002USD': ('NASDAQ100', 'BINGX:NASDAQ100USDT.P'),
    'NCSIRUSSELL20002USD': ('RUSSELL2000', 'BINGX:RUSSELL2000USDT.P'),
    'NCSIDOWJONES2USD': ('DOWJONES', 'BINGX:DOWJONESUSDT.P'),
    'NCSKNVDA2USD': ('NVDA', 'BINGX:NVDAUSDT.P'),
    'NCSKSPCX2USD': ('SPCX', 'BINGX:SPCXUSDT.P'),
}

# 查詢時可以打的別名（幣的代號優先：例如 SPX 是一個幣，不會被當成標普）
ALIASES = {
    'SP500': 'NCSISP5002USD', 'SNP500': 'NCSISP5002USD', 'SANDP500': 'NCSISP5002USD', 'US500': 'NCSISP5002USD', '標普': 'NCSISP5002USD',
    'NASDAQ100': 'NCSINASDAQ1002USD', 'NASDAQ': 'NCSINASDAQ1002USD', 'NDX': 'NCSINASDAQ1002USD', 'NQ': 'NCSINASDAQ1002USD',
    'NSDQ100': 'NCSINASDAQ1002USD', 'US100': 'NCSINASDAQ1002USD', '那斯達克': 'NCSINASDAQ1002USD',
    'RUSSELL2000': 'NCSIRUSSELL20002USD', 'RUSSELL': 'NCSIRUSSELL20002USD', 'RUT': 'NCSIRUSSELL20002USD', 'US2000': 'NCSIRUSSELL20002USD',
    '羅素': 'NCSIRUSSELL20002USD',
    'DOWJONES': 'NCSIDOWJONES2USD', 'DOW': 'NCSIDOWJONES2USD', 'DJI': 'NCSIDOWJONES2USD', 'DJIA': 'NCSIDOWJONES2USD', 'US30': 'NCSIDOWJONES2USD',
    '道瓊': 'NCSIDOWJONES2USD',
    'NVDA': 'NCSKNVDA2USD', 'NVIDIA': 'NCSKNVDA2USD', '輝達': 'NCSKNVDA2USD',
    'SPCX': 'NCSKSPCX2USD', 'SPACEX': 'NCSKSPCX2USD',
}

_PREFIX = re.compile(r'^NCS[IK](.+?)2USD$')


def base_of(symbol: str) -> str:
    return str(symbol or '').split('/')[0].split(':')[0]


def is_stock(symbol: str) -> bool:
    return bool(_PREFIX.match(base_of(symbol).upper()))


def display(symbol: str) -> str:
    """'NCSISP5002USD/USDT:USDT' → 'SP500'；一般的幣原樣回傳（BTC）。"""
    b = base_of(symbol)
    if b in STOCKS:
        return STOCKS[b][0]
    m = _PREFIX.match(b.upper())
    return m.group(1) if m else b


def tv_symbol(symbol: str):
    """TradingView 看圖代號；不是美股回傳 None（照原本 BINGX:XXXUSDT.P）。"""
    b = base_of(symbol)
    if b in STOCKS:
        return STOCKS[b][1]
    m = _PREFIX.match(b.upper())
    return f'BINGX:{m.group(1)}USDT.P' if m else None


def raw_base(name: str, known_bases=None):
    """顯示名字／別名 → BingX 代號（SP500 → NCSISP5002USD）。找不到回傳 None。
    known_bases：BingX 現有的代號，用來找名單外的其他美股（例如打 AAPL → NCSKAAPL2USD）。"""
    n = str(name or '').strip().upper()
    if not n:
        return None
    if n in STOCKS:
        return n
    for raw, (disp, _) in STOCKS.items():
        if disp == n:
            return raw
    if n in ALIASES:
        return ALIASES[n]
    if known_bases is not None:
        for cand in (f'NCSK{n}2USD', f'NCSI{n}2USD'):
            if cand in known_bases:
                return cand
    return None


def scan_symbols():
    """要一起掃的美股合約（完整交易對）。"""
    return [f'{raw}/USDT:USDT' for raw in STOCKS]


def js_names() -> dict:
    """給前端：BingX 代號 → 顯示名字、TV 代號。"""
    return {raw: {'n': d, 'tv': tv} for raw, (d, tv) in STOCKS.items()}
