"""
Price Analyzer - 價格分析服務
接收 Pub/Sub tick 訊息，計算每分鐘統計資訊寫入 Firestore，並每秒把即時 K 線與分析發布到 price-realtime
"""
import os
import signal
import sys
from contextlib import ExitStack
from collections.abc import Callable
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # 添加 apps 目錄到 Python 路徑

from datetime import datetime, timedelta
from decimal import Decimal
import threading
import time

from config import config
from pubsub import PubSubPublisher, PubSubSubscriber
from firestore_writer import AsyncFirestoreWriter, FirestoreWriter
from trading_calendar import ActiveWindow, ShouldContinue, run_session_loop
from .strategy import LongShortAnalyzer, TickData
from .hourly_docs import build_hour_doc_update, hour_doc_id
from .minute_aggregator import MinuteAggregator, MinuteBar, now_taipei
from .realtime import RealtimePublisher
from .volume_profile import Loader, Saver, sync_volume_profile

# 開盤前 5 分鐘就緒；收盤後多留 3 分鐘，讓最後一批 tick 消化完、分鐘與秒級資料都 flush 寫入
ACTIVE_WINDOW = ActiveWindow(warmup=timedelta(minutes=5), grace=timedelta(minutes=3))

# 收到 SIGTERM / SIGINT 時設定，讓每分鐘判斷的迴圈與目前時段一起結束
stop_event = threading.Event()


# ========== 獨立回調函數 ==========

def _extract_base_code(code: str) -> str:
    """移除合約月份，只保留商品類型（例如：MXFF6 -> MXF）"""
    return code[:3] if len(code) >= 3 else code


def _write_minute_bar(
    minute_bar: MinuteBar,
    firestore_writer: FirestoreWriter,
    analysis: object | None,
) -> str:
    """
    把一根分鐘 K 棒 merge 進所屬的小時文件：market/{code}/{YYYYMMDD}/{D00-D04 / N00-N13}。

    只寫 `bars.{HHMM}` 這一個 key（見 hourly_docs），merge 不會動到同一份文件的其他分鐘；
    set_created_at=False 避免每次 merge 都重設 created_at。

    Returns:
        寫入的文件路徑，供 log 使用
    """
    code = _extract_base_code(minute_bar.code)
    collection_path = f"market/{code}/{minute_bar.date.replace('-', '')}"
    doc_id = hour_doc_id(minute_bar.time, minute_bar.market_type)

    firestore_writer.write_document(
        collection=collection_path,
        data=build_hour_doc_update(minute_bar, analysis),
        document_id=doc_id,
        merge=True,
        set_created_at=False,
    )
    return f"{collection_path}/{doc_id}"


def on_minute_complete(minute_bar: MinuteBar, firestore_writer: FirestoreWriter, analyzer: LongShortAnalyzer):
    """當一分鐘的資料完成時，寫入 Firestore 的小時文件（含多空分析）"""
    try:
        # 使用最後一個 tick 的分析結果作為該分鐘的分析
        path = _write_minute_bar(minute_bar, firestore_writer, analyzer.get_latest_analysis())

        print(f"💾 已送出分鐘資料寫入: {path}#{minute_bar.time} "
              f"(O:{minute_bar.open} H:{minute_bar.high} L:{minute_bar.low} C:{minute_bar.close} "
              f"V:{minute_bar.volume})\n")

    except Exception as e:
        print(f"❌ 儲存分鐘資料時發生錯誤: {type(e).__name__}: {e}")


def on_minute_update(minute_bar: MinuteBar, firestore_writer: FirestoreWriter) -> None:
    """
    已寫出的分鐘資料被遲到 tick 更新後補寫 Firestore。

    不帶 analysis：merge 只更新 OHLC、成交量等 bar 欄位，不碰第一次寫入時的 analysis 欄位。
    """
    try:
        path = _write_minute_bar(minute_bar, firestore_writer, None)

        print(f"💾 已送出分鐘資料補寫: {path}#{minute_bar.time} "
              f"(O:{minute_bar.open} H:{minute_bar.high} L:{minute_bar.low} C:{minute_bar.close} "
              f"V:{minute_bar.volume})")

    except Exception as e:
        print(f"❌ 補寫分鐘資料時發生錯誤: {type(e).__name__}: {e}")


def _seconds_until_next_tick() -> float:
    """距離下一個整秒的秒數；定時器對齊整秒，避免每輪「工作時間 + 1 秒」造成節奏逐漸偏移而漏掉某一秒"""
    return max(0.05, 1.0 - (time.time() % 1.0))


def schedule_auto_flush(
    aggregator: MinuteAggregator,
    timer_lock: threading.Lock,
    timer_ref: dict,
    realtime_publisher: RealtimePublisher | None = None,
    sync_profile: Callable[[], None] | None = None,
) -> None:
    """
    每秒執行一次的背景定時器。

    負責聚合器的定時維護（分鐘 OHLC 逾時 / 收盤 flush、補寫被遲到 tick 更新過的 bar），
    以及把即時 K 線與分析發布到 price-realtime；統一成單一 timer 執行緒，
    避免多個背景執行緒同時存取聚合器的共用狀態。
    """
    try:
        aggregator.run_maintenance(delay_minutes=1.5)
    except Exception as e:
        print(f"⚠️  自動 flush 時發生錯誤: {e}")

    # 發布失敗不能影響上面的維護工作，所以獨立處理例外
    if realtime_publisher is not None:
        try:
            realtime_publisher.publish_once()
        except Exception as e:
            print(f"⚠️  發布即時資料時發生錯誤: {type(e).__name__}: {e}")

    # 分價量的讀回與寫入放在發布之後，讀取較慢時不延後這一秒的推送
    if sync_profile is not None:
        try:
            sync_profile()
        except Exception as e:
            print(f"⚠️  同步分價量時發生錯誤: {type(e).__name__}: {e}")

    # 重新排程下一次檢查
    with timer_lock:
        if timer_ref.get('timer') is not None:  # 確認沒有被取消
            timer = threading.Timer(
                _seconds_until_next_tick(),
                lambda: schedule_auto_flush(aggregator, timer_lock, timer_ref, realtime_publisher, sync_profile),
            )
            timer.daemon = True
            timer.start()
            timer_ref['timer'] = timer


def handle_message(data: dict, analyzer: LongShortAnalyzer, aggregator: MinuteAggregator):
    """處理接收到的 tick 訊息，加入分鐘聚合器"""
    # 驗證必要欄位
    required_fields = ['code', 'close', 'volume']
    missing_fields = [field for field in required_fields if field not in data or data[field] is None]
    
    if missing_fields:
        print(f"⚠️  跳過無效資料：缺少必要欄位 {missing_fields}")
        return
    
    # 驗證數值有效性
    if data.get('close') == 0 or data.get('volume') == 0:
        # print(f"⚠️  跳過無效資料：價格或成交量為 0")
        return
    
    # print(f"📊 收到 Tick: {data.get('code', 'N/A')} @ {data.get('close', 'N/A')}")
    
    try:
        # 轉換為 TickData 物件
        tick = dict_to_tick(data)

        # 執行多空比分析（保留在記憶體中；遲到的 tick 不納入分析）
        analysis_result = analyzer.analyze(tick)
        
        # if analysis_result:
        #     # 顯示即時分析結果（包含視窗統計）
        #     window_1m = analysis_result.window_1min
        #     print(f"   🎯 {analysis_result.signal} | "
        #           f"多:{analysis_result.long_ratio:.1f}% 空:{analysis_result.short_ratio:.1f}% | "
        #           f"買:{window_1m.buy_volume} 賣:{window_1m.sell_volume} ")
        
        # 加入分鐘聚合器（遲到的 tick 會更新對應的舊 bar）
        completed_bar = aggregator.add_tick(tick)
        # completed_bar 會在回調函數中自動處理
        
    except Exception as e:
        import traceback
        print(f"❌ 處理資料時發生錯誤: {type(e).__name__}: {e}")


# ========== 工具函數 ==========

def dict_to_tick(data: dict) -> TickData:
    """將字典資料轉換為 TickData 物件"""
    # 處理 datetime 欄位
    dt = data.get('datetime')
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    elif not isinstance(dt, datetime):
        dt = now_taipei()
    
    # 處理 Decimal 欄位
    def to_decimal(value, default='0'):
        if value is None:
            return Decimal(default)
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))
    
    return TickData(
        code=data.get('code', 'UNKNOWN'),
        datetime=dt,
        open=to_decimal(data.get('open')),
        underlying_price=to_decimal(data.get('underlying_price')),
        bid_side_total_vol=int(data.get('bid_side_total_vol', 0)),
        ask_side_total_vol=int(data.get('ask_side_total_vol', 0)),
        avg_price=to_decimal(data.get('avg_price')),
        close=to_decimal(data.get('close')),
        high=to_decimal(data.get('high')),
        low=to_decimal(data.get('low')),
        amount=to_decimal(data.get('amount')),
        total_amount=to_decimal(data.get('total_amount')),
        volume=int(data.get('volume', 0)),
        total_volume=int(data.get('total_volume', 0)),
        tick_type=int(data.get('tick_type', 0)),
        chg_type=int(data.get('chg_type', 0)),
        price_chg=to_decimal(data.get('price_chg')),
        pct_chg=to_decimal(data.get('pct_chg')),
        simtrade=bool(data.get('simtrade', False)),
    )


def stop_flush_timer(timer_lock: threading.Lock, timer_ref: dict) -> None:
    """停止自動 flush 定時器，並等待正在執行的那一輪結束，避免跟收尾的 flush_all() 同時處理聚合器"""
    with timer_lock:
        timer = timer_ref.get('timer')
        timer_ref['timer'] = None

    if timer is not None:
        timer.cancel()
        if timer is not threading.current_thread():
            timer.join(timeout=5)


def flush_remaining(aggregator: MinuteAggregator, load: Loader, save: Saver) -> None:
    """時段結束時完成所有未完成的分鐘資料與分價量"""
    print("📦 正在完成剩餘的分鐘資料...")
    aggregator.flush_all()
    sync_volume_profile(aggregator.volume_profile, load, save, force=True)


def run_analyzer_session(should_continue: ShouldContinue) -> None:
    """
    執行一個交易時段：訂閱 tick、聚合並寫入 Firestore。

    啟用窗口結束時會關閉訂閱、flush 剩餘資料並釋放連線；
    訂閱失敗（重試用盡或不可重試的錯誤）會先完成同樣的收尾，再拋出例外交給時段迴圈重試。
    """
    # 定時器控制（使用字典來保持可變引用）
    flush_timer_ref: dict = {'timer': None}
    timer_lock = threading.Lock()
    watcher_stop = threading.Event()

    # 收尾動作依註冊順序的相反順序執行：
    # 停止監看 -> 關閉訂閱（不再收新 tick）-> 停止定時器 -> flush 剩餘資料
    # -> 等寫入佇列清空 -> 關閉 Firestore 連線
    with ExitStack() as cleanup:
        sync_writer = FirestoreWriter(project_id=config['gcp_project_id'])
        cleanup.callback(sync_writer.close)

        # 寫入交給獨立 worker 執行緒，Firestore 的延遲與重試不會卡住 tick 處理
        firestore_writer = AsyncFirestoreWriter(sync_writer)
        cleanup.callback(firestore_writer.close)

        # 初始化多空比分析器
        analyzer = LongShortAnalyzer()

        # 初始化分鐘聚合器（使用 lambda 綁定參數）
        aggregator = MinuteAggregator(
            on_minute_complete=lambda bar: on_minute_complete(bar, firestore_writer, analyzer),
            on_minute_update=lambda bar: on_minute_update(bar, firestore_writer),
        )

        def save_profile(collection: str, doc_id: str, data: dict) -> None:
            firestore_writer.write_document(
                collection=collection, data=data, document_id=doc_id, set_created_at=False
            )

        def sync_profile() -> None:
            sync_volume_profile(aggregator.volume_profile, sync_writer.get_document, save_profile)

        cleanup.callback(flush_remaining, aggregator, sync_writer.get_document, save_profile)

        # 即時 K 線每秒發布到 price-realtime（非同步發布，不會卡住定時器）
        realtime_topic_id = config['pubsub_topic_id_realtime']
        realtime_pubsub = PubSubPublisher(project_id=config['gcp_project_id'], async_mode=True)
        cleanup.callback(realtime_pubsub.close)
        realtime_pubsub.ensure_topic_exists(realtime_topic_id)
        realtime_publisher = RealtimePublisher(realtime_pubsub, realtime_topic_id, aggregator, analyzer)

        # 啟動定時器（每秒執行：分鐘 OHLC 逾時 / 收盤 flush、補寫 dirty bar、發布即時資料）
        cleanup.callback(stop_flush_timer, timer_lock, flush_timer_ref)
        with timer_lock:
            flush_timer_ref['timer'] = threading.Timer(
                _seconds_until_next_tick(),
                lambda: schedule_auto_flush(aggregator, timer_lock, flush_timer_ref, realtime_publisher, sync_profile)
            )
            flush_timer_ref['timer'].daemon = True
            flush_timer_ref['timer'].start()
            print("⏰ 定時器已啟動（每秒維護聚合器並發布即時資料）\n")

        # 取得 Pub/Sub 配置
        topic_id = config['pubsub_topic_id']
        subscription_id = config['pubsub_subscription_id_analyzer']
        project_id = config['gcp_project_id']

        # 確保 Topic 存在（若無則自動創建）
        publisher = PubSubPublisher(project_id=project_id)
        try:
            publisher.ensure_topic_exists(topic_id)
        finally:
            publisher.close()

        # 初始化 Pub/Sub Subscriber（會自動確保訂閱存在）
        subscriber = PubSubSubscriber(
            project_id=project_id,
            subscription_id=subscription_id,
            topic_id=topic_id
        )
        cleanup.callback(subscriber.close)

        # 啟用窗口結束（或服務要關閉）時關閉訂閱，讓下面阻塞的 subscribe() 返回
        def watch_window() -> None:
            while not watcher_stop.wait(1.0):
                if not should_continue():
                    print("🔔 啟用窗口結束，關閉訂閱...")
                    subscriber.close()
                    return

        threading.Thread(target=watch_window, daemon=True).start()
        cleanup.callback(watcher_stop.set)

        # 開始訂閱（阻塞式運行）
        print("🚀 Price Analyzer 已啟動（分鐘級聚合模式）\n")
        print("📊 資料結構：market/{商品代碼}/{YYYYMMDD}/{D00-D04 | N00-N13}（每份一小時的分鐘 K 棒）\n")
        print(f"📡 即時推送：{realtime_topic_id}（每秒）\n")

        # 訂閱訊息（使用 lambda 綁定參數）
        subscriber.subscribe(
            callback=lambda data: handle_message(data, analyzer, aggregator)
        )


def _handle_stop_signal(signum: int, frame: object) -> None:
    """Docker 關閉服務（SIGTERM）或 Ctrl+C（SIGINT）時，通知時段迴圈收尾並結束"""
    print(f"\n\n🛑 收到訊號 {signum}，開始關閉...")
    stop_event.set()


def main() -> None:
    """Price Analyzer 主程式：每分鐘判斷是否在啟用窗口，進入窗口就開始一個時段，收盤後收尾並回到待機"""
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    run_session_loop(
        name="price-analyzer",
        run_session=run_analyzer_session,
        is_active_fn=ACTIVE_WINDOW.contains,
        stop_event=stop_event,
    )

    print("✨ price-analyzer 已停止")


__all__ = ["main"]
