# ChatGPT 排程任務設定

1. 確認新版 [排程規則](schedule-rules.md) 已合併至 GitHub `main`。官方 X 帳號由 [成員設定](../data/members.json) 維護。
2. 複製下方提示到私人 ChatGPT 任務，填入完整的 Cloudflare 快照網址及測試用 Google Sheet 的編輯連結。在實際排程環境驗證規則與快照讀取、週表圖片判讀、新增、同 ID 修正、寫後回讀及重跑去重。另用無法讀取的規則路徑確認任務會停止寫入。
3. 測試通過後，在私人任務提示換成正式 Sheet 的編輯連結，再啟用每小時執行的任務並確認寫入權限。後續更新排程規則並合併至 `main`，任務會在下次執行時讀取新版。GitHub 的 `SCHEDULE_CSV_URL` 填入 Sheet 發布的公開 CSV 網址，設定方式見 [匯入操作手冊](ingestion.md)。

## 測試 Sheet 驗收

- 確認可用 `GET /meridian-rss.json` 讀取 JSON 快照並開啟貼文的 `image_urls` 判讀週表。寫入 Sheet 後回讀，核對事件 ID、行程欄位及貼文層的官方 `source_url`。
- 模擬快照無法讀取或解析、`GET` 回傳舊快照，以及根層 `errors` 列出的成員仍出現在 `feeds[]` 的情況。確認無法讀取或解析時會停止寫入，快照過舊或部分擷取失敗時會回報未涵蓋的範圍並保留受影響的既有行程。
- 測試取消、延期未定及原列無法唯一對應但新場次可確認的情況。確認只異動能核對的資料，並以保留開台時間的資料確認網頁卡片及狀態篩選顯示「已取消」與「延期」。
- 分別測試當週改期與延至隔週。確認公告當輪標記原列並新增新場次。重跑公告及後續週表時，確認新場次只有一筆且沿用新 ID。模擬只寫成功一筆，確認重跑只補缺少的操作。
- 測試有掃描帳號但沒有新貼文，以及同篇週表混有 Shorts 與直播。確認回報省略零值且仍顯示掃描帳號數，Sheet 只寫入符合規則的直播。

## 任務提示

```text
執行 Meridian Schedule VTuber 週表同步。

GitHub 儲存庫：tonyu2129/Meridian-Schedule
分支：main
規則文件：docs/schedule-rules.md
Cloudflare 快照：<完整的 Cloudflare 快照網址>
Google Sheet：<試算表編輯連結>
工作表：schedule_ingestion

1. 每輪先讀取 GitHub main 最新的排程規則、必要正式資料及現有 Sheet。若無法確認規則完整且為最新版，或無法取得必要資料，停止本輪寫入並回報。
2. 使用 GET 讀取私人提示提供的 Cloudflare 快照網址。若快照無法讀取或解析，停止本輪寫入並回報。依根層 collected_at、errors 和正式成員名單檢查快照新鮮度與成員覆蓋範圍。成員層的 collected_at、items_total 和 warnings 可能沿用舊資料。
3. 從 feeds[].posts[] 取得貼文，保留字串型別的 post_id，以 published_at 確認發文時間，使用 text 和 image_urls 判讀週表。使用貼文層的官方 X source_url 作為 Sheet 的來源網址。
4. 若 posts 為空，回報該份成員資料沒有可供判讀的貼文，保留既有行程。若快照過舊、涵蓋範圍不足、成員缺漏或出現在 errors，回報受影響的成員及未查到的範圍，保留其既有行程及上次完整成功檢查時間。其餘有可靠來源的行程可依規則處理。
5. 依規則比對正式行程及現有 Sheet，沿用既有事件 ID，只寫入可確認的新增或修正，並在寫入後回讀核對。依規則回報掃描結果及已確認的進度，並指出需人工處理的事項。
```
