"""#84：缺 context 不得回報 pass、verdict 必須出現在 log、labels 來源必須可追溯。"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from policy_check import cli, pr_context
from policy_check.report import emit
from policy_check.rules._doc_links import resolve_base
from policy_check.rules.base import RuleContext, RuleResult, Status, not_evaluated
from policy_check.rules.r09_code_changelog_sync import R09CodeChangelogSync
from policy_check.rules.r11_pr_body_checklist import R11PrBodyChecklist
from policy_check.rules.r18_docs_sync import R18DocsSync
from policy_check.rules.r24_moc_alignment import R24MocAlignment

ROOT = Path(__file__).resolve().parent.parent
PR_RULES = ("R-09", "R-10", "R-11", "R-12", "R-17", "R-18")


@pytest.fixture(autouse=True)
def isolate_provider(monkeypatch):
    for name in (
        "CI_MERGE_REQUEST_IID", "GITHUB_EVENT_PATH", "POLICY_PR_LABELS_FILE",
    ):
        monkeypatch.delenv(name, raising=False)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    (root / ".project-policy.yml").write_text(
        f"policy_profile: flat\npolicy_version: {version}\n", encoding="utf-8"
    )
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def _event(repo: Path, monkeypatch, *, labels=(), body="text", number=7) -> None:
    path = repo.parent / "event.json"
    path.write_text(json.dumps({
        "pull_request": {
            "number": number, "title": "fix: x", "body": body,
            "labels": [{"name": name} for name in labels],
            "base": {"ref": "main"}, "head": {"ref": "feature/x", "sha": "b" * 40},
        },
        "repository": {"visibility": "public"},
    }), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))


def _live(repo: Path, monkeypatch, payload) -> None:
    path = repo.parent / "labels.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("POLICY_PR_LABELS_FILE", str(path))


# --- 陷阱 1：缺 context ---------------------------------------------------------

def test_bare_run_marks_every_pr_rule_as_not_evaluated(repo, capsys):
    cli.main(["--repo", str(repo), "--only", ",".join(PR_RULES)])
    out = capsys.readouterr().out
    assert "- pass: 0" in out
    assert f"- skip (not evaluated): {len(PR_RULES)}" in out
    assert "PR context: none" in out
    for rule_id in PR_RULES:
        assert f"{rule_id} — skip" in out


def test_exempt_and_unevaluated_skips_are_counted_apart(capsys):
    emit([
        RuleResult("R-17", Status.SKIP, "exempt", exempt_label="policy-exempt:issue-link"),
        not_evaluated("R-10", "PR context (title)"),
    ])
    out = capsys.readouterr().out
    assert "- skip (exempt): 1" in out
    assert "- skip (not evaluated): 1" in out


def test_empty_pr_body_is_known_context_not_missing_context(repo, monkeypatch):
    _event(repo, monkeypatch, body=None)
    context = cli.build_context(_args(repo))
    assert context.pr_body == ""


@pytest.mark.parametrize("rule", [R09CodeChangelogSync, R18DocsSync])
def test_uncomputable_diff_in_a_pr_warns_instead_of_passing(tmp_path, rule):
    context = RuleContext(
        repo_root=tmp_path, profile="flat", policy_version="1.0.0",
        config={"code_paths": ["**/*.py"]}, provider="github", changes_known=False,
    )
    result = rule().check(context)
    assert result.status == Status.WARN
    assert "not evaluated" in result.message
    assert result.unevaluated_part == "PR change set"


def test_changes_known_distinguishes_empty_diff_from_missing_base(repo):
    assert pr_context.changes_known("main", repo) is True
    assert pr_context.changed_files("main", repo) == []
    assert pr_context.changes_known("does-not-exist", repo) is False
    assert pr_context.changes_known(None, repo) is False


def _symbol_removing_branch(repo: Path) -> None:
    """main 有 `compute_total` 且 README 引用它；目前分支刪掉它但沒改 README。"""
    (repo / "README.md").write_text("Call `compute_total` first.\n", encoding="utf-8")
    (repo / "api.py").write_text("def compute_total():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-qb", "feature/x")
    (repo / "api.py").write_text("", encoding="utf-8")
    _git(repo, "commit", "-qam", "remove")


def test_r22_names_the_part_a_bare_run_cannot_see(repo, monkeypatch, capsys):
    _symbol_removing_branch(repo)
    assert cli.main(["--repo", str(repo), "--only", "R-22"]) == 0
    out = capsys.readouterr().out
    assert "- pass: 1 (1 only partly evaluated)" in out
    assert "> NOT evaluated: R-22 (symbols removed by this change)" in out

    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("see `gone.py`\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "docs")
    assert cli.main(["--repo", str(repo), "--only", "R-22"]) == 0
    out = capsys.readouterr().out
    assert "pre-existing" not in out
    assert (
        "R-22 (whether dangling references are new, symbols removed by this change)" in out
    )

    monkeypatch.setattr(pr_context, "load_pr_meta", lambda: {
        "provider": "github", "pr_base_ref": "main", "pr_head_ref": "feature/x",
    })
    assert cli.main(["--repo", str(repo), "--only", "R-22"]) == 1


def test_r22_does_not_pass_a_pr_whose_base_is_missing(repo, monkeypatch, capsys):
    _symbol_removing_branch(repo)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    _git(repo, "branch", "-D", "main")
    _event(repo, monkeypatch)
    cli.main(["--repo", str(repo), "--only", "R-22"])
    out = capsys.readouterr().out
    assert "R-22 — warn" in out and "not evaluated" in out


def test_r22_uses_the_base_commit_gitlab_provides(repo, monkeypatch):
    _symbol_removing_branch(repo)
    base = _git(repo, "rev-parse", "main")
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    _git(repo, "branch", "-D", "main")
    monkeypatch.setenv("CI_MERGE_REQUEST_IID", "3")
    monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "main")
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", base)
    assert cli.main(["--repo", str(repo), "--only", "R-22"]) == 1


MOC = "moc:\n  map: docs/MOC.md\n"


def _breaking_branch(repo: Path) -> None:
    """目前分支刪掉一個被引用的 symbol、一個被連結的檔案與一份地圖上的 plan。"""
    for name, text in {
        ".project-policy.yml": (repo / ".project-policy.yml").read_text(encoding="utf-8") + MOC,
        "README.md": "Call `compute_total`, see `api_old.py`.\n",
        "api.py": "def compute_total():\n    return 1\n",
        "api_old.py": "", "docs/superpowers/plans/p.md": "plan\n",
        "docs/MOC.md": "[p](superpowers/plans/p.md)\n",
    }.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-qb", "feature/x")
    _break(repo)
    _git(repo, "commit", "-qam", "remove")


def _break(repo: Path) -> None:
    (repo / "api.py").write_text("", encoding="utf-8")
    (repo / "api_old.py").unlink()
    (repo / "docs/superpowers/plans/p.md").unlink()


def _pr(monkeypatch, **meta) -> None:
    monkeypatch.setattr(pr_context, "load_pr_meta", lambda: {
        "provider": "github", "pr_base_ref": "main", "pr_head_ref": "feature/x", **meta,
    })


DOC_RULES = ["--only", "R-22,R-24"]


@pytest.mark.parametrize("missing", ["head", "base", "merge base"])
def test_doc_rules_do_not_judge_a_checkout_that_is_not_the_pr(
    repo, monkeypatch, capsys, tmp_path, missing
):
    _breaking_branch(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _pr(monkeypatch, pr_head_sha=head)
    assert cli.main(["--repo", str(repo), *DOC_RULES]) == 1
    if missing == "head":           # pull_request_target 的預設 checkout
        _git(repo, "checkout", "-q", "main")
    elif missing == "base":
        _pr(monkeypatch, pr_head_sha=head, pr_base_sha="0" * 39 + "1")
    else:                           # 各自 depth=1 取得的 base 與 head
        clone = tmp_path / "clone"
        _git(tmp_path, "clone", "-q", "--depth=1", "--no-single-branch", repo.as_uri(), str(clone))
        repo = clone
    capsys.readouterr()
    assert cli.main(["--repo", str(repo), *DOC_RULES]) == 0
    out = capsys.readouterr().out
    assert "R-22 — warn" in out and "R-24 — warn" in out
    assert "symbols removed by this change)" in out
    assert "R-24 (whether dangling references are new)" in out


def test_r24_names_what_a_bare_run_cannot_tell(repo, capsys):
    _breaking_branch(repo)
    assert cli.main(["--repo", str(repo), "--only", "R-24"]) == 0
    assert "> NOT evaluated: R-24 (whether dangling references are new)" in capsys.readouterr().out


def test_stale_local_branch_does_not_replace_the_remote_base(repo):
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "newer")
    newer = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", newer)
    _git(repo, "checkout", "-qb", "feature/x")
    _git(repo, "branch", "-f", "main", fork)
    assert resolve_base(repo, "main") == newer
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert resolve_base(repo, "main") == fork


@pytest.mark.parametrize("in_pr", [False, True])
def test_r24_reports_unknown_static_freshness(tmp_path, in_pr):
    context = RuleContext(
        repo_root=tmp_path, profile="flat", policy_version="1.0.0",
        config={"moc": {"static": "MOC.md", "triggers": ["src/**"]}},
        provider="github" if in_pr else None, changes_known=False,
    )
    result = R24MocAlignment().check(context)
    assert result.unevaluated_part == "static MOC freshness"
    assert result.status == (Status.WARN if in_pr else Status.PASS)


def test_r21_names_the_unscanned_commit_range(repo, capsys):
    cli.main(["--repo", str(repo), "--only", "R-21"])
    assert "> NOT evaluated: R-21 (PR commit range)" in capsys.readouterr().out


def test_diff_of_another_commit_is_not_taken_for_the_pr(repo):
    main = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature/x")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "pr")
    head = _git(repo, "rev-parse", "HEAD")
    assert pr_context.changes_known("main", repo, None, head) is True
    _git(repo, "checkout", "-q", main)  # pull_request_target 的預設 checkout
    assert pr_context.changes_known("main", repo, None, head) is False


@pytest.mark.parametrize(("name", "extra", "expected"), [
    ("absent", {}, Status.SKIP),
    ("empty", {"CI_MERGE_REQUEST_DESCRIPTION": ""}, Status.PASS),
    ("cut", {
        "CI_MERGE_REQUEST_DESCRIPTION": "- [x] a",
        "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED": "true",
    }, Status.WARN),
    ("cut after an unchecked box", {
        "CI_MERGE_REQUEST_DESCRIPTION": "- [ ] a",
        "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED": "true",
    }, Status.FAIL),
])
def test_gitlab_description_is_not_assumed_complete(repo, monkeypatch, name, extra, expected):
    for key in ("CI_MERGE_REQUEST_DESCRIPTION", "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CI_MERGE_REQUEST_IID", "3")
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    assert R11PrBodyChecklist().check(cli.build_context(_args(repo))).status == expected


def test_empty_cli_options_are_not_a_pr(repo):
    args = _args(repo)
    args.pr_title = args.pr_body = args.pr_base_ref = args.pr_head_ref = ""
    context = cli.build_context(args)
    assert not context.has_pr_context
    args.pr_title = "fix: x"
    assert cli.build_context(args).pr_body == ""


# --- 陷阱 2：labels ------------------------------------------------------------

def _args(repo: Path):
    import argparse
    return argparse.Namespace(
        repo=str(repo), pr_title=None, pr_body=None, pr_labels=None,
        pr_base_ref=None, pr_head_ref=None, repo_visibility=None, only=None,
    )


def test_live_labels_replace_a_stale_event_snapshot(repo, monkeypatch):
    _event(repo, monkeypatch, labels=[])
    _live(repo, monkeypatch, {
        "pull_number": 7, "fetched_at": "2026-01-01T00:00:00Z",
        "labels": ["policy-exempt:issue-link"],
    })
    context = cli.build_context(_args(repo))
    assert context.pr_labels == ["policy-exempt:issue-link"]
    assert context.labels_source == "live GitHub API at 2026-01-01T00:00:00Z"


def test_live_labels_also_remove_a_withdrawn_exemption(repo, monkeypatch):
    _event(repo, monkeypatch, labels=["wip"])
    _live(repo, monkeypatch, {"pull_number": 7, "labels": []})
    assert cli.build_context(_args(repo)).pr_labels == []


@pytest.mark.parametrize("payload", [
    "not json", [], {"pull_number": 8, "labels": ["wip"]}, {"labels": ["wip"]},
    {"pull_number": 7, "labels": "wip"}, {"pull_number": 7, "labels": [1]},
])
def test_unusable_live_labels_fall_back_to_the_snapshot_and_say_so(repo, monkeypatch, payload):
    _event(repo, monkeypatch, labels=["bug"])
    _live(repo, monkeypatch, payload)
    context = cli.build_context(_args(repo))
    assert context.pr_labels == ["bug"]
    assert "live lookup unavailable" in context.labels_source


def test_missing_live_labels_file_falls_back(repo, monkeypatch):
    _event(repo, monkeypatch, labels=["bug"])
    monkeypatch.setenv("POLICY_PR_LABELS_FILE", str(repo / "absent.json"))
    context = cli.build_context(_args(repo))
    assert context.pr_labels == ["bug"]
    assert "live lookup unavailable" in context.labels_source


def test_caller_workflow_reevaluates_when_rule_inputs_change():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/policy-check.yml").read_text(encoding="utf-8")
    )
    triggers = workflow[True]["pull_request"]["types"]  # YAML 1.1 把 `on` 解析成 True
    assert {"opened", "synchronize", "reopened", "edited", "labeled", "unlabeled"} <= set(triggers)


def test_label_token_is_scoped_to_its_own_step_and_adds_no_permission():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/reusable-policy-check.yml").read_text(encoding="utf-8")
    )
    # 多要一項權限會讓只給 contents: read 的 caller 在啟動時就失敗。
    assert workflow["permissions"] == {"contents": "read"}
    holders = [
        step["name"] for step in workflow["jobs"]["check"]["steps"]
        if "github.token" in json.dumps(step.get("env", {}))
    ]
    assert holders == ["Read live PR labels"]


def _run_label_step(tmp_path: Path, gh_script: str) -> tuple[subprocess.CompletedProcess, Path]:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/reusable-policy-check.yml").read_text(encoding="utf-8")
    )
    step = next(
        s for s in workflow["jobs"]["check"]["steps"] if s.get("name") == "Read live PR labels"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/usr/bin/env bash\n{gh_script}\n", encoding="utf-8")
    gh.chmod(0o755)
    target = tmp_path / "labels.json"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}", "PR_REPOSITORY": "o/r",
            "PR_NUMBER": "7", "LABELS_FILE": str(target),
        },
        capture_output=True, text=True, check=False,
    )
    return result, target


def test_label_step_writes_what_the_engine_reads(tmp_path):
    result, target = _run_label_step(tmp_path, r"printf 'wip\npolicy-exempt:issue-link\n'")
    assert result.returncode == 0, result.stderr
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["pull_number"] == 7
    assert payload["labels"] == ["wip", "policy-exempt:issue-link"]


def test_label_step_reports_an_empty_label_set_as_known(tmp_path):
    _result, target = _run_label_step(tmp_path, "true")
    assert json.loads(target.read_text(encoding="utf-8"))["labels"] == []


def test_label_step_degrades_without_failing_the_job(tmp_path):
    result, target = _run_label_step(tmp_path, "exit 1")
    assert result.returncode == 0
    assert "Live PR labels unavailable" in result.stdout
    assert not target.exists()


# --- 陷阱 3：verdict 可見性 -----------------------------------------------------

def test_step_summary_does_not_replace_stdout(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert emit([RuleResult("R-17", Status.FAIL, "broken")]) == 1
    out = capsys.readouterr().out
    assert "R-17 — fail" in out
    assert summary.read_text(encoding="utf-8") == out


def test_actions_log_annotates_each_failure(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    emit([
        RuleResult("R-10", Status.FAIL, "bad title\n100%"),
        RuleResult("R-17", Status.WARN, "advisory"),
    ])
    annotations = [l for l in capsys.readouterr().out.splitlines() if l.startswith("::error")]
    assert annotations == ["::error title=policy-check R-10::bad title%0A100%25"]


def test_report_text_cannot_inject_workflow_commands(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    emit([RuleResult("R-11", Status.FAIL, "unchecked", detail="::add-mask::x")])
    lines = capsys.readouterr().out.splitlines()
    token = lines[0].removeprefix("::stop-commands::")
    assert len(token) == 32
    assert lines.index("::add-mask::x") < lines.index(f"::{token}::")


def test_report_header_binds_revision_and_context(repo, monkeypatch, capsys):
    _event(repo, monkeypatch, labels=["bug"])
    cli.main(["--repo", str(repo), "--only", "R-10"])
    out = capsys.readouterr().out
    assert _git(repo, "rev-parse", "HEAD") in out
    assert "PR head " + "b" * 40 in out
    assert "PR context: GitHub pull_request event" in out
    assert "PR labels: 1 from GitHub event snapshot" in out


def test_engine_checkout_does_not_make_the_tree_dirty(repo):
    (repo / ".policy-engine").mkdir()
    (repo / ".policy-engine" / "x").write_text("x", encoding="utf-8")
    assert pr_context.tested_revision(repo) == _git(repo, "rev-parse", "HEAD")


def test_revision_describes_the_tree_before_the_rules_ran(repo, capsys):
    """規則會執行 repo 宣告的命令；命令留下的檔案不是被測內容。"""
    (repo / ".project-policy.yml").write_text(
        (repo / ".project-policy.yml").read_text(encoding="utf-8")
        + "generated_facts:\n  - {command: 'touch left-behind', reflected_in: README.md, marker: m}\n",
        encoding="utf-8",
    )
    _git(repo, "commit", "-qam", "config")
    cli.main(["--repo", str(repo), "--only", "R-26"])
    assert (repo / "left-behind").exists()
    assert "uncommitted changes" not in capsys.readouterr().out


@pytest.mark.parametrize("show_untracked", ["normal", "no"])
def test_dirty_tree_is_not_reported_as_the_commit(repo, show_untracked):
    _git(repo, "config", "status.showUntrackedFiles", show_untracked)
    (repo / "new.txt").write_text("x", encoding="utf-8")
    assert pr_context.tested_revision(repo).endswith("+ uncommitted changes")


# --- 本機關卡 -------------------------------------------------------------------

def _r09(repo: Path, capsys, *extra: str) -> tuple[int, str]:
    code = cli.main(["--repo", str(repo), "--only", "R-09", "--worktree", *extra])
    return code, capsys.readouterr().out


@pytest.mark.parametrize("stage", ["untracked", "staged", "committed"])
def test_worktree_sees_a_code_change_at_every_stage(repo, capsys, stage):
    _git(repo, "checkout", "-qb", "feature/x")
    assert _r09(repo, capsys)[0] == 0
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    if stage != "untracked":
        _git(repo, "add", ".")
    if stage == "committed":
        _git(repo, "commit", "-qm", "code")
    code, out = _r09(repo, capsys)
    assert code == 1 and "R-09 — fail" in out
    assert "PR context: local working tree against origin/main" in out

    (repo / "changelog.d").mkdir()
    (repo / "changelog.d" / "1-x.md").write_text("---\ntype: fix\n---\nx\n", encoding="utf-8")
    assert _r09(repo, capsys)[0] == 0


def test_worktree_scans_a_new_file_before_git_add(repo, capsys):
    _git(repo, "checkout", "-qb", "feature/x")
    home = "/" + "home/someone/"  # 組字串，避免本 repo 自己的 R-21 命中
    (repo / "notes.txt").write_text(f"see {home}x\n", encoding="utf-8")

    assert cli.main(["--repo", str(repo), "--only", "R-21", "--worktree"]) == 1
    assert "notes.txt:1 structural" in capsys.readouterr().out

    (repo / ".gitignore").write_text("notes.txt\n", encoding="utf-8")
    assert cli.main(["--repo", str(repo), "--only", "R-21", "--worktree"]) == 0


def test_worktree_ignores_what_only_the_base_changed(repo, capsys):
    _git(repo, "checkout", "-qb", "feature/x")
    _git(repo, "checkout", "-q", "main")
    (repo / "theirs.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "theirs")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "-q", "feature/x")
    assert _r09(repo, capsys)[0] == 0


def test_worktree_without_a_base_is_not_a_pass(repo, capsys):
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    code, out = _r09(repo, capsys)
    assert code == 0 and "R-09 — warn" in out and "not evaluated" in out


def test_worktree_doc_rules_name_the_uncommitted_part(repo, capsys):
    _breaking_branch(repo)
    _git(repo, "reset", "-q", "--hard", "main")
    args = ["--repo", str(repo), *DOC_RULES, "--worktree"]
    assert cli.main(args) == 0
    assert "NOT evaluated" not in capsys.readouterr().out
    _break(repo)
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "R-22 — warn" in out and "R-24 — warn" in out
    assert "> NOT evaluated: R-22 (uncommitted changes), R-24 (uncommitted changes)" in out


def test_worktree_says_when_it_guessed_the_base(repo, capsys):
    assert "(assumed: this clone does not record origin's default branch)" in _r09(repo, capsys)[1]
    assert "assumed" not in _r09(repo, capsys, "--pr-base-ref", "main")[1]
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert "assumed" not in _r09(repo, capsys)[1]


def test_worktree_conflicts_with_a_pr_event(repo, monkeypatch, capsys):
    _event(repo, monkeypatch)
    assert _r09(repo, capsys)[0] == 2
