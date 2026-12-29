# Phase 2 — Annaway 成員管理中心（開發分支）

## 使用者操作
- `/settings`：兩欄按鈕，優先顯示成員中心、禮品碼管理；既有管理功能依權限顯示。
- `/members`：僅限管理員／Manager，私密互動式成員中心。選擇聯盟後可看成員數、已有州別數、待補州別數、州別分布與自動兌換開關。可用暱稱、FID 或 `#4534` 搜尋；八筆一頁。可選擇成員編輯、確認轉移至同伺服器其他有權限的聯盟、或輸入 FID 確認移除。資料為本機登記，不是即時遊戲查詢。
- `/add oper1:聯盟完整名稱或ID oper2:FID state:4534 nickname:暱稱`：所有原本可使用此指令的人仍可登記新的 FID。州別／暱稱必填；舊指令格式會收到填寫提示。重複 FID 不轉移、不覆蓋，且不揭露其他伺服器資料。
- 舊 `/update_members`、聯盟控制工作改為提示或導向成員中心；舊遊戲資料同步、每月自動更新及自動刪除暫停。原本設定值與成員資料仍在資料庫。
- 舊 ID 頻道模組如已啟用，登記格式改為 `FID | 州別 | 暱稱`，只處理當前伺服器已設定的頻道新消息，不回放過去訊息。預設 main.py 未載入該模組，這次不擅自啟用。
- 禮品碼共用聯盟下拉選單恢復 callback、current_select；每頁最多 23 個聯盟以保留兩個批次操作位置，翻頁保留批次選項；選擇時重新確認權限與伺服器範圍。

## 資料與權限
- 不改動 SQLite schema；所有操作依現有 alliance_list.discord_server_id、users.alliance 和角色權限重新確認範圍。明確限定聯盟的 Manager 不得進入其他聯盟。FID 依舊全域唯一；不擅自跨伺服器搬移。
- 新增採原子交易，重複 FID 不會被改動。編輯不填熔爐等級會保留原值，並拒絕過時資料；手動移除只移除名單資料，不刪除兌換歷史。
- 州別由管理員或登記者依遊戲資料確認，不能推論為官方已驗證。4534 是否真正成功兌換仍待正式環境的安全實測。
- /members 介面採繁體中文；其他既有頁面仍沿用原語系。本階段不包含完整全站多語系重構、網頁管理後台、實際遊戲 API 或 GCP 部署。

## 離線驗證
在專案根目錄執行：
```
python -m unittest discover -s tests -v
python -m py_compile cogs/member_hub.py cogs/alliance_member_operations.py cogs/alliance.py cogs/control.py cogs/id_channel.py utils/member_management_v2.py utils/permissions.py
```
2026-12-29：第一階段 17 項、第二階段 16 項，共 33 項通過；Python 語法編譯通過。

測試以臨時 SQLite 資料庫、簡化 Discord 元件替身與第一階段模擬 HTTP 回應執行，不需 Discord Token 或現有玩家資料。未安裝 discord.py 的測試環境無法驗證真正手機端的渲染或 slash command 同步。

## 上線前要求
1. 備份 GCP 原始程式碼、設定與所有 SQLite 資料庫（含 WAL；應使用一致性備份）。
2. 建立獨立測試環境、測試 Discord 伺服器及測試憑證，不與正式程序共用資料庫或自動兌換佇列。
3. 驗證 /settings、/members、/add 及 4534 州的實際遊戲資料與一個可用禮品碼；確認管理者與普通玩家權限、輸入驗證、手機操作及回報。
4. 再進行正式服務切換；保留可回復的版本及備份。
