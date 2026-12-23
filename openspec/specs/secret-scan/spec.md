# secret-scan Specification

## Purpose
定義 repo 內容 tier 與機密掃描（R-21）的契約：掃描範圍（現行檔案、PR 範圍內每個 commit
新增的內容、commit 身分）、依 tier 與 visibility 的判定、標記清單來源與輸出遮蔽，以及把
repo 從 private 改為 public 之前使用的唯讀稽核工具。
## Requirements
### Requirement: 納管 repo 必須宣告內容 tier
每個由 `paulsha-conventions` 納管的 repo MUST 在 `.paul-project.yml` 宣告 `tier`，值為 `shareable`、`work` 或 `personal` 之一。tier 表達該 repo 內容的預期可見性等級，是機密掃描規則用來決定強制程度的輸入。

#### Scenario: 合法 tier 通過 schema 驗證
- **WHEN** 對一個 `.paul-project.yml` 設定 `tier: shareable` 的 repo 跑 `python3 -m policy_check --repo .`
- **THEN** project-config schema 規則接受該檔案

#### Scenario: 非法 tier 未通過 schema 驗證
- **WHEN** 某 repo 的 `.paul-project.yml` 將 `tier` 設為 `{shareable, work, personal}` 以外的值
- **THEN** project-config schema 規則回報失敗

### Requirement: shareable repo 不得含雇主機敏標記
機密掃描規則（R-21）MUST 掃描所有 tier 的 tracked 文字檔，不得因 `tier !=
shareable` 跳過。偵測結果 MUST 分成 `structural`、`credential`、`marker` 與
`identity`：結構與憑證偵測器恆啟用；marker 與 identity 沿用 baseline 與 per-repo
extend-only 設定，且 `public_names` 只能抑制這兩類。

R-21 MUST 依下列矩陣採用最嚴重 verdict：

| tier / visibility | structural 或 credential | marker | identity | clean |
| --- | --- | --- | --- | --- |
| `shareable` / 任意 | FAIL | FAIL | FAIL | PASS |
| 非 shareable / `public` | FAIL | WARN | WARN | PASS |
| 非 shareable / `private` 或 `internal` | WARN | WARN | 不回報 | PASS |
| 非 shareable / `unknown` | FAIL | WARN | WARN | PASS |

#### Scenario: shareable repo 的任一命中皆失敗
- **WHEN** 一個 `tier: shareable` repo 命中 structural、credential 或 marker detector
- **THEN** R-21 回報 FAIL，不受 repository visibility 影響

#### Scenario: public work repo 的 credential 命中失敗
- **WHEN** 一個非 shareable 且 visibility 為 `public` 的 repo 命中 credential detector
- **THEN** R-21 回報 FAIL

#### Scenario: public work repo 的 marker 命中警告
- **WHEN** 一個非 shareable 且 visibility 為 `public` 的 repo只命中 marker detector
- **THEN** R-21 回報 WARN

#### Scenario: private 或 internal repo 的命中警告
- **WHEN** 一個非 shareable 且 visibility 為 `private` 或 `internal` 的 repo 命中任一 detector
- **THEN** R-21 回報 WARN

#### Scenario: unknown visibility 採保守判定
- **WHEN** 一個非 shareable 且 visibility 為 `unknown` 的 repo 命中 structural 或 credential detector
- **THEN** R-21 回報 FAIL，且訊息明示 visibility unknown

#### Scenario: 同時命中採最嚴重 verdict
- **WHEN** 同一 repo 同時命中會導致 WARN 與 FAIL 的 detector
- **THEN** R-21 回報 FAIL

#### Scenario: clean repo 通過
- **WHEN** repo 沒有任何 R-21 命中
- **THEN** R-21 回報 PASS；visibility unknown 時訊息仍明示 unknown

### Requirement: PR 範圍內每個 commit 新增的內容必須納入掃描
有 PR context 時，R-21 MUST 在 head tree 之外，另掃描 base 到 PR head 之間每個 commit
新增的內容，並使用與 tree 掃描相同的偵測器、路徑豁免與編碼判定。PR head MUST 優先採用
provider 提供的 head commit；平台為 CI 合成的 merge commit MUST NOT 被視為 PR 的一部分。
base 原本就有的內容，以及 merge commit 從任一 parent 帶入的內容，MUST NOT 當成新增。
命中時訊息 MUST 說明事後刪檔不足以修正，須改寫分支歷史或重建 PR。

#### Scenario: 新增後又刪除的內容仍失敗
- **WHEN** `tier: shareable` repo 的 PR 某個 commit 新增含家目錄絕對路徑的檔案，後續 commit 又刪除它
- **THEN** R-21 回報 FAIL，detail 指出新增它的 commit，且訊息說明須改寫分支歷史

#### Scenario: 只移除既有內容的清理 PR 通過
- **WHEN** PR 只刪除 base 原本就有的命中內容
- **THEN** R-21 不因該內容回報命中

#### Scenario: 併入 base 分支不重複回報
- **WHEN** PR 分支以 merge commit 併入 base 分支，而命中內容來自 base 分支
- **THEN** R-21 不將該內容視為 PR 新增

#### Scenario: merge commit 自行加入的內容會被回報
- **WHEN** merge commit 的結果含有任何 parent 都沒有的命中行
- **THEN** R-21 將它視為該 merge commit 新增的內容

### Requirement: PR 範圍的 commit 身分必須比對機密標記
有 PR context 時，R-21 MUST 以同一份 effective markers 比對範圍內每個 commit 原始物件的
author 與 committer email，命中歸類為 `identity`。mailmap MUST NOT 影響判定，且 MUST NOT
為此新增另一份身分設定。

#### Scenario: shareable repo 的雇主身分失敗
- **WHEN** `tier: shareable` repo 的 PR 範圍內任一 commit 的 author 或 committer email 命中 marker
- **THEN** R-21 回報 FAIL，detail 只列短 commit SHA 與角色

#### Scenario: 私有的非 shareable repo 不回報身分
- **WHEN** 非 shareable 且 visibility 為 `private` 或 `internal` 的 repo 有相同的 commit 身分
- **THEN** R-21 不回報 identity 命中

### Requirement: 未掃描的 commit 範圍不得回報為通過
R-21 在有 PR context 但 commit 範圍不完整時 MUST 至少回報 WARN 並說明原因，包括 base 或
head 不在本機、或 shallow clone 截斷 PR 歷史。沒有 PR context 時 tree 掃描 MUST 照常執行，
且訊息 MUST 說明 commit 範圍未評估。

#### Scenario: shallow clone 不當成通過
- **WHEN** CI 以 shallow clone 執行，PR 範圍的歷史被截斷，且 tree 沒有命中
- **THEN** R-21 回報 WARN，並指出需要完整歷史

#### Scenario: 沒有 PR context 時說明範圍未評估
- **WHEN** 在沒有 PR context 的情況下執行，且 tree 沒有命中
- **THEN** R-21 回報 PASS，訊息說明 PR commit 範圍未評估

### Requirement: agent 範本不得含 baseline marker
canonical `CLAUDE.md` 範本 MUST NOT 含 baseline `markers` 的任何項目，使套用範本的
shareable repo 不會因範本本身而命中 R-21。

#### Scenario: 範本與 baseline 一致
- **WHEN** 以 baseline `markers` 逐項比對 canonical `CLAUDE.md`
- **THEN** 沒有任何項目命中

### Requirement: 機密掃描規則必須排除自身定義與 fixtures
由於 denylist 字串必然出現在規則實作、其測試 fixtures、以及被豁免的文件中，R-21 MUST 將這些路徑排除於掃描之外，使規則不會掃到自己。

#### Scenario: 規則不誤報自身原始碼
- **WHEN** R-21 在 `paulsha-conventions` repo（其 `r21_secret_scan.py` 與 fixtures 含 denylist 字串）內執行
- **THEN** R-21 對這些被豁免的路徑回報通過

### Requirement: 機密標記清單必須由設定驅動且可疊加
R-21 的 confidential marker 與 public-name 清單 MUST 來自引擎內附的 baseline 資料檔（非寫死於規則原始碼），且每個 repo 可於 `.paul-project.yml` 的 `secret_scan.markers` / `secret_scan.public_names` 疊加自身項目。疊加為 extend-only：repo 不能移除 baseline 的 marker；要在單一 repo 壓制某 marker，須將其加入該 repo 的 `public_names`。

#### Scenario: 中央減敏移除 baseline marker
- **WHEN** 將某 token 從 baseline 資料檔的 `markers` 移除（或加入 `public_names`）後重發引擎
- **THEN** 套用該版引擎的 shareable repo 不再因該 token 失敗

#### Scenario: per-repo 疊加 marker
- **WHEN** 某 `tier: shareable` repo 在 `.paul-project.yml` 的 `secret_scan.markers` 增補一個自身機密 token，且某 tracked 檔含該 token
- **THEN** R-21 對該 repo 回報失敗（baseline 未含該 token）

#### Scenario: per-repo public_names 局部壓制
- **WHEN** 某 `tier: shareable` repo 在 `secret_scan.public_names` 加入一個原本會命中的 token
- **THEN** R-21 不因該 token 使該 repo 失敗

### Requirement: project-config schema 必須驗證 secret_scan 標記欄位
project-config schema（R-08）MUST 接受 `secret_scan` 物件下的 optional `markers` 與 `public_names`（皆為 `list[str]`），與既有 `allow` 並存；元素非字串時回報失敗。

#### Scenario: 合法 secret_scan 標記欄位通過
- **WHEN** `.paul-project.yml` 設 `secret_scan: { markers: ["FOO123"], public_names: ["broadcom"] }`
- **THEN** R-08 接受該檔案

#### Scenario: 非法 secret_scan 標記欄位失敗
- **WHEN** `.paul-project.yml` 將 `secret_scan.markers` 設為非 list-of-str（如字串或含非字串元素）
- **THEN** R-08 回報失敗

### Requirement: repository visibility 必須由既有執行上下文注入
`RuleContext` SHALL 提供 `repo_visibility`。GitHub MUST 從 event payload 的
`repository.visibility` 取得，缺值時依 `repository.private` boolean 正規化；
GitLab MUST 從 `CI_PROJECT_VISIBILITY` 取得。即使 GitHub event 沒有
`pull_request`，repository metadata 仍 MUST 保留。CLI SHALL 提供
`--repo-visibility {public,private,internal,unknown}`，優先序 MUST 為 provider
payload > CLI > `unknown`。Policy engine MUST NOT 為此呼叫 GitHub 或 GitLab API。

#### Scenario: GitHub event visibility 優先於 CLI
- **WHEN** GitHub event 提供 `repository.visibility=private`，CLI 同時注入 `public`
- **THEN** `RuleContext.repo_visibility` 為 `private`

#### Scenario: GitHub private boolean 作為 fallback
- **WHEN** GitHub event 缺少 `repository.visibility` 且 `repository.private=true`
- **THEN** `RuleContext.repo_visibility` 為 `private`

#### Scenario: 非 PR event 保留 repository metadata
- **WHEN** GitHub event 有 repository visibility 但沒有 `pull_request`
- **THEN** visibility 仍注入 `RuleContext`

#### Scenario: GitLab visibility 由環境注入
- **WHEN** GitLab MR pipeline 設定 `CI_PROJECT_VISIBILITY=internal`
- **THEN** `RuleContext.repo_visibility` 為 `internal`

#### Scenario: offline CLI 可顯式注入
- **WHEN** provider payload 沒有 visibility 且 CLI 傳入 `--repo-visibility public`
- **THEN** `RuleContext.repo_visibility` 為 `public`

#### Scenario: 無 authority 時 fail-closed 為 unknown
- **WHEN** provider payload 與 CLI 都沒有 visibility
- **THEN** `RuleContext.repo_visibility` 為 `unknown`

### Requirement: 機密掃描輸出不得洩漏命中內容
R-21 的 detail MUST 僅輸出短 commit SHA、repo-relative `path:line`、detector 類別、
身分角色（author／committer）與受限命中筆數；message MAY 輸出各 detector 的命中數，但
MUST NOT 輸出 matched value、email、原始 line 或 token 片段。

#### Scenario: credential 命中只輸出位置與類別
- **WHEN** tracked 檔含測試 credential 且 R-21 命中
- **THEN** detail 包含 repo-relative `path:line credential`，但不含 credential 內容

#### Scenario: marker 命中不輸出 marker 字串
- **WHEN** tracked 檔含 confidential marker 且 R-21 命中
- **THEN** detail 僅標示 `marker` 類別，不輸出 matched marker 或原始行

#### Scenario: identity 命中不輸出 email
- **WHEN** PR 範圍內 commit 的 author email 命中 marker
- **THEN** detail 僅列短 commit SHA、角色與 `identity`，不輸出 email 或姓名

### Requirement: 公開前稽核工具必須逐面回報涵蓋範圍
引擎 SHALL 提供唯讀的 `python3 -m policy_check.publish_audit`，供 repo 從 private 改為
public 之前執行。它 MUST 使用與 R-21 相同的偵測器、標記與 allow list，MUST NOT 是
R-xx gate 規則，也 MUST NOT 輸出命中內容。本機部分 MUST 涵蓋所有 ref 可達的檔案歷史、
commit 與 annotated tag 的身分和訊息；指定 GitHub repo 時 MUST 透過 REST API 另外涵蓋
遠端 ref、issue／PR 內文與留言、review、release notes 與有明確上限的 Actions 日誌。
每個範圍 MUST 標示 scanned、partially scanned 或 NOT scanned 及原因，無法透過 API 讀取的
編輯紀錄 MUST 明列。

#### Scenario: 完整且無命中
- **WHEN** 要求的範圍都已掃完且沒有命中
- **THEN** exit code 為 0

#### Scenario: 有命中
- **WHEN** 任一 ref 的歷史、commit 身分或 GitHub 文字命中
- **THEN** exit code 為 1，輸出只含位置與 detector 類別

#### Scenario: 涵蓋不完整不當成乾淨
- **WHEN** 沒有命中，但 clone 為 shallow、遠端 ref 不在本機、API 拒絕存取，或 Actions run 超過上限
- **THEN** exit code 為 2，並在涵蓋表指出未掃的部分

#### Scenario: mirror clone 使用 repo 自己的設定
- **WHEN** 對 bare mirror clone 執行且未指定 `--config`
- **THEN** 工具從 `HEAD` 讀取該 repo 的 policy config
