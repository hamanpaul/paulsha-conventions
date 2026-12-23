# verdict-reporting Specification

## Purpose
定義 `policy_check` 結果的語意與可診斷性：未評估不得冒充通過、verdict 必須出現在
log，且結果必須能追溯到被測 revision 與實際使用的 PR context。
## Requirements
### Requirement: 缺少必要 context 時不得回報通過
規則缺少必要的 PR context 或 diff 時 MUST 回報 `skip` 並說明缺少什麼、未評估，
MUST NOT 回報 `pass`。報告 MUST 將這類結果計入 `skip (not evaluated)`，與豁免 label
造成的 `skip (exempt)` 分開。已知但為空的值（例如空白 PR 內文）SHALL 照常評估。

#### Scenario: 裸跑
- **WHEN** 執行 `python3 -m policy_check --repo .` 且沒有 provider event 或 PR 參數
- **THEN** R-09、R-10、R-11、R-12、R-17、R-18 回報 skip（not evaluated），不計入 pass

#### Scenario: PR 內文為空
- **WHEN** GitHub event 的 `pull_request.body` 為 null
- **THEN** 內文視為空字串，R-11 與 R-17 照常評估

#### Scenario: 有 PR context 但 diff 算不出來
- **WHEN** PR base 已知，但 checkout 缺少計算 diff 所需的 commit
- **THEN** R-09 與 R-18 回報 WARN 並說明未評估，不當成「沒有變動」

### Requirement: verdict 必須出現在 log
完整報告 MUST 印到 stdout；存在 `GITHUB_STEP_SUMMARY` 時 SHALL 另外寫入同一份內容。
在 GitHub Actions 中，每條 FAIL MUST 產生一則含 rule id 的 error annotation，且報告
中的外部文字 MUST NOT 被 runner 解讀成 workflow command。

#### Scenario: Actions 中有規則失敗
- **WHEN** `GITHUB_ACTIONS=true` 且 R-10 為 FAIL
- **THEN** job log 含完整報告，並有標題為 `policy-check R-10` 的 error annotation

#### Scenario: 報告含類似指令的文字
- **WHEN** 規則 detail 含以 `::` 開頭的行
- **THEN** 該行只被印出，runner 不執行

### Requirement: 結果必須綁定 revision 與 context 來源
報告抬頭 MUST 列出被測 commit（工作樹有未提交變更時須註明）、PR context 來源，以及
labels 的數量與來源。

#### Scenario: 工作樹不乾淨
- **WHEN** 被測 repo 有未提交變更
- **THEN** 抬頭在 commit SHA 後註明 uncommitted changes

### Requirement: 豁免 label 必須以 PR 當下狀態判定
Reusable workflow SHALL 在執行引擎前讀取 PR 當下的 labels 交給引擎，取代 event 快照；
讀不到、內容不合法或不屬於該 PR 時 MUST 退回快照並在抬頭註明。讀取用的 token MUST
只提供給該 step，且 workflow MUST NOT 因此要求比 `contents: read` 更多的權限。
Caller workflow SHALL 在 `edited`、`labeled` 與 `unlabeled` 時重新評估。

#### Scenario: label 晚於 event 快照補上
- **WHEN** event 快照沒有豁免 label，但 PR 當下已有
- **THEN** 對應規則回報 skip（exempt），抬頭標示 labels 來自即時查詢

#### Scenario: token 無權讀取
- **WHEN** 即時查詢失敗
- **THEN** job 不因此失敗，引擎使用快照，抬頭註明即時查詢不可用
