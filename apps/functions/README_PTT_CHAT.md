# PTT Stock 板盤中/盤後閒聊功能

## 功能說明

每分鐘由 Cloud Scheduler 觸發 `crawl_ptt_chat`：
1. 抓取 PTT Stock 板當天的「盤中閒聊」「盤後閒聊」文章推文
2. 用 PTT 網頁版「推文自動更新」的 poll 網址當增量游標（不受文章頁 10 分鐘快取影響），只寫入新增的部分
3. 寫入 Firestore `pttThreads` / `pttPosts`

前端在網頁右下角提供彈窗顯示，並記錄使用者捲動到的已讀位置。

## 盤中/盤後與日期判斷邏輯

- **盤中閒聊**：平日 08:30-13:59
- **盤後閒聊**：平日 14:00 ~ 隔天 08:30；假日（週六、週日）整天延續盤後閒聊，
  所以週五的盤後閒聊會一路延續到下週一 08:30
- 只排除週六、週日，沒有國定假日日曆，與 `daily_report.py` 的 `is_trading_day()` 現況一致

## 檔案結構

```
apps/functions/
├── ptt_chat.py                  # PTT 閒聊爬蟲模組 + Cloud Functions entry point
├── test_ptt_chat.py             # pytest 單元測試（mock，不連外網/Firestore）
├── test_ptt_chat_manual.py      # 手動觸發腳本（會真的打 ptt.cc + 寫入 Firestore）
└── README_PTT_CHAT.md           # 本文件

web/app/
├── lib/pttSession.ts            # 盤中/盤後與日期判斷（前端版本，邏輯與 ptt_chat.py 一致）
├── lib/pttLatestPosts.ts        # 當天沒資料時退回同盤別上一篇的訂閱邏輯
├── lib/firestoreApi.ts          # subscribeToPttPosts / getPttReadState / savePttReadState / getPttWindowSize / savePttWindowSize
├── components/PttChatWidget.tsx # 右下角彈窗元件
└── types/pttChat.ts             # PttSession / PttPush 型別定義
```

## Firestore Schema

```
pttThreads/{session}
  { date: string, article_url: string, last_fingerprint: string | null, poll_url: string | null, part: number, updated_at }

pttPosts/{date}_{session}          # 第 1 片
pttPosts/{date}_{session}_p{n}     # 第 n 片（n >= 2）
  { posts: [ { userid, content, push_tag, time }, ... ], is_full?: boolean, updated_at }

users/{uid}/setting/pttReadState
  {
    intraday: { date: string, last_read_index: number },
    afterhours: { date: string, last_read_index: number },
    width: number,
    height: number,
  }
```

- `session`：`intraday`（盤中閒聊）| `afterhours`（盤後閒聊）
- `date`：`YYYYMMDD`
- `pttThreads` **只維護 intraday/afterhours 兩份文件**，不依日期累積，隔天會直接覆蓋掉
  前一天的內容；文件內用 `date` 欄位記錄目前鎖定的文章屬於哪一天，`date` 跟當天不同時會先找
  當天的文章，找不到才沿用這一篇
- `users/{uid}/setting/pttReadState` 是**單一文件**，盤中/盤後的已讀位置各自存在
  `intraday`/`afterhours` 巢狀欄位（同樣用內部的 `date` 判斷是否為前一天舊資料，不同則視為未讀），
  視窗大小（`width`/`height`）也存在同一份文件；寫入時用 dot-notation（例如
  `intraday.last_read_index`）做局部更新，彼此不會互相覆蓋，捲動位置與拖曳調整視窗大小都是
  「停止操作 10 秒後才寫入」的 debounce
- `pttPosts` 才是實際聊天內容，依日期各自保留歷史，推文存在 `posts` 陣列（用 `ArrayUnion` 附加）
- Firestore 單一文件上限 1 MiB（實測每則推文平均約 90 bytes），所以 `pttPosts` 會**分片**：
  每片最多 `MAX_POSTS_PER_PART`（8000）則（約 720 KB；只以則數控制，平均每則超過約 131 bytes 才會超過文件上限）；
  寫入前會排除分片已有與本批次重複的推文（`ArrayUnion` 會忽略它們），讓分片確實寫滿。
  寫滿或換片時在該片標記 `is_full: true`；`pttThreads.part` 記錄目前寫到第幾片
- 前端逐片以單一文件訂閱（看到 `is_full` 才接著訂閱下一片），依序串接成同一個陣列，
  `last_read_index` 沿用串接後的絕對索引；已寫滿的分片不再變動，每分鐘只會推送最新那一片
- 前端為避免一次渲染上萬則造成卡頓，預設只渲染最新 1200 則，捲到頂會自動往前多渲染 1200 則；已讀位置在渲染範圍之外時，以該位置為中心重設範圍，捲到底再自動往後多渲染 1200 則

## 爬蟲流程（每分鐘執行一次）

1. 讀 `pttThreads/{session}`，若文件的 `date` 等於今天且有 `article_url` 就跳到步驟 3
2. 沒有（或 `date` 是舊的）就去板面 index (`bbs/Stock/index.html`) 找當天對應文章：
   從最新頁開始找，找不到就往前翻頁（較舊），最多翻到 4 頁（最新頁 + 3 頁）；
   找到後連同 `date` 一起覆蓋寫入 `pttThreads/{session}`，`last_fingerprint` 歸零
   - 還是找不到（國定假日、晚發文）就沿用**同盤別**上一篇的文章、游標與分片，推文寫回它原本日期的 `pttPosts`；
     連上一篇都沒有才結束本次。前端同樣在當天沒資料時往前找同盤別最近一篇（最多 5 天，受 `firestore.rules` 限制），
     當天有推文後自動切換
3. 有 `pttThreads.poll_url` 就**只打一次 poll**（不抓文章頁、不經過 longpoll、不等待）：
   回傳游標之後的新推文與下一個 `poll_url`，沒有新推文就直接結束，等下一分鐘再觸發
4. 沒有 `poll_url` 或 poll 失效（`success: false`、請求失敗）時，改抓文章頁重建游標：
   - 文章頁在 PTT 端快取最長 10 分鐘，只當作游標起點；頁面 `#article-polling` 的 `data-pollurl` 即快照結尾位置的 poll 網址
   - 立刻 poll 一次補上快照之後的推文；補抓失敗就不保留 `poll_url`，下一分鐘重新抓文章頁
   - 用 `last_fingerprint` 找出快照中新增的部分
     （指紋在畫面上找不到代表游標失效，視為全部新增並記警告 log；
     這時會先比對所有分片已存在的推文，只寫入尚未存在的，避免舊推文被重複寫進新分片尾端）
5. 用 `ArrayUnion` 依序填入 `pttPosts` 分片（寫滿換下一片並標記 `is_full`），
   寫入成功後才更新 `pttThreads` 的 `last_fingerprint`、`poll_url` 與 `part`

### poll 機制說明

網頁版按下「推文自動更新」後，瀏覽器是先 longpoll（`/v1/longpoll?id=..`，等有新推文才回應）拿到 `size`/`sig`，
再打 `data-pollurl` 加上 `&size=..&size-sig=..`。PTT 伺服器只用 `size` 驗簽，不影響回傳內容，
所以爬蟲直接把網址內已簽章的 `offset`/`offset-sig` 當成 `size`/`size-sig`，一次請求就取回該位置之後的所有推文，
不必等 longpoll。回應格式：`{"contentHtml": "<div class=\"push\">...", "pollUrl": "...", "success": true}`。
同一位置的 poll 結果 PTT 端會快取 1 分鐘，最壞情況延遲約 1 分鐘。這屬於 PTT 前端的實作細節，若日後失效會自動退回抓文章頁。

## 已知限制

- PTT 網頁版推文數過多時會隱藏中段內容（畫面上會出現「檔案過大！部分文章無法顯示」），
  爬蟲已排除這個提示區塊，但代表無法保證 100% 完整抓到，極端爆量時段中間可能會漏接
- 沒有 `is_full` 欄位的舊分片，前端不會讀取其下一片（舊資料不回補）
- 沒有國定假日日曆，國定假日當天仍會被當成平日去嘗試解析盤中/盤後閒聊文章
- 板面翻頁最多找 4 頁（`MAX_INDEX_PAGES_TO_SEARCH`），文章若在被爬蟲鎖定前就洗出這個範圍
  （板面流量極大、文章遲遲沒發文），仍然會找不到並持續跳過

## 手動測試

```bash
cd apps/functions
uv sync

# pytest 單元測試（不連外網）
uv run pytest test_ptt_chat.py

# 手動觸發（會真的打 ptt.cc、寫入 Firestore，注意 GCP_PROJECT_ID / FIRESTORE_EMULATOR_HOST 指向哪個環境）
uv run python test_ptt_chat_manual.py
uv run python test_ptt_chat_manual.py --now "2026-08-06 14:00"   # 模擬觸發時間，測試盤中/盤後切換
```

## 部署

Cloud Function 本身已加入 [.github/workflows/deploy-cron-job.yml](../../.github/workflows/deploy-cron-job.yml)，
在 GitHub Actions 頁面手動觸發（`workflow_dispatch`）選擇 `ptt-chat` 或 `all` 即可部署
（部署名稱 `ptt-chat`，entry point `crawl_ptt_chat`）。詳見 [README.md](README.md) 的部署說明。

**Cloud Scheduler 排程需要手動建立一次**（跟 `daily_report`/`chip_report` 一樣，GitHub Action
只負責部署 function 本身，不建立/更新排程）：

> ⚠️ 以下指令不會由 Claude 自動執行，僅供參考。

```bash
gcloud iam service-accounts create scheduler-invoker \
  --display-name="Cloud Scheduler Function Invoker"

gcloud functions add-invoker-policy-binding ptt-chat \
  --region=asia-east1 \
  --member="serviceAccount:scheduler-invoker@your-project-id.iam.gserviceaccount.com"

PTT_CHAT_URL=$(gcloud functions describe ptt-chat --gen2 --region=asia-east1 --format='value(serviceConfig.uri)')

gcloud scheduler jobs create http ptt-chat-job \
  --location=asia-east1 \
  --schedule="* * * * *" \
  --time-zone="Asia/Taipei" \
  --uri="$PTT_CHAT_URL" \
  --http-method=POST \
  --oidc-service-account-email="scheduler-invoker@your-project-id.iam.gserviceaccount.com" \
  --max-retry-attempts=1 \
  --min-backoff=30s
```

沒有用 `1-5` 排除週末——PTT 板面本身沒有交易日限制，`resolve_current_session`/
`resolve_session_date` 已經處理假日延續盤後閒聊的邏輯，排程本身不需要跳過假日。

也需要把 [firestore.rules](../../firestore.rules) 裡新增的 `pttPosts`（僅限最近 5 天，`pttThreads` 前端不可讀）/
`users/{uid}/setting/pttReadState`（文件名寫死，不開放同路徑下其他文件）規則部署到專案，
在 GitHub Actions 手動觸發
[.github/workflows/deploy-firebase-rules.yml](../../.github/workflows/deploy-firebase-rules.yml) 即可。

## 相關文件

- [README.md](README.md) - Cloud Functions 部署總覽
- [firestore.rules](../../firestore.rules) - Firestore 安全規則
