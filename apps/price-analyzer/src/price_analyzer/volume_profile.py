"""
分價量（每個成交價位的累計口數）

每個交易時段一份 Firestore 文件，和分鐘 K 棒放在同一個日期集合：

    market/{商品}/{YYYYMMDD}/VPD   日盤
    market/{商品}/{YYYYMMDD}/VPN   夜盤

    { "prices": { "23450": [總量, 外盤, 內盤] }, "updated_at": ... }

- tick 執行緒累加、定時器執行緒讀取，所有狀態由同一把鎖保護；Firestore 讀寫一律在鎖外進行。
- 即時推送只帶最近一段時間有變動的價位（值是累計量），漏掉訊息時下一則會自動補齊。
- 每份文件要先成功讀回既有內容（服務重啟時接續累加）才會寫入，避免用不完整的資料覆蓋。
"""
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Dict, List, Optional, Tuple

# 即時推送重複帶送的時間窗（秒）
RECENT_WINDOW_SECONDS = 120.0

# Firestore 寫入間隔（秒）
SAVE_INTERVAL_SECONDS = 60.0

# 讀回失敗後的重試間隔（秒）
RESTORE_RETRY_SECONDS = 60.0

# (商品代碼, 交易日 YYYY-MM-DD, market_type)
ProfileKey = Tuple[str, str, str]

# 價位 -> [總量, 外盤, 內盤]
Prices = Dict[str, List[int]]

Loader = Callable[[str, str], Optional[dict]]
Saver = Callable[[str, str, dict], None]


def price_key(price: Decimal) -> str:
    """價位轉成文件與訊息用的字串 key（整數價位不帶小數點）"""
    return str(int(price)) if price == price.to_integral_value() else str(price.normalize())


def profile_location(key: ProfileKey) -> Tuple[str, str]:
    """分價量文件的（集合路徑, 文件 ID）"""
    code, date, market_type = key
    doc_id = "VPD" if market_type == "regular" else "VPN"
    return f"market/{code}/{date.replace('-', '')}", doc_id


@dataclass
class _Profile:
    prices: Prices = field(default_factory=dict)
    touched_at: Dict[str, float] = field(default_factory=dict)
    restored: bool = False
    dirty: bool = False
    saved_at: Optional[float] = None
    restore_failed_at: Optional[float] = None


class VolumeProfile:
    """執行緒安全的分價量累加器"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._profiles: Dict[ProfileKey, _Profile] = {}

    def add(self, key: ProfileKey, price: Decimal, volume: int, tick_type: int) -> None:
        """累加一筆成交"""
        price_str = price_key(price)
        buy = volume if tick_type == 1 else 0
        sell = volume if tick_type == 2 else 0

        with self._lock:
            profile = self._profiles.setdefault(key, _Profile())
            self._accumulate(profile, price_str, [volume, buy, sell])
            profile.touched_at[price_str] = self._clock()
            profile.dirty = True

    def recent(self, key: ProfileKey, window_seconds: float = RECENT_WINDOW_SECONDS) -> Prices:
        """最近 window_seconds 內有成交的價位與其累計量（回傳複本）"""
        with self._lock:
            profile = self._profiles.get(key)
            if profile is None:
                return {}
            cutoff = self._clock() - window_seconds
            return {
                price: list(profile.prices[price])
                for price, touched in profile.touched_at.items()
                if touched >= cutoff
            }

    def pending_restore(self) -> List[ProfileKey]:
        """尚未讀回既有文件、且可以（重新）嘗試的 key"""
        with self._lock:
            now = self._clock()
            return [
                key
                for key, profile in self._profiles.items()
                if not profile.restored
                and (profile.restore_failed_at is None or now - profile.restore_failed_at >= RESTORE_RETRY_SECONDS)
            ]

    def restore(self, key: ProfileKey, stored: Prices) -> None:
        """把既有文件的量加進目前累計（記憶體內只有啟動後的 tick，相加不會重複）"""
        with self._lock:
            profile = self._profiles.setdefault(key, _Profile())
            if profile.restored:
                return
            for price, volumes in stored.items():
                self._accumulate(profile, price, volumes)
            profile.restored = True

    def mark_restore_failed(self, key: ProfileKey) -> None:
        with self._lock:
            self._profiles[key].restore_failed_at = self._clock()

    def take_due(self, force: bool = False) -> List[Tuple[ProfileKey, Prices]]:
        """取出該寫入的分價量（回傳複本）並清除變動標記；尚未讀回的不取出"""
        with self._lock:
            now = self._clock()
            due: List[Tuple[ProfileKey, Prices]] = []
            for key, profile in self._profiles.items():
                if not (profile.restored and profile.dirty):
                    continue
                if not force and profile.saved_at is not None and now - profile.saved_at < SAVE_INTERVAL_SECONDS:
                    continue
                profile.dirty = False
                profile.saved_at = now
                due.append((key, {price: list(v) for price, v in profile.prices.items()}))
            return due

    @staticmethod
    def _accumulate(profile: _Profile, price: str, volumes: List[int]) -> None:
        current = profile.prices.get(price, [0, 0, 0])
        profile.prices[price] = [a + b for a, b in zip(current, volumes)]


def sync_volume_profile(profile: VolumeProfile, load: Loader, save: Saver, force: bool = False) -> None:
    """
    讀回尚未接續的文件，再寫出到期的分價量。

    失敗只記錄：讀回失敗的稍後重試（期間不寫入），寫入失敗由下一次整份覆寫補上。
    """
    for key in profile.pending_restore():
        collection, doc_id = profile_location(key)
        try:
            document = load(collection, doc_id)
            profile.restore(key, (document or {}).get("prices", {}))
        except Exception as e:
            profile.mark_restore_failed(key)
            print(f"❌ 讀回分價量失敗 {collection}/{doc_id}: {type(e).__name__}: {e}")

    for key, prices in profile.take_due(force):
        collection, doc_id = profile_location(key)
        try:
            save(collection, doc_id, {"prices": prices})
        except Exception as e:
            print(f"❌ 寫入分價量失敗 {collection}/{doc_id}: {type(e).__name__}: {e}")
