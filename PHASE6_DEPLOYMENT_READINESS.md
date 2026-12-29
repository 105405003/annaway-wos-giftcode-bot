# Phase 6｜正式部署準備與整合驗收

**狀態：部署準備完成；正式 GCP 存取受阻，尚未上線。**
日期：2026-12-29（台灣時間）。
Phase 5 應用程式基準：`3ee935e1f12c2e004015c477e159a51ed27dca8f`。本階段只增加操作工具、測試和文件，不變更機器人兌換行為或正式 main。

## 已驗證的候選版

- 擷取開發分支完整 cogs、utils、main 與相關 Python 模組；比對 47 個來源檔 Git blob SHA，均與上述基準一致。
- 47 個 Python 檔（含 Phase 6 操作工具）全部通過語法編譯。
- 88 項離線測試通過：既有 78 項，加上 10 項 Phase 6 安全測試。
- 新增 `ops/phase6_preflight.py`：不啟動 Bot、不匯入主程式、不呼叫遊戲 API、不寫入來源 SQLite 資料、不列印 Token 或 FID、暱稱、禮品碼。
- 運行中的正式 VM、磁碟、systemd、Discord.py 實際版本與正式資料庫仍未驗證，不能宣稱部署成功或故障已修復。

## Step 1｜辨識現況（唯讀）

舊部署文件記載 VM 名稱可能為 `wos-giftcode-bot`，服務可能為 `wos-bot.service`、工作目錄可能為 `~/wos_bot`。這是歷史文件，不是目前服務查詢結果。不可直接假設。

先確認 GCP 正確專案、執行個體、區域、服務名稱、磁碟與工作目錄、磁碟保留策略；確認目前只運行一個 Bot 實例，沒有另一個容器、screen、tmux 或手動程序。對應真實服務後，以正確帳號從候選版工具位置執行（以下路徑為占位）：

```bash
python3 /path/to/staged/ops/phase6_preflight.py \
  --root /actual/current/bot \
  --service wos-bot.service --state 4534 \
  --candidate /path/to/staged
```

報告包含：

- systemd 執行狀態、MainPID、工作目錄、是否與 bot root 相符；不讀取 service Environment 或啟動命令內的密碼。
- 核心 SQLite 是否存在、quick_check、必要欄位；不存在時不建立空資料庫。
- 指定州別成員數、有效聯盟綁定數、啟用自動兌換且有綁定的數量，以及全名單待補州別數量。
- 共用禮品碼儲存狀態、該州別的歷史新版送出結果（不是目前 FID 名單的即時統計）、持久化批次與不明結果（若資料表存在）。
- 資料庫所在檔案系統類型與磁碟剩餘空間；本機檔案系統類型不能證明 GCP 磁碟持久性，所以仍需人工檢查雲端磁碟設定。
- 候選版必要程式檔與語法；不執行 Bot、未驗證 Discord 依賴或登入。報告永遠不自行宣稱 ready_to_deploy。

在 VM 原本虛擬環境中確認 Python、套件（包含 discord.py >= 2.5.2）與 `pip check`；不得直接執行 main.py 作為 preflight，因為其啟動流程會進行依賴管理及 Bot 啟動。保留原 Token 與設定檔，不重設 Token、不傳送密碼。

## Step 2｜切換前的備份與停機條件

- 先取得一段維護窗口，暫停新的人工操作並確認舊版記憶體佇列已排空；不要在尚有批次執行時直接停止舊 Bot。若無法證實排空，暫緩切換。
- 先保存現有程式原始碼／部署版本及服務設定、本地私密環境設定；勿將真實資料庫、Token 或環境設定提交 GitHub。
- 使用目前確認過的 service 停止舊 Bot，確認 service 已停止且沒有其他 Bot 進程；**不建立另一個 Bot 使用相同 Token**。
- 工具要求操作者確認排空／沒有其他程序，且確定 systemd 正確工作目錄、狀態 inactive 或 failed、MainPID=0，才可備份。

```bash
python3 /path/to/staged/ops/phase6_preflight.py \
  --root /actual/current/bot --service wos-bot.service \
  --backup /private/backup/new-unique-directory --confirm-drained
```

- 備份目錄必須是新目錄、在部署目錄和資料庫目錄之外，父目錄已存在且可寫。使用 SQLite backup API 取得一致單檔快照（包括已提交的 WAL 內容），分別 integrity_check 及 SHA-256 清單。
- 備份包括 db/ 第一層所有 .sqlite/.sqlite3/.db；不包含 Token、環境檔、其他目錄或外部資料庫。須確認有無其他部署資料需要另行私密備份。
- 只有 manifest.json 的 status=verified 才可視為此工具完成；過程偵測服務重啟會停止並保留 incomplete。多庫同一時間點一致性以所有寫入者確實停止為前提；此工具無法辨識全部非 systemd 程序。
- 備份為本機私密目錄，不上傳到 GitHub 或聊天。須另外保護持久磁碟與備份保存位置。

## Step 3｜正式升級（待 GCP 存取可用）

使用經驗證的確切候選提交，另建 staging 目錄；先比對真實部署是 Git checkout 還是原始 ZIP，不能假定直接 git pull。只替換已審核的程式文件，不以壓縮包覆寫 db/、log/、bot_config.env、bot_token.txt、venv 或原服務設定，也不進行清理或刪除備份。使用既有持久化 db/ 與同一服務啟動新版，保持單一實例。

Phase 5 在首次啟動時遷移 additive SQLite 表並執行自動補兌換。這可能立即觸發已驗證碼的尚未處理成員；不能用真實正式資料庫啟動第二個測試實例。正式開啟前重新確認操作範圍。

## Step 4｜正式 Discord 驗收（全部待實機）

| 檢查 | 驗收方式 | 結果 |
|---|---|---|
| 服務與程式版本 | 正式 service active、實際程式版本、啟動日誌確認核心 cogs 全部載入 | 未驗收 |
| Discord | /members、/gifts、/health 真實手機頁面開啟 | 未驗收 |
| 權限隔離 | 使用授權管理員、Manager、非管理員檢查只能存取自己的聯盟 | 未驗收 |
| 4534 州 | 用只讀工具與 /health 核對州別、聯盟、自動兌換、進度頻道及近期結果 | 未驗收 |
| 排程 | /health 確認 UTC 00:00／12:00（台灣 08:00／20:00），新碼驗證後立即佇列 | 未驗收 |
| 持久化 | 確認升級後表存在、工作狀態正常、使用隔離測試資料驗證重啟後恢復 | 未驗收 |
| 實際兌換 | 只使用經使用者確認的有效禮品碼及授權成員，核對真實遊戲收件與查詢結果 | 未驗收 |

只在這些驗收通過後宣告正式上線完成；不要因 Bot 顯示 online 就推定 4534 已修復。

## 異常與回復

若 startup 出錯，停止新版，保留當前資料庫、工作及收件護欄與日誌，先做修正後再啟動。**新版一旦送出過請求，不可直接覆寫舊 DB 快照或啟動不懂新版護欄的舊版 Bot**，否則可能重複兌換。回退必須由操作者審核且先確認所有不明結果；不在本工具自動回滾。既有備份只供資料救援和稽核，不等於可直接回放。

目前 GCP Cloud Console 回傳 HTTP 403、無適用的 GCP 管理連線，因此只能完成候選版準備，未停止、重啟、備份或修改正式 Bot。取得具授權的 VM 操作途徑後才繼續。
