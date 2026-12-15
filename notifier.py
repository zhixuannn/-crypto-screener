"""
發送 Telegram 通知的模組。
需要在環境變數設定：
- TELEGRAM_BOT_TOKEN：你的Bot Token
- TELEGRAM_CHAT_ID：你的Chat ID（所有通知都會發給你，包含日誌）
- TELEGRAM_SHARE_CHAT_IDS（可不設）：要分享訊號的朋友 Chat ID，好幾個用逗號隔開，例如 123456,789012
  朋友只會收到「進場訊號／平倉」這類訊號通知，不會收到你的【日誌】
  ※ 朋友要先在 Telegram 對機器人按「開始」(/start)，機器人才傳得到訊息給他
"""
import os
import requests

BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')
SHARE_CHAT_IDS = [x.strip() for x in os.environ.get('TELEGRAM_SHARE_CHAT_IDS', '').replace('，', ',').split(',') if x.strip()]


def _send_one(chat_id: str, text: str) -> bool:
    url = f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage'
    try:
        resp = requests.post(url, data={
            'chat_id': chat_id,
            'text': text,
            'parse_mode': 'HTML',
        }, timeout=10)
        if resp.status_code != 200:
            print(f'[notifier] 發給 {chat_id} 失敗 ({resp.status_code})：{resp.text[:200]}')
        return resp.status_code == 200
    except Exception as e:
        print(f'[notifier] 發送Telegram通知失敗: {e}')
        return False


def send_telegram_message(text: str, share: bool = False) -> bool:
    """發給你自己；share=True 時也發給 TELEGRAM_SHARE_CHAT_IDS 裡的朋友（訊號通知用）。回傳你自己有沒有收到。"""
    if not BOT_TOKEN or not CHAT_ID:
        print('[notifier] 尚未設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，跳過通知')
        return False
    ok = _send_one(CHAT_ID, text)
    if share:
        for cid in SHARE_CHAT_IDS:
            if cid != CHAT_ID:
                _send_one(cid, text)
    return ok


def test_share(text: str) -> list:
    """測試用：發一則訊息給分享名單，回傳每個對象的結果（ID 只露前後幾碼）。"""
    out = []
    for cid in SHARE_CHAT_IDS:
        masked = cid[:3] + '…' + cid[-3:] if len(cid) > 6 else cid
        try:
            r = requests.post(f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage',
                              data={'chat_id': cid, 'text': text}, timeout=10)
            j = r.json() if r.headers.get('content-type', '').startswith('application/json') else {}
            out.append({'id': masked, 'ok': r.status_code == 200, 'error': None if r.status_code == 200 else j.get('description', str(r.status_code))})
        except Exception as e:
            out.append({'id': masked, 'ok': False, 'error': str(e)[:120]})
    return out


def format_signal_message(symbol: str, direction: str, entry_price: float, sl_price: float, tp_price: float,
                           timeframe: str, strategy_label: str = 'XUAN 3+1', score: dict = None, source: str = None) -> str:
    direction_text = '📈 做多 (Long)' if direction == 'long' else '📉 做空 (Short)'
    risk = abs(entry_price - sl_price)
    risk_pct = (risk / entry_price) * 100 if entry_price else 0
    tp_line = f'止盈價: {tp_price:.6g}\n' if tp_price is not None else ''
    score_line = ''
    if score:
        smax = score.get('max', 40)
        title = '綜合評分' if smax == 100 else '資料評分'
        detail = score.get('detail') or []
        if detail:
            parts = ' ｜ '.join(f"{i['l']} {i['s']}/{i['m']}" for i in detail)
            score_line = f'{title}: <b>{score["total"]}/{smax}</b>\n{parts}\n'
        else:
            score_line = f'{title}: <b>{score["total"]}/{smax}</b>\n'
        if score.get('warning'):
            score_line += f'⚠️ <b>要小心</b>：{score["warning"]}\n'
    source_line = '來源: TV 警報觸發\n' if source == 'tv' else ''
    return (
        f'<b>{strategy_label} 進場訊號</b>\n'
        f'幣種: <b>{__import__("stocks").display(symbol)}</b>\n'
        f'週期: {timeframe}\n'
        f'方向: {direction_text}\n'
        f'進場價: {entry_price:.6g}\n'
        f'止損價: {sl_price:.6g}\n'
        f'{tp_line}'
        f'止損距離: {risk_pct:.2f}%\n'
        f'{score_line}'
        f'{source_line}'.rstrip('\n')
    )


def format_close_message(symbol: str, direction: str, status: str, entry_price: float, exit_price: float,
                          strategy_label: str = 'XUAN 3+1') -> str:
    direction_text = '做多 (Long)' if direction == 'long' else '做空 (Short)'
    is_win = status == 'tp_hit'
    result_text = '✅ 止盈' if is_win else '❌ 止損'
    if direction == 'long':
        pnl_pct = (exit_price - entry_price) / entry_price * 100
    else:
        pnl_pct = (entry_price - exit_price) / entry_price * 100
    return (
        f'<b>{strategy_label} 平倉通知</b>\n'
        f'幣種: <b>{__import__("stocks").display(symbol)}</b>\n'
        f'方向: {direction_text}\n'
        f'結果: {result_text}\n'
        f'進場價: {entry_price:.6g}\n'
        f'出場價: {exit_price:.6g}\n'
        f'損益: {pnl_pct:+.2f}%'
    )
