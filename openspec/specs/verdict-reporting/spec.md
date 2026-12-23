# verdict-reporting Specification

## Purpose
定義 `policy_check` 結果的語意與可診斷性：未評估不得冒充通過、verdict 必須出現在
log，且結果必須能追溯到被測 revision 與實際使用的 PR context。
## Requirements
### Requirement: 缺少必要 context 時不得回報通過
規則缺少必要的 PR context 或 diff 時 MUST 回報 `skip` 並說明缺少什麼、未評估，
MUST NOT 回報 `pass`。報告 MUST 將這類結果計入 `skip (not evaluated)`，與豁免 label
造成的 `skip (exempt)` 分開。已知但為空的值（例如空白 PR 內文）SHALL 照常評估。
規則只有一部分需要該 context 時，SHALL 依已評估的部分判定，並 MUST 在報告的
NOT evaluated 行列出 rule id 與未評估的部分；有 PR context 卻缺該部分時 MUST 至少為 WARN。

#### Scenario: 裸跑
- **WHEN** 執行 `python3 -m policy_check --repo .` 且沒有 provider event 或 PR 參數
- **THEN** R-09、R-10、R-11、R-12、R-17、R-18 回報 skip（not evaluated），不計入 pass

#### Scenario: PR 內文為空
- **WHEN** GitHub event 的 `pull_request.body` 為 null
- **THEN** 內文視為空字串，R-11 與 R-17 照常評估

#### Scenario: 有 PR context 但 diff 算不出來
- **WHEN** PR base 已知，但 checkout 缺少計算 diff 所需的 commit
- **THEN** R-09、R-18、R-22 與宣告 `moc.map` 的 R-24 回報 WARN 並說明未評估，不當成
  「沒有變動」，也不改用其他 commit 當 base

#### Scenario: checkout 不是該 PR
- **WHEN** event 的 PR head commit 不在 `HEAD` 的歷史中（例如 `pull_request_target`）
- **THEN** R-09、R-18、R-22 與宣告 `moc.map` 的 R-24 回報 WARN，不以其他 commit 的 diff 判定

#### Scenario: 裸跑時只能評估一部分
- **WHEN** 裸跑且目前檔案沒有命中
- **THEN** R-21 與 R-22 回報 pass，pass 計數註明只有部分評估，NOT evaluated 行列出
  `R-21 (PR commit range)` 與 `R-22 (symbols removed by this change)`

#### Scenario: 裸跑時有懸空引用
- **WHEN** 裸跑且文件或 `moc.map` 有懸空引用
- **THEN** R-22 與 R-24 不稱其為陳年懸空，NOT evaluated 行列出
  `whether dangling references are new`

#### Scenario: PR 內文被 provider 截斷
- **WHEN** GitLab 標示 MR description 已截斷，且可見部分沒有未勾選項目
- **THEN** R-11 回報 WARN 並說明其餘未評估，不回報 pass

### Requirement: 本機關卡可納入未 commit 的變更
`--worktree` SHALL 讓 R-09、R-18 與 R-21 以 `origin/<base>` 與 `HEAD` 的分岔點計算變更集，並納入
未 commit 與未追蹤（但未被 ignore）的檔案；未指定 base 時使用 `origin` 的預設分支，clone 沒有
記錄預設分支時使用 `main`，且抬頭 MUST 註明這是假設。R-09 與 R-18 SHALL 只看工作樹；R-21 另讀
index 版本（見 secret-scan）。工作樹有未 commit 的變更時，R-22 與宣告 `moc.map` 的 R-24 MUST 回報
WARN 並列出這部分未評估。PR 標題、內文與 head 分支 MUST 維持未評估。與 provider 的 PR event
併用時 MUST 報錯。

#### Scenario: 改了 code 尚未 commit
- **WHEN** 工作樹有未 commit 的 code 變更、沒有 changelog fragment，並以 `--worktree` 執行
- **THEN** R-09 回報 FAIL；加入未追蹤的 fragment 後回報 PASS

#### Scenario: 新檔尚未 git add 就含機密
- **WHEN** 未追蹤且未被 ignore 的檔案含 R-21 會命中的內容，並以 `--worktree` 執行
- **THEN** R-21 依判定矩陣回報該檔

#### Scenario: 找不到 base
- **WHEN** repo 沒有 `origin/<base>`
- **THEN** R-09 回報 WARN 並說明未評估，不回報 pass；R-21 仍掃描未 commit 的內容

#### Scenario: 未 commit 的刪除仍被文件引用
- **WHEN** 工作樹刪除某個 symbol 但尚未 commit，文件仍引用它，並以 `--worktree` 執行
- **THEN** R-22 回報 WARN，NOT evaluated 行列出 `R-22 (uncommitted changes)`

### Requirement: 讀到的內容必須屬於受檢 repo
引擎向 git 取得的路徑 MUST 原樣使用，不受 `core.quotePath` 影響，也不去除首尾空白；`--repo` 是 git
repo 的子目錄時，路徑 MUST 相對於它，且只含該目錄下的檔案。含非 UTF-8 位元組的檔名 MUST NOT 使報告
輸出失敗。呼叫者環境中的 `GIT_DIR` 等變數與本機 grafts MUST NOT 使引擎改讀其他 repo 或略過 commit；
`GIT_INDEX_FILE` 屬於受檢 repo 時 MUST 沿用，因為 hook 以它指出即將 commit 的內容。Composite action
MUST NOT 執行受檢 repo 自帶的 `policy_check`。

#### Scenario: 檔名不是 ASCII
- **WHEN** PR 只改動 `src/工具.py` 且沒有 changelog fragment
- **THEN** R-09 回報 FAIL

#### Scenario: 在別的 repo 的 hook 中檢查
- **WHEN** 環境的 `GIT_DIR` 指向另一個 repo，而 `--repo` 指向受檢 repo
- **THEN** 規則與稽核工具只讀受檢 repo

#### Scenario: 受檢 repo 自帶同名套件
- **WHEN** 受檢 repo 根目錄有自己的 `policy_check` 套件，並由 reusable workflow 檢查
- **THEN** 執行的仍是釘選的引擎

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
報告抬頭 MUST 列出被測 commit（規則執行前工作樹有未提交變更時須註明）、PR context 來源，
以及 labels 的數量與來源。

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
