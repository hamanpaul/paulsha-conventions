---
type: fix
scope: report
issue: 84
---
policy check 的三個可用性陷阱：缺 PR context 或 diff 的規則改報 `skip (not evaluated)` 並另計筆數，不再混入 `pass`；verdict 恆印 stdout（Step Summary 同一份內容），Actions log 另對每條 FAIL 發 annotation；reusable workflow 以獨立 step 重抓即時 labels，caller 範例加入 `edited`／`labeled`／`unlabeled` 觸發。報告抬頭標示被測 revision、PR context 與 labels 來源
