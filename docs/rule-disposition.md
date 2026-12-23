# 規則處置表（R-01 ~ R-27）

回應 [issue 85](https://github.com/hamanpaul/paulsha-conventions/issues/85)：逐條記錄規則防哪種錯誤、
依據何在、觀察到多少噪音，再決定保留或降級。規則行為以程式碼與 [README 規則表](../README.md)為準，本表只記
處置理由，不是第二份規格。

**等級**：阻擋＝FAIL 擋 merge；advisory＝只發 WARN；opt-in 阻擋＝manifest 宣告對應區塊後才會 FAIL。
**處置**：保留／已降級／重複候選（錯誤已由別處擋下，合併前仍保留）。

## 證據範圍與限制

- 只涵蓋本 repo 2026-04-23 至 2026-10-19 的 67 個公開 PR、其 labels 與 issues，**不是** fleet 量測；
  下游只引用 issue 內已公開的案例
- 同期 `policy-check` 的 138 次 PR run 有 28 次 failure，最近一次是 2026-07-27。log 已過保存期（抽查 3 次皆
  HTTP 410），**無法回溯各是哪條規則、是否誤報**，因此沒有誤報率可報；
  排錯工時只有 issue 77 記錄過一次（約兩小時）
- 「無紀錄」只表示沒有找到公開紀錄，不等於沒有噪音。本 repo 只建立過 `branch-name`、`issue-link`、
  `skip-changelog` 三個豁免 label，其他規則從 label 次數看不出任何事

## 規則表

| 規則 | 等級 | 防止的錯誤 | 既有依據 | 已觀察的誤報／噪音 | 處置 |
|---|---|---|---|---|---|
| R-01 | 阻擋 | 沒有 README 或只有空殼 | 檔案本身 | 無紀錄 | 保留；缺檔時 R-02 同時 FAIL |
| R-02 | 阻擋 | README 缺安裝、使用、版本段落 | README 標題 | 無紀錄 | 保留 |
| R-03 | 阻擋 | 沒有 CHANGELOG | 檔案本身 | 無紀錄 | 重複候選：缺檔時 R-04 已 FAIL；僅在 R-04 被豁免時才有獨立作用 |
| R-04 | 阻擋 | CHANGELOG 缺 `# Changelog` 標頭 | Keep a Changelog | 無紀錄 | 保留 |
| R-05 | 阻擋 | 沒有 VERSION | 檔案本身 | 無紀錄 | 重複候選：缺檔時 R-06、R-07 必定同時 FAIL，兩者都沒有豁免 label |
| R-06 | 阻擋 | 版號格式無法比較 | 版號規則 | 無紀錄 | 保留 |
| R-07 | 阻擋 | VERSION 與已發布 tag 脫節 | git tag | 19 個 PR 帶 `release:*`，屬發版的正常路徑 | 保留（release identity） |
| R-08 | 阻擋 | manifest 缺漏或型別錯誤，使其他規則靜默失效 | manifest schema | 無紀錄 | 保留 |
| R-09 | 阻擋 | 改了 code 卻沒有變更紀錄 | `changelog.d/` | `skip-changelog` 2 次（PR 8、73），都附理由 | 保留 |
| R-10 | 阻擋 | PR 標題格式不一 | Conventional Commits | 無紀錄 | 保留；純格式，引擎內沒有消費者，出現噪音紀錄時優先檢討 |
| R-11 | 阻擋 | 未完成的 checklist 被 merge | PR 內文 | 無紀錄 | 保留；勾選是作者自述，不是執行證據 |
| R-12 | 阻擋（GitLab 不適用） | 非約定分支合入 main | `branch_source` | `branch-name` 8 次（PR 5、19、22、29、32、34、38、41），其中 7 次是發版分支 slug 含點號；[PR 49](https://github.com/hamanpaul/paulsha-conventions/pull/49) 因此關閉重開；[issue 87](https://github.com/hamanpaul/paulsha-conventions/issues/87) 為 `fix/` 前綴 | 保留；發版分支改用連字號後，2026-07-02 起未再使用豁免；`fix/` 由 v1.0.18 的 opt-in 解決 |
| R-13 | 阻擋 | 缺 agent 慣例檔 | 檔案本身 | 無紀錄 | 保留 |
| R-14 | 阻擋 | agent 慣例檔彼此或與 manifest 版本不一致 | manifest 的 `policy_version` | 無紀錄 | 保留 |
| R-15 | 阻擋 | workflow 引用可移動的 branch ref | workflow `uses:` | 無誤報紀錄；有漏報：只掃 `*.yml`，且略過沒有 `@ref` 的引用 | 保留；漏報待另案修正 |
| R-16 | opt-in 阻擋 | 文件中的 CLI help 過時 | 指令實際輸出 | 無紀錄 | 保留；R-26 是一般化版本，合併需下游搬 marker，不為減少規則數而做 |
| R-17 | **advisory** | 該關的 issue 沒有自動關閉 | GitHub closing keyword | `issue-link` 6 次，見下節 | **已降級** |
| R-18 | advisory | 行為改了但文件沒動 | `doc_paths` | 無紀錄；只看有沒有動文件，不判斷內容（[issue 26](https://github.com/hamanpaul/paulsha-conventions/issues/26)） | 保留 advisory |
| R-19 | 阻擋；條件式、僅命中註解或安裝行、不支援形式為 WARN | 有測試但 CI 沒有測試指令 | workflow 的 `run` | 誤報：[issue 83](https://github.com/hamanpaul/paulsha-conventions/issues/83)，兩個下游被迫改寫有效指令；漏報：[issue 62](https://github.com/hamanpaul/paulsha-conventions/issues/62) | 保留；已修 83，並把「不支援」與「沒有測試」分開 |
| R-20 | 阻擋 | workflow 宣告的版本與 manifest 不同 | manifest 的 `policy_version` | 無紀錄 | 重複候選：經 reusable workflow 時，`.github/actions/policy-check/run.sh` 會先擋同一不一致；本地執行與 env 形式仍只有 R-20 |
| R-21 | 阻擋；非 shareable 依 visibility 分級 | 機密、個人路徑外洩 | detector 與 marker 資料檔 | 誤報：[issue 77](https://github.com/hamanpaul/paulsha-conventions/issues/77)，記錄排錯約兩小時；漏報：[issue 45](https://github.com/hamanpaul/paulsha-conventions/issues/45)、[issue 96](https://github.com/hamanpaul/paulsha-conventions/issues/96) | 保留（安全檢查，不列入減負） |
| R-22 | 本次新破壞阻擋；陳年 WARN | 文件引用已刪除的檔案或 symbol | git tree、ctags | 本 repo 每次執行固定 4 筆 WARN，都是 runbook 提到的 bundle 內檔名；v1.0.10 修過純單字誤報 | 保留 |
| R-23 | opt-in 阻擋 | 實際 pin 的引擎與宣告版本不同 | workflow `uses:`、已安裝套件 | 無紀錄 | 保留；`mode: pip` 部分是重複候選，啟動版本 gate 會先以 exit 2 擋下 |
| R-24 | opt-in；新懸空阻擋，其餘 WARN | 專案地圖連到不存在的文件 | `moc` 宣告 | 無紀錄 | 保留 |
| R-25 | opt-in 阻擋 | 新增公開介面卻沒有寫進文件 | `doc_coverage` 宣告 | 無紀錄（本 repo 未啟用） | 保留 opt-in，不推為全域 |
| R-26 | opt-in 阻擋 | 文件中的生成內容過時 | 指令輸出 | 無紀錄 | 保留 |
| R-27 | opt-in 阻擋 | 診斷碼沒有說明與處置 | `diagnostic_codes` 宣告 | 無紀錄（v1.0.19 新增，本 repo 未啟用） | 保留 opt-in，不推為全域 |

重複候選只是紀錄：重複的代價是同一個錯誤多印一行，沒有噪音證據前不為減少規則數而刪除。

## R-17 為什麼降為 advisory

- **噪音**：豁免 label 用了 6 次（PR 29、32、34、38、40、41），都是「只引用、不關閉」，其中 5 次是發版
  PR。之後的 PR 改寫成不帶井字號的「PR 91」「issue 74」（例如 PR 71、81、89、93、94），結果是 GitHub
  不再產生交叉連結，與規則的目的相反。改寫動機是推定，PR 內沒有明說
- **不影響安全**：它只比對 PR 內文的字樣，不看 code、機密、版本或測試，也不驗證關的是不是對的 issue。最壞結果是
  issue 沒有自動關閉，手動關閉即可；測試、R-21、R-15 與版本檢查都沒有改動
- **相容**：`policy-exempt:issue-link` 仍然接受；既有寫法不需修改
- **回復條件與方法**：若出現因此漏關 issue 而造成實際損失的案例，把 `policy_check/rules/r17_pr_issue_link.py`
  的 `Status.WARN` 改回 `Status.FAIL`，並同步 README、CLAUDE.md 與該規則的測試

## 待人決策：#39 內部發行管道

[#39](https://github.com/hamanpaul/paulsha-conventions/issues/39) 維持 open。技術前置已完成；在公司指定 authority 與
owner 之前，不再派 agent 研究或實作 adapter。需要決定：

1. **Artifact authority**：Artifactory、內部 PyPI、GitLab Package Registry、vendored bundle 擇一，並指定 owner 與 on-call
2. **Runner 可達性**：哪些 runner 連得到，以及 proxy、隔離網路的路徑與失敗時的行為
3. **權限**：發布者、讀取者、CI 身分、憑證輪替與緊急存取
4. **不可變性與稽核**：禁止覆寫、保留期、digest 或簽章、存取紀錄
5. **發布責任**：誰上傳、誰核准、誰執行 canary 與 rollback
6. **依賴來源**：vendored wheels 的來源、SBOM、授權與漏洞掃描、重建規則
7. **安裝契約**：index URL 或 bundle 傳輸方式、憑證注入、離線備援

## 新規則審查準則（停止清單）

提案符合任一項就不收，或只能是 advisory／opt-in：

- 說不出防哪個具體錯誤，或沒有實際發生過的案例
- 新增必填文件、核准鏈或豁免 label，卻沒有對應的風險
- 為已有的事實再建一份來源或驗證；應改用現有 CI、repo 自己的指令與同一份報告
- 以規則數、同步 PR 數或測試總數證明效益
- 要求下游改寫原本有效的指令來遷就偵測器；應修偵測器，或回報 unsupported
- 缺 context 或看不懂時回報 pass
