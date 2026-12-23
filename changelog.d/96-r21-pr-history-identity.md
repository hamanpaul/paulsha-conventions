---
type: fix
scope: r21
issue: 96
---
R-21 補上轉 public 前的三個缺口：PR 中改掃 `base..head` 每個 commit 新增的內容（新增後又刪除仍 FAIL，訊息說明須改寫分支歷史），並以同一份 markers 檢查 commit 作者與 committer email（新 detector `identity`）；範圍算不出來時至少 WARN。`CLAUDE.md` 範本的語言規範不再具名雇主，雇主名稱列入 baseline markers，因此仍帶舊範本文字的 `shareable` 下游升版時須一併同步範本。另新增唯讀 ops 工具 `python3 -m policy_check.publish_audit`，在 repo 轉 public 前稽核全部 ref 歷史、commit 身分、issue／PR／留言與 Actions 日誌，並逐項列出涵蓋狀態
