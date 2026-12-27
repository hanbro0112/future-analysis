"""
即時 K 線推送

每秒把每個商品「目前這一分鐘」與「上一分鐘」的最新 K 棒、最新多空分析發布到 price-realtime topic，
由 price-broadcaster 轉發給前端。每則訊息都是完整的最新狀態（不是增量），
所以前端漏掉任何一則都會在下一則自動補齊，broadcaster 也只需要快取最後一則。

訊息格式：

    {
      "type": "bar",
      "ts": 1760000000000,              # 發布時間（epoch 毫秒），訂閱端用來丟棄過期 / 亂序的訊息
      "code": "MXFF6",
      "price": 23450.0,                 # 最新成交價
      "underlying_price": 23440.0,      # 現貨價格
      "volume": 12,                     # 上一秒到這一秒之間的成交量
      "current": {...K 棒...},          # 目前這一分鐘（每秒更新）
      "prev": {...K 棒...} | null,      # 上一分鐘（帶著遲到 tick 的修正）
      "analysis": {...} | null,         # 最新多空分析
      "profile": {"23450": [8, 5, 3]}   # 最近有成交價位的累計量 [總量, 外盤, 內盤]
    }
"""
import time
from typing import Any, Callable, Dict, Optional, Tuple

from pubsub import PubSubPublisher

from .hourly_docs import analysis_to_dict, bar_to_payload
from .minute_aggregator import MinuteAggregator, RealtimeSnapshot
from .strategy import LongShortAnalyzer


class RealtimePublisher:
    """把聚合器的即時狀態每秒發布到 Pub/Sub"""

    def __init__(
        self,
        publisher: PubSubPublisher,
        topic_id: str,
        aggregator: MinuteAggregator,
        analyzer: LongShortAnalyzer,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self._publisher = publisher
        self._topic_id = topic_id
        self._aggregator = aggregator
        self._analyzer = analyzer
        self._clock_ms = clock_ms

        # 每個商品上一次發布時（分鐘時間, 該分鐘累計成交量），用來算「這一秒的成交量」
        self._last_volume: Dict[str, Tuple[str, int]] = {}
        self._last_ts_ms = 0

    def publish_once(self) -> int:
        """
        發布一輪（每個商品一則）。

        Returns:
            成功交給 publisher 的訊息數；publisher 內部失敗不會拋出，由它自己計數與記錄
        """
        snapshots = self._aggregator.snapshot()
        if not snapshots:
            return 0

        analysis = self._analyzer.get_latest_analysis()
        analysis_payload = analysis_to_dict(analysis) if analysis is not None else None

        published = 0
        for snapshot in snapshots:
            message = self.build_message(snapshot, analysis_payload)
            if self._publisher.publish_message_async(self._topic_id, message):
                published += 1
        return published

    def build_message(self, snapshot: RealtimeSnapshot, analysis_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """建立單一商品的即時訊息"""
        return {
            "type": "bar",
            "ts": self._next_ts_ms(),
            "code": snapshot.code,
            "price": float(snapshot.current.close),
            "underlying_price": snapshot.underlying_price,
            "volume": self._second_volume(snapshot),
            "current": bar_to_payload(snapshot.current),
            "prev": bar_to_payload(snapshot.prev) if snapshot.prev is not None else None,
            "analysis": analysis_payload,
            "profile": self._aggregator.volume_profile.recent(
                (snapshot.code[:3], snapshot.current.date, snapshot.current.market_type)
            ),
        }

    def _next_ts_ms(self) -> int:
        """發布時間，保證嚴格遞增（同一毫秒內連續發布也不會重複），訂閱端才能用它判斷新舊"""
        self._last_ts_ms = max(self._clock_ms(), self._last_ts_ms + 1)
        return self._last_ts_ms

    def _second_volume(self, snapshot: RealtimeSnapshot) -> int:
        """上一次發布到現在新增的成交量；換分鐘時整個新分鐘的量都算進來"""
        current = snapshot.current
        previous = self._last_volume.get(snapshot.code)
        self._last_volume[snapshot.code] = (current.time, current.volume)

        if previous is None:
            return 0
        last_time, last_volume = previous
        if last_time != current.time:
            return current.volume
        return max(0, current.volume - last_volume)
