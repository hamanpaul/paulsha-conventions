---
type: fix
scope: report
issue: 84
---
policy check 的三個可用性陷阱：沒有 PR context 時，需要它的規則改報 `skip (not evaluated)` 並另計筆數，不再混入 `pass`；只有部分需要 diff 的規則（R-21、R-22、R-24）在報告列出未評估的部分。**行為變更**：有 PR context 但 checkout 算不出 diff（shallow clone、缺 base、HEAD 不是該 PR）時，R-09、R-18、R-22、R-24 由 PASS 改為 WARN；GitLab MR 內文被截斷時 R-11、R-17 為 WARN。verdict 恆印 stdout（Step Summary 同一份內容），Actions log 另對每條 FAIL 發 annotation；reusable workflow 以獨立 step 重抓即時 labels，caller 範例加入 `edited`／`labeled`／`unlabeled` 觸發。報告抬頭標示被測 revision、PR context 與 labels 來源；preflight 的失敗摘要不再被 stderr 警告蓋掉規則名稱
