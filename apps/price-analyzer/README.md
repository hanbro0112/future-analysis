# Price Analyzer - 價格分析服務

接收 Pub/Sub 逐筆報價，計算每分鐘統計與多空分析並寫入 Firestore，同時每秒把最新 K 棒與分析推送給 price-broadcaster。

## 運行方式

常駐運行，每分鐘判斷是否在啟用窗口（開盤前 5 分鐘到收盤後 3 分鐘，排除週末與國定假日，由 [libs/trading-calendar](../libs/trading-calendar/README.md) 提供）。進入窗口才建立 Firestore 與 Pub/Sub 連線並開始訂閱；窗口結束時關閉訂閱、把未完成的分鐘 K 棒全部 flush 寫入後釋放連線，回到待機等下一個時段。收盤後多留 3 分鐘是為了讓最後一批 tick 消化完、最後一根 K 棒 flush 完。

收到 `SIGTERM` / `Ctrl+C` 時同樣先收尾再離開。訂閱失敗（重試用盡或不可重試的錯誤）會完成收尾並在下一分鐘重試，不會結束 process。

## 功能

### 即時價格分析
- 接收 Pub/Sub（`price-updates`）tick 資料
- 計算每分鐘 OHLCV 統計與多空比分析

### 每分鐘寫入 Firestore（小時文件）
`market/{商品代碼}/{YYYYMMDD}/{文件 ID}`，每份文件收一個小時的分鐘 K 棒，每分鐘以 merge 只寫一個 `bars.{HHMM}` key：

| 盤別 | 文件 ID | 時段 |
| --- | --- | --- |
| 日盤 | `D00`–`D04` | 從 08:45 起每小時一份，`D04` 為 12:45–13:45 |
| 夜盤 | `N00`–`N13` | 從 15:00 起每小時一份，`N09` 為 00:00，`N13` 為 04:00–05:00 |

- 文件 ID 用序號而非時間：夜盤跨午夜，用時間命名排序會錯亂
- 夜盤 00:00–05:00 寫在所屬交易日的集合內（與 15:00 起的資料同一個集合）
- 文件格式與欄位見 [hourly_docs.py](src/price_analyzer/hourly_docs.py)；一個交易日最多 19 份文件，前端初始化最多讀 19 次
- 最後一根 K 棒：日盤 `1344`（結算日 13:30 收盤則為 `1329`）、夜盤 `0459`
- 不再寫入秒級資料（舊的 `{日期}_tick` 集合不再更新，既有資料由 data-cleanup 清除）

### 分價量
每個成交價位累計 `[總量, 外盤, 內盤]`（[volume_profile.py](src/price_analyzer/volume_profile.py)），和分鐘 K 棒放在同一個日期集合：日盤 `market/{商品代碼}/{YYYYMMDD}/VPD`、夜盤 `VPN`，內容為 `{ "prices": { "23450": [8, 5, 3] } }`。

- 每分鐘整份覆寫一次，時段收尾時再寫一次。
- 寫入前先讀回既有文件接續累加；讀回失敗時不寫入，每 60 秒重試。服務異常中止時最多少算約 60 秒的量。
- 即時訊息的 `profile` 只帶最近 120 秒有成交的價位（值是累計量），前端同一價位取總量較大者。
- 累加由鎖保護；只支援單一 analyzer 實例。

### 每秒即時推送（`price-realtime` topic）
每秒對每個商品發布一則訊息（[realtime.py](src/price_analyzer/realtime.py)），內容是**完整的最新狀態**而不是增量：

```json
{
  "type": "bar",
  "ts": 1760000000000,
  "code": "MXFF6",
  "price": 23450.0,
  "underlying_price": 23440.0,
  "volume": 12,
  "current": { "...": "目前這一分鐘的 K 棒" },
  "prev": { "...": "上一分鐘的 K 棒（含遲到 tick 修正），沒有時為 null" },
  "analysis": { "...": "最新多空分析，沒有時為 null" }
}
```

- `ts`（epoch 毫秒）嚴格遞增，訂閱端用它丟棄亂序或過期的訊息
- Pub/Sub 至少一次、不保證順序；因為每則都是完整狀態，漏一則會在下一則自動補齊
- 前端據此每秒更新走勢圖最後一根分鐘線（不產生秒級資料點）

## Flush 機制

每秒觸發的背景定時器（`schedule_auto_flush`）呼叫 `MinuteAggregator.run_maintenance()`，並同時發布即時訊息：
- **tick 驅動的 finalize**：新分鐘的第一筆 tick 到達時，自動完成上一分鐘
- **逾時保險 flush**：`auto_flush_if_needed(delay_minutes=1.5)` 處理沒有新 tick 到達而卡住的分鐘，條件是「超過 1.5 分鐘」**或**「已過收盤時間 + 5 秒」（日盤 13:45:05、夜盤 05:00:05），所以最後一根 K 棒（1344／0459）在收盤後 5 秒就寫入，不必等 1.5 分鐘
- **補寫 dirty bar**：`flush_dirty_if_needed()` 每分鐘檢查一次（見下節）

## 遲到（亂序）tick

- 分鐘 K 棒的 finalize 時機不變，寫入 Firestore 的時間點固定
- finalize 後的 bar 在整個時段內保留在記憶體；遲到 tick 直接更新對應的舊 bar（open 取時間最早、close 取時間最晚），並標記為 dirty
- dirty bar 每 1 分鐘補寫一次，但只補寫「分鐘結束後已過 5 分鐘」的；收盤（`flush_all`）時一次補寫全部。補寫用 merge，不會動到 `analysis` 與 `created_at`
- 記憶體中沒有對應 bar 的遲到 tick（例如服務重啟後）會被丟棄並計數，避免用單筆資料覆蓋已完整的文件
- 遲到 tick 不納入多空比等即時分析（視窗統計假設 tick 依時間遞增）

## 寫入與效能

- Firestore 寫入由 `AsyncFirestoreWriter` 的獨立 worker 執行緒執行，不會卡住 tick 處理；收尾時會等佇列寫完才關閉連線
- 多空比分析的各時間視窗（1／5／30 分鐘）以增量方式維護（`SlidingWindow`），每筆 tick 的成本不隨視窗大小成長
- 訂閱的訊息處理失敗一律 ack（`PubSubSubscriber._on_message_failure` 為日後調整策略的單一出口）

## 元件說明

| 檔案 | 功用 |
| --- | --- |
| `main.py` | 服務啟動入口 |
| `src/price_analyzer/__init__.py` | 主流程：訂閱 Pub/Sub、`dict_to_tick` 轉換訊息、驅動分析與分鐘聚合、每秒背景定時器（逾時保險 flush + 發布即時訊息）、分鐘完成時寫入 Firestore |
| `src/price_analyzer/strategy.py` | 多空比分析策略：`LongShortAnalyzer` 彙整成交量爆量偵測（`VolumeExplosionIndicator`）、期現價差（`BasisAnalysis`）、市場情緒（`SentimentIndicator`）、多空比（`LongShortRatio`），詳見 [STRATEGY_README.md](src/price_analyzer/STRATEGY_README.md) |
| `src/price_analyzer/minute_aggregator.py` | `MinuteAggregator` 收集每分鐘 tick 並計算 OHLC 統計，逐分鐘產出 `MinuteBar`；`snapshot()` 提供「目前分鐘 + 上一分鐘」的即時狀態 |
| `src/price_analyzer/hourly_docs.py` | 小時文件的 ID 規則（`hour_doc_id`）與 K 棒／分析的序列化 |
| `src/price_analyzer/realtime.py` | `RealtimePublisher`：每秒把即時狀態發布到 `price-realtime` |

## 環境變數

```bash
# GCP 專案設定
GCP_PROJECT_ID=demo-project
PUBSUB_TOPIC_ID=price-updates
PUBSUB_SUBSCRIPTION_ID_ANALYZER=price-analyzer-subscription
# 每秒發布即時 K 棒的 topic（price-broadcaster 訂閱）
PUBSUB_TOPIC_ID_REALTIME=price-realtime

# Firestore Emulator (開發環境)
FIRESTORE_EMULATOR_HOST=localhost:8080
PUBSUB_EMULATOR_HOST=localhost:8085
```

## 安裝依賴

```bash
cd apps/price-analyzer
uv sync
```

## 執行

### 啟動服務

```bash
cd apps
uv run --package price-analyzer python -m price-analyzer.main
```

## 部署

由 [.github/workflows/deploy-apps-gce.yml](../../.github/workflows/deploy-apps-gce.yml) 建置 image 並推送到 Artifact Registry，再透過 IAP SSH 在 VM 上以 Docker Compose 重啟，設定見 [infra/gce/README.md](../../infra/gce/README.md)。

- 與 price-listener、price-broadcaster 共用同一個 `IMAGE_TAG`，三個服務固定一起部署
- 環境變數由 VM 上的 `deploy.sh` 寫入 `.env`；VM 的 service account 需要 `roles/datastore.user`（寫 Firestore）與 `roles/pubsub.editor`（訂閱不存在時自動建立）
- compose 設定 `stop_grace_period: 30s`，讓收到 `SIGTERM` 後有足夠時間 flush 未完成的分鐘 K 棒
- 重啟期間 tick 會留在 Pub/Sub，重啟後補送，但重啟那一分鐘的 OHLC 與成交量不完整，多空比分析視窗會重新累積，請避開交易時段部署

