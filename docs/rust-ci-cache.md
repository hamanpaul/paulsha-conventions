# Rust CI 的 cargo 快取（opt-in）

範本：[examples/workflows/rust-tests.yml](../examples/workflows/rust-tests.yml)，背景見
[issue 92](https://github.com/hamanpaul/paulsha-conventions/issues/92)。複製到自己 repo 的
`.github/workflows/`，調整標示 `adjust` 的值即可；沒有對應的 manifest 欄位或規則，不採用的
repo 不受影響。

> **效果尚未量測。** 提出需求的 private Rust repo 還沒有跑過前後對照，本文不宣稱節省幅度。
> 採用者先依[量測步驟](#前後對照尚未執行)取得自己的數字，再決定是否保留。

以下行為以 `Swatinem/rust-cache` v2.9.3 的 README、action 定義與 key 產生邏輯核對；換版本時須重新核對。

## Key 涵蓋範圍

| 維度 | action 內建 | 範本補上 |
|---|---|---|
| Cargo.lock | 有：鎖檔內外部套件的 hash，加上 workspace 成員 manifest 的 hash | 不需補；build 一律帶 `--locked` |
| toolchain | 有：所有已安裝 toolchain 的版本與 commit，加上 rust-toolchain 檔；runner image 預裝的也算，image 更新會造成一次冷快取 | 安裝步驟必須排在快取步驟**之前** |
| OS | 部分：OS 類型與 CPU 架構，**不含** runner image 版本 | `key` 加 `matrix.os`，並寫明版本而非 `*-latest` |
| job | 有：job id；**不含** matrix 值 | 同上，由 `key` 區分 matrix |
| feature 旗標 | **沒有** | `key` 加 `matrix.features` |
| 編譯環境變數 | 有：`CARGO`、`CC`、`CFLAGS`、`CXX`、`CMAKE`、`RUST` 開頭者 | profile 設定放 workflow 層 `env`，不要只寫在單一指令前 |

- 設 `shared-key` 會同時丟掉 `key` 與 job id，範本刻意不用
- key 不可含逗號，多個 feature 以空白分隔

## 寫入策略

- 只有 main 寫入：`save-if: ${{ github.ref == 'refs/heads/main' }}`，其他 ref 只還原。每個 repo
  的快取總量有上限（README 記為 10 GB），超過會逐出舊快取；大量分支各自寫入會擠掉 main 的快取
- workflow 必須保留 `push: main` 觸發，否則沒有寫入者。需要整合分支也寫入時，在 `save-if`
  明列該 ref，分支結束後移除
- `concurrency` 取消同一 PR 被新推送取代的 run；main 不取消，因為被取消的 run 不會存快取

## 快取內容與磁碟

- 預設快取 registry、git 依賴與 `target/` 內的**外部依賴**產物；workspace crate 不快取
- `CARGO_INCREMENTAL=0` 與 `CARGO_PROFILE_DEV_DEBUG=line-tables-only` 用來壓低 `target/` 體積
  （issue 92 記錄過磁碟滿與連結期 SIGBUS）；test profile 繼承 dev，不需另設
- 還原會先佔用空間，所以範本在還原後量一次可用空間，低於 `MIN_FREE_GB` 就發 warning。範本的值
  只是佔位：以冷建置前後的可用空間差估出需求，再加上餘裕。前後差不含連結期的瞬間峰值
- 餘量不足時先把 `cache-targets` 設為 `false`（只留 registry），不要用刪系統檔案換空間

## Windows 預設只快取 registry

`target/` 由大量小檔組成，在 Windows runner 上的還原時間與大小都還沒有實測。還原若比重編慢，
快取只會增加成本，而 issue 92 的 Windows 分鐘單價是 Linux 的兩倍。因此範本在 Windows 設
`cache-targets: false`；要改成 `true`，先用下節步驟兩種設定各量一輪，熱快取的 job 總時間確實
較短、且還原後磁碟餘量足夠才切換。

## 正確性

- **快取命中不得取代建置候選 commit。** 範本的建置與測試步驟沒有 `if`，不讀 `cache-hit`；不要
  加上「命中就跳過」的條件
- workspace crate 不在快取內，候選 commit 的程式碼每次都重新編譯
- key 必含 Cargo.lock 與 toolchain。toolchain 不同時不會還原；只有 Cargo.lock 不同時，action 會
  還原前綴相同的舊快取（`cache-hit` 為 `false`），由 cargo 重編有變的依賴
- 懷疑產物過期時，改 `prefix-key` 強制冷建置並比對結果

## 供應鏈

- 第三方 action 釘 40 字元 commit SHA 並加版本尾註：tag 可以被移動，SHA 不行；尾註供人與更新
  工具辨識版本。核對方式：`git ls-remote https://github.com/Swatinem/rust-cache 'refs/tags/v2.9.3^{}'`
- 更新責任：範本與本文由本 repo 維護者在同一個 PR 更新，並重新核對 inputs 與 key 行為；下游副本由該
  repo 的 owner 更新（人工或依賴更新工具），不做 fleet 同步，也不另建 action 清單或核准流程
- 與 R-15 不衝突：R-15 接受 tag 或 40 字元 SHA。它不強制第三方 action 用 SHA，那是本範本自己的要求
- 與 R-23 不衝突：R-23 只比對 `conventions_engine.repo` 指向的引擎，其他 action 的 SHA 與版本尾註
  不會拿來和 `policy_version` 比較
- job 只需 `contents: read`

範本由測試解析並實際跑過 R-15、R-19、R-23。R-19 只在 `tests/` 內有 Python 測試檔時適用；純 Rust
repo 不受檢，不代表 R-19 確認過測試有執行。

## 前後對照（尚未執行）

同一個 commit、同一個 workflow run 重跑，避免把程式碼差異算進快取效果：

1. 在 main 選定一個 commit，先記錄**沒有快取步驟**時的 run 作為基準
2. 先確認 repo 沒有同前綴的舊快取（有就刪除），再把範本合併到 main。合併觸發的那個 run 就是
   **冷**快取：log 應為 `No cache found.`，post 步驟會寫入快取
3. 對同一個 run 選 Re-run all jobs：這是**熱**快取，log 應為 `full match: true`，且仍看得到
   workspace crate 的 `Compiling`
4. 以 API 取每個 attempt 的 job 分鐘數（`N` 為 attempt；冷是 1、熱是 2）與快取步驟秒數：

   ```bash
   gh api "repos/OWNER/REPO/actions/runs/RUN_ID/attempts/N/jobs" --jq '.jobs[]
     | [.name, .conclusion, (((.completed_at|fromdateiso8601) - (.started_at|fromdateiso8601)) / 60 | ceil)] | @tsv'
   gh api "repos/OWNER/REPO/actions/runs/RUN_ID/attempts/N/jobs" --jq '.jobs[] | .name as $job | .steps[]
     | select(.name | test("cargo cache"))
     | [$job, .name, ((.completed_at|fromdateiso8601) - (.started_at|fromdateiso8601))] | @tsv'
   gh api "repos/OWNER/REPO/actions/caches" --jq '.actions_caches[] | [.key, .ref, .size_in_bytes] | @tsv'
   ```

5. 從 log 抄錄還原後與建置後的可用空間。Windows 把 `cache-targets` 改為 `true` 後重複 2–4

| job | commit | 無快取（分） | 冷（分） | 熱（分） | 還原（秒） | 快取大小 | 還原後可用磁碟 |
|---|---|---|---|---|---|---|---|
| Linux | 未量測 | — | — | — | — | — | — |
| Windows，只有 registry | 未量測 | — | — | — | — | — | — |
| Windows，含 target | 未量測 | — | — | — | — | — | — |

冷快取 run 包含寫入成本，應與「無快取」分開看；熱快取沒有明顯優於無快取時，移除快取步驟。
