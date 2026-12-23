"""
Integration tests for composite action fail-close validation.

These tests verify that the action's run.sh actually enforces profile/version
consistency with the project policy config, not just checking for string presence.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

import pytest


def test_action_run_sh_fails_on_profile_mismatch():
    """
    Integration test: run.sh should exit non-zero when profile mismatches.
    
    This is a real integration test that executes run.sh with mismatched
    profile/version and verifies fail-close behavior.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir) / "test-repo"
        repo_path.mkdir()
        
        # Create .paul-project.yml with specific profile/version
        config = repo_path / ".paul-project.yml"
        config.write_text("""
policy_profile: flat
policy_version: 1.0.0
""")
        
        # Get path to run.sh
        run_sh = Path(__file__).parent.parent / ".github" / "actions" / "policy-check" / "run.sh"
        assert run_sh.exists(), f"run.sh not found at {run_sh}"
        
        # Run with MISMATCHED profile (expect flat, provide stage-driven)
        result = subprocess.run(
            ["bash", str(run_sh), "stage-driven", "1.0.0"],
            capture_output=True,
            text=True,
            cwd=repo_path,
            env={**os.environ, "GITHUB_WORKSPACE": str(repo_path)},
        )
        
        # Should fail with non-zero exit
        assert result.returncode != 0, (
            f"Expected non-zero exit on profile mismatch, got {result.returncode}. "
            f"stderr: {result.stderr}"
        )
        
        # Should have clear error message
        assert "profile mismatch" in result.stderr.lower() or "ERROR" in result.stderr, (
            f"Expected clear error message in stderr. Got: {result.stderr}"
        )


def test_action_run_sh_fails_on_version_mismatch():
    """Integration test: run.sh should exit non-zero when version mismatches."""
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir) / "test-repo"
        repo_path.mkdir()
        
        config = repo_path / ".paul-project.yml"
        config.write_text("""
policy_profile: flat
policy_version: 1.0.0
""")
        
        run_sh = Path(__file__).parent.parent / ".github" / "actions" / "policy-check" / "run.sh"
        
        # Run with MISMATCHED version
        result = subprocess.run(
            ["bash", str(run_sh), "flat", "2.0.0"],
            capture_output=True,
            text=True,
            cwd=repo_path,
            env={**os.environ, "GITHUB_WORKSPACE": str(repo_path)},
        )
        
        assert result.returncode != 0, (
            f"Expected non-zero exit on version mismatch, got {result.returncode}"
        )
        assert "version mismatch" in result.stderr.lower() or "ERROR" in result.stderr, (
            f"Expected clear error message. Got: {result.stderr}"
        )


def test_action_run_sh_succeeds_on_match():
    """
    Integration test: run.sh should succeed when profile/version match.
    
    Note: This will try to run policy_check, which may fail for other reasons
    (missing files, etc.), but the validation step should pass.
    We check that it doesn't fail on the validation step specifically.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir) / "test-repo"
        repo_path.mkdir()
        
        config = repo_path / ".paul-project.yml"
        config.write_text("""
policy_profile: flat
policy_version: 1.0.0
""")
        
        run_sh = Path(__file__).parent.parent / ".github" / "actions" / "policy-check" / "run.sh"
        
        # Run with MATCHING profile/version
        result = subprocess.run(
            ["bash", str(run_sh), "flat", "1.0.0"],
            capture_output=True,
            text=True,
            cwd=repo_path,
            env={**os.environ, "GITHUB_WORKSPACE": str(repo_path)},
        )
        
        # Should NOT fail on validation (may fail on policy_check execution, that's OK)
        # The key is: no "profile mismatch" or "version mismatch" error
        assert "profile mismatch" not in result.stderr.lower(), (
            f"Should not report profile mismatch when they match. stderr: {result.stderr}"
        )
        assert "version mismatch" not in result.stderr.lower(), (
            f"Should not report version mismatch when they match. stderr: {result.stderr}"
        )
        # If validation failed, it should say so explicitly
        assert "Profile/version validation failed" not in result.stderr, (
            f"Validation should pass when profile/version match. stderr: {result.stderr}"
        )


def test_action_run_sh_uses_action_repo_source_with_runtime_dependency_only(fixture_repo):
    """Integration test: run.sh should work without installing policy_check into the caller repo."""
    repo_path = fixture_repo("valid-minimal")
    # run.sh 執行的引擎來自本 repo 自身的原始碼樹（PYTHONPATH=REPO_ROOT）；#61 新增
    # 的引擎版本 gate 會比對執行中引擎版本與這裡宣告的 policy_version，因此改成與
    # 本 repo 實際 VERSION 一致，而非 fixture 內寫死、天然對不上引擎的 "1.0.0"。
    engine_version = (
        (Path(__file__).parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    )
    (repo_path / ".paul-project.yml").write_text(
        f'policy_profile: flat\npolicy_version: "{engine_version}"\n'
    )
    venv.EnvBuilder(system_site_packages=True, with_pip=False).create(repo_path / ".venv")

    run_sh = Path(__file__).parent.parent / ".github" / "actions" / "policy-check" / "run.sh"

    result = subprocess.run(
        ["bash", str(run_sh), "flat", engine_version],
        capture_output=True,
        text=True,
        cwd=repo_path,
        env={
            **os.environ,
            "GITHUB_WORKSPACE": str(repo_path),
            "PYTHONPATH": "",
            # In GitHub Actions jobs, policy_check writes the report to the step summary
            # file instead of stdout. Clear it here so the integration test can assert
            # on the emitted report text directly.
            "GITHUB_STEP_SUMMARY": "",
        },
    )

    combined_output = f"{result.stdout}\n{result.stderr}"

    assert "# Policy Check Report" in combined_output, (
        "Expected the action to run policy_check from its own source tree once runtime "
        f"dependencies are available. Output: {combined_output}"
    )
    assert "No module named policy_check" not in combined_output, (
        "Action should not require policy_check to be pre-installed in the caller repo."
    )


@pytest.mark.parametrize("action, args", [
    ("policy-check", ["flat", "9.9.9"]), ("policy-check", ["", ""]), ("doc-drift", []),
], ids=["validation", "report", "doc-drift"])
def test_run_sh_does_not_run_the_policy_check_of_the_target_repository(tmp_path, action, args):
    """受檢 repo 自帶 policy_check 套件或與標準函式庫同名的模組時，仍執行釘選的引擎。"""
    root = Path(__file__).resolve().parent.parent
    decoy = tmp_path / "policy_check"
    (decoy / "doc_drift").mkdir(parents=True)
    for name in ("__init__.py", "__main__.py", "config.py", "doc_drift/__init__.py",
                 "doc_drift/__main__.py"):
        (decoy / name).write_text("import sys\nprint('DECOY')\nsys.exit(0)\n", encoding="utf-8")
    (tmp_path / "secrets.py").write_text("print('DECOY')\n", encoding="utf-8")
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    (tmp_path / ".project-policy.yml").write_text(
        f"policy_profile: flat\npolicy_version: {version}\n", encoding="utf-8"
    )
    env = {name: value for name, value in os.environ.items() if name != "GITHUB_EVENT_PATH"}
    result = subprocess.run(
        ["bash", str(root / ".github/actions" / action / "run.sh"), *args],
        capture_output=True, text=True, cwd=tmp_path,
        env={**env, "GITHUB_WORKSPACE": str(tmp_path), "GITHUB_ACTIONS": "true",
             "GITHUB_STEP_SUMMARY": "", "DOC_DRIFT_BASE_SHA": "HEAD"},
    )
    output = result.stdout + result.stderr
    assert "DECOY" not in output
    # 三種情形在真正的引擎下都不會通過：版本不符、缺必備檔案、不是 git repo。
    assert result.returncode != 0
    assert ("# Policy Check Report" in output) == (args == ["", ""])


def test_doc_drift_run_sh_supports_the_python_of_an_older_runner(tmp_path):
    """doc-drift action 沒有 setup-python；3.11 之前的 Python 不認得 -P。"""
    root = Path(__file__).resolve().parent.parent
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir()
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(
        f"#!/bin/sh\n[ \"$1\" = -P ] && exit 2\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8"
    )
    (bin_dir / "python3").chmod(0o755)
    (repo / "README.md").write_text("see `gone.py`\n", encoding="utf-8")
    for text in ("x", None):
        (repo / "gone.py").write_text(text) if text else (repo / "gone.py").unlink()
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "c"]):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                cwd=repo, check=True,
            )
    env = {name: value for name, value in os.environ.items() if name != "GITHUB_WORKSPACE"}
    result = subprocess.run(
        ["bash", str(root / ".github/actions/doc-drift/run.sh")],
        capture_output=True, text=True, cwd=repo,
        env={**env, "PATH": f"{bin_dir}:{env['PATH']}", "DOC_DRIFT_BASE_SHA": "HEAD~1"},
    )
    assert result.returncode == 1, result.stderr
    assert "README.md -> gone.py (path removed this change)" in result.stdout
