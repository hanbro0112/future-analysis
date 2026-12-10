"""
Price Broadcaster - 報價廣播服務
訂閱 price-analyzer 每秒發布的即時 K 線訊息（price-realtime），透過 WebSocket 轉發給前端。

本服務不做任何統計：訊息是 analyzer 算好的完整最新狀態，這裡只負責
（1）丟棄過期 / 亂序的訊息 （2）快取每個商品的最後一則給新連線 （3）扇出給所有連線。
沒有跨訊息累計的狀態，所以多開 instance 時各自訂閱即可（見 README）。
"""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # 添加 apps 目錄到 Python 路徑

import asyncio
from datetime import timedelta
from typing import Optional, Dict, Set

# WebSocket 關閉代碼：非交易時段拒絕連線 / 收盤時中斷連線（自訂應用層代碼，對應 HTTP 403）
WS_CLOSE_CODE_NOT_TRADING_HOURS = 4403
# WebSocket 標準關閉代碼：伺服器關閉中 / 服務重啟中
WS_CLOSE_CODE_GOING_AWAY = 1001
WS_CLOSE_CODE_SERVICE_RESTART = 1012

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from config import config
from pubsub import PubSubSubscriber
from trading_calendar import ActiveWindow, is_session_open

from .auth import verify_firebase_token, InvalidTokenError

# 開盤前 5 分鐘就開始訂閱；廣播不需要寫入資料，所以收盤當下就結束（不留緩衝）。
# 收盤那一根（日盤 13:44、夜盤 04:59）在整個收盤後的那一分鐘內都還會透過 analyzer 訊息的 prev 送達，
# 連線撐到收盤分鐘結束（13:45:59 / 05:00:59），所以不需要額外緩衝。
ACTIVE_WINDOW = ActiveWindow(warmup=timedelta(minutes=5))

# 待機時每分鐘判斷一次是否進入啟用窗口；時段進行中縮短間隔，才能在收盤後立刻中斷連線
IDLE_CHECK_INTERVAL_SECONDS = 60.0
RUNNING_CHECK_INTERVAL_SECONDS = 1.0

# 等待 Pub/Sub 訂閱關閉的上限秒數
SUBSCRIBER_STOP_TIMEOUT_SECONDS = 10.0

# 單一連線送出一則訊息的時間上限；太慢的連線直接移除，避免拖慢其他連線
SEND_TIMEOUT_SECONDS = 5.0

# 未確認訊息的保留秒數（Pub/Sub 最少 600）：即時資料過期就沒用，重啟後只需要最近 10 分鐘
SUBSCRIPTION_RETENTION_SECONDS = 600

# 丟棄訊息的 log 節流：第 1 筆與之後每 N 筆才印一行
DROP_LOG_EVERY = 100


class PriceBroadcaster:
    """報價廣播器"""
    
    def __init__(self):
        self.app = FastAPI(title="Price Broadcaster")
        
        # CORS 設定
        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        
        # WebSocket 連接管理
        self.active_connections: Set[WebSocket] = set()
        
        # 每個商品 analyzer 發布的最後一則即時訊息（完整的最新狀態），新連線上來先送這個
        self.latest_messages: Dict[str, dict] = {}

        # 每個商品最後處理的訊息時間（epoch 毫秒），用來丟棄過期 / 亂序的訊息
        self._latest_ts: Dict[str, int] = {}

        # 等待廣播的訊息：同一商品只保留最新一則（每則都是完整狀態，中間漏掉的不影響結果）
        self._outbox: Dict[str, dict] = {}
        self._outbox_ready = asyncio.Event()
        self._dropped_count = 0

        # Pub/Sub 訂閱器（用於關閉時清理）
        self.subscriber: Optional[PubSubSubscriber] = None
        
        # 設定路由
        self.setup_routes()
        
        # 背景任務
        self.broadcast_task: Optional[asyncio.Task] = None
        self.pubsub_task: Optional[asyncio.Task] = None
        self.supervisor_task: Optional[asyncio.Task] = None

    @property
    def session_running(self) -> bool:
        """目前是否正在進行一個交易時段（背景任務已啟動）"""
        return self.broadcast_task is not None

    def setup_routes(self):
        """設定 API 路由"""
        
        @self.app.get("/")
        async def root():
            return {"message": "Price Broadcaster is running"}
        
        @self.app.get("/health")
        async def health():
            return {
                "status": "healthy",
                "session_running": self.session_running,
                "connections": len(self.active_connections),
                "latest_ts": self._latest_ts,
            }
        
        @self.app.websocket("/ws/price")
        async def websocket_endpoint(websocket: WebSocket):
            token = websocket.query_params.get("token")
            try:
                verify_firebase_token(token)
            except InvalidTokenError as e:
                print(f"❌ WebSocket 驗證失敗: {e}")
                await websocket.close(code=4401)
                return

            if not is_session_open():
                print("⛔ 非交易時段，拒絕 WebSocket 連線")
                await websocket.close(code=WS_CLOSE_CODE_NOT_TRADING_HOURS)
                return

            await self.handle_websocket(websocket)
    
    async def handle_websocket(self, websocket: WebSocket):
        """處理 WebSocket 連接"""
        await websocket.accept()
        self.active_connections.add(websocket)
        
        print(f"✅ WebSocket 連接建立，目前連接數: {len(self.active_connections)}")
        
        try:
            # 先送各商品最後一則即時訊息，前端不必等下一秒就能顯示目前這一分鐘的狀態
            for message in list(self.latest_messages.values()):
                await websocket.send_json(message)
            
            # 保持連接
            while True:
                # 接收訊息（心跳包）
                await websocket.receive_text()
        
        except WebSocketDisconnect:
            # print(f"🔌 WebSocket 連接斷開")
            pass
        except Exception as e:
            # print(f"❌ WebSocket 錯誤: {e}")
            pass
        finally:
            self.active_connections.discard(websocket)
            print(f"📊 連接已移除，目前連接數: {len(self.active_connections)}")
    
    async def broadcast_messages(self) -> None:
        """有新訊息就扇出給所有連線；廣播期間又來的新訊息只保留每個商品最新的一則"""
        while True:
            try:
                await self._outbox_ready.wait()
                self._outbox_ready.clear()

                messages = list(self._outbox.values())
                self._outbox.clear()

                for message in messages:
                    await self._send_to_all(message)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"❌ 廣播錯誤: {type(e).__name__}: {e}")
                await asyncio.sleep(1)

    async def _send_to_all(self, message: dict) -> None:
        """同時送給所有連線，送失敗或逾時的連線直接移除"""
        connections = list(self.active_connections)
        if not connections:
            return

        results = await asyncio.gather(*(self._send(connection, message) for connection in connections))
        self.active_connections -= {c for c, ok in zip(connections, results) if not ok}

    async def _send(self, connection: WebSocket, message: dict) -> bool:
        """送一則訊息給單一連線；失敗或逾時回傳 False（不拋出，避免影響其他連線）"""
        try:
            await asyncio.wait_for(connection.send_json(message), timeout=SEND_TIMEOUT_SECONDS)
            return True
        except Exception as e:
            print(f"⚠️  發送失敗: {type(e).__name__}: {e}")
            return False

    def handle_message(self, data: dict) -> None:
        """
        處理 analyzer 發布的即時訊息（必須在事件迴圈執行緒呼叫）。

        Pub/Sub 不保證順序，所以只接受時間比該商品已處理過的更新的訊息；
        通過的訊息存成最新快取並排入廣播。
        """
        try:
            code = data.get("code")
            ts = data.get("ts")
            if data.get("type") != "bar" or not isinstance(code, str) or not isinstance(ts, int):
                self._record_drop(f"格式不符的訊息: type={data.get('type')!r}")
                return

            if ts <= self._latest_ts.get(code, 0):
                self._record_drop(f"過期或重複的訊息: {code} ts={ts}")
                return

            self._latest_ts[code] = ts
            self.latest_messages[code] = data
            self._outbox[code] = data
            self._outbox_ready.set()

        except Exception as e:
            print(f"⚠️  處理即時訊息錯誤: {type(e).__name__}: {e}")

    def _record_drop(self, reason: str) -> None:
        """丟棄訊息的計數與節流記錄"""
        self._dropped_count += 1
        if self._dropped_count == 1 or self._dropped_count % DROP_LOG_EVERY == 0:
            print(f"⚠️  丟棄{reason}（累計 {self._dropped_count} 筆）")

    def clear_realtime_state(self) -> None:
        """清空快取與待廣播訊息；收盤後的資料已過期，下個時段開始前不能被當成最新狀態送出"""
        self.latest_messages.clear()
        self._latest_ts.clear()
        self._outbox.clear()
        self._outbox_ready.clear()

    async def subscribe_pubsub(self):
        """訂閱即時訊息；訂閱失敗（重試用盡或不可重試的錯誤）會拋出例外，由時段監控收尾後重啟"""
        topic_id = config['pubsub_topic_id_realtime']
        subscription_id = config['pubsub_subscription_id_broadcaster']
        project_id = config['gcp_project_id']

        print(f"🚀 開始訂閱 Pub/Sub: {project_id}/{subscription_id}")

        # 初始化訂閱器（保存引用以便關閉時清理）
        self.subscriber = PubSubSubscriber(
            project_id=project_id,
            subscription_id=subscription_id,
            topic_id=topic_id,
            message_retention_seconds=SUBSCRIPTION_RETENTION_SECONDS,
        )

        # 訂閱在背景執行緒阻塞執行，訊息要交回事件迴圈才能安全地操作連線與快取
        loop = asyncio.get_running_loop()

        def on_message(data: dict) -> None:
            loop.call_soon_threadsafe(self.handle_message, data)

        await loop.run_in_executor(None, self.subscriber.subscribe, on_message)

    async def close_all_connections(self, code: int) -> None:
        """主動中斷所有 WebSocket 連線，避免客戶端停留在已經沒有新報價的連線上"""
        connections = list(self.active_connections)
        self.active_connections.clear()

        for connection in connections:
            try:
                await connection.close(code=code)
            except Exception as e:
                print(f"⚠️  關閉 WebSocket 連線時發生錯誤: {e}")

        if connections:
            print(f"🔌 已中斷 {len(connections)} 個 WebSocket 連線 (code: {code})")

    async def start_background_tasks(self):
        """開始一個交易時段：啟動廣播與 Pub/Sub 訂閱（每個時段都建立全新的訂閱連線）"""
        print("⏰ 啟動背景任務...")

        # 啟動廣播任務
        self.broadcast_task = asyncio.create_task(self.broadcast_messages())
        print("✅ 報價廣播任務已啟動")

        # 啟動 Pub/Sub 訂閱任務
        self.pubsub_task = asyncio.create_task(self.subscribe_pubsub())
        print("✅ Pub/Sub 訂閱任務已啟動")

    async def stop_background_tasks(self, close_code: int = WS_CLOSE_CODE_NOT_TRADING_HOURS):
        """
        結束交易時段：關閉訂閱、停止背景任務、中斷所有連線並清空報價快取。
        回到待機狀態後，下一個窗口可以重新呼叫 start_background_tasks()。
        """
        print("🛑 停止背景任務...")

        # 先關閉 Pub/Sub 訂閱器（這會讓阻塞的 subscribe() 呼叫乾淨地返回）
        if self.subscriber:
            try:
                self.subscriber.close()
                print("🔌 Pub/Sub 訂閱已關閉")
            except Exception as e:
                print(f"⚠️  關閉 Pub/Sub 訂閱時發生錯誤: {e}")

        # 等訂閱執行緒返回，確認不會再有訊息寫進快取（訂閱若已因錯誤結束，這裡會把錯誤記錄下來）
        if self.pubsub_task and not self.pubsub_task.cancelled():
            try:
                await asyncio.wait_for(self.pubsub_task, timeout=SUBSCRIBER_STOP_TIMEOUT_SECONDS)
            except TimeoutError:
                print("⚠️  等待 Pub/Sub 訂閱結束逾時，強制取消")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"⚠️  Pub/Sub 訂閱結束時發生錯誤: {e}")

        if self.broadcast_task and not self.broadcast_task.done():
            self.broadcast_task.cancel()
            try:
                await self.broadcast_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"⚠️  取消廣播任務時發生錯誤: {e}")

        # 廣播任務停止後再中斷連線，避免廣播迴圈與清除連線集合同時進行
        await self.close_all_connections(close_code)

        # 收盤後的資料已過期，清空以免下個時段開始前還被當成最新狀態送出
        self.clear_realtime_state()

        self.broadcast_task = None
        self.pubsub_task = None
        self.subscriber = None

        print("✨ 背景任務已停止")

    async def reconcile_session(self) -> None:
        """依目前是否在啟用窗口內，啟動、結束或重啟交易時段"""
        active = ACTIVE_WINDOW.contains()

        if active and not self.session_running:
            print("▶️  進入啟用時段，開始廣播")
            await self.start_background_tasks()
        elif not active and self.session_running:
            print("⏹️  啟用時段結束，中斷連線並回到待機")
            await self.stop_background_tasks()
        elif self.pubsub_task is not None and self.pubsub_task.done():
            # 訂閱任務在時段進行中意外結束，收尾後待下一輪檢查重新啟動
            print("⚠️  Pub/Sub 訂閱任務在時段進行中結束，收尾後將重新啟動本時段")
            await self.stop_background_tasks(close_code=WS_CLOSE_CODE_SERVICE_RESTART)

    async def supervise_sessions(self) -> None:
        """持續判斷是否在啟用窗口內：待機時每分鐘檢查一次，時段進行中每秒檢查一次"""
        while True:
            try:
                await self.reconcile_session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"❌ 時段監控發生錯誤: {e}")

            await asyncio.sleep(
                RUNNING_CHECK_INTERVAL_SECONDS if self.session_running else IDLE_CHECK_INTERVAL_SECONDS
            )

    async def shutdown(self) -> None:
        """服務關閉：停止時段監控，並結束進行中的時段"""
        if self.supervisor_task and not self.supervisor_task.done():
            self.supervisor_task.cancel()
            try:
                await self.supervisor_task
            except asyncio.CancelledError:
                pass

        await self.stop_background_tasks(close_code=WS_CLOSE_CODE_GOING_AWAY)


# 全域實例
broadcaster = PriceBroadcaster()


@broadcaster.app.on_event("startup")
async def startup_event():
    """應用啟動事件：開始每分鐘判斷是否啟用的時段監控"""
    broadcaster.supervisor_task = asyncio.create_task(broadcaster.supervise_sessions())


@broadcaster.app.on_event("shutdown")
async def shutdown_event():
    """應用關閉事件"""
    await broadcaster.shutdown()


def main() -> None:
    """主函數"""
    # 預設值同步為 Cloud Run 注入的 PORT 預設值（8080），避免本機測試與正式環境行為不一致
    port = int(os.environ.get("PORT", 8080))
    print("🚀 Price Broadcaster 啟動中...")

    if config["is_local"]:
        print(f"📊 WebSocket 端點: ws://localhost:{port}/ws/price")
        print(f"🔍 健康檢查: http://localhost:{port}/health\n")

    uvicorn.run(
        broadcaster.app,
        host="0.0.0.0",
        port=port,
        reload=False,
        log_level="info",
        # 使用新版 sans-I/O 實作，避免 websockets legacy 在客戶端異常斷線時印出冗長 traceback
        ws="websockets-sansio",
    )


__all__ = ["main", "broadcaster"]
