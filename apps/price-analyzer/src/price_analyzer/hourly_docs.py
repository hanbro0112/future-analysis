"""
分鐘 K 棒的 Firestore 小時文件格式

每個交易日的集合 `market/{商品}/{YYYYMMDD}` 內，每份文件收一個小時的分鐘 K 棒：

    日盤  D00 08:45-09:44   D01 09:45-10:44   D02 10:45-11:44   D03 11:45-12:44   D04 12:45-13:45
    夜盤  N00 15:00-15:59 … N08 23:00-23:59   N09 00:00-00:59 … N13 04:00-05:00

文件 ID 用序號而不用時間，因為夜盤跨午夜，時間命名（N0000 會排在 N1500 前面）排序會錯亂。
文件內容：

    { "session": "D", "bars": { "0845": {...K 棒與分析...}, "0846": {...} }, "updated_at": ... }

每分鐘只 merge 一個 `bars.{HHMM}` key，遲到 tick 補寫也只改那一根。
"""
from typing import Any, Dict, Optional

from .minute_aggregator import MinuteBar

# 日盤 08:45 起每小時一份，共 D00-D04（13:45 併入最後一份）
DAY_SESSION_START_MINUTE = 8 * 60 + 45
DAY_DOC_COUNT = 5

# 夜盤 15:00 起每小時一份，共 N00-N13（05:00 併入最後一份）
NIGHT_SESSION_START_MINUTE = 15 * 60
NIGHT_DOC_COUNT = 14

MINUTES_PER_DAY = 24 * 60


def hour_doc_id(time_hhmm: str, market_type: str) -> str:
    """
    分鐘 K 棒所屬的小時文件 ID。

    盤前、盤後等時段外的分鐘（例如 08:30 的試搓 tick）併入最近的文件，不另開文件。

    Args:
        time_hhmm: 分鐘 K 棒時間，格式 HHMM
        market_type: 'regular'（日盤）或 'after_hours'（夜盤）
    """
    minute_of_day = int(time_hhmm[:2]) * 60 + int(time_hhmm[2:])

    if market_type == 'regular':
        index = (minute_of_day - DAY_SESSION_START_MINUTE) // 60
        return f"D{min(max(index, 0), DAY_DOC_COUNT - 1):02d}"

    # 夜盤：把 00:00-05:00 視為接在 24:00 之後，才能與 15:00 連續計算
    offset = minute_of_day - NIGHT_SESSION_START_MINUTE
    if offset < 0:
        offset += MINUTES_PER_DAY
    index = offset // 60
    return f"N{min(index, NIGHT_DOC_COUNT - 1):02d}"


def analysis_to_dict(analysis: Any) -> Dict[str, Any]:
    """多空分析結果轉成可寫入 Firestore／JSON 的字典"""
    return {
        'signal': analysis.signal,
        'long_ratio': float(analysis.long_ratio),
        'short_ratio': float(analysis.short_ratio),
        'confidence': float(analysis.confidence),
        'volume_explosion_level': analysis.volume_indicator.explosion_level,
        'sentiment_label': analysis.sentiment_indicator.sentiment_label,
        'sentiment_score': float(analysis.sentiment_indicator.sentiment_score),
        'volatility': analysis.sentiment_indicator.volatility,
        'basis': float(analysis.basis_analysis.basis),
        'basis_pct': float(analysis.basis_analysis.basis_pct),
    }


def bar_to_payload(bar: MinuteBar) -> Dict[str, Any]:
    """
    K 棒轉成文件內 `bars.{HHMM}` 與即時訊息共用的欄位。

    商品代碼已在路徑中、K 棒時間戳記可由 date + time 推得，不重複存放以節省文件大小。
    """
    return {
        'date': bar.date,
        'time': bar.time,
        'market_type': bar.market_type,
        'open': float(bar.open),
        'high': float(bar.high),
        'low': float(bar.low),
        'close': float(bar.close),
        'volume': bar.volume,
        'buy_volume': bar.buy_volume,
        'sell_volume': bar.sell_volume,
        'avg_price': float(bar.avg_price),
        'tick_count': bar.tick_count,
        'bid_total_vol': bar.bid_total_vol,
        'ask_total_vol': bar.ask_total_vol,
    }


def build_hour_doc_update(bar: MinuteBar, analysis: Optional[Any] = None) -> Dict[str, Any]:
    """
    建立寫入小時文件的 merge 資料：只包含該分鐘的 `bars.{HHMM}`。

    補寫（遲到 tick 更新）時不傳 analysis，merge 不會動到第一次寫入的分析欄位。
    """
    payload = bar_to_payload(bar)
    if analysis is not None:
        payload['analysis'] = analysis_to_dict(analysis)

    return {
        'session': hour_doc_id(bar.time, bar.market_type)[0],
        'bars': {bar.time: payload},
    }
