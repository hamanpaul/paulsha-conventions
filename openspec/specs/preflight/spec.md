# preflight Specification

## Purpose
定義本地 CI-parity preflight 的 PR context、typed repo-owned gates、pinned
engine resolution、offline fail-closed 與整體 verdict 契約。
## Requirements
### Requirement: canonical local preflight CLI
引擎 SHALL 提供 `policy-preflight` 與 `python3 -m policy_check.preflight`
兩個等價入口，支援 `--repo`、`--pr`、`--pr-title`、`--pr-body-file`、
`--pr-labels`、`--base`、`--head`、`--repo-visibility`、`--skip-tests`、
`--policy-only`、`--offline`、`--cache-dir`、`--conventions-version`、
`--conventions-source`、`--fetch-engine` 與 `--project-config`。

#### Scenario: GitHub PR context 由 gh 取得
- **WHEN** 使用者傳入 `--pr <number-or-url>`
- **THEN** preflight 以 `gh pr view` 取得 title、body、labels、base、head 與 head commit，並取得 repository visibility

#### Scenario: checkout 不是該 PR 的內容
- **WHEN** 本地 HEAD 不包含 PR 的 head commit，或 `--pr` 的 URL 屬於其他 repository
- **THEN** preflight 回傳 exit 2 並說明原因；前者列出兩個 SHA

#### Scenario: PR mode 不混用手動 authority
- **WHEN** `--pr` 與任一手動 PR context 參數同時出現
- **THEN** preflight 回傳 exit 2，不猜測 precedence

#### Scenario: offline 與 PR lookup 互斥
- **WHEN** `--offline` 與 `--pr` 同時出現
- **THEN** argument parser 回傳 exit 2，且不呼叫 `gh`

#### Scenario: 手動模式要求完整文字 context
- **WHEN** 未提供 `--pr`，且缺少 `--pr-title` 或 `--pr-body-file`
- **THEN** preflight 回傳 exit 2，且不得輸出 `PREFLIGHT PASS`

#### Scenario: labels 可明確為空
- **WHEN** 手動模式傳入空的 `--pr-labels`
- **THEN** effective labels 為空陣列，不視為 context 缺失

#### Scenario: base 與 head 安全推導
- **WHEN** 手動模式未提供 base 或 head
- **THEN** preflight 只從本地 git symbolic refs 推導；無法安全推導時 exit 2

#### Scenario: checkout 與 PR context 一致
- **WHEN** effective head 不等於目前 checkout branch，或 `origin/<base>` 不存在／無法建立 merge base
- **THEN** preflight 回傳 exit 2，不以空 changed-files context 繼續

### Requirement: repo-owned preflight steps 必須 typed 且可驗證
`.paul-project.yml` SHALL 支援 optional `preflight.steps`。每一步 MUST 是
mapping，包含唯一非空 `name`、`kind: validation|tests` 與非空
`argv: list[str]`；optional `cwd` 與 `when_path_exists` MUST 為不可逃出 repo
的相對路徑；optional `timeout_seconds` MUST 為正整數，未設時使用有界預設。
已知欄位型別錯誤 MUST 由 R-08 FAIL；未知 subkey SHALL 保持 lenient。

#### Scenario: argv 不經 shell
- **WHEN** preflight 執行 repo-owned step
- **THEN** 它以 typed argv 直接 spawn subprocess，MUST NOT 使用 shell string

#### Scenario: 路徑逃逸被拒絕
- **WHEN** `cwd` 或 `when_path_exists` 為 absolute path、含 `..`，或 symlink resolve 到 repo 外
- **THEN** config/runtime validation 拒絕該 step

#### Scenario: skip-tests 只跳測試
- **WHEN** 使用者傳入 `--skip-tests`
- **THEN** `kind: tests` 回報 SKIP，`kind: validation` 仍執行

#### Scenario: policy-only 跳過所有 repo-owned steps
- **WHEN** 使用者傳入 `--policy-only`
- **THEN** 所有 repo-owned steps 回報 SKIP，但 engine resolution 與 policy gate 仍執行

#### Scenario: when-path 不存在時跳過
- **WHEN** step 宣告的 `when_path_exists` 在 repo 內不存在
- **THEN** 該 step 回報 SKIP 而非 FAIL

### Requirement: policy gate 必須使用已驗證的 engine identity
preflight MUST 先解析 engine authority，再以該 engine 的獨立 subprocess 執行
policy gate，並傳入完整 title、body、labels、base、head 與 visibility context。

對 engine repo self-dogfood，MUST 核對 checkout 的 `VERSION` 與
`.paul-project.yml.policy_version`。對 `conventions_engine.mode: pip`，
MUST 核對 installed distribution version。對 workflow/source mode，MUST 從
`.github/workflows/policy-check.yml` 取得 remote reusable workflow 的完整 SHA 與
`policy_engine_ref`，兩者 MUST 相同，且 configured engine repo MUST 一致。
workflow pin 指向執行中 distribution 以外的 repository 時 MUST FAIL，不得 fetch。

以 source checkout 執行引擎時（self、skill 或 cache），該 subprocess 看到的
`policy-check` distribution metadata MUST 等於該 checkout 已驗證的 `VERSION`，不得是
直譯器內另行安裝的版本，且 MUST NOT 洩漏到引擎為目標 repo 執行的命令。

#### Scenario: workflow dual pin 不一致
- **WHEN** reusable workflow `uses` SHA 與 `policy_engine_ref` 不一致
- **THEN** engine gate FAIL，且不得 fallback 到 default branch 或其他版本

#### Scenario: installed version skew
- **WHEN** pip mode 的 installed `policy-check` version 與 policy_version 不同
- **THEN** engine gate FAIL

#### Scenario: 直譯器另裝了不同版本的 policy-check
- **WHEN** workflow pin 的 cached engine 版本等於 repo 的 `policy_version`，而直譯器
  安裝的 `policy-check` 是另一版本
- **THEN** cached engine 的啟動版本閘以其 checkout 版本判定並通過

#### Scenario: workflow pin 指向其他 repository
- **WHEN** `policy-check.yml` pin 的 engine repo 不是執行中的 distribution
- **THEN** engine gate FAIL，且不執行任何可連網命令

#### Scenario: self-dogfood version skew
- **WHEN** engine repo checkout 的 `VERSION` 與 project config 不同
- **THEN** engine gate FAIL

### Requirement: exact-SHA cache 與 offline resolution 必須 fail-closed
source cache MUST 以 `engine repo + full SHA` 為 immutable key，並包含帶 digest
的 manifest。Cache hit MUST 驗證 manifest identity/digest、checkout HEAD、tree
與 clean worktree（包含 ignored/untracked artifact）。Online 缺 cache時 MAY
fetch exact SHA；MUST NOT fallback。

以 editable 或本機目錄安裝的 `policy-check`（PEP 610 `direct_url.json` 含 `dir_info`）
MUST NOT 視為已安裝的 release，不得滿足 `--conventions-version`、`--fetch-engine` 或
offline fallback。`conventions_engine.mode: pip` SHALL 接受它，且 artifact MUST 標示該
安裝方式。

`--offline` MUST 禁止 `gh`、`git fetch`、`git clone` 或其他 network resolver；
只接受 matching installed release、self engine，或驗證通過的 exact-SHA
cache。缺 artifact 時 MUST 明示 repo/SHA/version 並 exit 1。

`--fetch-engine` SHALL 只在所選版本未安裝時，把來源 remote 的 tag `vX.Y.Z` 解析為
full SHA，再以同一 exact-SHA cache 契約取得 checkout。此路徑的 key MUST 另含 host，
checkout 的 `VERSION` MUST 等於 X.Y.Z；版本與 SHA 的對應 MUST 留存供 offline 使用，
之後 tag 解析出不同 SHA 時 MUST FAIL。與 `--offline` 併用時 MUST 只使用既有 cache。
未給此選項時，除 repo 自己的 workflow 所 pin 的 full SHA 外，MUST NOT 為取得未安裝的
版本而連網。

使用者指定版本或傳入 `--fetch-engine` 時，resolver SHALL 依序採用已安裝的該版本、
workflow pin 的 full SHA（僅限直接執行 `policy-preflight`，且其 checkout 的 `VERSION`
等於所求版本；skill 與 launcher 不採用）、上述 tag checkout；workflow pin 無法解析或版本不符 MUST NOT 阻擋其餘途徑。多個程序同時建立同一
cache artifact 時，未搶先者 MUST 驗證並使用已存在的 artifact，不得因此失敗。

#### Scenario: verified cache offline 通過
- **WHEN** offline cache 的 manifest digest、repo、SHA、tree、HEAD 與 clean status 全部一致
- **THEN** resolver 使用該 cache，且不執行 network-capable command

#### Scenario: dirty 或遭竄改的 cache 被拒絕
- **WHEN** cache checkout dirty，或 manifest digest/HEAD/tree 任一不一致
- **THEN** resolver 不將它視為 cache hit

#### Scenario: offline artifact 缺失
- **WHEN** offline 模式沒有 matching installed release 或 verified cache
- **THEN** engine gate FAIL（exit 1），訊息列出缺少的 repo、SHA 與 version

#### Scenario: online 只 fetch exact SHA
- **WHEN** online mode 需要建立 cache
- **THEN** resolver 只 fetch requested full SHA 並 detached checkout 該 SHA，不 checkout default branch

#### Scenario: 明確授權後取得未安裝的版本
- **WHEN** 所選版本未安裝且傳入 `--fetch-engine`
- **THEN** resolver 使用該 tag 對應 SHA 的已驗證 checkout，並記錄版本與 SHA

#### Scenario: offline 重用先前取得的版本
- **WHEN** `--fetch-engine --offline` 且該版本先前已取得
- **THEN** resolver 使用該 cache，且不執行 network-capable command

#### Scenario: offline 且從未取得
- **WHEN** `--fetch-engine --offline` 但該來源與版本沒有 cache
- **THEN** engine gate FAIL（exit 1），訊息指出來源與版本，且不執行 network-capable command

#### Scenario: 所求版本等於 pin，但 workflow pin 無法使用
- **WHEN** `policy-check.yml` 以 tag pin 引擎，或其 SHA 的 `VERSION` 不等於
  `policy_version`，且使用者傳入 `--fetch-engine`
- **THEN** resolver 使用已安裝的該版本，或該版本 tag 的已驗證 checkout

#### Scenario: 直譯器裝的是 editable checkout
- **WHEN** 所求版本 X 只有一份 metadata 為 X 的 editable `policy-check`
- **THEN** 未給 `--fetch-engine` 時 engine gate FAIL 並說明該安裝不是 release；給了則
  使用 tag `vX` 的已驗證 checkout

#### Scenario: 所求版本已安裝
- **WHEN** 使用者傳入 `--conventions-version`，該版本已安裝，且 workflow 以 SHA pin 引擎
- **THEN** resolver 使用已安裝的 release，且不執行 network-capable command

#### Scenario: 同時首次取得同一版本
- **WHEN** 多個程序以 `--fetch-engine` 同時取得尚未快取的同一版本
- **THEN** 每個程序都使用同一份通過驗證的 cache

#### Scenario: release tag 已移動
- **WHEN** remote 的 tag 解析結果與先前記錄的 SHA 不同
- **THEN** engine gate FAIL，不使用新舊任一 commit

#### Scenario: 相同 repository path 位於不同 host
- **WHEN** 兩個 host 上有相同的 owner/repo 與版本號
- **THEN** 兩者使用不同的 cache，互不命中

### Requirement: 引擎版本與來源可由 repo 外部明確指定
preflight SHALL 以下列順序決定版本：`--conventions-version`、manifest 的
`policy_version`、報錯；MUST NOT 以 active release 作為預設。明確指定的版本只作用於
該次執行，MUST NOT 寫入目標 repo 或全域狀態；與 pin 不同時 MUST 在 selection 行
同時列出兩者。引擎的啟動版本閘在此情況下 MUST 只接受實際執行的引擎正是所指定的
版本。早於 1.0.20 的引擎 MUST NOT 用於 override 或沒有 manifest 的 repo，並 MUST
以明確訊息說明；作為 repo 自己的 pin 時 SHALL 維持可用。

來源 SHALL 由目標 repo 的 `conventions_engine.repo`、workflow 對
`reusable-policy-check.yml` 的 `uses:`，以及 GitLab 頂層 `include` 的 `project`、
`component` 或 `remote`（含多層 group）識別。Include MUST 只在專案名為
`paulsha-conventions`、`arc-conventions` 或與執行中、已安裝的 distribution 同名時視為
引擎來源；其他專案、註解與 block scalar 內的文字 MUST NOT 影響選擇。Repository path
的比對 MUST 不分大小寫；`component` 或 `remote` 寫明 host 時，host 也 MUST 相符。
逐行讀取看不到的引用（anchor、merge key、折行）MUST 由引擎以 YAML parser 補讀並適用
相同規則。

沒有宣告時 SHALL 使用執行中 distribution 並註明。兩個以上不同來源，或引用含 CI 變數
而無法判定時，未指定 `--conventions-source` MUST 報錯並列出證據，不得擇一；指定值為
宣告的來源之一時 SHALL 採用它，不在宣告之中時 MUST 報錯。目標 repo 宣告執行中
distribution 以外的來源時，宣告本身 MUST NOT 觸發 fetch 或執行該來源的程式碼。以
`owner/repo` 指定的未安裝來源缺少 host，MUST 報錯並要求 https URL，不得沿用執行中
distribution 的 host。

#### Scenario: 明確版本與 pin 不同
- **WHEN** repo pin 為 Y，使用者傳入 `--conventions-version X`
- **THEN** 該次以 X 執行，repo 與 active release 不變，下一次不帶選項的執行仍使用 Y

#### Scenario: 沒有 pin 也沒有指定版本
- **WHEN** repo 沒有 manifest，且未傳入 `--conventions-version` 或 `--project-config`
- **THEN** preflight 非零結束，訊息列出已安裝版本並指示使用 `--conventions-version`

#### Scenario: 來源宣告互相衝突
- **WHEN** 目標 repo 的 workflow 與 GitLab include 指向不同來源
- **THEN** preflight 報錯並列出每個來源的檔案與行號；以 `--conventions-source` 指定
  其中之一時照該來源執行

#### Scenario: 無關的 conventions 專案
- **WHEN** GitLab include 引用 `devops/coding-conventions`，或 `run: |` 內的文字含
  `uses: x/y/.github/workflows/reusable-policy-check.yml@v1`
- **THEN** 來源選擇不受影響

#### Scenario: include 指向另一 host 的相同路徑
- **WHEN** include 為 `component: <另一 host>/<路徑>/arc-conventions/gate@X`，而已安裝的
  distribution 只有 host 不同
- **THEN** preflight 報錯並列出宣告的 URL，不以已安裝的 distribution 判定

#### Scenario: include 路徑含 CI 變數
- **WHEN** include 為 `project: $GROUP/arc-conventions` 且未指定來源
- **THEN** preflight 報錯並要求 `--conventions-source`，不宣稱 repo 沒有宣告來源

#### Scenario: 只有宣告、未安裝的來源
- **WHEN** 目標 repo 宣告未安裝的來源，且使用者只傳入 `--fetch-engine`
- **THEN** preflight 失敗並說明前置條件，且不執行 network-capable command

#### Scenario: 較舊的引擎被要求 override
- **WHEN** 指定版本早於 1.0.20 且不等於 repo 的 pin
- **THEN** preflight 在執行任何 gate 前以該限制報錯

### Requirement: 未導入 conventions 的 repo 可由外部檢查
preflight SHALL 能在不於目標 repo 寫入任何檔案的前提下檢查沒有 manifest 的 repo，
設定來自內建最小設定（`flat` profile），或 `--project-config` 指定、schema 與
`.project-policy.yml` 相同的外部檔案；外部檔案的 `policy_version` 視同 pin。設定
MUST 以明確的 CLI 選項傳給 policy engine。只檢查導入產物的 R-08、R-13、R-14 MUST
回報 not evaluated，MUST NOT 回報 pass；其餘規則 SHALL 照常判定。沒有 manifest 的
目標 MUST 為 git repo 根目錄；為子目錄時 MUST 報錯並指出根目錄，不得視為未導入。
`--project-config` 為空值，或 repo 已有 manifest 時 MUST 報錯。直接執行
`policy_check --repo` 而 repo 沒有 manifest 時 SHALL 維持 configuration error。

#### Scenario: 內建最小設定
- **WHEN** repo 沒有 manifest，使用者傳入 `--conventions-version X --policy-only`
- **THEN** policy gate 以 X 執行，輸出列出 R-08、R-13、R-14 not evaluated，repo 內容不變

#### Scenario: 在已導入 repo 的子目錄執行
- **WHEN** `--repo` 指向沒有自己 manifest 的子目錄，無論是否指定版本
- **THEN** preflight 非零結束並指出 repo 根目錄，不執行任何 gate

#### Scenario: 外部設定宣告 steps
- **WHEN** `--project-config` 的檔案宣告 `preflight.steps`
- **THEN** 這些 step 以目標 repo 為 cwd root 執行

#### Scenario: 未宣告 steps 的完整執行
- **WHEN** repo 沒有 manifest，且未使用 `--policy-only`、也沒有任何 step
- **THEN** preflight exit 2，並指出 `--policy-only` 與 `--project-config`

### Requirement: preflight verdict 與輸出不得誤導或洩密
每個 selected gate SHALL 輸出 `PASS|FAIL|SKIP`、duration（執行 gate）與 effective
engine identity；輸出 MUST NOT 包含 token、完整 GitHub metadata、matched secret
或 repo-owned command 的原始 stdout/stderr。各 gate 之前 MUST 印出恰好一行
selection，包含來源、精確版本、artifact 種類與兩者的選擇依據，且不含 credential；
並 MUST 印出恰好一行 revision，包含 HEAD 的完整 SHA，worktree 有未 commit 的變更時
MUST 說明這些變更在規則讀取的檔案中、但不在 PR diff 內，應 commit 後重跑。
只有 engine、policy 與所有 selected repo-owned steps 全部通過時，最後一行才 SHALL
為 `PREFLIGHT PASS`；以不同於 pin 的版本通過時 MUST 為
`PREFLIGHT PASS (override: X; repo pins Y)`；pin 來自 `--project-config` 時 `repo pins`
改為 `project config pins`。

#### Scenario: 任一 gate failure
- **WHEN** policy、validation 或 tests 任一 selected gate 非零或 timeout
- **THEN** 最終 exit 1、輸出 `PREFLIGHT FAIL`，且不得輸出 `PREFLIGHT PASS`

#### Scenario: config 或 context error
- **WHEN** CLI/context/config contract 不合法
- **THEN** preflight exit 2

#### Scenario: 全部 selected gates 通過
- **WHEN** engine、policy 與所有 selected steps 都通過
- **THEN** preflight exit 0，最後一行輸出 `PREFLIGHT PASS`

#### Scenario: override 通過時可辨識
- **WHEN** 指定版本 X 不同於 repo pin Y，且全部 selected gates 通過
- **THEN** 最後一行為 `PREFLIGHT PASS (override: X; repo pins Y)`

#### Scenario: offline 保證邊界明示
- **WHEN** 使用 `--offline`
- **THEN** 輸出明示 offline 只約束 resolver；repo-owned commands 仍由 repo authority 負責

### Requirement: preflight-ci skill authority belongs to paulsha-conventions
The repository MUST contain and deploy the canonical `preflight-ci` agent
skill. The skill wrapper MUST delegate to the adjacent
`policy_check.preflight` implementation and MUST NOT execute a GitHub Actions
workflow, clone/fetch an engine without an explicit `--fetch-engine`, or
duplicate policy/OpenSpec/test orchestration. It judges the repository it runs in
and MUST reject `--repo`, `--engine-source`, and `--installed-manifest` instead of
silently replacing them.

#### Scenario: installed skill resolves one canonical authority
- **WHEN** the user installs `preflight-ci` from a conventions checkout
- **THEN** `~/.agents/skills/preflight-ci` resolves to this repository's skill
  directory and no copy from another skill store is required

#### Scenario: skill execution does not require Actions resolution
- **WHEN** the skill runs against a target repository
- **THEN** it supplies its adjacent verified source engine directly; workflow
  files are read only for the engine source they refer to, and never executed

### Requirement: skill source engine must fail closed
The source checkout supplied by the skill MUST have the canonical repository
origin, a clean worktree, a full HEAD SHA, and a `VERSION` matching the target
repo's `policy_version`. Any mismatch MUST fail the engine gate without
falling back to a workflow/default branch/other installed version, unless the
caller explicitly requests a version, source, or `--fetch-engine`. Then the
checkout SHALL be used only if it is that source and version; otherwise an
installed runtime of that version, then the verified cache, SHALL be used.

#### Scenario: source version skew
- **WHEN** the deployed skill checkout VERSION differs from target policy_version
- **THEN** preflight exits nonzero before running policy or repo-owned steps

#### Scenario: explicitly requested version
- **WHEN** the checkout is version Y and the caller passes
  `--conventions-version X` with X installed as a runtime release
- **THEN** the installed release X runs, and the adjacent checkout does not

### Requirement: full skill mode requires repo-owned gates
When invoked through the canonical skill, full preflight MUST require an
explicit `preflight` declaration in the target manifest, or in the
`--project-config` file for a repository without one. Absence MUST return exit 2
unless the caller explicitly requests `--policy-only`.

#### Scenario: missing target gate declaration
- **WHEN** a target repo has no `preflight` block and the skill runs without
  `--policy-only`
- **THEN** preflight rejects the incomplete local gate instead of printing
  `PREFLIGHT PASS`
