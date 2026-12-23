---
type: fix
scope: r19
issue: 83
---
R-19 以 basename 辨識帶路徑的 python 家族與 pytest（如 `.venv/bin/python -m pytest`），下游不必再改寫有效的測試指令；帶路徑的安裝指令仍不算測試。`uv run pytest`、`bash -c "pytest"` 等包在已知 launcher 內的測試指令由 FAIL 改報「不支援的形式、未確認測試執行」WARN（`r19.strict` 下 FAIL），與「沒有測試」分開；引號內的 `;`、`&&` 不再被切成獨立指令，`echo "a; pytest; b"` 因此不再誤判為通過
