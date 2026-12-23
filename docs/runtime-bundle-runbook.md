# Runtime bundle runbook

本文件描述 #48 交付的 production runtime unit。它回答「如何 build、驗證、
安裝、精確選版與回滾」；公司 artifact registry、上傳權限、retention、audit
與 canary owner 仍由 #39 決策。

## Artifact contract

正式 bundle 只能由 canonical origin 的 clean annotated tag 建立。builder
交叉驗證 `VERSION`、tag、HEAD、wheel metadata 與 release manifest，下載
wheel-only Python dependency closure，產生 deterministic `tar.gz` 與外部
archive SHA-256。

解包後版型：

```text
paulsha-conventions-vX.Y.Z/
├── wheels/
├── skills/preflight-ci/
├── runtime/runtime_manager.py
├── runtime/runtime_verifier.py
├── install.sh
├── manifest.json
└── SHA256SUMS
```

`SHA256SUMS` 是封閉檔案集合：缺檔、多檔、duplicate name、dot segment、
traversal、symlink 或任何 payload hash 不一致都 fail-closed。`manifest.json` <!-- doc-drift-ignore -->
再交叉驗證 policy/package/skill/tag/commit/wheel/skill/runtime identity。
發行來源真實性由外部 archive digest 與 #39 未來選定的 artifact authority
承擔；checksum 不等於 registry authentication。

上述 legacy alias 與 bundle root 的 `install.sh`、`manifest.json`、`state.json` <!-- doc-drift-ignore -->
是相容／artifact contract 名稱，不是 source repo root 檔案；同一行使用既有
`doc-drift-ignore` marker 做局部列管，不涵蓋其他任意懸空路徑。

## Build and verify

輸出目錄應位於 source repo 外，且不得預先存在同名 archive：

```bash
policy-runtime-bundle build \
  --repo /path/paulsha-conventions \
  --tag vX.Y.Z \
  --output-dir /path/release-output
```

發行建置環境需提供 Python 3.11+、`build` 與 pip。安裝主機另需 `git`、
GNU `sha256sum` 與支援 JSON output 的 `universal-ctags`；installer 會依
manifest prerequisites 在 staging 前驗證命令存在且可用。Python dependency 版本由
`policy_check/runtime_bundle/constraints.txt` 鎖定；builder 會先檢查每個
`[project].dependencies` 都有一筆 exact `name==version` constraint，下載後再要求
完整 resolved dependency wheel closure 的每一個 distribution/version 都命中該
constraint，未鎖的 transitive wheel 直接 fail-closed。接著正規化 archive
mode/mtime/owner/order，並把 build interpreter、ABI 與 platform 寫入 manifest。
constraint 檔也會包含在 wheel package data，避免 source/wheel 交付內容漂移。

在任何 Python 3.11+ 主機以外部 digest 驗證 archive 與 member，再原子解包：

```bash
policy-runtime-bundle extract \
  --archive /path/paulsha-conventions-vX.Y.Z.tar.gz \
  --sha256 <published-archive-sha256> \
  --output-dir /safe/staging
```

`extract` 拒絕 digest mismatch、duplicate/traversal/dot-segment member、
symlink/hardlink/device、多重 root 與已存在 destination；解包後再次執行完整
bundle payload 驗證。已安全解包的目錄仍可另跑
`policy-runtime-bundle verify --bundle <dir>`。

## Install and state

`install.sh` 先以 `sha256sum --check --strict` 驗證所有 payload，再確認
Python 3.11+ 與 `venv/ensurepip` 可用，之後才執行 <!-- doc-drift-ignore -->
bundle 內 stdlib manager。Debian/Ubuntu 若顯示 `python3-venv` 診斷，先由系統
管理者安裝與該 Python minor version 相符的 venv 套件；manager 也會在建立
staging 前重做相同能力檢查。manager 與 source engine 共用同一份 stdlib
verifier；manager 在同一 runtime root 建 staging venv，使用 isolated Python 加
`pip --no-index --find-links` 離線安裝，隨即移除只供 bootstrap 的
pip/setuptools。接著由尚未執行 selected venv site-packages 的 stdlib manager
驗證每個 wheel RECORD payload，並拒絕 `.pth`、site/user customization 與同名
module shadow；通過後才於暫存 HOME 與獨立 git fixture 執行完整
`PREFLIGHT PASS`。成功後才 rename 成 immutable release。

### Caught failure transaction guarantee

activation 會把 `state.json`、`current`、兩個 stable launcher 與 managed skill
link 視為單一 in-process transaction；任一可捕捉的 step failure 都回復先前
snapshot，並清除已完成或已中止的 activation journal。<!-- doc-drift-ignore -->

### Power-loss recovery guarantee

上述五個切換步驟由 append-only、逐筆 fsync 的 hash-chain journal 記錄，並以
獨立 atomic digest anchor 驗證 journal 完整性。`SIGKILL`、主機斷電或
filesystem/kernel 在多個 `os.replace` 之間終止後，下一次 `install`、`activate`、
`rollback`、`uninstall` 或明確的 `recover` 會依 journal 還原完整舊世代；
成功提交的世代則保留。恢復完成後 journal 會歸檔清除。新舊 immutable release
都保留，stable launcher 的 manifest/manager digest anchor 與所有既有
installed wheel、venv、`pyvenv.cfg`、bundle payload 重驗仍維持 fail-closed。
<!-- doc-drift-ignore -->
若 host 的 Python major/minor、implementation、ABI 或 platform 不等於 manifest 的
`runtime_compatibility`，會在建立 staging 前 fail-closed；這避免把建置主機的
ABI/platform-specific wheel closure 誤當成任意 Python 3.11+ 通用 bundle。

預設版型：

```text
~/.local/share/<distribution_name>/
├── releases/<version>/
│   ├── artifact/
│   ├── venv/
│   └── VERIFIED
├── current -> releases/<active-version>
├── bin/policy-preflight
├── bin/policy-runtime-bundle
├── state.json
├── activation.journal
└── activation.journal.anchor
```

預設 root 為 `~/.local/share/<distribution_name>`（upstream 即
`~/.local/share/paulsha-conventions`）。可用 `--root <PATH>`、`XDG_DATA_HOME` 或
`PSC_CONVENTIONS_ROOT` 調整 root，
並可用 `--skill-target <PATH>` 指定受管 skill symlink。部署後的 skill 先從
自身解析後的 `current/artifact/skills/preflight-ci` 實體位置反推 runtime
root，再退回環境變數與預設值，因此 custom `--root` 不要求永久 export。
安裝器不覆寫實體 skill directory，也不接管指向 runtime root 外的既有 symlink。

既有 source checkout 安裝通常會留下實體目錄或指向 repo 的 symlink；首次切換
到 runtime bundle 前必須由操作者明確備份，不可讓 installer 自動接管：

```bash
skill_target="$HOME/.agents/skills/preflight-ci"
skill_backup="$HOME/.agents/skills/preflight-ci.pre-runtime-bundle"
test ! -e "$skill_backup" && test ! -L "$skill_backup"
mv "$skill_target" "$skill_backup"
./install.sh
```

若安裝失敗，在確認 `$skill_target` 仍不存在後用
`mv "$skill_backup" "$skill_target"` 還原。安裝成功並完成 smoke 後才可保留或
人工移除 backup；不要以覆寫、遞迴刪除或自動 adopt 取代這個可逆步驟。

反向從 bundle-managed skill 切回 source checkout 時，普通 `--replace` 會拒絕
覆寫受管 symlink。先確認目前不需切換到另一個 VERIFIED bundle release（需要時
用 `policy-runtime-bundle rollback --version X.Y.Z`），再由 source checkout
明確執行：

```bash
scripts/install-preflight-skill.sh --replace-managed-runtime
```

這只改變 agent skill discovery；不會偽造 `state.json`、移除 active release <!-- doc-drift-ignore -->
或刪除 runtime root。非 active 舊版本仍須用受管 `uninstall --version X.Y.Z`
移除；若要恢復 bundle discovery，重新執行已驗證 bundle 的 install/activate
流程，不要手動改 `current` 或 `state.json`。 <!-- doc-drift-ignore -->

## Exact selection

stable launcher 以自身實體位置決定 runtime root，不接受 ambient
`PSC_CONVENTIONS_ROOT` 改寫既有 launcher 的 ownership；deployed skill 會把其已
定案 root 傳給 launcher。兩者與 source wrapper 都以 Python isolated mode 執行，
不消費 ambient `PYTHONPATH`/`PYTHONHOME`。selector 在啟動 selected venv 前先由
active stdlib manager 重做 installed wheel attestation，避免竄改的第三方 module
在驗證前被 import。兩個 stable launcher 亦內嵌 activation 時的 active manifest
SHA-256 anchor，先由 isolated host Python核對 manifest，再用其中的 runtime hash
核對 manager，通過前不執行 current manager。selector 以下列優先序決定版本：
命令列 `--conventions-version`、目標 repo 的 `.project-policy.yml`（legacy alias
相容）`policy_version`，兩者皆無則報錯並列出已安裝版本。選定後要求 `releases/<version>/VERIFIED`、artifact checksum、
manifest、venv interpreter/`pyvenv.cfg` activation hash、<!-- doc-drift-ignore --> 每個 installed wheel 的
distribution version/RECORD payload 全部相符。
`current` 僅供 agent skill discoverability，
不是 engine version fallback。目標版本未安裝時應安裝該精確 release，不應切換
到最新版或較舊版。bootstrap launcher 本身由 active release 提供，但它只負責
載入共用 verifier 與 selector；真正執行的 engine/skill/manifest identity 仍由
上述 exact version 決定。安裝較舊的 bundle 會連帶啟用它，而 1.0.20 之前的
launcher 不認得本節的選項；selector 列出的安裝指令因此以
`policy-runtime-bundle activate --version` 切回原本的 active release，自行安裝時
也應如此。這不影響各 repo 依 pin 選到的版本。

### 選擇輸出

每次執行在各 gate 之前印一行 `selection:`，含來源、精確版本、artifact 種類
（`installed-bundle`／`source-checkout`／`cache@<sha>`／`pip`）與來源、版本各自的
選擇依據。以 editable 或本機目錄安裝的 `policy-check` 不是 release：只有 repo 宣告
`conventions_engine.mode: pip` 時才使用，並標示為
`pip policy-check==X (editable install, not a release)`；`--conventions-version`、
`--fetch-engine` 與 offline fallback 都不採用。版本號相同但來源不同的 artifact 以此行的
來源 URL 與 commit 區分。執行者（引擎或另一 distribution 的 launcher）早於 1.0.20 時，由交棒的 launcher 代印。

1.0.20 起的引擎另印一行 `revision:`，列出受檢的 commit 與是否有未 commit 的變更，並核對
`--pr` 的 head commit 在本地 HEAD 內。repo pin 更舊的 release 時沒有這兩項，須自行確認。

### 外部指定版本

`--conventions-version X.Y.Z` 只作用於該次執行，不寫入目標 repo、`state.json`、<!-- doc-drift-ignore -->
`current` 或 skill link。與 manifest pin 不同時，selection 行同時列出兩者，通過時
末行為 `PREFLIGHT PASS (override: X; repo pins Y)`；規則仍以 repo 自己的 pin 比對
repo 內容。刻意不提供環境變數：殘留的 export 會靜默蓋過每個 repo 的 pin。1.0.20
之前的引擎無法這樣執行，selector 會直接說明；作為 repo 自己的 pin 時照常可用。

### 來源識別

| 目標 repo 的狀態 | 結果 |
|---|---|
| 沒有任何來源宣告 | 使用 launcher 所屬 distribution，並註明此依據 |
| 宣告單一來源 | 使用該來源 |
| 宣告兩個以上不同來源 | 報錯，逐一列出證據位置；可用 `--conventions-source` 指定其中之一 |
| include 指向引擎但路徑含 CI 變數 | 報錯，須以 `--conventions-source` 指明 |
| `--conventions-source` 不在宣告之中 | 報錯 |

宣告只讀三處：manifest 的 `conventions_engine.repo`、`.github/workflows/` 內引用
`<owner>/<repo>/.github/workflows/reusable-policy-check.yml` 的 `uses:`，以及
`.gitlab-ci.yml` 頂層 `include` 的 `project`、`component` 與 `remote`（支援多層 <!-- doc-drift-ignore -->
group）。include 只在專案名為 `paulsha-conventions`、`arc-conventions` 或與執行中、
已安裝的 distribution 同名時才算引擎來源，因此 `devops/coding-conventions` 之類的
專案不受影響。路徑比對不分大小寫；`run: |` 等 block scalar 內的文字不算宣告。
`component` 與 `remote` 寫明 host 時，host 也必須與 distribution 相符；其他寫法（含
以 CI 變數表示 host 者）只比對 repository path，實際使用的 host 見 selection 行。
include 指向執行中 distribution 的 mirror 時，以不含 host 的
`--conventions-source <owner>/<repo>` 指明。

launcher 沒有 YAML parser，以逐行方式讀取。經 anchor、merge key 或折行寫成的引用由
1.0.20 起的引擎以 YAML 再讀一次並照同一規則處理；repo pin 更舊的引擎時，這種寫法不會被發現。

來源是另一個 distribution 時，在本 runtime root 及其同層目錄、`XDG_DATA_HOME` 與
`~/.local/share` 尋找 manifest 身分相符的 runtime，並執行**它自己的** launcher，
由它以自己的 anchor 驗證自己；本 manager 的信任範圍不因此擴大。目標 repo 內或任何
git work tree 內（以 git 管理的 HOME 除外）的目錄一律不採用，否則 clone 下來的 repo
可以自帶「runtime」。找不到時列出前置條件，找到多個時列出路徑並停止。

`PSC_CONVENTIONS_ROOT` 指向另一個 distribution 的 runtime 時，`policy-preflight` 會
在 stderr 註明，並改到本 distribution 的預設位置尋找自己的 release。

### 版本未安裝時

預設為 hard failure，不碰網路，訊息附上安裝該 bundle 的指令。預設 skill 位置
（`~/.agents/skills/preflight-ci`）已屬於另一個 distribution 或 source checkout 時，
installer 會拒絕接管，須另給 `--skill-target <PATH>`；印出的指令會自動帶上。加上
`--fetch-engine`
才允許改用 source checkout：

1. 以 `git ls-remote` 將 `vX.Y.Z` 解析為完整 commit SHA；
2. 將該 SHA 取入 `~/.cache/paulsha-conventions/preflight/@<host>/<repo>/<sha>`，驗證
   HEAD、tree、clean status，並要求 checkout 的 `VERSION` 等於 X.Y.Z；
3. 記錄版本與 SHA 的對應。日後 tag 指向不同 commit 時拒絕執行。

已安裝的 release 一律優先於 cache；已安裝但驗證失敗時直接 FAIL，不改用 cache。
直接執行 `policy-preflight`、該版本未安裝，而 repo 的 policy-check workflow 以完整 SHA
pin 了引擎時，先採用該 commit，但 `VERSION` 必須等於所求版本；以 tag pin 或版本不符時
改依上述步驟取得。skill 與 launcher 不看這個 pin，一律用 release tag。多個程序同時
首次取得同一版本時共用一份 cache，先完成者的內容同樣經過驗證。
cache 不寫入 runtime root，也不改變 active release。`--fetch-engine --offline`
只用既有 cache，不執行任何可連網命令，缺漏時 FAIL 並指出來源與版本。

可取用的來源只有：launcher 所屬 distribution、已安裝的 distribution，以及使用者以
`--conventions-source` 明確指定者。目標 repo 宣告其他來源，不會觸發下載與執行。

### 未導入 conventions 的 repo

目標 repo 沒有 manifest 時須指定版本，且 `--repo` 須為 repo 根目錄：在子目錄執行會
報錯並指出根目錄，因為找不到 manifest 不代表該 repo 未導入。設定來自內建最小設定
（`flat` profile）或
`--project-config` 指定的外部檔案（schema 同 `.project-policy.yml`；其
`policy_version` 視同 pin）。不會在目標 repo 寫入任何檔案。只檢查導入產物的
R-08、R-13、R-14 回報 not evaluated，其餘規則照常判定。未宣告 step 時須加
`--policy-only`。目標 repo 已有 manifest 時，`--project-config` 為錯誤。

## Rollback and uninstall

部署主機使用 runtime root 下的 stable lifecycle wrapper，不依賴 venv 內含 staging
shebang 的 console script。`activate` 可用 exit 0 修復 current/launcher/skill link；
rollback 不下載、不重建，只 activation 已驗證 release：

```bash
~/.local/share/<distribution_name>/bin/policy-runtime-bundle \
  activate --version X.Y.Z
~/.local/share/<distribution_name>/bin/policy-runtime-bundle \
  rollback --version X.Y.Z
```

若上一個 activation 在程序被硬終止後留下 journal，可明確執行
`policy-runtime-bundle recover`；其他 lifecycle 命令也會在動工前自動執行同一
個 recovery gate。

rollback target 已是 current 時會重驗並修復 managed links，回報成功且不改寫
`previous`。省略 `--version` 時使用 `state.json.previous`。uninstall 必須指定版本，
且拒絕 <!-- doc-drift-ignore -->
移除 active release：

```bash
~/.local/share/<distribution_name>/bin/policy-runtime-bundle \
  uninstall --version X.Y.Z
```

任何 staging/smoke 失敗都不得改變 `current`。若驗證回報 tamper，可 uninstall
由 `state.json` 明確列管且非 active 的精確 release，<!-- doc-drift-ignore --> 再從已核對外部 SHA-256
的 artifact 重裝。若 tamper 發生在 active release，使用同一份已核對外部
SHA-256 的 bundle 執行：

```bash
./install.sh --force-reinstall
```

manager 會先完成全新 staging/venv/smoke，再原子交換 state-owned 同版 release；
交換成功後才清理 displaced 舊目錄。清理失敗只輸出含精確路徑的 warning，
不把已完成的 state/link 切換誤報為失敗；操作者可在確認路徑是
`releases/.replaced-<version>-<uuid>` 且不是 active/current 後人工清理。不得以
手動刪除 active directory 或整個 runtime root 代替。

## Automated release

推送符合 policy 版本格式的 annotated tag（`vX.Y.Z` 或 `vX.Y.Z-fix.N`）會觸發
`.github/workflows/release.yml`，全程不需人工介入：

1. **bundle**（matrix，每個支援的 Python minor version 各一輪）：以 clean-tag
   attestation 建置 bundle、依 ABI 命名 archive、以外部 digest 驗證並解包、
   跑完整 payload verify，再於隔離 HOME 執行 `install.sh` 並實跑安裝出的
   engine。
2. **publish**：等全部 bundle job 成功後才執行；組出 release notes（本版
   CHANGELOG 段落、各 archive 的 SHA-256 對照表、與前一 tag 的 compare 連結），
   建立 release、上傳 archive 與 `.sha256`，最後重新下載回驗 digest。

任一驗證步驟失敗即不發布。寫入權限只授予 publish job，建置階段唯讀。

Bundle 內含 C extension wheel，ABI 綁建置用的 Python minor version，因此**同一個
tag 在不同 Python 版本下的 archive digest 必然不同**，這是預期行為而非重現性缺陷；
可重現性的成立條件是「同一 tag ＋ 同一 Python minor version」。matrix 涵蓋的版本
即本專案對外支援的安裝主機版本，其他版本請依上文自行 build。

已發布的 tag 可用 `workflow_dispatch` 帶 `tag` input 重跑，asset 以 `--clobber`
覆寫、notes 重新產生。

發行用的 release notes 取自 `CHANGELOG.md` 該版段落（`policy-check-changelog
extract`），因此 release commit 必須已完成 fragment collation；缺少對應 dated
section 時 publish 會失敗，而非發出空白 notes。

## Publication boundary

GitHub Release 是本 repo 的**公開**發行管道，供外部取得可驗證的 bundle；它不
等同公司內部 artifact authority。在 #39 決定公司 authority 前，不得把任一任意
位置宣稱為公司 production registry。#39 仍需明確決定：

- artifact service 與 owner；
- runner/network reachability；
- authentication 與 least-privilege upload/download；
- retention、immutability、audit 與 incident rollback；
- upload automation、canary 與 rollout owner。
