"""#96：PR 範圍內每個 commit 新增的內容與 commit 身分都要掃，不只掃 head 樹。

機密樣本一律在執行期組出來：本檔不在 R-21 的自我豁免清單內。
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from policy_check import cli
from policy_check import config as cfg
from policy_check.rules._secret_scan_config import load_baseline
from policy_check.rules.base import RuleContext, Status
from policy_check.rules.r21_secret_scan import R21SecretScan

ROOT = Path(__file__).resolve().parent.parent
USER = "somebody"
HOME = "/".join(("", "home", USER, ""))
TOKEN = "gh" + "p_" + "A1" * 18
EMPLOYER = load_baseline()["markers"][0]
EMPLOYER_EMAIL = f"dev@{EMPLOYER}.example"
CLEAN_EMAIL = "dev@example.com"


class Repo:
    def __init__(self, root: Path, tier: str = "shareable", extra: str = ""):
        self.root = root
        root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.write(".project-policy.yml",
                   f"policy_profile: flat\npolicy_version: {version}\ntier: {tier}\n{extra}")
        self.write("old.txt", f"intro\nsee {HOME}notes\n")
        self.commit("init")
        self.publish_main()
        self.git("checkout", "-q", "-b", "feature/x")

    def git(self, *args: str, author: str = CLEAN_EMAIL, committer: str = CLEAN_EMAIL) -> str:
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "dev", "GIT_AUTHOR_EMAIL": author,
            "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": committer,
        }
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()

    def write(self, name, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message: str, **identity: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, **identity)
        return self.git("rev-parse", "HEAD")

    def add_then_delete(self, name, text: str) -> str:
        self.write(name, text)
        added = self.commit("add")
        (self.root / name).unlink()
        self.commit("delete")
        return added

    def publish_main(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "main")

    def drop_old_hit(self) -> None:
        """清掉 base 就有的命中，讓後續判定只取決於 PR 範圍。"""
        self.write("old.txt", "intro\n")
        self.commit("clean")

    def check(self, *, visibility="public", labels=(), **overrides):
        context = {
            "repo_root": self.root, "profile": "flat", "policy_version": "1.0.0",
            "config": cfg.load(self.root), "repo_visibility": visibility,
            "pr_labels": list(labels), "pr_base_ref": "main", "pr_head_ref": "feature/x",
        }
        return R21SecretScan().check(RuleContext(**{**context, **overrides}))


@pytest.fixture
def repo(tmp_path) -> Repo:
    made = Repo(tmp_path / "repo")
    made.drop_old_hit()
    return made


def _assert_redacted(result) -> None:
    report = result.message + result.detail
    for secret in (USER, TOKEN, EMPLOYER, "dev@"):
        assert secret not in report


# 內容：新增後又刪除

@pytest.mark.parametrize("secret, detector", [
    (HOME, "structural"), (TOKEN, "credential"), (EMPLOYER, "marker"),
])
def test_content_added_then_deleted_inside_the_pr_fails(repo, secret, detector):
    sha = repo.add_then_delete("prompts/worker.md", f"title\n\nuse {secret}\n")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} prompts/worker.md:3 {detector}"
    assert f"{detector}:1" in result.message
    assert "Deleting the file in a later commit is NOT enough" in result.message
    assert "rewrite the branch history" in result.message
    assert "refs/pull" in result.message
    _assert_redacted(result)


def test_clean_range_passes_and_names_what_was_scanned(repo):
    repo.write("a.txt", "fine\n")
    repo.commit("a")
    result = repo.check()
    assert result.status == Status.PASS
    assert "2 PR commit(s)" in result.message


def test_cleanup_pr_that_only_removes_old_content_passes(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("old.txt", f"new intro\nsee {HOME}notes\n")
    repo.commit("edit another line")
    repo.git("mv", "old.txt", "moved.txt")
    repo.commit("move")
    (repo.root / "moved.txt").unlink()
    repo.commit("remove")
    assert repo.check().status == Status.PASS


def test_changing_a_line_that_still_leaks_is_new_content(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("old.txt", f"intro\nsee {HOME}notes and {HOME}more\n")
    sha = repo.commit("extend the leak")
    repo.write("old.txt", "intro\n")
    repo.commit("clean")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} old.txt:2 structural"


def test_merging_main_does_not_report_what_main_already_has(repo):
    repo.git("checkout", "-q", "main")
    repo.write("from-main.txt", f"{HOME}x\n")
    repo.commit("main adds", author=EMPLOYER_EMAIL)
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("merge", "-q", "--no-ff", "-m", "merge main", "main")
    (repo.root / "from-main.txt").unlink()
    repo.commit("drop")
    assert repo.check().status == Status.PASS


def test_content_added_by_the_merge_commit_itself_is_reported(repo):
    repo.git("checkout", "-q", "main")
    repo.write("other.txt", "x\n")
    repo.commit("main moves")
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "main")
    repo.write("other.txt", f"x\n{HOME}y\n")
    sha = repo.commit("merge main")
    repo.write("other.txt", "x\n")
    repo.commit("clean")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} other.txt:2 structural"


def test_range_uses_the_same_path_exemptions_as_the_tree_scan(tmp_path):
    repo = Repo(tmp_path / "repo", extra="secret_scan:\n  allow: ['docs/**']\n")
    repo.drop_old_hit()
    for name in ("docs/a.md", "logo.png", "node_modules/m.js",
                 "tests/fixtures/secret-scan/a.txt"):
        repo.add_then_delete(name, f"{HOME}x\n")
    assert repo.check().status == Status.PASS
    # 從豁免路徑搬到會被掃描的路徑，就是新的曝光。
    repo.write("docs/b.md", f"{HOME}x\n")
    repo.commit("allowed")
    repo.git("mv", "docs/b.md", "b.md")
    sha = repo.commit("move out")
    (repo.root / "b.md").unlink()
    repo.commit("delete")
    assert repo.check().detail == f"{sha[:12]} b.md:1 structural"


@pytest.mark.parametrize("name", ['say "hi" 中文.txt', "tab\tname.txt", "new\nline.txt"])
def test_unusual_file_names_are_scanned_and_stay_on_one_line(repo, name):
    repo.add_then_delete(name, f"{HOME}x\n")
    result = repo.check()
    assert result.status == Status.FAIL
    assert len(result.detail.splitlines()) == 1


def test_non_utf8_file_name_is_scanned(repo):
    name = os.fsdecode(b"caf\xe9.txt")
    try:
        repo.add_then_delete(name, f"{HOME}x\n")
    except OSError:
        pytest.skip("filesystem rejects non-UTF-8 names")
    result = repo.check()
    assert result.status == Status.FAIL
    result.detail.encode("utf-8")


def test_diff_attributes_cannot_hide_content(repo):
    repo.write(".gitattributes", "*.txt -diff\n*.md binary\n")
    repo.commit("attributes")
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    repo.add_then_delete("b.md", f"{HOME}y\n")
    assert "structural:2" in repo.check().message


def test_range_detail_is_capped_but_counts_are_complete(repo):
    repo.add_then_delete("many.txt", "".join(f"{HOME}{n}\n" for n in range(30)))
    result = repo.check()
    assert "structural:30" in result.message
    assert len(result.detail.splitlines()) == 20


# commit 身分

@pytest.mark.parametrize("identity, role", [
    ({"author": EMPLOYER_EMAIL}, "author"),
    ({"committer": EMPLOYER_EMAIL}, "committer"),
    ({"author": EMPLOYER_EMAIL, "committer": EMPLOYER_EMAIL.upper()}, "author+committer"),
])
def test_employer_identity_in_the_range_fails_for_shareable(repo, identity, role):
    sha = repo.commit("work", **identity)
    repo.commit("later clean commit")
    result = repo.check(visibility="private")
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} {role} identity"
    assert "identity:1" in result.message
    assert "rewrite the branch history" in result.message
    _assert_redacted(result)


@pytest.mark.parametrize("visibility, status", [
    ("public", Status.WARN), (None, Status.WARN),
    ("private", Status.PASS), ("internal", Status.PASS),
])
def test_identity_verdict_for_non_shareable_follows_visibility(tmp_path, visibility, status):
    repo = Repo(tmp_path / "repo", tier="work")
    repo.drop_old_hit()
    repo.commit("work", author=EMPLOYER_EMAIL)
    assert repo.check(visibility=visibility).status == status


def test_identity_uses_the_repo_marker_settings(tmp_path):
    extra = (
        "secret_scan:\n  allow: [.project-policy.yml]\n"
        f"  markers: [acme9000]\n  public_names: [{EMPLOYER}]\n"
    )
    repo = Repo(tmp_path / "repo", extra=extra)
    repo.drop_old_hit()
    repo.commit("public name", author=EMPLOYER_EMAIL)
    assert repo.check().status == Status.PASS
    repo.commit("repo marker", author="dev@acme9000.example")
    assert repo.check().status == Status.FAIL


def test_identity_ignores_commits_already_in_base(repo):
    repo.git("checkout", "-q", "main")
    repo.commit("old work", author=EMPLOYER_EMAIL)
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("rebase", "-q", "main")
    assert repo.check().status == Status.PASS


def test_mailmap_does_not_hide_the_raw_identity(repo):
    repo.write(".mailmap", f"dev <{CLEAN_EMAIL}> <{EMPLOYER_EMAIL}>\n")
    # .mailmap 本身會命中 tree scan；只看 commit 身分是否仍被回報。
    repo.commit("map", author=EMPLOYER_EMAIL)
    assert "identity:1" in repo.check().message


# 範圍的起訖與缺 context

def _synthetic_merge(repo: Repo, **identity: str) -> str:
    head = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "--detach", "main")
    repo.git("merge", "-q", "--no-ff", "-m", "synthetic", "feature/x", **identity)
    return head


def test_platform_merge_commit_is_not_part_of_the_pr(repo):
    head = _synthetic_merge(repo, author=EMPLOYER_EMAIL, committer=EMPLOYER_EMAIL)
    result = repo.check(pr_head_sha=head)
    assert result.status == Status.PASS
    assert f"..{head[:12]}" in result.message


def test_range_behind_a_platform_merge_commit_is_scanned(repo):
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    assert repo.check(pr_head_sha=_synthetic_merge(repo)).status == Status.FAIL


def test_base_sha_is_used_when_the_provider_gives_one(repo):
    base = repo.git("rev-parse", "main")
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    assert repo.check(pr_base_sha=base).status == Status.FAIL


@pytest.mark.parametrize("overrides, reason", [
    ({"pr_base_ref": "gone"}, "base commit is not in this clone"),
    ({"pr_base_ref": None}, "base is unknown"),
])
def test_unknown_base_warns_instead_of_passing(repo, overrides, reason):
    result = repo.check(**overrides)
    assert result.status == Status.WARN
    assert "NOT evaluated" in result.message
    assert reason in result.message


def test_unknown_head_scans_what_is_here_but_does_not_pass(repo):
    result = repo.check(pr_head_sha="0" * 39 + "1")
    assert result.status == Status.WARN
    assert "is not in this clone" in result.message


def test_shallow_clone_warns_instead_of_passing(repo, tmp_path):
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    repo.commit("tip")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", "--no-single-branch",
         repo.root.as_uri(), str(clone)],
        check=True, capture_output=True,
    )
    repo.root = clone
    result = repo.check()
    assert result.status == Status.WARN
    assert "shallow clone" in result.message
    assert "fetch-depth: 0" in result.message


def test_tree_hit_still_fails_when_the_range_is_unknown(tmp_path):
    repo = Repo(tmp_path / "repo")
    result = repo.check(pr_base_ref="gone")
    assert result.status == Status.FAIL
    assert "NOT evaluated" in result.message


def test_without_pr_context_only_the_tree_is_scanned_and_the_message_says_so(repo):
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    result = repo.check(pr_base_ref=None, pr_head_ref=None)
    assert result.status == Status.PASS
    assert "PR commit range not evaluated (no PR context)" in result.message


def test_exemption_label_still_applies_to_the_range(repo):
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    result = repo.check(labels=["policy-exempt:secret-scan"])
    assert result.status == Status.SKIP
    assert result.exempt_label == "policy-exempt:secret-scan"


def test_pull_request_event_fails_end_to_end_without_leaking(repo, monkeypatch, capsys):
    for name in ("CI_MERGE_REQUEST_IID", "GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY",
                 "POLICY_PR_LABELS_FILE"):
        monkeypatch.delenv(name, raising=False)
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    repo.commit("work", author=EMPLOYER_EMAIL)
    head = _synthetic_merge(repo)
    event = repo.root.parent / "event.json"
    event.write_text(json.dumps({
        "pull_request": {
            "number": 1, "title": "fix: x", "body": "", "labels": [],
            "base": {"ref": "main"}, "head": {"ref": "feature/x", "sha": head},
        },
        "repository": {"visibility": "private"},
    }), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert cli.main(["--repo", str(repo.root), "--only", "R-21"]) == 1
    out = capsys.readouterr().out
    assert "structural:1" in out and "identity:1" in out
    assert HOME not in out and EMPLOYER not in out


# 範本與 marker 清單一致

def test_agent_template_contains_no_baseline_marker():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").lower()
    assert [m for m in load_baseline()["markers"] if m in text] == []


def test_this_repository_has_no_tree_findings():
    result = R21SecretScan().check(RuleContext(
        repo_root=ROOT, profile="flat", policy_version="1.0.0",
        config=cfg.load(ROOT), repo_visibility="public",
    ))
    assert result.status == Status.PASS, result.detail
