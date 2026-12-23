"""引擎向 git 讀取的內容必須屬於受檢 repo，路徑必須原樣取回。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from policy_check import cli, pr_context, publish_audit

ROOT = Path(__file__).resolve().parent.parent
HOME = "/".join(("", "home", "somebody", ""))
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
CONFIG = (
    f"policy_profile: flat\npolicy_version: {VERSION}\ntier: shareable\n"
    "code_paths: ['src/**']\n"
)
ODD_NAMES = ["工具.py", 'quo"te.py', "new\nline.py", os.fsdecode(b"caf\xe9.py")]


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    for name in ("CI_MERGE_REQUEST_IID", "GITHUB_EVENT_PATH", "POLICY_PR_LABELS_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{name}_NAME", "t")
        monkeypatch.setenv(f"{name}_EMAIL", "t@example.com")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def _write(repo: Path, name: str, text: str = "x = 1\n") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "work") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _new_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _write(root, ".project-policy.yml", CONFIG)
    _commit(root, "init")
    _git(root, "update-ref", "refs/remotes/origin/main", "main")
    _git(root, "checkout", "-q", "-b", "feature/x")
    return root


@pytest.fixture
def repo(tmp_path) -> Path:
    return _new_repo(tmp_path / "repo")


@pytest.fixture
def run(repo, capsys):
    def _run(rule: str, *args: str, root: Path = repo) -> tuple[int, str]:
        code = cli.main(["--repo", str(root), "--only", rule, *args])
        return code, capsys.readouterr().out
    return _run


# 檔名

@pytest.mark.parametrize("name", ODD_NAMES)
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "untracked"])
def test_code_change_is_seen_whatever_the_file_is_called(repo, run, name, committed):
    _write(repo, f"src/{name}")
    if committed:
        _commit(repo)
    assert run("R-09", *(["--pr-base-ref", "main"] if committed else ["--worktree"]))[0] == 1


@pytest.mark.parametrize("name", [*ODD_NAMES, " lead.md", "trail.md "])
def test_untracked_secret_is_found_whatever_the_file_is_called(repo, run, name):
    _write(repo, name, f"{HOME}x\n")
    code, out = run("R-21", "--worktree")
    assert code == 1 and "structural:1" in out


def test_fragment_with_a_chinese_name_counts(repo, run):
    _write(repo, "src/a.py")
    _write(repo, "changelog.d/12-修正.md", "---\ntype: fix\n---\nx\n")
    _commit(repo)
    assert run("R-09", "--pr-base-ref", "main")[0] == 0


def test_r22_reads_a_document_with_a_chinese_name(repo, run):
    _write(repo, "docs/指南.md", "see `src/old.py`\n")
    _write(repo, "README.md", "[guide](docs/指南.md)\n")
    _write(repo, "src/old.py")
    _commit(repo)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert "R-22 — pass" in run("R-22", "--pr-base-ref", "main")[1]
    (repo / "src/old.py").unlink()
    _commit(repo)
    code, out = run("R-22", "--pr-base-ref", "main")
    assert code == 1 and "docs/指南.md -> src/old.py (removed this change)" in out


def test_non_utf8_name_does_not_break_the_report(repo, tmp_path):
    name = os.fsdecode(b"docs/caf\xe9.md")
    _write(repo, name, "see `src/gone.py`\n")
    base = _commit(repo)
    summary = tmp_path / "summary.md"
    env = {**os.environ, "PYTHONUTF8": "1", "GITHUB_STEP_SUMMARY": str(summary)}
    for args in (["policy_check", "--only", "R-22"], ["policy_check.doc_drift", "--base", base]):
        result = subprocess.run(
            [sys.executable, "-m", *args, "--repo", str(repo)], env=env, cwd=ROOT, capture_output=True,
        )
        assert result.returncode == 0, result.stderr.decode()
        assert rb"docs/caf\udce9.md -> src/gone.py" in result.stdout
    assert rb"docs/caf\udce9.md" in summary.read_bytes()


def test_paths_are_relative_to_a_repo_in_a_subdirectory(repo, run):
    _write(repo, "proj/.project-policy.yml", CONFIG)
    _commit(repo)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    sub = repo / "proj"
    _write(repo, "src/sibling.py")
    _write(repo, "proj/notes.md", f"{HOME}x\n")
    assert "notes.md:1 structural" in run("R-21", "--worktree", root=sub)[1]
    assert run("R-09", "--worktree", root=sub)[0] == 0
    (sub / "notes.md").unlink()
    _write(repo, "proj/src/a.py")
    assert run("R-09", "--worktree", root=sub)[0] == 1
    _commit(repo)
    assert run("R-09", "--pr-base-ref", "main", root=sub)[0] == 1
    _write(repo, "proj/changelog.d/1-a.md", "---\ntype: fix\n---\nx\n")
    _commit(repo)
    assert run("R-09", "--pr-base-ref", "main", root=sub)[0] == 0


# 呼叫者的 git 環境

def test_inherited_git_dir_does_not_redirect_the_scan(repo, run, tmp_path, monkeypatch, capsys):
    other = _new_repo(tmp_path / "other")
    sha = _commit(repo, f"ran in {HOME}x")
    _write(repo, "s.md", f"{HOME}x\n")
    _commit(repo)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(other / ".git" / "objects"))
    code, out = run("R-21", "--pr-base-ref", "main")
    assert code == 1
    assert "s.md:1 structural" in out and f"{sha[:12]} message:1 structural" in out
    assert pr_context.changed_files("main", repo) == ["s.md"]
    assert publish_audit.main(["--repo", str(repo)]) == 1
    assert "s.md:1 structural" in capsys.readouterr().out


def test_work_tree_without_a_git_entry_keeps_the_callers_repository(repo, tmp_path, monkeypatch):
    _write(repo, "s.md", f"{HOME}x\n")
    _commit(repo)
    git_dir = tmp_path / "elsewhere.git"
    (repo / ".git").rename(git_dir)
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert pr_context.changed_files("main", repo) == ["s.md"]


def test_grafts_do_not_hide_commits(repo, run, capsys):
    _write(repo, "s.md", f"{HOME}x\n")
    sha = _commit(repo)
    (repo / "s.md").unlink()
    head = _commit(repo)
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/grafts").write_text(f"{head}\n", encoding="ascii")
    code, out = run("R-21", "--pr-base-ref", "main")
    assert code == 1 and f"{sha[:12]} s.md:1 structural" in out
    assert publish_audit.main(["--repo", str(repo)]) == 1
    assert f"{sha[:12]} s.md:1 structural" in capsys.readouterr().out


# git 直接執行的 pre-commit hook（不是會先 stash 的 pre-commit 框架）

def _install_hook(repo: Path) -> None:
    hook = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit"))
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        f"#!/bin/sh\nPYTHONPATH='{ROOT}' exec '{sys.executable}' -P -m policy_check "
        "--repo . --worktree --only R-21\n", encoding="utf-8",
    )
    hook.chmod(0o755)


def _try_commit(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "x", *args], capture_output=True, text=True,
    )


@pytest.fixture(params=["main", "linked"])
def hooked(repo, tmp_path, request) -> Path:
    if request.param == "linked":
        _git(repo, "worktree", "add", "-q", "-b", "feature/y", str(tmp_path / "linked"))
    _install_hook(repo)
    return repo if request.param == "main" else tmp_path / "linked"


@pytest.mark.parametrize("fix", ["edit", "delete"])
def test_hook_judges_the_staged_copy_and_not_only_the_working_copy(hooked, fix):
    _write(hooked, "cfg.md", f"path = {HOME}x\n")
    _git(hooked, "add", "cfg.md")
    assert _try_commit(hooked).returncode != 0
    if fix == "edit":
        _write(hooked, "cfg.md", "clean\n")
    else:
        (hooked / "cfg.md").unlink()
    blocked = _try_commit(hooked)
    assert blocked.returncode != 0
    assert "index cfg.md:1 structural" in blocked.stdout + blocked.stderr
    _write(hooked, "cfg.md", "clean\n")
    _git(hooked, "add", "cfg.md")
    assert _try_commit(hooked).returncode == 0


def test_hook_of_a_partial_commit_reads_the_index_of_that_commit(hooked):
    _write(hooked, "cfg.md", "clean\n")
    _git(hooked, "add", "cfg.md")
    assert _try_commit(hooked).returncode == 0
    # 預設 index 裡的 other.md 含機密，但 `git commit cfg.md` 不會帶走它。
    _write(hooked, "other.md", f"path = {HOME}x\n")
    _git(hooked, "add", "other.md")
    _write(hooked, "other.md", "clean\n")
    _write(hooked, "cfg.md", "still clean\n")
    partial = _try_commit(hooked, "cfg.md")
    assert partial.returncode == 0, partial.stdout + partial.stderr
    assert _try_commit(hooked).returncode != 0
