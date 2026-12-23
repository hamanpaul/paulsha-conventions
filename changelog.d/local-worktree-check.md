---
type: feat
scope: cli
---
`policy_check --worktree`：供 Stop hook、pre-commit 等本機關卡使用，以 base 分支的分岔點計算變更並納入未 commit 與未追蹤的檔案，因此 commit 前就能發現缺少 changelog fragment。引擎規則不變，PR 標題、內文與分支名稱仍列為未評估
