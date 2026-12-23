---
type: fix
scope: r19
issue: 83
---
R-19 以 basename 辨識帶路徑的 python 家族與 pytest（如 `.venv/bin/python -m pytest`、`.venv/Scripts/python.exe -m pytest`），下游不必再改寫有效的測試指令；帶路徑的安裝指令仍不算測試。`uv run pytest`、`bash -c "pytest"`、`docker run … sh -c "pytest"` 等包在 launcher 或引號內腳本的測試指令改報「不支援的形式、未確認測試執行」WARN（`r19.strict` 下 FAIL），與「沒有測試」分開。**行為變更**：引號內的 `;`、`&&` 不再被切成獨立指令，行尾 `\` 續接的多行視為同一指令。因此 `bash -c "a && pytest && b"`、`docker run … sh -c "a && pytest && b"` 這類原本 PASS 的寫法改為 WARN，`r19.strict: true` 的 repo 會 FAIL；`echo "a; pytest; b"` 與分行的 `pip install \` + `pytest` 不再誤判為通過
