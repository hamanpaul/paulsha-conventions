---
type: feat
scope: cli
---
`policy_check --worktree`：供 Stop hook、pre-commit 等本機關卡使用，讓 R-09、R-18、R-21 以 base 分支的分岔點計算變更並納入未 commit 與未追蹤的檔案，因此 commit 前就能發現缺少 changelog fragment 或含機密的內容（R-21 另讀已 `git add` 的版本與新檔名）。R-22、R-24 不判定未 commit 的變更，以 WARN 註明；PR 標題、內文與分支名稱仍列為未評估
