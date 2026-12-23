"""#92：Rust 快取範本必須通過本 repo 自己的 workflow 規則，且快取不得取代測試。"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
import yaml

from policy_check.rules.base import RuleContext, Status
from policy_check.rules.r15_workflow_pinning import R15WorkflowPinning
from policy_check.rules.r19_ci_tests import R19CiRunsTests
from policy_check.rules.r23_engine_pin_attestation import R23EnginePinAttestation

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "workflows" / "rust-tests.yml"
PIN = re.compile(r"uses: Swatinem/rust-cache@[0-9a-f]{40} # v\d+\.\d+\.\d+$", re.MULTILINE)
MAIN_ONLY = "${{ github.ref == 'refs/heads/main' }}"


@pytest.fixture
def adopt(tmp_path):
    """A downstream repo that copied the example, optionally with an edit applied."""
    def _make(old: str = "", new: str = "") -> RuleContext:
        text = EXAMPLE.read_text(encoding="utf-8")
        assert old in text
        workflows = tmp_path / ".github" / "workflows"
        shutil.rmtree(tmp_path / ".github", ignore_errors=True)
        workflows.mkdir(parents=True)
        (workflows / "rust-tests.yml").write_text(text.replace(old, new), encoding="utf-8")
        (tmp_path / "tests").mkdir(exist_ok=True)
        (tmp_path / "tests" / "test_cli.py").write_text("", encoding="utf-8")
        return RuleContext(
            repo_root=tmp_path,
            profile="flat",
            policy_version="1.0.19",
            config={
                "conventions_engine": {"repo": "hamanpaul/paulsha-conventions"},
                "r19": {"strict": True},
            },
        )
    return _make


def _workflow() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["test"]["steps"]


def test_example_passes_workflow_rules(adopt):
    ctx = adopt()
    assert R15WorkflowPinning().check(ctx).status == Status.PASS
    assert R19CiRunsTests().check(ctx).status == Status.PASS
    # The action's own version comment must not be read as an engine pin.
    engine_pin = R23EnginePinAttestation().check(ctx)
    assert engine_pin.status == Status.PASS
    assert "not applicable" in engine_pin.message


def test_cache_action_is_pinned_by_full_sha_with_version_comment():
    text = EXAMPLE.read_text(encoding="utf-8")
    assert text.count("Swatinem/rust-cache@") == 1
    assert PIN.search(text)


def test_branch_ref_would_be_rejected(adopt):
    pin = PIN.search(EXAMPLE.read_text(encoding="utf-8")).group(0)
    result = R15WorkflowPinning().check(adopt(pin, "uses: Swatinem/rust-cache@master"))
    assert result.status == Status.FAIL


def test_skipping_tests_on_cache_hit_would_be_rejected(adopt):
    ctx = adopt(
        "      - name: Restore cargo cache\n",
        "      - name: Restore cargo cache\n        id: cache\n",
    )
    path = ctx.repo_root / ".github" / "workflows" / "rust-tests.yml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "      - name: Run tests\n",
        "      - name: Run tests\n        if: steps.cache.outputs.cache-hit != 'true'\n",
    ), encoding="utf-8")
    result = R19CiRunsTests().check(ctx)
    assert result.status == Status.FAIL
    assert "可被靜默跳過" in result.detail


def test_only_main_writes_the_cache_and_main_is_never_cancelled():
    workflow = _workflow()
    # YAML 1.1 reads the bare ``on`` key as True.
    assert workflow[True]["push"]["branches"] == ["main"]
    cache = next(s for s in _steps() if "rust-cache" in s.get("uses", ""))
    assert cache["with"]["save-if"] == MAIN_ONLY
    assert cache["with"]["cache-workspace-crates"] == "false"
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"


def test_key_covers_what_the_action_leaves_out():
    steps = _steps()
    names = [step.get("name", step.get("uses")) for step in steps]
    cache = steps[names.index("Restore cargo cache")]
    assert "matrix.os" in cache["with"]["key"] and "matrix.features" in cache["with"]["key"]
    assert "shared-key" not in cache["with"]
    # The action hashes the toolchains present when it runs.
    assert names.index("Install pinned toolchain") < names.index("Restore cargo cache")
    assert "--locked" in steps[names.index("Run tests")]["run"]


def test_windows_defaults_to_registry_only():
    matrix = _workflow()["jobs"]["test"]["strategy"]["matrix"]["include"]
    targets = {entry["os"].split("-")[0]: entry["cache-targets"] for entry in matrix}
    assert targets == {"ubuntu": True, "windows": False}
    # @actions/cache rejects keys containing commas.
    assert not any("," in entry["os"] + entry["features"] for entry in matrix)
