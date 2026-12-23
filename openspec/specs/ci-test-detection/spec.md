# ci-test-detection Specification

## Purpose
定義 R-19 如何從 GitHub workflow 靜態判斷「有測試套件的 repo，CI 是否含測試指令」，以及它無法
判斷時的回報方式。辨識結果不是測試已執行的證據；執行證據是 CI job 本身。

## Requirements
### Requirement: 辨識直接與帶路徑的測試指令
R-19 MUST 以執行檔的 basename 辨識 python 家族與 `pytest`／`py.test`，使帶路徑的呼叫與裸名等價。
其他工具只認裸名。行尾 `\` 續接的多行 MUST 視為同一個指令。安裝指令不論是否帶路徑、是否分行都
MUST NOT 視為測試執行。

#### Scenario: venv 內的 interpreter
- **WHEN** workflow 唯一的測試步驟是 `.venv/bin/python -m pytest -q tests`
- **THEN** R-19 回報 PASS，且訊息說明這是靜態比對、不是測試已執行的證據

#### Scenario: 帶路徑的安裝指令
- **WHEN** workflow 只有 `.venv/bin/pip install pytest` 或 `.venv/bin/python -m pip install pytest`
- **THEN** R-19 回報 FAIL

#### Scenario: 分行的指令
- **WHEN** workflow 唯一的測試步驟是 `pytest \` 續接下一行 `-q tests`
- **THEN** R-19 回報 PASS

#### Scenario: 分行的安裝指令
- **WHEN** workflow 只有 `.venv/bin/pip install \` 續接下一行 `pytest`
- **THEN** R-19 回報 FAIL

#### Scenario: 只提到測試工具
- **WHEN** workflow 只有 `echo "run pytest"`、`grep pytest setup.cfg` 或 `which pytest`
- **THEN** R-19 回報 FAIL

### Requirement: 不支援的形式與沒有測試分開回報
R-19 MUST 將「已知 launcher 包住可辨識的測試指令」回報為不支援的形式，而不是「沒有測試」或通過。
訊息 MUST 列出 `<檔名>:<job>/<step>` 並說明未確認測試執行，步驟帶 `if` 條件時 MUST 一併說明。
已知 launcher 是固定清單。清單外的程式只有在 `bash`／`sh -c` 腳本內含測試指令，或 1.0.19 以前會
通過時，才回報為不支援的形式；其餘視為沒有測試指令。

#### Scenario: launcher 包住測試指令
- **WHEN** workflow 唯一的測試步驟是 `uv run pytest`
- **THEN** R-19 回報 WARN，訊息含該步驟位置與未確認執行的說明

#### Scenario: strict 模式
- **WHEN** 同一 workflow 且 manifest 設定 `r19.strict: true`
- **THEN** R-19 回報 FAIL，訊息含同樣的位置與說明

#### Scenario: launcher 執行的是其他程式
- **WHEN** workflow 只有 `timeout 60 grep pytest build.log`、`uvx --with pytest ruff check .` 或
  `uvx -w pytest ruff check .`
- **THEN** R-19 回報 FAIL

#### Scenario: 容器內的 shell 腳本
- **WHEN** workflow 唯一的測試步驟是 `docker run img sh -c "pip install . && pytest -q && echo done"`
- **THEN** R-19 回報 WARN 與不支援的形式，而不是沒有測試

#### Scenario: launcher 步驟可能被跳過
- **WHEN** 步驟是 `timeout 900 cargo test`，且 `if` 條件引用同 job 快取步驟的輸出
- **THEN** R-19 回報 WARN，detail 同時說明不支援的形式與可被靜默跳過的高風險樣式

#### Scenario: 另有可直接辨識的測試指令
- **WHEN** workflow 同時含 `uv run pytest` 與不帶條件的 `.venv/bin/pytest`
- **THEN** R-19 回報 PASS
