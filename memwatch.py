"""
記憶體看門狗：Render 免費方案只有 512MB，超過就被強制重開。
- 開機就把 glibc 的記憶體池（arena）限制成 2 個：多執行緒的 Python 很容易因為池子太多，記憶體只升不降
- 每 2 分鐘：整理一次垃圾（gc）＋把用不到的記憶體還給系統（malloc_trim），記下目前用量
- /api/mem 看得到現在用量和最近的紀錄，之後被重開時可以對照是哪個時間點衝上去的
"""
import ctypes
import gc
import logging
import threading
import time

logger = logging.getLogger(__name__)

try:
    _libc = ctypes.CDLL('libc.so.6')
    _libc.mallopt(-8, 2)          # M_ARENA_MAX = 2
except Exception:                 # 不是 Linux／glibc 就跳過
    _libc = None

HIST_MAX = 360                    # 最近 12 小時（每 2 分鐘一筆）
_hist = []
_peak = [0, 0]                    # (MB, 時間)


def rss_mb() -> float:
    try:
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:
        pass
    return 0.0


def trim():
    gc.collect()
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def note(tag=''):
    """記一筆用量；tag 是當下在做什麼（例如某個比較吃記憶體的網址）。"""
    mb = rss_mb()
    now = int(time.time() * 1000)
    _hist.append([now, mb, tag])
    del _hist[:-HIST_MAX]
    if mb > _peak[0]:
        _peak[0], _peak[1] = mb, now
    if mb >= 420:
        logger.warning(f'[記憶體] {mb} MB（快到 512MB 上限）{tag}')
    return mb


def loop(every=120):
    while True:
        try:
            before = rss_mb()
            trim()
            after = note('定時')
            logger.info(f'[記憶體] {before} → {after} MB')
        except Exception as e:
            logger.warning(f'[記憶體] 看門狗失敗: {e}')
        time.sleep(every)


def status():
    return {'ok': True, 'now_mb': rss_mb(), 'peak_mb': _peak[0], 'peak_at': _peak[1], 'hist': _hist[-120:]}
