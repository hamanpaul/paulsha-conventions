---
type: fix
scope: engine
---
引擎向 git 讀取的內容改為一律屬於受檢 repo，且不會無聲漏看。**行為變更**：檔名含中文等非 ASCII 字元的 code、fragment 與文件過去被 R-09、R-18、R-22、R-24 略過，現在會判定，因此可能新出現 FAIL，也會消除「已加中文檔名的 fragment 卻被判缺少」的誤判；`--repo` 為子目錄時路徑相對於它；GitLab merged results pipeline 只判定該 MR 的變更；base commit 不在本機、merge-base 算不出來或 checkout 不是該 PR 時，R-22、R-24、R-25 改報 WARN 未評估，不再拿別的 commit 比對，獨立的 doc-drift action 則以 exit 2 結束；`origin/<base>` 優先於同名本機分支；ctags 執行失敗（例如 PATH 上是 exuberant-ctags）改為報錯，且不再讀取 `.ctags.d`；兩個 composite action 不再可能執行受檢 repo 自帶的 `policy_check`
