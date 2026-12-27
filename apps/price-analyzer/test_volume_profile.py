"""測試分價量：累加、多執行緒、即時視窗、讀回與寫入，以及與聚合器／推送的整合"""
import sys
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

from price_analyzer.minute_aggregator import MinuteAggregator
from price_analyzer.volume_profile import VolumeProfile, profile_location, sync_volume_profile
from test_realtime import FakePubSub, make_publisher, make_tick

KEY = ("MXF", "2026-07-27", "regular")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Store:
    def __init__(self, document: dict | None = None) -> None:
        self.document = document
        self.error: Exception | None = None
        self.saved: list[tuple[str, str, dict]] = []

    def load(self, collection: str, doc_id: str) -> dict | None:
        if self.error is not None:
            raise self.error
        return self.document

    def save(self, collection: str, doc_id: str, data: dict) -> None:
        self.saved.append((collection, doc_id, data))


def test_accumulates_total_buy_sell_per_price() -> None:
    profile = VolumeProfile()
    profile.add(KEY, Decimal("23450"), 5, 1)
    profile.add(KEY, Decimal("23450.0"), 3, 2)
    profile.add(KEY, Decimal("23451"), 1, 0)

    assert profile.recent(KEY) == {"23450": [8, 5, 3], "23451": [1, 0, 0]}


def test_concurrent_adds_to_same_price_lose_nothing() -> None:
    profile = VolumeProfile()

    def work() -> None:
        for _ in range(2000):
            profile.add(KEY, Decimal("23450"), 1, 1)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert profile.recent(KEY) == {"23450": [16000, 16000, 0]}


def test_recent_only_carries_prices_traded_within_window() -> None:
    clock = Clock()
    profile = VolumeProfile(clock)
    profile.add(KEY, Decimal("1"), 1, 1)
    clock.now += 121
    profile.add(KEY, Decimal("2"), 1, 1)

    assert list(profile.recent(KEY)) == ["2"]


def test_location_by_session() -> None:
    assert profile_location(KEY) == ("market/MXF/20260727", "VPD")
    assert profile_location(("MXF", "2026-07-27", "after_hours")) == ("market/MXF/20260727", "VPN")


def test_sync_resumes_stored_volume_then_saves_once_per_interval() -> None:
    clock = Clock()
    profile = VolumeProfile(clock)
    store = Store({"prices": {"100": [10, 6, 4]}})
    profile.add(KEY, Decimal("100"), 2, 1)

    sync_volume_profile(profile, store.load, store.save)
    profile.add(KEY, Decimal("100"), 1, 2)
    sync_volume_profile(profile, store.load, store.save)  # 未滿一分鐘
    clock.now += 60
    sync_volume_profile(profile, store.load, store.save)

    assert [data["prices"]["100"] for _, _, data in store.saved] == [[12, 8, 4], [13, 8, 5]]


def test_sync_never_overwrites_before_restore_succeeds() -> None:
    clock = Clock()
    profile = VolumeProfile(clock)
    store = Store({"prices": {"100": [10, 10, 0]}})
    store.error = RuntimeError("unavailable")
    profile.add(KEY, Decimal("100"), 1, 1)

    sync_volume_profile(profile, store.load, store.save, force=True)
    assert store.saved == []

    store.error = None
    clock.now += 60
    sync_volume_profile(profile, store.load, store.save)
    assert store.saved[0][2]["prices"]["100"] == [11, 11, 0]


def test_publish_message_carries_profile_including_late_ticks() -> None:
    aggregator = MinuteAggregator()
    base = datetime(2026, 7, 27, 9, 0, 0)
    aggregator.add_tick(make_tick(base, price=100, volume=2))
    aggregator.add_tick(make_tick(base + timedelta(minutes=1), price=101, volume=1))
    aggregator.add_tick(make_tick(base + timedelta(seconds=30), price=100, volume=3))  # 遲到
    pubsub = FakePubSub()

    make_publisher(aggregator, pubsub).publish_once()

    assert pubsub.messages[0][1]["profile"] == {"100": [5, 5, 0], "101": [1, 1, 0]}
