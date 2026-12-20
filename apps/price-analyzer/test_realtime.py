"""
測試每秒即時推送：訊息內容（current / prev / analysis）、每秒成交量、時間戳遞增，
以及聚合器 snapshot 在換分鐘、遲到 tick、收盤後的行為
"""
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(src_path))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price_analyzer.minute_aggregator import MinuteAggregator
from price_analyzer.realtime import RealtimePublisher
from price_analyzer.strategy import TickData

BASE = datetime(2026, 7, 27, 9, 0, 0)  # 週一日盤


def make_tick(dt: datetime, price: float = 100.0, volume: int = 1, underlying: float | None = None) -> TickData:
    return TickData(
        code="MXFF6",
        datetime=dt,
        open=Decimal(str(price)),
        underlying_price=Decimal(str(underlying if underlying is not None else price - 1)),
        bid_side_total_vol=1000,
        ask_side_total_vol=1000,
        avg_price=Decimal(str(price)),
        close=Decimal(str(price)),
        high=Decimal(str(price)),
        low=Decimal(str(price)),
        amount=Decimal(str(price * volume)),
        total_amount=Decimal("0"),
        volume=volume,
        total_volume=100,
        tick_type=1,
        chg_type=2,
        price_chg=Decimal("0"),
        pct_chg=Decimal("0"),
        simtrade=False,
    )


class FakeAnalyzer:
    def get_latest_analysis(self) -> None:
        return None


class FakePubSub:
    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.messages: list[tuple[str, dict]] = []

    def publish_message_async(self, topic_id: str, data: dict, **attributes: str) -> bool:
        self.messages.append((topic_id, data))
        return self.accept


def make_publisher(aggregator: MinuteAggregator, pubsub: FakePubSub, clock: list[int] | None = None) -> RealtimePublisher:
    ticks = clock if clock is not None else [1_000]
    return RealtimePublisher(pubsub, "price-realtime", aggregator, FakeAnalyzer(), clock_ms=lambda: ticks[0])  # type: ignore[arg-type]


# ========== 聚合器 snapshot ==========


def test_snapshot_is_empty_before_any_tick() -> None:
    assert MinuteAggregator().snapshot() == []


def test_snapshot_returns_forming_bar_before_it_is_finalized() -> None:
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=5), price=100, volume=2))
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=20), price=105, volume=3, underlying=104))

    (snapshot,) = aggregator.snapshot()

    assert snapshot.current.time == "0900"
    assert (snapshot.current.open, snapshot.current.high, snapshot.current.close) == (Decimal("100"), Decimal("105"), Decimal("105"))
    assert snapshot.current.volume == 5
    assert snapshot.prev is None
    assert snapshot.underlying_price == 104.0


def test_snapshot_carries_previous_minute_with_late_tick_corrections() -> None:
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=10), price=100, volume=1))
    aggregator.add_tick(make_tick(BASE + timedelta(minutes=1, seconds=1), price=101, volume=1))
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=40), price=120, volume=4))  # 09:00 遲到

    (snapshot,) = aggregator.snapshot()

    assert snapshot.current.time == "0901"
    assert snapshot.prev is not None
    assert (snapshot.prev.time, snapshot.prev.high, snapshot.prev.volume) == ("0900", Decimal("120"), 5)


def test_snapshot_keeps_last_bars_after_close_without_new_ticks() -> None:
    """收盤後沒有新 tick，仍持續回傳最後一根（前端靠它收到收盤那根）"""
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(datetime(2026, 7, 27, 13, 43, 10), price=100))
    aggregator.add_tick(make_tick(datetime(2026, 7, 27, 13, 44, 30), price=101))

    first = aggregator.snapshot()
    second = aggregator.snapshot()

    assert [s.current.time for s in first] == ["1344"]
    assert first[0].prev is not None and first[0].prev.time == "1343"
    assert [s.current.close for s in second] == [Decimal("101")]


# ========== 訊息內容 ==========


def test_publish_once_sends_one_message_per_code_to_realtime_topic() -> None:
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=5), price=100, volume=2, underlying=99))
    pubsub = FakePubSub()

    assert make_publisher(aggregator, pubsub).publish_once() == 1

    topic_id, message = pubsub.messages[0]
    assert topic_id == "price-realtime"
    assert message["type"] == "bar"
    assert message["code"] == "MXFF6"
    assert (message["price"], message["underlying_price"]) == (100.0, 99.0)
    assert message["current"]["time"] == "0900"
    assert message["current"]["volume"] == 2
    assert message["prev"] is None
    assert message["analysis"] is None


def test_publish_once_does_nothing_before_any_tick() -> None:
    pubsub = FakePubSub()

    assert make_publisher(MinuteAggregator(), pubsub).publish_once() == 0
    assert pubsub.messages == []


def test_publish_once_counts_only_accepted_messages() -> None:
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(BASE))

    assert make_publisher(aggregator, FakePubSub(accept=False)).publish_once() == 0


def test_second_volume_is_the_increase_since_last_publish() -> None:
    aggregator = MinuteAggregator()
    pubsub = FakePubSub()
    publisher = make_publisher(aggregator, pubsub)

    aggregator.add_tick(make_tick(BASE + timedelta(seconds=1), volume=3))
    publisher.publish_once()  # 第一次沒有基準，量為 0
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=2), volume=4))
    aggregator.add_tick(make_tick(BASE + timedelta(seconds=2), volume=1))
    publisher.publish_once()
    publisher.publish_once()  # 這一秒沒有成交
    aggregator.add_tick(make_tick(BASE + timedelta(minutes=1, seconds=1), volume=6))
    publisher.publish_once()  # 換分鐘：新分鐘的量全部算進來

    assert [data["volume"] for _, data in pubsub.messages] == [0, 5, 0, 6]


def test_timestamps_strictly_increase_even_within_same_millisecond() -> None:
    aggregator = MinuteAggregator()
    aggregator.add_tick(make_tick(BASE))
    pubsub = FakePubSub()
    publisher = make_publisher(aggregator, pubsub, clock=[5_000])

    publisher.publish_once()
    publisher.publish_once()

    first, second = (data["ts"] for _, data in pubsub.messages)
    assert second > first
