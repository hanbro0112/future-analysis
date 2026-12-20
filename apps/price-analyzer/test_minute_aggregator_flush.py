"""
測試分鐘聚合器的逾時自動 flush 機制是否正確以台北時間為準（而非容器預設的 UTC）
"""
import sys
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal

src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(src_path))

from price_analyzer.strategy import TickData
from price_analyzer.minute_aggregator import MinuteAggregator


def make_tick(dt: datetime) -> TickData:
    """建立最小可用的測試 tick 資料"""
    return TickData(
        code="MXFF6",
        datetime=dt,
        open=Decimal("21800"),
        underlying_price=Decimal("21790"),
        bid_side_total_vol=1000,
        ask_side_total_vol=1000,
        avg_price=Decimal("21800"),
        close=Decimal("21800"),
        high=Decimal("21805"),
        low=Decimal("21795"),
        amount=Decimal("21800"),
        total_amount=Decimal("2180000"),
        volume=10,
        total_volume=1000,
        tick_type=1,
        chg_type=2,
        price_chg=Decimal("0"),
        pct_chg=Decimal("0"),
        simtrade=False,
    )


def test_should_flush_uses_taipei_time_not_utc(monkeypatch):
    """last_minute（台北時間）與「現在」的差距若超過門檻，should_flush 應回傳 True"""
    aggregator = MinuteAggregator()
    tick_time = datetime(2026, 7, 27, 16, 30, 0)
    aggregator.add_tick(make_tick(tick_time))

    monkeypatch.setattr(
        "price_analyzer.minute_aggregator.now_taipei",
        lambda: tick_time + timedelta(minutes=2),
    )

    assert aggregator.should_flush(delay_minutes=1.5) is True


def test_should_flush_false_when_within_threshold(monkeypatch):
    """last_minute 與「現在」的差距若未超過門檻，should_flush 應回傳 False"""
    aggregator = MinuteAggregator()
    tick_time = datetime(2026, 7, 27, 16, 30, 0)
    aggregator.add_tick(make_tick(tick_time))

    monkeypatch.setattr(
        "price_analyzer.minute_aggregator.now_taipei",
        lambda: tick_time + timedelta(seconds=30),
    )

    assert aggregator.should_flush(delay_minutes=1.5) is False


def test_auto_flush_if_needed_finalizes_stale_bar(monkeypatch):
    """超過門檻時，auto_flush_if_needed 應完成該分鐘的 bar 並觸發回調"""
    completed = []
    aggregator = MinuteAggregator(on_minute_complete=completed.append)
    tick_time = datetime(2026, 7, 27, 16, 30, 0)
    aggregator.add_tick(make_tick(tick_time))

    monkeypatch.setattr(
        "price_analyzer.minute_aggregator.now_taipei",
        lambda: tick_time + timedelta(minutes=2),
    )

    bars = aggregator.auto_flush_if_needed(delay_minutes=1.5)

    assert len(bars) == 1
    assert len(completed) == 1
    assert bars[0].time == "1630"


# ========== 收盤時間點 flush ==========

CLOSE_FLUSH_DELAY = timedelta(seconds=5)


def _flush_at(monkeypatch, tick_time: datetime, now: datetime) -> list:
    """在 tick_time 送入一筆 tick，並以 now 為現在時間執行 auto flush，回傳完成的分鐘 bar"""
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(tick_time))
    monkeypatch.setattr("price_analyzer.minute_aggregator.now_taipei", lambda: now)
    return aggregator.auto_flush_if_needed(delay_minutes=1.5)


def test_day_session_last_bar_is_flushed_five_seconds_after_close(monkeypatch):
    """日盤最後一根 13:44 在 13:45:05 就完成，不用等 1.5 分鐘保險機制（13:45:30）"""
    tick_time = datetime(2026, 7, 27, 13, 44, 30)
    close_at = datetime(2026, 7, 27, 13, 45, 0)

    assert _flush_at(monkeypatch, tick_time, close_at + CLOSE_FLUSH_DELAY) != []
    assert _flush_at(monkeypatch, tick_time, close_at + CLOSE_FLUSH_DELAY - timedelta(seconds=1)) == []


def test_day_session_flushed_bar_is_the_1344_bar(monkeypatch):
    bars = _flush_at(monkeypatch, datetime(2026, 7, 27, 13, 44, 30), datetime(2026, 7, 27, 13, 45, 5))

    assert [bar.time for bar in bars] == ["1344"]


def test_night_session_last_bar_is_flushed_after_0500(monkeypatch):
    """夜盤最後一根 04:59 在 05:00:05 完成，日期歸屬仍是前一天"""
    tick_time = datetime(2026, 7, 28, 4, 59, 30)
    close_at = datetime(2026, 7, 28, 5, 0, 0)

    bars = _flush_at(monkeypatch, tick_time, close_at + CLOSE_FLUSH_DELAY)

    assert [bar.time for bar in bars] == ["0459"]
    assert bars[0].date == "2026-07-27"
    assert _flush_at(monkeypatch, tick_time, close_at + CLOSE_FLUSH_DELAY - timedelta(seconds=1)) == []


def test_night_session_evening_bar_is_not_flushed_by_close_time_before_next_morning(monkeypatch):
    """夜盤 23:59 的收盤時間點是隔天 05:00，不能被當天的 05:00 誤判成已收盤"""
    tick_time = datetime(2026, 7, 27, 23, 59, 30)

    assert _flush_at(monkeypatch, tick_time, tick_time + timedelta(seconds=30)) == []


def test_mid_session_bar_is_not_flushed_early(monkeypatch):
    tick_time = datetime(2026, 7, 27, 10, 30, 30)

    assert _flush_at(monkeypatch, tick_time, tick_time + timedelta(seconds=40)) == []


def test_should_flush_is_true_after_close_even_within_delay_minutes(monkeypatch):
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(datetime(2026, 7, 27, 13, 44, 50)))

    monkeypatch.setattr(
        "price_analyzer.minute_aggregator.now_taipei", lambda: datetime(2026, 7, 27, 13, 45, 6)
    )

    assert aggregator.should_flush(delay_minutes=1.5) is True
