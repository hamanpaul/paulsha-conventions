import argparse
import subprocess
from pathlib import Path

from policy_check import cli
from policy_check import pr_context as prc
from policy_check.rules.base import Status
from policy_check.rules.r09_code_changelog_sync import R09CodeChangelogSync
from policy_check.rules.r22_doc_reference import R22DocReference


def _git(repo, *a) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *a], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("x = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (tmp_path / "b.py").write_text("y = 2\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "next")
    return tmp_path, base


def test_changed_files_by_sha_no_origin_prefix(tmp_path):
    repo, base = _repo(tmp_path)
    got = prc.changed_files(None, repo, base_sha=base)
    assert "b.py" in got


def test_changed_files_by_branch_no_origin_returns_empty(tmp_path):
    repo, _ = _repo(tmp_path)
    assert prc.changed_files("main", repo) == []


def test_changed_files_by_branch_uses_origin_prefix(tmp_path):
    repo, base = _repo(tmp_path)
    _git(repo, "branch", "-f", "target", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/target", base)
    assert prc.changed_files("target", repo) == ["b.py"]


def test_changed_files_without_inputs_returns_empty(tmp_path):
    assert prc.changed_files(None, tmp_path) == []


def test_github_diff_ignores_the_stale_base_sha_of_the_event(tmp_path):
    """base 在 PR 開立後前進時，event 的 base.sha 會把別人合併的檔案算進這個 PR。"""
    repo, _ = _repo(tmp_path)
    branch = _git(repo, "symbolic-ref", "--short", "HEAD")

    def add(name: str) -> str:
        (repo / name).write_text("x\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", name)
        return _git(repo, "rev-parse", "HEAD")

    opened_at = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature/x")
    head = add("mine.py")
    _git(repo, "checkout", "-q", branch)
    add("theirs.py")
    _git(repo, "checkout", "-q", "--detach")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge ref", head)
    merge_ref = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", branch)
    add("later.py")
    _git(repo, "update-ref", "refs/remotes/origin/main", branch)
    _git(repo, "checkout", "-q", merge_ref)

    event = {"pull_request": {"base": {"ref": "main", "sha": opened_at}, "head": {"sha": head}}}
    meta = prc.pr_meta_from_event(event)
    assert prc.changed_files(meta["pr_base_ref"], repo, meta["pr_base_sha"]) == ["mine.py"]
    assert "theirs.py" in prc.changed_files("main", repo, opened_at)


def test_gitlab_merged_results_checkout_judges_only_the_merge_request(tmp_path, monkeypatch):
    """merged results pipeline 的 HEAD 是合併結果，含 target branch 上別人的變更。"""
    repo, _ = _repo(tmp_path)
    (repo / ".project-policy.yml").write_text(
        "policy_profile: flat\npolicy_version: 1.0.0\ncode_paths: ['**/*.py']\n", encoding="utf-8"
    )
    (repo / "README.md").write_text("see `a.py`\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature/x")
    (repo / "src").mkdir()
    (repo / "src" / "mine.py").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "mine")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach", fork)
    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "9-other.md").write_text("---\ntype: fix\n---\nx\n", encoding="utf-8")
    (repo / "a.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "theirs")
    target = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merged result", head)
    for name, value in {
        "CI_MERGE_REQUEST_IID": "3", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": fork, "CI_MERGE_REQUEST_SOURCE_BRANCH_SHA": head,
        "CI_MERGE_REQUEST_TARGET_BRANCH_SHA": target,
        "CI_COMMIT_SHA": _git(repo, "rev-parse", "HEAD"),
    }.items():
        monkeypatch.setenv(name, value)
    context = cli.build_context(argparse.Namespace(
        repo=str(repo), pr_title=None, pr_body=None, pr_labels=None,
        pr_base_ref=None, pr_head_ref=None, repo_visibility=None, only=None,
    ))
    assert context.changes_known
    assert context.changed_files == ["src/mine.py"]
    assert R09CodeChangelogSync().check(context).status == Status.FAIL
    # README 指向的檔案是 target 上別人刪的。
    assert R22DocReference().check(context).status == Status.WARN


def test_merge_ref_of_a_shallow_clone_still_shows_the_pr_changes(tmp_path):
    """fetch-depth: 2 看得到 merge ref 的兩個 parent，但看不到 PR 與 base 的分岔點。"""
    (tmp_path / "origin").mkdir()
    origin, _ = _repo(tmp_path / "origin")
    _git(origin, "branch", "-M", "main")
    _git(origin, "checkout", "-qb", "feature/x")
    for name in ("mine.py", "main.py"):
        if name == "main.py":
            head = _git(origin, "rev-parse", "HEAD")
            _git(origin, "checkout", "-q", "main")
        (origin / name).write_text("x\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", name)
    _git(origin, "checkout", "-qb", "merge-ref")
    _git(origin, "merge", "-q", "--no-ff", "-m", "merge ref", head)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth=2", "-b", "merge-ref", origin.as_uri(), str(clone))
    _git(clone, "update-ref", "refs/remotes/origin/main", "HEAD^1")
    assert prc.changes_known("main", clone, head_sha=head)
    assert prc.changed_files("main", clone) == ["mine.py"]
