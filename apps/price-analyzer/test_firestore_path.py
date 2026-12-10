"""
測試寫入 Firestore 的路徑與文件內容：
- 商品代碼使用截斷後的格式（例如 MXFH6 -> MXF）
- 分鐘 K 棒 merge 進所屬的小時文件（日盤 D00-D04、夜盤 N00-N13），文件內只帶該分鐘的 bars.{HHMM}
"""
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(src_path))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price_analyzer import _extract_base_code, on_minute_complete
from price_analyzer.minute_aggregator import MinuteBar
from price_analyzer.strategy import LongShortAnalyzer


class FakeFirestoreWriter:
    """假的 FirestoreWriter，只記錄呼叫參數，不實際連線 GCP"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def write_document(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


def make_minute_bar(code: str, time: str = "0900", date: str = "2026-07-27", market_type: str = "regular") -> MinuteBar:
    return MinuteBar(
        code=code,
        timestamp=datetime(2026, 7, 27, int(time[:2]), int(time[2:])),
        date=date,
        time=time,
        market_type=market_type,
        open=Decimal("21800"),
        high=Decimal("21805"),
        low=Decimal("21795"),
        close=Decimal("21800"),
        volume=10,
    )


def test_extract_base_code_strips_contract_month():
    assert _extract_base_code("MXFH6") == "MXF"
    assert _extract_base_code("MXFF6") == "MXF"
    assert _extract_base_code("TXFH6") == "TXF"


def test_extract_base_code_keeps_short_code_unchanged():
    assert _extract_base_code("MX") == "MX"
    assert _extract_base_code("") == ""


def test_on_minute_complete_writes_to_truncated_code_path_and_hour_doc():
    writer = FakeFirestoreWriter()
    analyzer = LongShortAnalyzer()
    bar = make_minute_bar("MXFH6")

    on_minute_complete(bar, writer, analyzer)

    assert len(writer.calls) == 1
    call = writer.calls[0]
    assert call["collection"] == "market/MXF/20260727"
    assert call["document_id"] == "D00"


def test_on_minute_complete_merges_single_bar_key_without_resetting_created_at():
    writer = FakeFirestoreWriter()

    on_minute_complete(make_minute_bar("MXFH6", time="1030"), writer, LongShortAnalyzer())

    call = writer.calls[0]
    assert call["document_id"] == "D01"  # 10:30 在 09:45-10:44 這一份
    assert call["merge"] is True
    assert call["set_created_at"] is False
    assert call["data"]["session"] == "D"
    assert list(call["data"]["bars"]) == ["1030"]
    bar = call["data"]["bars"]["1030"]
    assert (bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]) == (21800.0, 21805.0, 21795.0, 21800.0, 10)
    assert "code" not in bar and "timestamp" not in bar  # 路徑已有代碼，時間可由 date + time 推得


def test_night_session_after_midnight_goes_to_previous_trading_date_hour_doc():
    writer = FakeFirestoreWriter()
    bar = make_minute_bar("MXFH6", time="0130", date="2026-07-27", market_type="after_hours")

    on_minute_complete(bar, writer, LongShortAnalyzer())

    call = writer.calls[0]
    assert call["collection"] == "market/MXF/20260727"  # 日期沿用夜盤所屬交易日
    assert call["document_id"] == "N10"
    assert call["data"]["session"] == "N"
