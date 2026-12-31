# Phase 15｜成員異動紀錄

## 使用方式
- 在 Discord 使用 `/member_history`，或進入 `/members` →「異動紀錄」。
- 僅具現行聯盟管理權限者可見，所有紀錄以 ephemeral 私人面板呈現。
- 支援切換可管理聯盟、近 7／30／90 天／全部期間、完整 FID 或暱稱（ASCII 大小寫不敏感，字面搜尋）、異動類型篩選及分頁。
- 顯示台灣時間、來源、操作者／審核者 Discord 數字 ID（非 ping）、增刪移轉與資料前後差異。
- 跨伺服器移轉分別建立本地轉出與轉入紀錄，僅顯示該側資料與該側審核者。聯盟移至另一 Discord 伺服器後，舊伺服器紀錄不會被新伺服器讀取。
- 過期選單、另一使用者、權限撤銷、成員已經被其他人修改時，拒絕舊畫面操作。

## 寫入與範圍
新增 `users.sqlite` 的 `annaway_roster_audit` 與範圍索引。受管理的登記、新增、編輯、移除、轉移、完成移轉審核、玩家審核新建成員及批次補州，異動與紀錄在同一 SQLite 交易內提交；失敗整筆退回。沒有實際名單變更、僅申請／拒絕移轉或只綁定既有 FID 都不新增異動。
本功能不推測或回填舊紀錄，不宣稱涵蓋任意直接 SQL、舊匯入、其他舊版名單更新或整個聯盟刪除；玩家身分審核另有 Phase 14 紀錄。無自動刪除或外傳紀錄；既存歷史及 FID 發放資料保留。只讀畫面不發送遊戲兌換請求，不改動 UTC 0/12 排程、持久化佇列或兌換去重約束。

## 驗收
`PYTHONPATH=.:tests python -B -m unittest discover -s tests -q`
覆蓋實際 SQLite 交易、跨伺服器權限、轉移審核、玩家新增、狀態填補、舊畫面、UI 私人呈現及讀取不寫入。部署後要在 Discord 開啟新面板並確認有權限才可讀取；不要求為驗收而異動正式名單或重複兌換。

## 2026-12-31 微更新｜手機版異動紀錄

- 每筆先顯示異動當時的暱稱與異動類型，下一行保留完整 FID；資料修改優先顯示前後差異，再列時間、來源及操作者或審核者。長暱稱的標題保留頭尾並以省略號標示，內文保留較完整的名稱；舊紀錄若無暱稱則明示。
- 只使用已儲存的該側歷史快照，不以目前名單覆蓋當時名稱，不新增跨聯盟或跨服查詢、資料寫入、通知與兌換動作。維持既有分頁與權限檢查。
- 上游追蹤（台灣時間 2026-12-31）：[main 4e43a3758a62](https://github.com/whiteout-project/bot/commit/4e43a3758a627c12337db6806e6bf1efb487cfa3)（12/26）及 [v2.3.1](https://github.com/whiteout-project/bot/releases/tag/v2.3.1)（12/22）與先前基準相同。最近八筆 release 無預覽版。[更新日誌](https://github.com/whiteout-project/bot/wiki/Changelog) 查得 v2.3.0 的同步紀錄整理，v2.3.1 的名稱優先概念則見正式版 release notes。本次獨立實作於 Annaway 私密異動紀錄。
- 已查閱 [PR #102](https://github.com/whiteout-project/bot/pull/102)（兌換歷史／摘要）與 [PR #109](https://github.com/whiteout-project/bot/pull/109)（管理角色），兩者均已合併。現有 Phase 10、12 和角色、範圍機制涵蓋相關需求，不重複導入公開成員失敗名單或新增授權模型。[Issue #112](https://github.com/whiteout-project/bot/issues/112) 的型別與權限問題仍以現有隔離測試守護；[Issue #114](https://github.com/whiteout-project/bot/issues/114) 的連線回收議題留待其他維護審查。[PR #111](https://github.com/whiteout-project/bot/pull/111) 已關閉未合併，未驗證遊戲端配額前不據此修改兌換節奏。延後無關的活動與部長預約功能。
- 保留 Custom Usage License 與 ANNAWAY_NOTICE；未引入上游程式碼、外部 API、V3 切換或新依賴。手機實機驗收與正式部署留待合併發布。
- 驗證：開發分支基準 231 項，全套更新後 234 項通過；額外將同一程式與測試變更套用至 20.2 的本機獨立工作目錄，365 項回歸通過。兩個本機版本都以 discord.py 2.5.2 檢查實際序列化的私人面板、文字及元件尺寸、提及符號處理、分頁、跨服資料隔離和唯讀行為。正式發布分支與主機未改動。
