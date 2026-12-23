# tests/conftest.py
import shutil
from pathlib import Path
import pytest

FIXTURE_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_repo(tmp_path):
    def _make(name: str) -> Path:
        src = FIXTURE_DIR / name
        if not src.exists():
            raise FileNotFoundError(f"fixture {name} not found at {src}")
        dst = tmp_path / name
        shutil.copytree(src, dst)
        return dst
    return _make


@pytest.fixture(autouse=True)
def _report_as_outside_actions(monkeypatch):
    """報告格式隨 Actions 環境變數改變；測試不得因自己跑在 CI 裡而得到另一種輸出。"""
    for name in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
