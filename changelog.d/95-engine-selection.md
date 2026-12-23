---
type: feat
scope: preflight
issue: 95
---
既有 `preflight-ci`／runtime selector 支援外部選擇引擎：`--conventions-version` 單次指定版本（與 manifest pin 不同時於 selection 行與末行明示 override，不改動 repo 或全域狀態）、依 manifest／workflow／GitLab include 自動識別來源並交由該 distribution 自己的 launcher 執行（衝突、矛盾或未安裝時報錯，不靜默切換）、`--fetch-engine` 明確授權後以 release tag 對應的完整 SHA 建立依 host 分隔的驗證快取（可離線重用、偵測 tag 移動），以及以 `--project-config` 或內建最小設定檢查未導入 conventions 的 repo（R-08／R-13／R-14 回報 not evaluated）。每次執行印出來源、精確版本、artifact 與選擇依據；目標 repo 的宣告不再能讓本機下載並執行其他來源的引擎；快取引擎改以自身 checkout 的版本通過版本閘，不受直譯器內另一版 policy-check 影響；R-08 在 `conventions_engine.mode: pip` 下接受 GitLab 多層 group。另：editable 與本機目錄安裝不視為 release；每次執行印出 `revision:`，並註明未 commit 的變更不在 PR diff 內；`--pr` 要求本機 `HEAD` 包含該 PR 的 head commit 且屬於本 repo；source checkout 模式的 skill 拒絕 `--repo`；GitLab include 寫明的 host 納入來源比對
