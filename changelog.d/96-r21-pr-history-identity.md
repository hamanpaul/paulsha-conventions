---
type: fix
scope: r21
issue: 96
---
R-21 補上轉 public 前的三個缺口：PR 中改掃 `base..head` 每個 commit 新增的內容、檔名與 commit 訊息（新增後又刪除仍 FAIL，訊息說明須改寫分支歷史），並以同一份 markers 檢查 commit 作者與 committer 身分（新 detector `identity`）；範圍算不出來時至少 WARN。UTF-16、Big5 等非 UTF-8 文字檔過去整檔略過，現在 tree 掃描也會讀，既有的這類檔案若含機密，升版後會開始命中；報告中的路徑若本身含命中內容則以 `***` 遮蔽。檔案內容的 credential 與 marker 改用 ASCII 字界，緊貼中文、沒有空白的 token 與緊貼英數字的中文 marker 過去不會命中，升版後會。`CLAUDE.md` 範本的語言規範不再具名雇主，雇主名稱列入 baseline markers，因此仍帶舊範本文字的下游升版後會命中（`shareable` FAIL、其他 public repo WARN），須一併同步範本。另新增唯讀 ops 工具 `python3 -m policy_check.publish_audit`，在 repo 轉 public 前稽核全部 ref 歷史、commit 身分、issue／PR／留言與 Actions 日誌，並逐項列出涵蓋狀態
