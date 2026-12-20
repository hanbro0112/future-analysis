"""
測試 broadcaster 的轉發行為：丟棄過期 / 亂序 / 格式不符的訊息、每個商品只保留最新一則待廣播、
新連線先收到快取的最後一則、慢或壞掉的連線被移除而不影響其他連線，以及訂閱時帶保留時間。
"""
import asyncio
import sys
from pathlib import Path

import pytest

apps_path = Path(__file__).resolve().parents[1]
src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(apps_path))
sys.path.insert(0, str(src_path))

import price_broadcaster
from price_broadcaster import PriceBroadcaster


def make_message(ts: int, code: str = "MXFF6", price: float = 100.0) -> dict:
    return {
        "type": "bar",
        "ts": ts,
        "code": code,
        "price": price,
        "current": {"time": "0900", "close": price},
        "prev": None,
        "analysis": None,
    }


class FakeWebSocket:
    def __init__(self, fail: bool = False, hang: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail
        self.hang = hang
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, message: dict) -> None:
        if self.hang:
            await asyncio.sleep(60)
        if self.fail:
            raise RuntimeError("connection closed")
        self.sent.append(message)

    async def receive_text(self) -> str:
        raise price_broadcaster.WebSocketDisconnect()


# ========== handle_message ==========


def test_newer_message_replaces_cache_and_is_queued() -> None:
    broadcaster = PriceBroadcaster()

    broadcaster.handle_message(make_message(ts=1, price=100))
    broadcaster.handle_message(make_message(ts=2, price=101))

    assert broadcaster.latest_messages["MXFF6"]["price"] == 101
    assert broadcaster._outbox["MXFF6"]["ts"] == 2  # 同商品只保留最新一則待廣播


def test_stale_or_duplicate_messages_are_dropped() -> None:
    """Pub/Sub 不保證順序：比已處理過的更舊（或相同）的訊息不能蓋掉較新的狀態"""
    broadcaster = PriceBroadcaster()
    broadcaster.handle_message(make_message(ts=10, price=110))

    broadcaster.handle_message(make_message(ts=9, price=109))
    broadcaster.handle_message(make_message(ts=10, price=999))  # 重複投遞

    assert broadcaster.latest_messages["MXFF6"]["price"] == 110
    assert broadcaster._latest_ts["MXFF6"] == 10


def test_each_code_is_tracked_independently() -> None:
    broadcaster = PriceBroadcaster()

    broadcaster.handle_message(make_message(ts=10, code="MXFF6"))
    broadcaster.handle_message(make_message(ts=5, code="TXFF6"))  # 另一個商品的時間較小也要收

    assert set(broadcaster.latest_messages) == {"MXFF6", "TXFF6"}


@pytest.mark.parametrize(
    "data",
    [
        {"type": "price", "code": "MXFF6", "ts": 1},  # 不是 bar
        {"type": "bar", "ts": 1},  # 沒有 code
        {"type": "bar", "code": "MXFF6"},  # 沒有 ts
        {"type": "bar", "code": "MXFF6", "ts": "1"},  # ts 不是數字
        {},
    ],
)
def test_malformed_messages_are_ignored(data: dict) -> None:
    broadcaster = PriceBroadcaster()

    broadcaster.handle_message(data)

    assert broadcaster.latest_messages == {}
    assert broadcaster._outbox == {}


def test_drop_logs_are_throttled(capsys: pytest.CaptureFixture[str]) -> None:
    broadcaster = PriceBroadcaster()
    broadcaster.handle_message(make_message(ts=100))

    for _ in range(price_broadcaster.DROP_LOG_EVERY + 1):
        broadcaster.handle_message(make_message(ts=1))

    assert capsys.readouterr().out.count("丟棄") == 2  # 第 1 筆與第 DROP_LOG_EVERY 筆


# ========== 廣播 ==========


def test_broadcast_sends_latest_message_to_all_connections_concurrently() -> None:
    async def scenario() -> tuple[FakeWebSocket, FakeWebSocket]:
        broadcaster = PriceBroadcaster()
        first, second = FakeWebSocket(), FakeWebSocket()
        broadcaster.active_connections.update({first, second})  # type: ignore[arg-type]

        task = asyncio.create_task(broadcaster.broadcast_messages())
        broadcaster.handle_message(make_message(ts=1, price=100))
        broadcaster.handle_message(make_message(ts=2, price=101))  # 廣播前又來一則：只送最新的
        await asyncio.sleep(0.05)
        task.cancel()
        return first, second

    first, second = asyncio.run(scenario())

    assert [m["price"] for m in first.sent] == [101]
    assert [m["price"] for m in second.sent] == [101]


def test_failing_and_hanging_connections_are_removed_without_blocking_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(price_broadcaster, "SEND_TIMEOUT_SECONDS", 0.05)

    async def scenario() -> tuple[PriceBroadcaster, FakeWebSocket, FakeWebSocket, FakeWebSocket]:
        broadcaster = PriceBroadcaster()
        healthy, broken, slow = FakeWebSocket(), FakeWebSocket(fail=True), FakeWebSocket(hang=True)
        broadcaster.active_connections.update({healthy, broken, slow})  # type: ignore[arg-type]

        await broadcaster._send_to_all(make_message(ts=1))
        return broadcaster, healthy, broken, slow

    broadcaster, healthy, broken, slow = asyncio.run(scenario())

    assert broadcaster.active_connections == {healthy}
    assert len(healthy.sent) == 1


def test_new_connection_receives_cached_messages_first() -> None:
    async def scenario() -> FakeWebSocket:
        broadcaster = PriceBroadcaster()
        broadcaster.handle_message(make_message(ts=1, code="MXFF6", price=100))
        broadcaster.handle_message(make_message(ts=2, code="MXFF6", price=105))
        ws = FakeWebSocket()

        await broadcaster.handle_websocket(ws)  # type: ignore[arg-type]
        assert broadcaster.active_connections == set()  # 斷線後已移除
        return ws

    ws = asyncio.run(scenario())

    assert ws.accepted is True
    assert [m["price"] for m in ws.sent] == [105]  # 只有最新的一則


def test_new_connection_with_empty_cache_receives_nothing() -> None:
    async def scenario() -> FakeWebSocket:
        ws = FakeWebSocket()
        await PriceBroadcaster().handle_websocket(ws)  # type: ignore[arg-type]
        return ws

    assert asyncio.run(scenario()).sent == []


def test_clear_realtime_state_resets_cache_and_outbox() -> None:
    broadcaster = PriceBroadcaster()
    broadcaster.handle_message(make_message(ts=1))

    broadcaster.clear_realtime_state()

    assert (broadcaster.latest_messages, broadcaster._latest_ts, broadcaster._outbox) == ({}, {}, {})
    # 清空後下個時段的第一則訊息即使 ts 比較小也要能被接受
    broadcaster.handle_message(make_message(ts=1))
    assert "MXFF6" in broadcaster.latest_messages


# ========== 訂閱設定 ==========


def test_subscribe_uses_realtime_topic_with_short_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class CapturingSubscriber:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def subscribe(self, callback: object) -> None:
            captured["callback"] = callback

    monkeypatch.setattr(price_broadcaster, "PubSubSubscriber", CapturingSubscriber)
    monkeypatch.setitem(price_broadcaster.config, "pubsub_topic_id_realtime", "price-realtime")
    monkeypatch.setitem(
        price_broadcaster.config, "pubsub_subscription_id_broadcaster", "price-realtime-broadcaster-subscription"
    )

    asyncio.run(PriceBroadcaster().subscribe_pubsub())

    assert captured["topic_id"] == "price-realtime"
    assert captured["subscription_id"] == "price-realtime-broadcaster-subscription"
    assert captured["message_retention_seconds"] == 600


def test_message_from_subscription_thread_is_handled_on_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """訂閱回調在背景執行緒，必須交回事件迴圈才處理訊息"""
    handled_threads: list[str] = []

    class DeliveringSubscriber:
        def __init__(self, **kwargs: object) -> None:
            pass

        def subscribe(self, callback: object) -> None:
            callback(make_message(ts=1))  # type: ignore[operator]

    monkeypatch.setattr(price_broadcaster, "PubSubSubscriber", DeliveringSubscriber)

    async def scenario() -> PriceBroadcaster:
        broadcaster = PriceBroadcaster()
        original = broadcaster.handle_message

        def recording(data: dict) -> None:
            import threading

            handled_threads.append(threading.current_thread().name)
            original(data)

        broadcaster.handle_message = recording  # type: ignore[method-assign]
        await broadcaster.subscribe_pubsub()
        await asyncio.sleep(0.01)  # 讓 call_soon_threadsafe 排入的工作執行
        return broadcaster

    broadcaster = asyncio.run(scenario())

    assert "MXFF6" in broadcaster.latest_messages
    assert handled_threads == ["MainThread"]
