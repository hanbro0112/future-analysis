"""
分鐘級資料聚合器
收集每分鐘的 tick 資料並計算 OHLC 和統計資訊。

遲到（亂序）的 tick：
- 分鐘 OHLC 的 finalize 時機維持不變（給前端的資料固定在同樣的時間點寫出）。
- finalize 之後的 bar 會保留在記憶體（整個時段），遲到的 tick 直接更新對應的舊 bar 並標記為 dirty。
- dirty 的 bar 每隔一段時間（預設 1 分鐘）補寫一次，但只補寫「已經過了保留時間（預設 5 分鐘）」的，
  避免頻繁重寫還在變動的分鐘；收盤時（flush_all）一次補寫全部。

即時推送：
- snapshot() 提供每個商品「目前這一分鐘」與「上一分鐘」的最新狀態（未 finalize 也包含在內），
  由定時器每秒取用並發布，不依賴 finalize 時機。

收盤 flush：
- 最後一根（日盤 13:44、夜盤 04:59）之後不會再有 tick，無法靠「下一分鐘第一筆 tick」觸發 finalize；
  逾時保險機制也要等 1.5 分鐘，所以收盤時間點（日盤 13:45:00、夜盤 05:00:00）過後數秒直接完成。
"""
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable, Deque, Dict, List, Optional
from zoneinfo import ZoneInfo

from .strategy import TickData
from .volume_profile import VolumeProfile

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

# dirty bar 的補寫間隔（秒）
DIRTY_FLUSH_INTERVAL_SECONDS = 60.0

# 分鐘結束後要等多久，dirty bar 才會被定期補寫（避免重寫還在變動的分鐘）
DIRTY_HOLD_MINUTES = 5

# 遲到 tick 的 log 節流：第 1 筆與之後每 N 筆才印一行
LATE_TICK_LOG_EVERY = 100

# 收盤時間點過後多久，強制完成尚未 finalize 的最後一根（留給收盤集合競價的 tick 到達）
SESSION_CLOSE_FLUSH_DELAY_SECONDS = 5.0

# 日盤 13:45:00、夜盤（次日）05:00:00 收盤
DAY_SESSION_CLOSE_HOUR, DAY_SESSION_CLOSE_MINUTE = 13, 45
NIGHT_SESSION_CLOSE_HOUR = 5


def now_taipei() -> datetime:
    """
    取得目前台北時間（naive datetime，不帶 tzinfo）。

    tick.datetime 來自 Shioaji，本身是不帶 tzinfo 的台北當地時間；
    容器內部時鐘預設為 UTC，若直接用 datetime.now() 會與 tick 時間差 8 小時，
    因此統一用這個函數取得「數值正確但仍為 naive」的台北時間，才能跟 tick 時間戳直接比較。
    """
    return datetime.now(TAIPEI_TZ).replace(tzinfo=None)


@dataclass
class MinuteBar:
    """分鐘級 K 線資料"""
    code: str
    timestamp: datetime  # 分鐘開始時間
    date: str  # YYYY-MM-DD
    time: str  # HHMM
    market_type: str  # regular / after_hours

    # OHLC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    # 成交量
    volume: int  # 分鐘總成交量

    # 內外盤統計
    buy_volume: int = 0  # 外盤成交量
    sell_volume: int = 0  # 內盤成交量

    # 價格統計
    avg_price: Decimal = Decimal('0')

    # Tick 統計
    tick_count: int = 0

    # 委買賣量
    bid_total_vol: int = 0
    ask_total_vol: int = 0

    def to_dict(self) -> dict:
        """轉換為字典格式"""
        return {
            'code': self.code,
            'timestamp': self.timestamp,
            'date': self.date,
            'time': self.time,
            'market_type': self.market_type,
            'open': float(self.open),
            'high': float(self.high),
            'low': float(self.low),
            'close': float(self.close),
            'volume': self.volume,
            'buy_volume': self.buy_volume,
            'sell_volume': self.sell_volume,
            'avg_price': float(self.avg_price),
            'tick_count': self.tick_count,
            'bid_total_vol': self.bid_total_vol,
            'ask_total_vol': self.ask_total_vol,
        }


@dataclass
class RealtimeSnapshot:
    """單一商品的即時狀態：目前這一分鐘與上一分鐘的最新 K 棒（含尚未 finalize 的）"""
    code: str
    current: MinuteBar
    prev: Optional[MinuteBar]
    underlying_price: float  # 最新一筆 tick 的現貨價格


@dataclass
class _MinuteState:
    """
    單一商品、單一分鐘的聚合狀態。

    finalize（寫出）之後仍保留在聚合器中，讓遲到的 tick 可以更新它。
    """
    code: str
    timestamp: datetime  # 分鐘開始時間
    date: str  # YYYY-MM-DD
    time: str  # HHMM
    market_type: str

    # OHLC：open / close 以 tick 時間決定，不受到達順序影響
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    open_ts: datetime
    close_ts: datetime

    volume: int = 0
    buy_volume: int = 0
    sell_volume: int = 0
    total_amount: Decimal = Decimal('0')
    tick_count: int = 0
    bid_total_vol: int = 0
    ask_total_vol: int = 0

    # 與 close 同一筆 tick 的現貨價格
    underlying_price: Decimal = Decimal('0')

    # 寫出狀態
    minute_finalized: bool = False
    minute_dirty: bool = False  # finalize 後又被遲到 tick 更新，尚未補寫


class MinuteAggregator:
    """分鐘級資料聚合器"""

    def __init__(
        self,
        on_minute_complete: Optional[Callable[[MinuteBar], None]] = None,
        on_minute_update: Optional[Callable[[MinuteBar], None]] = None,
        dirty_flush_interval_seconds: float = DIRTY_FLUSH_INTERVAL_SECONDS,
        dirty_hold_minutes: float = DIRTY_HOLD_MINUTES,
    ):
        """
        初始化聚合器

        Args:
            on_minute_complete: 分鐘 OHLC 第一次完成時的回調函數
            on_minute_update: 已寫出的分鐘資料被遲到 tick 更新後，補寫時的回調函數
            dirty_flush_interval_seconds: 定期補寫 dirty bar 的間隔
            dirty_hold_minutes: 分鐘結束後要等多久才會被定期補寫
        """
        self.on_minute_complete = on_minute_complete
        self.on_minute_update = on_minute_update
        self.dirty_flush_interval = timedelta(seconds=dirty_flush_interval_seconds)
        self.dirty_hold = timedelta(minutes=dirty_hold_minutes)

        # tick 由多條 Pub/Sub 回調執行緒送進來，定時器執行緒又會讀寫同一份狀態，所以整個聚合器共用一把鎖
        self._lock = threading.RLock()

        # 分價量（自帶鎖；遲到、找不到分鐘 bar 的 tick 一樣是成交，照常累加）
        self.volume_profile = VolumeProfile()

        # 本時段所有分鐘狀態（含已寫出的），key: (code, minute_timestamp)；時段結束隨聚合器一起釋放
        self.minute_states: Dict[tuple, _MinuteState] = {}

        # 分鐘 OHLC 尚未 finalize 的狀態（即「當前正在聚合」的分鐘）
        self.current_bars: Dict[tuple, _MinuteState] = {}

        # 每個商品最近建立的兩個分鐘（舊 -> 新），即時推送用
        self._recent_minutes: Dict[str, Deque[datetime]] = {}

        # finalize 後被遲到 tick 更新、等待補寫的 key
        self._dirty_keys: set[tuple[str, datetime]] = set()

        # 記錄最後處理的時間（目前看過最晚的 tick 所在分鐘）
        self.last_minute: Optional[datetime] = None

        # 上次補寫 dirty bar 的時間（wall clock）
        self.last_dirty_flush_at: Optional[datetime] = None

        # 遲到 tick 統計
        self.late_updated_count = 0  # 更新了已寫出的舊 bar
        self.late_discarded_count = 0  # 找不到對應的 bar（例如服務重啟後），無法安全更新而丟棄

    # ========== tick 輸入 ==========

    def add_tick(self, tick: TickData) -> Optional[MinuteBar]:
        """
        添加一筆 tick 資料

        Args:
            tick: Tick 資料

        Returns:
            如果完成了上一分鐘的資料，返回 MinuteBar，否則返回 None
        """
        with self._lock:
            return self._add_tick_locked(tick)

    def _add_tick_locked(self, tick: TickData) -> Optional[MinuteBar]:
        # 取得分鐘時間戳（對齊到分鐘）
        minute_timestamp = tick.datetime.replace(second=0, microsecond=0)
        key = (tick.code, minute_timestamp)
        self._add_to_profile(tick, minute_timestamp)

        completed_bar = None
        if self.last_minute is None or minute_timestamp > self.last_minute:
            # 進入更晚的分鐘：完成所有更早的分鐘
            if self.last_minute is not None:
                completed_bar = self._finalize_minutes_before(minute_timestamp)
            self.last_minute = minute_timestamp

        state = self.minute_states.get(key)
        if state is None:
            if minute_timestamp < self.last_minute:
                # 遲到的 tick 但記憶體中沒有對應的 bar（例如服務重啟）：
                # 此時建立新 bar 會讓只有一筆 tick 的資料覆蓋已完整的資料，所以丟棄
                self.late_discarded_count += 1
                self._log_late(self.late_discarded_count, f"找不到 {tick.code} {minute_timestamp.strftime('%H:%M')} 的資料，丟棄遲到 tick")
                return completed_bar

            state = self._create_state(tick, minute_timestamp)
            self.minute_states[key] = state
            self.current_bars[key] = state
            self._recent_minutes.setdefault(tick.code, deque(maxlen=2)).append(minute_timestamp)

        self._apply_tick(state, tick)
        return completed_bar

    def _add_to_profile(self, tick: TickData, minute_timestamp: datetime) -> None:
        """依 tick 所屬交易日與盤別累加分價量"""
        market_type = self._get_market_type(minute_timestamp)
        date = self._bar_date(minute_timestamp, market_type).strftime('%Y-%m-%d')
        self.volume_profile.add((tick.code[:3], date, market_type), tick.close, tick.volume, tick.tick_type)

    def _create_state(self, tick: TickData, minute_timestamp: datetime) -> _MinuteState:
        """建立新的分鐘狀態（尚未套用這筆 tick）"""
        market_type = self._get_market_type(minute_timestamp)
        return _MinuteState(
            code=tick.code,
            timestamp=minute_timestamp,
            date=self._bar_date(minute_timestamp, market_type).strftime('%Y-%m-%d'),
            time=minute_timestamp.strftime('%H%M'),
            market_type=market_type,
            open=tick.close,
            high=tick.close,
            low=tick.close,
            close=tick.close,
            open_ts=tick.datetime,
            close_ts=tick.datetime,
            underlying_price=tick.underlying_price,
        )

    def _apply_tick(self, state: _MinuteState, tick: TickData) -> None:
        """
        把 tick 套用到分鐘狀態。

        最高 / 最低 / 成交量 / 內外盤與到達順序無關；open 取時間最早的 tick，
        close（與委買賣量、現貨價格）取時間最晚的 tick，因此亂序到達也能得到正確結果。
        """
        state.high = max(state.high, tick.close)
        state.low = min(state.low, tick.close)
        state.volume += tick.volume
        state.total_amount += tick.amount
        state.tick_count += 1

        if tick.datetime < state.open_ts:
            state.open = tick.close
            state.open_ts = tick.datetime
        if tick.datetime >= state.close_ts:
            state.close = tick.close
            state.close_ts = tick.datetime
            state.bid_total_vol = tick.bid_side_total_vol
            state.ask_total_vol = tick.ask_side_total_vol
            state.underlying_price = tick.underlying_price

        # 內外盤統計
        if tick.tick_type == 1:  # 外盤 (買進)
            state.buy_volume += tick.volume
        elif tick.tick_type == 2:  # 內盤 (賣出)
            state.sell_volume += tick.volume

        # 已寫出的 bar 被更新：標記為 dirty（放在最後，確保補寫時一定能看到完整的更新）
        if state.minute_finalized:
            state.minute_dirty = True
            self._dirty_keys.add((state.code, state.timestamp))
            self.late_updated_count += 1
            self._log_late(self.late_updated_count, f"遲到 tick 更新已寫出的 {state.code} {state.time}，待補寫")

    # ========== 分鐘 OHLC ==========

    def _finalize_minutes_before(self, minute_timestamp: datetime) -> Optional[MinuteBar]:
        """完成所有早於 minute_timestamp 的分鐘 bar，回傳最後一個完成的 bar"""
        completed_bar = None
        for key in list(self.current_bars.keys()):
            state = self.current_bars.get(key)
            if state is None or state.timestamp >= minute_timestamp:
                continue
            print(f"✅ 完成分鐘 {state.timestamp.strftime('%H:%M')} "
                  f"(共 {state.tick_count} 筆 Tick, 成交量: {state.volume})")
            completed_bar = self._emit_minute(state)
        return completed_bar

    def _emit_minute(self, state: _MinuteState) -> MinuteBar:
        """完成一個分鐘 bar：標記為已寫出（狀態仍保留供遲到 tick 更新），並觸發回調"""
        state.minute_finalized = True
        self.current_bars.pop((state.code, state.timestamp), None)

        bar = self._build_minute_bar(state)
        if self.on_minute_complete:
            self.on_minute_complete(bar)
        return bar

    def _build_minute_bar(self, state: _MinuteState) -> MinuteBar:
        """由目前的分鐘狀態建立 MinuteBar 快照"""
        avg_price = Decimal('0')
        if state.volume > 0 and state.total_amount > 0:
            avg_price = state.total_amount / Decimal(state.volume)

        return MinuteBar(
            code=state.code,
            timestamp=state.timestamp,
            date=state.date,
            time=state.time,
            market_type=state.market_type,
            open=state.open,
            high=state.high,
            low=state.low,
            close=state.close,
            volume=state.volume,
            buy_volume=state.buy_volume,
            sell_volume=state.sell_volume,
            avg_price=avg_price,
            tick_count=state.tick_count,
            bid_total_vol=state.bid_total_vol,
            ask_total_vol=state.ask_total_vol,
        )

    # ========== 即時推送 ==========

    def snapshot(self) -> List[RealtimeSnapshot]:
        """
        每個商品目前這一分鐘與上一分鐘的最新 K 棒（含尚未 finalize 的）。

        「目前」是指最近一個有 tick 的分鐘，因此收盤後仍會持續回傳最後一根，不依賴 finalize 時機；
        上一分鐘則帶著遲到 tick 的修正，直到下一分鐘開始有資料為止。
        """
        with self._lock:
            snapshots: List[RealtimeSnapshot] = []
            for code, recent in self._recent_minutes.items():
                current_state = self.minute_states.get((code, recent[-1]))
                if current_state is None:
                    continue

                prev_state = self.minute_states.get((code, recent[0])) if len(recent) > 1 else None
                snapshots.append(RealtimeSnapshot(
                    code=code,
                    current=self._build_minute_bar(current_state),
                    prev=self._build_minute_bar(prev_state) if prev_state is not None else None,
                    underlying_price=float(current_state.underlying_price),
                ))
            return snapshots

    # ========== 補寫 dirty bar ==========

    def flush_dirty_if_needed(self, force: bool = False) -> int:
        """
        補寫被遲到 tick 更新過的 bar。

        - 一般呼叫（force=False）：距離上次補寫超過間隔才執行，且只補寫分鐘結束後
          已過保留時間的 bar（最近幾分鐘還可能繼續被更新，先不寫）。
        - force=True（收盤 / 服務關閉）：立刻補寫全部。

        Returns:
            本次補寫的 bar 數量
        """
        with self._lock:
            return self._flush_dirty_locked(force)

    def _flush_dirty_locked(self, force: bool) -> int:
        now = now_taipei()
        if not force:
            if self.last_dirty_flush_at is not None and now - self.last_dirty_flush_at < self.dirty_flush_interval:
                return 0
            self.last_dirty_flush_at = now

        written = 0
        for key in sorted(list(self._dirty_keys), key=lambda k: k[1]):
            state = self.minute_states.get(key)
            if state is None:
                self._dirty_keys.discard(key)
                continue

            if not force and now < state.timestamp + timedelta(minutes=1) + self.dirty_hold:
                continue

            # 先清除標記再建立快照：補寫期間若又有遲到 tick，會重新標記並在下一輪補寫
            self._dirty_keys.discard(key)
            minute_dirty = state.minute_dirty
            state.minute_dirty = False

            if minute_dirty and self.on_minute_update:
                self.on_minute_update(self._build_minute_bar(state))
                written += 1

        return written

    # ========== 定時維護 ==========

    def run_maintenance(self, delay_minutes: float = 1.5) -> None:
        """
        每秒由背景定時器呼叫：逾時保險 / 收盤 flush 分鐘 OHLC、補寫 dirty bar。
        """
        with self._lock:
            self.auto_flush_if_needed(delay_minutes=delay_minutes)
            self.flush_dirty_if_needed()

    def should_flush(self, delay_minutes: float = 1.5) -> bool:
        """
        檢查是否有分鐘 bar 應該被 flush：

        - 逾時保險：該分鐘開始已超過 delay_minutes 分鐘（下一分鐘沒有 tick 時才會走到這裡）
        - 收盤：已過所屬時段的收盤時間點加上 SESSION_CLOSE_FLUSH_DELAY_SECONDS

        Args:
            delay_minutes: 逾時保險的延遲分鐘數，預設 1.5 分鐘

        Returns:
            是否需要 flush
        """
        with self._lock:
            if not self.current_bars:
                return False

            now = now_taipei()
            return any(self._is_flush_due(state, now, delay_minutes) for state in self.current_bars.values())

    def auto_flush_if_needed(self, delay_minutes: float = 1.5) -> List[MinuteBar]:
        """
        如果需要則自動 flush 所有應完成的分鐘資料

        Args:
            delay_minutes: 逾時保險的延遲分鐘數，預設 1.5 分鐘

        Returns:
            完成的 MinuteBar 列表
        """
        with self._lock:
            now = now_taipei()
            completed_bars = []

            for key in list(self.current_bars.keys()):
                state = self.current_bars.get(key)
                if state is None or not self._is_flush_due(state, now, delay_minutes):
                    continue
                print(f"⏰ 自動完成分鐘 {state.timestamp.strftime('%H:%M')} "
                      f"(共 {state.tick_count} 筆 Tick, 成交量: {state.volume})")
                completed_bars.append(self._emit_minute(state))

            return completed_bars

    def flush_all(self) -> List[MinuteBar]:
        """
        強制完成所有正在聚合的分鐘資料，並補寫所有被遲到 tick 更新過的 bar（用於收盤 / 程式結束時）

        Returns:
            本次新完成的 MinuteBar 列表（補寫的 bar 不在其中）
        """
        with self._lock:
            completed_bars = []
            for key in list(self.current_bars.keys()):
                state = self.current_bars.get(key)
                if state is not None:
                    completed_bars.append(self._emit_minute(state))

            self.flush_dirty_if_needed(force=True)

            return completed_bars

    # ========== 輔助 ==========

    def _is_flush_due(self, state: _MinuteState, now: datetime, delay_minutes: float) -> bool:
        """分鐘 bar 是否該被 flush：逾時保險，或已過所屬時段的收盤時間點"""
        if (now - state.timestamp).total_seconds() >= delay_minutes * 60:
            return True

        close_at = self._session_close_at(state)
        return now >= close_at + timedelta(seconds=SESSION_CLOSE_FLUSH_DELAY_SECONDS)

    def _session_close_at(self, state: _MinuteState) -> datetime:
        """該分鐘所屬時段的收盤時間點（日盤 13:45:00、夜盤次日 05:00:00）"""
        timestamp = state.timestamp
        if state.market_type == 'regular':
            return timestamp.replace(
                hour=DAY_SESSION_CLOSE_HOUR, minute=DAY_SESSION_CLOSE_MINUTE, second=0, microsecond=0
            )

        close = timestamp.replace(hour=NIGHT_SESSION_CLOSE_HOUR, minute=0, second=0, microsecond=0)
        # 夜盤 15:00-23:59 的分鐘，收盤在隔天凌晨
        return close if timestamp.hour < 6 else close + timedelta(days=1)

    def _bar_date(self, minute_timestamp: datetime, market_type: str) -> datetime:
        """夜盤跨日時（00:00-05:59）文件日期使用前一天"""
        if market_type == 'after_hours' and minute_timestamp.hour < 6:
            return minute_timestamp - timedelta(days=1)
        return minute_timestamp

    def _log_late(self, count: int, message: str) -> None:
        """遲到 tick 的 log 節流：第 1 筆與之後每 N 筆才印一行"""
        if count == 1 or count % LATE_TICK_LOG_EVERY == 0:
            print(f"⏪ {message}（累計 {count} 筆）")

    def _get_market_type(self, dt: datetime) -> str:
        """
        判斷市場時段類型

        台指期交易時間：
        - 日盤：08:45 - 13:45
        - 夜盤：15:00 - 05:00 (次日)

        Args:
            dt: 時間

        Returns:
            'regular' 或 'after_hours'
        """
        hour = dt.hour
        minute = dt.minute
        time_in_minutes = hour * 60 + minute

        # 日盤時段：08:45 - 13:45
        day_session_start = 8 * 60 + 45  # 525
        day_session_end = 13 * 60 + 45   # 825

        # 夜盤時段：15:00 - 05:00 (次日)
        night_session_start = 15 * 60    # 900
        night_session_end = 5 * 60       # 300 (次日)

        if day_session_start <= time_in_minutes <= day_session_end:
            return 'regular'
        elif time_in_minutes >= night_session_start or time_in_minutes <= night_session_end:
            return 'after_hours'
        else:
            # 盤前或休市時段，預設為 regular
            return 'regular'
