# Price Broadcaster - 報價廣播服務

FastAPI WebSocket 伺服器，把 price-analyzer 每秒發布的即時 K 棒與分析轉發給前端。

> 本服務**只轉發、不做任何統計**：分鐘 K 棒、多空分析全部由 [price-analyzer](../price-analyzer/README.md) 計算，
> 因此 broadcaster 可以水平擴張。

## 功能

1. **轉發即時訊息**：訂閱 `price-realtime` topic，每則訊息原封不動廣播給所有 WebSocket 客戶端
2. **丟棄過期訊息**：以訊息的 `ts` 判斷，比已收到的舊（亂序、重複投遞）就丟棄，只記錄計數
3. **快取最後一則**：每個商品快取最新一則，新連線一建立就先收到，不必等下一秒
4. **慢連線隔離**：每個連線有獨立的送出逾時，卡住的連線會被移除，不拖慢其他連線；送出佇列只保留每個商品最新一則
5. **WebSocket 連接管理**：自動清理斷開連接

## 資料格式

### WebSocket 訊息
```json
{
  "type": "bar",
  "ts": 1760000000000,
  "code": "MXFF6",
  "price": 23450.0,
  "underlying_price": 23644.4,
  "volume": 125,
  "current": {
    "date": "2026-07-03", "time": "0901", "market_type": "regular",
    "open": 23448.0, "high": 23452.0, "low": 23446.0, "close": 23450.0,
    "volume": 310, "buy_volume": 170, "sell_volume": 140,
    "avg_price": 23449.6, "tick_count": 88, "bid_total_vol": 6318, "ask_total_vol": 6120
  },
  "prev": null,
  "analysis": null
}
```

- `current`：目前這一分鐘的 K 棒（每秒更新）
- `prev`：上一分鐘的 K 棒（帶著遲到 tick 的修正），沒有時為 `null`
- `analysis`：最新多空分析，沒有時為 `null`
- `ts`：發布時間（epoch 毫秒），嚴格遞增

訊息內容完全由 price-analyzer 決定，欄位說明見 [price-analyzer README](../price-analyzer/README.md)。
每則都是完整的最新狀態，前端漏掉任何一則都會在下一則補齊。

## 執行

```bash
# 在 apps 目錄下執行
cd apps

# 安裝依賴
uv sync

# 啟動服務（預設埠 8080；前端本地預設連 8001，所以本地開發請指定 PORT=8001）
PORT=8001 uv run --package price-broadcaster python -m price-broadcaster.main
```

## 部署

### GCE（目前使用）

由 [.github/workflows/deploy-apps-gce.yml](../../.github/workflows/deploy-apps-gce.yml) 建置 image 並推送到 Artifact Registry，再透過 IAP SSH 在 VM 上以 Docker Compose 重啟，設定見 [infra/gce/README.md](../../infra/gce/README.md)。

```
瀏覽器 ──wss──▶ Cloudflare Proxy (ws.txfutures.com)
                     │ 443（Origin CA，SSL Full strict）
                     ▼
              caddy ──▶ price-broadcaster:8080（compose 內部網路，不對外開放）
```

- 容器只 `expose: 8080`，對外只有 Caddy 的 443；Caddy 憑證為 Cloudflare Origin CA，不是 Let's Encrypt
- 前端建置時以 `NEXT_PUBLIC_WS_URL=wss://ws.txfutures.com` 指向此端點（`/ws/price` 路徑由前端補上）
- `/health` 經 Cloudflare 可用 `curl https://ws.txfutures.com/health` 驗證
- 重啟期間訊息會留在 Pub/Sub（subscription 保留 10 分鐘），重啟後過期的訊息會被丟棄；已連線的 WebSocket 客戶端會被中斷，前端會自動重連，並重新讀取 Firestore 補齊中斷期間的 K 棒

### Cloud Run（舊版，歷史參考）

由 [.github/workflows/deploy-apps.yml](../../.github/workflows/deploy-apps.yml) 部署（`--allow-unauthenticated`，瀏覽器直連 Cloud Run 網址）。

## API 端點

- `GET /`：服務狀態（埠號取環境變數 `PORT`，預設 8080）
- `GET /health`：健康檢查（包含連接數和最新報價）
- `WS /ws/price`：WebSocket 報價訂閱

## WebSocket 客戶端範例

### JavaScript
```javascript
const ws = new WebSocket('ws://localhost:8001/ws/price?token=<Firebase ID Token>');

ws.onmessage = (event) => {
  const message = JSON.parse(event.data);
  if (message.type !== 'bar') return;
  // message.current：目前這一分鐘的 K 棒（每秒更新）
  // message.prev：上一分鐘的 K 棒（含遲到 tick 的修正）
  // message.analysis：最新多空分析
  console.log(message.code, message.price, message.current.close);
};

// 發送心跳包維持連接
setInterval(() => {
  if (ws.readyState === WebSocket.OPEN) {
    ws.send('ping');
  }
}, 30000);
```

### Python 測試客戶端
```bash
# 執行測試客戶端（接收 10 筆訊息）
uv run python test_ws_client.py
```

## 配置

在 `apps/config.py` 中配置 GCP 專案和 Pub/Sub 資訊：

```python
config = {
    'gcp_project_id': 'demo-project',
    'pubsub_topic_id_realtime': 'price-realtime',
    'pubsub_subscription_id_broadcaster': 'price-realtime-broadcaster-subscription'
}
```

> 目前只有一個 broadcaster instance，使用這個固定的 subscription（訊息保留 10 分鐘）。
> **水平擴張時，每個 instance 必須有自己的 subscription**：同一個 subscription 會把訊息瓜分給多個 instance，
> 每個 instance 只會收到一部分，前端每秒的訊息就會缺一截。

## 架構

```
price-broadcaster/
├── main.py                    # 入口檔案
├── pyproject.toml             # 專案配置
├── README.md                  # 說明文件
├── test_ws_client.py          # WebSocket 測試客戶端
├── test_auth.py               # Firebase ID Token 驗證測試
├── test_session_lifecycle.py  # 時段生命週期測試
├── test_forwarding.py         # 轉發、丟棄過期訊息、慢連線隔離測試
└── src/
    └── price_broadcaster/
        ├── __init__.py        # FastAPI 應用和 WebSocket 邏輯
        └── auth.py            # Firebase ID Token 驗證
```

## 元件說明

| 檔案 | 功用 |
| --- | --- |
| `main.py` | 服務啟動入口，啟動 FastAPI/uvicorn |
| `src/price_broadcaster/__init__.py` | FastAPI 應用主體：Pub/Sub 訂閱、訊息轉發與 WebSocket 廣播、`/health` 健康檢查 |
| `src/price_broadcaster/auth.py` | 驗證前端 WebSocket 連線帶上的 Firebase ID Token（`firebase_admin.auth`），拒絕未登入連線 |
| `src/price_broadcaster/__init__.py` 中的 `supervise_sessions()` | 時段監控：待機時每分鐘、時段進行中每秒判斷是否在啟用窗口（開盤前 5 分鐘到收盤，排除週末與國定假日，由 [libs/trading-calendar](../libs/trading-calendar/README.md) 提供），窗口內啟動廣播與 Pub/Sub 訂閱，收盤時中斷所有連線並清空快取 |
| `src/price_broadcaster/__init__.py` 中的 `is_session_open()` 檢查 | WebSocket 連線時以台北時間判斷是否為交易時段，非交易時段拒絕連線（關閉代碼 `4403`） |
| `test_ws_client.py` | 本地測試用 WebSocket 客戶端，接收並印出訊息 |

## 特性

- ✅ 純轉發：不做統計，運算全部在 price-analyzer，方便水平擴張
- ✅ 以 `ts` 丟棄亂序／過期訊息；快取每個商品最後一則，新連線立即收到
- ✅ 慢連線隔離：每個連線獨立送出逾時，送出佇列只保留每個商品最新一則
- ✅ 非交易時段拒絕 WebSocket 連線（關閉代碼 `4403`）
- ✅ 收盤時主動以 `4403` 中斷所有已連線的客戶端，並清空快取，不會在收盤後繼續推送過期資料
- ✅ Pub/Sub 訂閱在時段進行中失敗（重試用盡或不可重試的錯誤）時，會中斷連線（`1012`）並於下一分鐘重新訂閱，不會靜默停擺
- ✅ 每個時段使用全新的 Pub/Sub 訂閱連線
- ✅ CORS 支援（允許所有來源）
- ✅ 健康檢查端點
- ✅ 正確的服務關閉機制（清理所有背景任務）

## 注意事項

1. **資料來源**：必須先啟動 `price-listener` 與 `price-analyzer`，broadcaster 才有訊息可轉發
2. **WebSocket 心跳**：客戶端應定期發送訊息以維持連接
3. **交易時段限制**：非交易時段（日盤 8:45-13:45、夜盤 15:00-次日 5:00，週末與國定假日休市）連線會被拒絕，關閉代碼為 `4403`；已連線的客戶端也會在收盤後 59 秒（晚於 analyzer 寫入最後一根 K 棒的收盤後 5 秒）被以 `4403` 中斷，前端收到後會補讀一次 Firestore
4. **健康檢查**：`/health` 的 `session_running` 為 `false` 代表目前不在啟用窗口（待機中）或正在等待重啟訂閱
