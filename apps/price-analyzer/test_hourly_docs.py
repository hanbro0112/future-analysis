"""
測試小時文件的 ID 對應：日盤 D00-D04、夜盤 N00-N13，邊界分鐘落在正確的文件
"""
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(src_path))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price_analyzer.hourly_docs import (
    DAY_DOC_COUNT,
    NIGHT_DOC_COUNT,
    bar_to_payload,
    build_hour_doc_update,
    hour_doc_id,
)
from price_analyzer.minute_aggregator import MinuteBar


@pytest.mark.parametrize(
    ("time_hhmm", "expected"),
    [
        ("0845", "D00"),
        ("0944", "D00"),
        ("0945", "D01"),
        ("1044", "D01"),
        ("1045", "D02"),
        ("1144", "D02"),
        ("1145", "D03"),
        ("1244", "D03"),
        ("1245", "D04"),
        ("1329", "D04"),  # 結算日 13:30 收盤的最後一根
        ("1344", "D04"),
        ("1345", "D04"),  # 13:45 併入最後一份
    ],
)
def test_day_session_hour_doc_id(time_hhmm: str, expected: str) -> None:
    assert hour_doc_id(time_hhmm, "regular") == expected


@pytest.mark.parametrize(
    ("time_hhmm", "expected"),
    [
        ("1500", "N00"),
        ("1559", "N00"),
        ("1600", "N01"),
        ("2300", "N08"),
        ("2359", "N08"),
        ("0000", "N09"),  # 跨午夜後接續編號
        ("0059", "N09"),
        ("0100", "N10"),
        ("0300", "N12"),
        ("0400", "N13"),
        ("0459", "N13"),  # 夜盤最後一根
        ("0500", "N13"),  # 05:00 併入最後一份
    ],
)
def test_night_session_hour_doc_id(time_hhmm: str, expected: str) -> None:
    assert hour_doc_id(time_hhmm, "after_hours") == expected


def test_doc_ids_sort_in_chronological_order() -> None:
    """文件 ID 字典序就是時間順序（這是用序號而不用時間命名的原因）"""
    day = [f"D{i:02d}" for i in range(DAY_DOC_COUNT)]
    night = [f"N{i:02d}" for i in range(NIGHT_DOC_COUNT)]
    assert day == sorted(day)
    assert night == sorted(night)


def test_pre_open_minutes_fall_into_nearest_doc() -> None:
    assert hour_doc_id("0830", "regular") == "D00"
    assert hour_doc_id("1400", "regular") == "D04"


def make_bar() -> MinuteBar:
    return MinuteBar(
        code="MXFF6",
        timestamp=datetime(2026, 7, 27, 9, 0),
        date="2026-07-27",
        time="0900",
        market_type="regular",
        open=Decimal("100"),
        high=Decimal("120"),
        low=Decimal("90"),
        close=Decimal("110"),
        volume=5,
        buy_volume=3,
        sell_volume=2,
        avg_price=Decimal("105.5"),
        tick_count=4,
    )


def test_bar_payload_is_plain_json_values() -> None:
    payload = bar_to_payload(make_bar())

    assert payload["time"] == "0900"
    assert payload["avg_price"] == 105.5
    assert all(isinstance(value, (str, int, float)) for value in payload.values())


def test_hour_doc_update_contains_only_that_minute() -> None:
    update = build_hour_doc_update(make_bar())

    assert update["session"] == "D"
    assert list(update["bars"]) == ["0900"]
    assert "analysis" not in update["bars"]["0900"]
