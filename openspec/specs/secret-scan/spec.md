# secret-scan Specification

## Purpose
定義 repo 內容 tier 與機密掃描（R-21）的契約：掃描範圍（現行檔案、PR 範圍內每個 commit
新增的內容、commit 訊息與身分）、依 tier 與 visibility 的判定、標記清單來源與輸出遮蔽，以及把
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
extend-only 設定，且 `public_names` 只能抑制這兩類。文字檔不限 UTF-8：帶 BOM 的 UTF-16
與 Big5、Latin-1 等舊編碼 MUST 一併比對；沒有讀取的 binary 檔 MUST 在訊息中列出數量。
credential 與 marker 的字界 MUST 只看 ASCII 英數字與底線：緊貼中文的 token 與緊貼英數字的中文 marker 同樣命中。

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

#### Scenario: 非 UTF-8 文字檔仍會掃描
- **WHEN** `tier: shareable` repo 有 Big5 或 UTF-16 編碼的文字檔，內含家目錄絕對路徑
- **THEN** R-21 回報 FAIL

#### Scenario: token 緊貼中文
- **WHEN** 檔案內容的 marker 或 credential 前後直接接中文字，沒有空白
- **THEN** R-21 依判定矩陣回報

#### Scenario: 沒有讀取的 binary 不隱藏
- **WHEN** repo 有內容為 binary、但副檔名不在跳過清單的檔案，且沒有其他命中
- **THEN** R-21 回報 PASS，訊息列出未讀取的 binary 檔數量

#### Scenario: 同時命中採最嚴重 verdict
- **WHEN** 同一 repo 同時命中會導致 WARN 與 FAIL 的 detector
- **THEN** R-21 回報 FAIL

#### Scenario: clean repo 通過
- **WHEN** repo 沒有任何 R-21 命中
- **THEN** R-21 回報 PASS；visibility unknown 時訊息仍明示 unknown

### Requirement: 本機關卡必須掃描未 commit 的內容
`--worktree` 時，R-21 MUST 另外掃描未追蹤（但未被 ignore）的檔案、index 內容與工作樹不同的檔案的
index 版本，以及尚未 commit 的新檔名，且不因 base 未知而略過；搬移目錄 MUST NOT 使既有檔名算成新
檔名。index 版本的命中 MUST 以 `index <path>:<line>` 與工作樹版本區分。git 無法提供這些內容時 MUST
至少回報 WARN。

#### Scenario: 改好後忘了重新 git add
- **WHEN** 已 `git add` 的檔案含機密，工作樹版本已改乾淨但未重新 `git add`，並在 pre-commit hook 執行
- **THEN** R-21 回報 `index <path>:<line>`，commit 不成立

#### Scenario: 只 commit 部分檔案
- **WHEN** `git commit <path>` 觸發 pre-commit hook，而機密在另一個已 `git add` 的檔案
- **THEN** R-21 以這次 commit 的 index 判定，不回報該檔的 index 版本

#### Scenario: 新檔名命中
- **WHEN** 未追蹤或已 `git add` 的新檔案，檔名含 marker
- **THEN** R-21 以 `file name` 回報，該名稱以 `***` 遮蔽

### Requirement: PR 範圍內每個 commit 新增的內容必須納入掃描
有 PR context 時，R-21 MUST 在 head tree 之外，另掃描 base 到 PR head 之間每個 commit
新增的檔案內容、新增的檔名與 commit 訊息，並使用與 tree 掃描相同的偵測器、路徑豁免與編碼
判定；allow list 與掃描範圍 MUST 和 tree 掃描一樣相對於 `--repo`，即使它是 git repo 的
子目錄。PR head MUST 優先採用 provider 提供的 head commit；平台為 CI 合成的 merge commit
MUST NOT 被視為 PR 的一部分。base 原本就有的內容，以及 merge commit 從任一 parent 帶入的
內容（含分支已將該檔改名的情形），MUST NOT 當成新增。
命中時訊息 MUST 說明事後刪檔不足以修正，須改寫分支歷史或重建 PR。
merge commit 內嵌的簽章 tag（`mergetag`）的 tagger 與訊息 MUST 視同該 commit 的身分與訊息。

#### Scenario: 新增後又刪除的內容仍失敗
- **WHEN** `tier: shareable` repo 的 PR 某個 commit 新增含家目錄絕對路徑的檔案，後續 commit 又刪除它
- **THEN** R-21 回報 FAIL，detail 指出新增它的 commit，且訊息說明須改寫分支歷史

#### Scenario: 只移除既有內容的清理 PR 通過
- **WHEN** PR 只刪除 base 原本就有的命中內容
- **THEN** R-21 不因該內容回報命中

#### Scenario: 併入 base 分支不重複回報
- **WHEN** PR 分支以 merge commit 併入 base 分支，而命中內容來自 base 分支
- **THEN** R-21 不將該內容視為 PR 新增

#### Scenario: 分支改過檔名後併入 base 分支
- **WHEN** PR 分支已將某檔改名，之後併入在舊檔名帶入命中行的 base 分支
- **THEN** R-21 不將該命中行視為 PR 新增

#### Scenario: 新檔名或 commit 訊息命中
- **WHEN** PR 範圍內某個 commit 新增檔名含 marker 的檔案，或訊息含家目錄絕對路徑
- **THEN** R-21 依判定矩陣回報，detail 以 `file name` 或 `message:line` 指出位置

#### Scenario: 子目錄 repo 沿用自己的 allow list
- **WHEN** `--repo` 指向 git repo 的子目錄，且 PR 只在該目錄 allow list 內的路徑或其他子目錄新增命中內容
- **THEN** R-21 不回報命中

#### Scenario: merge commit 自行加入的內容會被回報
- **WHEN** merge commit 的結果含有任何 parent 都沒有的命中行
- **THEN** R-21 將它視為該 merge commit 新增的內容

#### Scenario: 合併簽章 tag
- **WHEN** PR 合併一個簽章 tag，tagger email 含 marker，且該 tag 之後被刪除
- **THEN** R-21 回報該 merge commit 的 `mergetag tagger identity`

### Requirement: PR 範圍的 commit 身分必須比對機密標記
有 PR context 時，R-21 MUST 以同一份 effective markers 比對範圍內每個 commit 原始物件的
author 與 committer 姓名與 email，命中歸類為 `identity`；commit 訊息裡 `Signed-off-by:`、
`Co-authored-by:` 等署名行的 marker 命中亦為 `identity`，其他行仍為 `marker`。身分與 commit 訊息的比對 MUST
將底線視為字界，以涵蓋 `user_company` 形式的帳號。mailmap MUST NOT 影響判定，且 MUST NOT
為此新增另一份身分設定。

#### Scenario: shareable repo 的雇主身分失敗
- **WHEN** `tier: shareable` repo 的 PR 範圍內任一 commit 的 author 或 committer 姓名或 email 命中 marker
- **THEN** R-21 回報 FAIL，detail 只列短 commit SHA 與角色

#### Scenario: 私有的非 shareable repo 不回報身分
- **WHEN** 非 shareable 且 visibility 為 `private` 或 `internal` 的 repo 有相同的 commit 身分，或 commit 訊息的署名含 marker
- **THEN** R-21 不回報該命中

#### Scenario: 私有 repo 的一般訊息仍回報 marker
- **WHEN** 同一類 repo 的 commit 訊息在署名行以外含 marker
- **THEN** R-21 依判定矩陣回報 WARN

### Requirement: 未掃描的 commit 範圍不得回報為通過
R-21 在有 PR context 但 commit 範圍不完整時 MUST 至少回報 WARN 並說明原因，包括 base 或
head 不在本機，或 shallow clone 截斷 PR 或 base 的歷史，以致無法確定哪些 commit 屬於
這個 PR。provider 指定的 base 或 head commit 不在本機時 MUST NOT 改掃其他 revision；provider 沒有
給 head commit，而指名的 head 分支有 commit 不在 `HEAD` 中時同樣未評估。
沒有 PR context 時 tree 掃描 MUST 照常執行，
且訊息 MUST 說明 commit 範圍未評估。

#### Scenario: shallow clone 不當成通過
- **WHEN** CI 以 shallow clone 執行，PR 範圍的歷史被截斷，且 tree 沒有命中
- **THEN** R-21 回報 WARN，並指出需要完整歷史

#### Scenario: base 被截斷時不把舊歷史算進 PR
- **WHEN** 完整 checkout 之後以 `git fetch --depth=1` 取得 base，使 base 的歷史不在本機
- **THEN** R-21 回報 WARN，不將 base 的舊 commit 回報為 PR 命中

#### Scenario: 截斷處早於整個 PR 範圍仍會掃描
- **WHEN** shallow clone 的截斷處早於 PR 範圍內所有 commit
- **THEN** R-21 照常掃描該範圍

#### Scenario: checkout 不是指名的 head 分支
- **WHEN** 以 `--pr-head-ref` 指名某分支，但目前 checkout 的是不含它的另一個分支
- **THEN** R-21 回報 WARN，不以 `HEAD` 的範圍回報通過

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
MUST NOT 輸出 matched value、email、原始 line 或 token 片段。檔名本身含命中內容時，
該部分 MUST 以 `***` 取代。

#### Scenario: credential 命中只輸出位置與類別
- **WHEN** tracked 檔含測試 credential 且 R-21 命中
- **THEN** detail 包含 repo-relative `path:line credential`，但不含 credential 內容

#### Scenario: marker 命中不輸出 marker 字串
- **WHEN** tracked 檔含 confidential marker 且 R-21 命中
- **THEN** detail 僅標示 `marker` 類別，不輸出 matched marker 或原始行

#### Scenario: 路徑含命中內容時遮蔽
- **WHEN** 命中檔案的路徑本身含 marker 或家目錄絕對路徑
- **THEN** detail 的路徑以 `***` 取代該部分，行號與 detector 類別不變

#### Scenario: identity 命中不輸出 email
- **WHEN** PR 範圍內 commit 的 author email 命中 marker
- **THEN** detail 僅列短 commit SHA、角色與 `identity`，不輸出 email 或姓名

### Requirement: 公開前稽核工具必須逐面回報涵蓋範圍
引擎 SHALL 提供唯讀的 `python3 -m policy_check.publish_audit`，供 repo 從 private 改為
public 之前執行。它 MUST 使用與 R-21 相同的偵測器、標記與 allow list，MUST NOT 是
R-xx gate 規則，也 MUST NOT 輸出命中內容。本機部分 MUST 涵蓋所有 ref 可達的檔案歷史、
commit 與 annotated tag 的身分和訊息，且 MUST 讀取 allow list 以外的所有檔案，包括 R-21
不讀的 binary、`.venv` 與 `node_modules`；指定 GitHub repo 時 MUST 透過 REST API 另外涵蓋
遠端 ref、issue／PR 內文與留言、review、release notes 與有明確上限的 Actions 日誌。
每個範圍 MUST 標示 scanned、partially scanned 或 NOT scanned 及原因。工具一律不讀的部分 MUST
每次明列，包括編輯紀錄、PR head 分支名稱、label 與 milestone、Actions run 的分支／標題／job 名稱、
Git LFS 物件與 submodule 內容；它們不影響 exit code。

#### Scenario: 完整且無命中
- **WHEN** 要求的範圍都已掃完且沒有命中
- **THEN** exit code 為 0

#### Scenario: 有命中
- **WHEN** 任一 ref 的歷史、commit 身分或 GitHub 文字命中
- **THEN** exit code 為 1，輸出只含位置與 detector 類別

#### Scenario: 涵蓋不完整不當成乾淨
- **WHEN** 沒有命中，但 clone 為 shallow、遠端 ref 不在本機、API 拒絕存取，或 Actions run 超過上限
- **THEN** exit code 為 2，並在涵蓋表指出未掃的部分

#### Scenario: 單一來源損壞不中止稽核
- **WHEN** 某個 Actions 日誌壓縮檔損壞，無法完整讀取
- **THEN** 工具保留其他結果與已讀出的命中，並將該日誌列為未讀取的缺口

#### Scenario: 只接受整個 repo
- **WHEN** `--repo` 指向 git repo 的子目錄
- **THEN** exit code 為 2，因為公開的是整個 repo

#### Scenario: mirror clone 使用 repo 自己的設定
- **WHEN** 對 bare mirror clone 執行且未指定 `--config`
- **THEN** 工具從 `HEAD` 讀取該 repo 的 policy config
