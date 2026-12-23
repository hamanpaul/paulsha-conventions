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

    def git(self, *args: str, author: str = CLEAN_EMAIL, committer: str = CLEAN_EMAIL,
            name: str = "dev", when: str = "") -> str:
        env = {
            **os.environ,
            **({"GIT_COMMITTER_DATE": when} if when else {}),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": author,
            "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": committer,
        }
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()

    def write(self, name, text: str | bytes) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))

    def commit(self, message: str, **identity: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, **identity)
        return self.git("rev-parse", "HEAD")

    def add_then_delete(self, name, text: str | bytes) -> str:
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
], ids=["home", "token", "marker"])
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


def _rename_then_merge_leaking_main(repo: Repo) -> None:
    """分支把 old/ 改名為 new/，main 在 old/a.txt 帶入命中行，再把 main 併進分支。"""
    repo.git("checkout", "-q", "main")
    body = "".join(f"line {n}\n" for n in range(8))
    repo.write("old/a.txt", body)
    repo.commit("base file")
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("merge", "-q", "--no-ff", "-m", "sync", "main")
    repo.git("mv", "old", "new")
    repo.commit("rename")
    repo.git("checkout", "-q", "main")
    repo.write("old/a.txt", f"{body}{HOME}x\n")
    repo.commit("main leaks")
    repo.write("old/a.txt", body)
    repo.commit("main cleans")
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "main~1")


def test_merged_content_is_recognised_when_the_branch_renamed_the_file(repo):
    _rename_then_merge_leaking_main(repo)
    repo.commit("merge main while it leaks")
    assert HOME in (repo.root / "new/a.txt").read_text(encoding="utf-8")
    repo.git("merge", "-q", "--no-ff", "-m", "merge clean main", "main")
    assert repo.check().status == Status.PASS


def test_merge_commit_adding_its_own_line_to_a_renamed_file_is_reported(repo):
    _rename_then_merge_leaking_main(repo)
    repo.write("new/a.txt", (repo.root / "new/a.txt").read_text(encoding="utf-8") + f"{HOME}y\n")
    sha = repo.commit("merge main while it leaks")
    repo.write("new/a.txt", "clean\n")
    repo.commit("clean")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} new/a.txt:10 structural"


LEGACY_TEXT = [
    ("cp950", "\u5bb6\u76ee\u9304 "), ("latin-1", "caf\xe9 "), ("utf-16", "\u4e0a "),
    ("utf-16-le", ""),
]


@pytest.mark.parametrize("encoding, prefix", LEGACY_TEXT, ids=[case[0] for case in LEGACY_TEXT])
def test_text_that_is_not_utf8_is_scanned(repo, encoding, prefix):
    data = f"title\n{prefix}{HOME}x\n".encode(encoding)
    sha = repo.add_then_delete("notes.txt", data)
    assert repo.check().detail == f"{sha[:12]} notes.txt:2 structural"
    repo.write("kept.txt", data)
    repo.commit("keep")
    assert repo.check(pr_base_ref=None, pr_head_ref=None).detail == "kept.txt:2 structural"


def test_binary_content_is_not_read_but_the_message_says_so(repo):
    data = b"\x7fELF\x00\xff\xfe" + f"{HOME}x\n".encode()
    repo.write("tool", data)
    repo.commit("tool")
    result = repo.check()
    assert result.status == Status.PASS
    assert "1 binary file version(s) in PR commits not read" in result.message
    assert "1 tracked binary file(s) not read" in result.message
    repo.write("tool", "text\n")
    repo.commit("text")
    assert "tracked binary" not in repo.check().message


# 檔名與 commit 訊息

@pytest.mark.parametrize("name, shown", [
    (f"docs/{EMPLOYER}-notes.md", "docs/***-notes.md"),
    (f"img/{EMPLOYER}.png", "img/***.png"),
    (f"node_modules/{EMPLOYER}/a.js", "node_modules/***/a.js"),
], ids=["text", "binary", "vendored"])
def test_a_new_file_name_can_be_the_finding(repo, name, shown):
    sha = repo.add_then_delete(name, "clean\n")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} file name {shown} marker"
    _assert_redacted(result)


def test_paths_are_redacted_wherever_they_are_printed(repo):
    name = f"notes/{EMPLOYER}/a_{EMPLOYER}{HOME}x.md"
    sha = repo.add_then_delete(name, f"{HOME}x\n")
    result = repo.check()
    assert f"{sha[:12]} notes/***/a_******x.md:1 structural" in result.detail
    _assert_redacted(result)
    repo.write(name, f"{HOME}x\n")
    repo.commit("back")
    result = repo.check(pr_base_ref=None, pr_head_ref=None)
    assert result.detail == "notes/***/a_******x.md:1 structural"
    _assert_redacted(result)


def test_names_the_base_already_had_are_not_new(repo):
    repo.git("checkout", "-q", "main")
    repo.write(f"docs/{EMPLOYER}.md", "a\n")
    repo.commit("old name")
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("rebase", "-q", "main")
    repo.write(f"docs/{EMPLOYER}.md", "b\n")
    repo.commit("edit")
    repo.git("mv", "docs", "guide")
    repo.commit("move the directory")
    repo.git("rm", "-rq", "guide")
    repo.commit("remove")
    assert repo.check().status == Status.PASS


def test_commit_message_is_scanned(repo):
    message = f"fix: x\n\nran in {HOME}work\n\nCo-authored-by: P <1+p_{EMPLOYER}@example.com>"
    sha = repo.commit(message)
    repo.git("merge", "-q", "--no-ff", "-m", "clean merge", "main")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail.splitlines() == [
        f"{sha[:12]} message:3 structural", f"{sha[:12]} message:5 identity",
    ]
    _assert_redacted(result)


def test_message_signature_is_normal_in_a_private_work_repo_but_a_token_is_not(tmp_path):
    repo = Repo(tmp_path / "repo", tier="work")
    repo.drop_old_hit()
    repo.commit(f"fix: x\n\nSigned-off-by: P <{EMPLOYER_EMAIL}>")
    assert repo.check(visibility="private").status == Status.PASS
    assert repo.check(visibility="public").status == Status.WARN
    repo.commit(f"fix: y\n\n{TOKEN}")
    assert repo.check(visibility="private").status == Status.WARN


def test_marker_in_an_ordinary_message_line_is_reported_in_a_private_repo(tmp_path):
    repo = Repo(tmp_path / "repo", tier="work")
    repo.drop_old_hit()
    sha = repo.commit(f"fix: roll out to {EMPLOYER}")
    result = repo.check(visibility="private")
    assert result.status == Status.WARN
    assert result.detail == f"{sha[:12]} message:1 marker"


def test_signed_tag_embedded_in_a_merge_commit_is_scanned(repo, tmp_path):
    """合併簽章 tag 後，tagger 與 tag 訊息留在 merge commit 裡，刪掉 tag 也還在。"""
    signer = tmp_path / "signer"
    signer.write_text(
        "#!/bin/sh\ncat >/dev/null\n"
        "printf '\\n[GNUPG:] SIG_CREATED D 1 8 00 0 0\\n' >&2\n"
        "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n-----END PGP SIGNATURE-----\\n'\n",
        encoding="utf-8",
    )
    signer.chmod(0o755)
    repo.git("checkout", "-q", "-b", "side")
    repo.commit("side")
    repo.git("-c", f"gpg.program={signer}", "tag", "-s", "-u", "k", "v1",
             "-m", f"release\n\nbuilt in {HOME}x", committer=EMPLOYER_EMAIL)
    repo.git("checkout", "-q", "feature/x")
    repo.commit("work")
    repo.git("merge", "-q", "--no-ff", "-m", "merge v1", "v1")
    repo.git("tag", "-d", "v1")
    sha = repo.git("rev-parse", "HEAD")
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail.splitlines() == [
        f"{sha[:12]} mergetag tagger identity", f"{sha[:12]} mergetag message:3 structural",
    ]
    _assert_redacted(result)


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
    ({"author": f"1+dev_{EMPLOYER}@users.noreply.example"}, "author"),
    ({"name": f"dev ({EMPLOYER})"}, "author"),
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


def test_marker_inside_a_longer_word_is_not_an_identity(repo):
    repo.commit("work", author=f"dev@x{EMPLOYER}.example", committer=f"{EMPLOYER}0@example.com")
    assert repo.check().status == Status.PASS


def test_identity_accepts_a_repo_marker_that_starts_with_a_symbol(tmp_path):
    extra = "secret_scan:\n  allow: [.project-policy.yml]\n  markers: ['@acme.example']\n"
    repo = Repo(tmp_path / "repo", extra=extra)
    repo.drop_old_hit()
    repo.commit("work", author="dev@acme.example")
    assert repo.check().status == Status.FAIL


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


@pytest.mark.parametrize("missing", ["pr_head_sha", "pr_base_sha"])
def test_missing_provider_commit_is_not_replaced_by_another_revision(repo, missing):
    """HEAD 與 origin/main 都可用且範圍內有命中，但那不是 provider 指定的 revision。"""
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    assert repo.check().status == Status.FAIL
    result = repo.check(**{missing: "0" * 39 + "1"})
    assert result.status == Status.WARN
    assert "NOT evaluated" in result.message and result.detail == ""
    assert result.unevaluated_part == "PR commit range"


@pytest.mark.parametrize("ref", ["refs/heads/feature/x", "refs/remotes/origin/feature/x"])
def test_checkout_without_the_named_head_is_not_a_clean_range(repo, ref):
    repo.add_then_delete("a.txt", f"{HOME}x\n")
    head = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "main")
    repo.git("branch", "-D", "feature/x")
    repo.git("rm", "-q", "old.txt")
    repo.commit("clean")
    repo.git("update-ref", ref, head)
    result = repo.check()
    assert result.status == Status.WARN
    assert "HEAD does not contain the PR head branch" in result.message
    assert result.unevaluated_part == "PR commit range"
    repo.git("merge", "-q", "--no-ff", "-s", "ours", "-m", "synthetic", head)
    assert repo.check().status == Status.FAIL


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


@pytest.mark.parametrize("depth", [1, 2])
def test_truncated_base_does_not_turn_old_history_into_pr_commits(repo, tmp_path, depth):
    """完整 checkout 之後再 ``git fetch --depth=N`` base，是 CI 常見的寫法。"""
    repo.git("checkout", "-q", "main")
    repo.drop_old_hit()
    repo.commit("old work", author=EMPLOYER_EMAIL)
    repo.git("branch", "-f", "feature/x", "main")
    repo.git("checkout", "-q", "feature/x")
    repo.commit("clean feature")
    for step in range(3):
        repo.git("checkout", "-q", "main")
        repo.commit(f"main moves {step}")
    clone = tmp_path / "clone"
    url = repo.root.as_uri()
    subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "feature/x", url, str(clone)],
                   check=True, capture_output=True)
    repo.root = clone
    repo.git("fetch", "-q", f"--depth={depth}", "origin", "main:refs/remotes/origin/main")
    result = repo.check()
    assert result.status == Status.WARN
    assert "NOT evaluated: this is a shallow clone" in result.message
    assert result.detail == ""


def test_shallow_clone_that_holds_the_whole_range_is_scanned(repo, tmp_path):
    repo.git("checkout", "-q", "main")
    for step in range(4):
        repo.commit(f"older main {step}")
    repo.git("checkout", "-q", "-B", "feature/x")
    repo.write("a.txt", f"{HOME}x\n")
    sha = repo.commit("add", when="2040-01-01T00:00:00Z")
    repo.git("rm", "-q", "a.txt")
    repo.write("old.txt", "clean\n")
    repo.commit("delete", when="2040-01-02T00:00:00Z")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth=3", "--no-single-branch",
         repo.root.as_uri(), str(clone)],
        check=True, capture_output=True,
    )
    repo.root = clone
    assert (clone / ".git/shallow").exists()
    result = repo.check()
    assert result.status == Status.FAIL
    assert result.detail == f"{sha[:12]} a.txt:1 structural"


def test_shallow_ref_outside_the_pr_does_not_stop_the_scan(repo, tmp_path):
    sha = repo.add_then_delete("a.txt", f"{HOME}x\n")
    repo.git("checkout", "-q", "--orphan", "other")
    repo.commit("other 1")
    repo.commit("other 2")
    clone = tmp_path / "clone"
    url = repo.root.as_uri()
    subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "feature/x", url, str(clone)],
                   check=True, capture_output=True)
    base = repo.git("rev-parse", "main")
    repo.root = clone
    repo.git("fetch", "-q", "--depth=1", "origin", "other")
    assert (clone / ".git/shallow").exists()
    assert repo.check(pr_base_sha=base).detail == f"{sha[:12]} a.txt:1 structural"


def test_subdirectory_repo_uses_its_own_paths_and_scope(repo):
    """monorepo 子專案：allow list 與範圍都相對於 repo_root，與 tree 掃描一致。"""
    policy = (repo.root / ".project-policy.yml").read_text(encoding="utf-8")
    repo.write("proj/.project-policy.yml", f"{policy}secret_scan:\n  allow: ['docs/**']\n")
    repo.write("proj/a.txt", "x\n")
    repo.add_then_delete("proj/docs/a.md", f"{HOME}x\n")
    repo.add_then_delete("sibling/a.md", f"{HOME}x\n")
    repo.git("checkout", "-q", "-b", "side")
    repo.commit("side")
    repo.git("checkout", "-q", "feature/x")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
    repo.write("proj/docs/b.md", f"{HOME}y\n")
    repo.commit("merge commit touches an allow-listed file")
    top, repo.root = repo.root, repo.root / "proj"
    assert repo.check().status == Status.PASS
    repo.root = top
    sha = repo.add_then_delete("proj/src/a.txt", f"{HOME}z\n")
    repo.root = top / "proj"
    assert repo.check().detail == f"{sha[:12]} src/a.txt:1 structural"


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


# --worktree：尚未 commit 的內容

def _worktree(repo: Repo, capsys) -> tuple[int, str]:
    code = cli.main(["--repo", str(repo.root), "--worktree", "--only", "R-21"])
    return code, capsys.readouterr().out


@pytest.fixture
def _no_provider(monkeypatch):
    for name in ("CI_MERGE_REQUEST_IID", "GITHUB_EVENT_PATH", "POLICY_PR_LABELS_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("stage", ["untracked", "staged", "staged then deleted", "committed"])
def test_worktree_checks_a_new_file_name_at_every_stage(repo, capsys, _no_provider, stage):
    name = f"{EMPLOYER}.txt"
    repo.write(name, "x\n")
    if stage != "untracked":
        repo.git("add", "-A")
    if stage == "staged then deleted":
        (repo.root / name).unlink()
    if stage == "committed":
        repo.commit("add")
    code, out = _worktree(repo, capsys)
    assert code == 1
    assert "file name ***.txt marker" in out and EMPLOYER not in out


@pytest.mark.parametrize("staged", [True, False])
def test_worktree_does_not_call_a_moved_name_new(repo, capsys, _no_provider, staged):
    repo.git("checkout", "-q", "main")
    repo.write(f"docs/{EMPLOYER}.md", "a\n")
    repo.commit("old name")
    repo.publish_main()
    repo.git("checkout", "-q", "feature/x")
    repo.git("rebase", "-q", "main")
    (repo.root / "docs").rename(repo.root / "guide")
    if staged:
        repo.git("add", "-A")
    assert _worktree(repo, capsys)[0] == 0


def test_worktree_scans_untracked_files_even_when_the_base_is_unknown(repo, capsys, _no_provider):
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    assert _worktree(repo, capsys)[0] == 0
    repo.write("n.md", f"{HOME}x\n")
    code, out = _worktree(repo, capsys)
    assert code == 1 and "n.md:1 structural" in out


def test_worktree_that_git_cannot_read_is_not_a_pass(repo, capsys, _no_provider):
    (repo.root / ".git/index").write_bytes(b"broken")
    code, out = _worktree(repo, capsys)
    assert "R-21 — warn" in out
    assert "Uncommitted changes NOT evaluated" in out
    assert "R-21 (uncommitted changes" in out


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


def test_symlink_is_scanned_as_committed_not_followed(repo, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text(f"{HOME}secret\n", encoding="utf-8")
    (repo.root / "link").symlink_to("../outside.txt")
    repo.commit("a link whose target only exists on this machine")
    assert repo.check().status == Status.PASS

    (repo.root / "link").unlink()
    (repo.root / "link").symlink_to(f"{HOME}secret")
    repo.commit("a link that names a home directory")
    result = repo.check()
    assert result.status == Status.FAIL
    assert "link:1 structural" in result.detail.splitlines()
