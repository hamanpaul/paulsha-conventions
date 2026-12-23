"""#96：轉 public 前的全量稽核；沒讀到的範圍必須說出來，不得當成沒有命中。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from policy_check import publish_audit
from policy_check.rules._secret_scan_config import load_baseline

USER = "somebody"
HOME = "/".join(("", "home", USER, ""))
HOSTED_HOME = "/".join(("", "home", "runner", ""))
EMPLOYER = load_baseline()["markers"][0]
CONFIG = "policy_profile: flat\npolicy_version: 1.0.0\ntier: shareable\n"
SLUG = "owner/repo"


def git(root: Path, *args: str, name: str = "dev", email: str = "dev@example.com") -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()


def commit(root: Path, files: dict[str, str | bytes], message: str = "work",
           **identity: str) -> str:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", message, **identity)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {".project-policy.yml": CONFIG, "a.txt": "fine\n"})
    return root


@pytest.fixture
def audit(repo, capsys):
    def _run(*args: str, root: Path = repo) -> tuple[int, str]:
        code = publish_audit.main(["--repo", str(root), *args])
        out = capsys.readouterr().out
        for secret in (USER, EMPLOYER):
            assert secret not in out
        return code, out
    return _run


def test_clean_repository_exits_zero_and_lists_every_surface(audit):
    code, out = audit()
    assert code == 0
    assert "Findings: 0" in out
    assert "| file contents and names | scanned |" in out
    assert "| commit and tag metadata | scanned |" in out
    assert "NOT scanned | not requested; pass --github" in out
    for uncovered in ("edit histories", "PR head branches", "job names", "Git LFS objects"):
        assert uncovered in out


def test_unmerged_branch_and_deleted_file_are_found(repo, audit):
    git(repo, "checkout", "-q", "-b", "backup")
    sha = commit(repo, {"prompt.md": f"x\n{HOME}y\n"})
    git(repo, "rm", "-q", "prompt.md")
    commit(repo, {})
    git(repo, "checkout", "-q", "main")
    code, out = audit()
    assert code == 1
    assert f"- {sha[:12]} prompt.md:2 structural" in out
    assert out.count("prompt.md") == 1


def test_identity_message_tag_and_names_are_found(repo, audit):
    by_email = commit(repo, {}, email=f"dev@{EMPLOYER}.example")
    by_name = commit(repo, {}, name=f"dev ({EMPLOYER})")
    message = commit(repo, {}, message=f"subject\n\nran in {HOME}work")
    named = commit(repo, {f"{EMPLOYER}/notes.md": f"about {EMPLOYER}\n"})
    git(repo, "tag", "-a", "v1", "-m", f"built in {HOME}work")
    tag = git(repo, "rev-parse", "v1")
    git(repo, "branch", f"backup/{EMPLOYER}")
    code, out = audit()
    assert code == 1
    assert f"- commit {by_email[:12]} author identity" in out
    assert f"- commit {by_name[:12]} author identity" in out
    assert f"- commit {message[:12]} message:3 structural" in out
    assert f"- tag {tag[:12]} message:1 structural" in out
    assert f"- {named[:12]} file name ***/notes.md marker" in out
    assert f"- {named[:12]} ***/notes.md:1 marker" in out
    assert f"- ref name at {named[:12]} marker" in out


def test_allow_list_is_honoured_and_reported_as_not_read(repo, audit):
    commit(repo, {
        ".project-policy.yml": f"{CONFIG}secret_scan:\n  allow: ['docs/**']\n",
        "docs/a.md": f"{HOME}x\n",
    })
    code, out = audit()
    assert code == 0
    assert "1 of them allow-listed and not read" in out


@pytest.mark.parametrize("name, data", [
    ("build.log", f"\u4e0a\n{HOME}x\n".encode("utf-16")),
    ("notes.md", f"\u5bb6\u76ee\u9304\n{HOME}x\n".encode("cp950")),
    (".venv/pyvenv.cfg", f"\nhome = {HOME}bin\n".encode()),
    ("node_modules/m/a.js", f"\n{HOME}x\n".encode()),
    ("key.bin", b"\x00\xff\n-----BEGIN RSA " + b"PRIVATE KEY-----\n"),
], ids=["utf-16", "cp950", "venv", "node_modules", "binary"])
def test_files_r21_does_not_read_are_still_audited(repo, audit, name, data):
    sha = commit(repo, {name: data})
    code, out = audit()
    assert code == 1
    assert f"- {sha[:12]} {name}:2 structural" in out


def test_name_of_a_binary_file_is_checked(repo, audit):
    sha = commit(repo, {f"{EMPLOYER}-logo.png": b"\x89PNG\xff\x00"})
    code, out = audit()
    assert code == 1
    assert f"- {sha[:12]} file name ***-logo.png marker" in out


def test_unusual_ref_name_does_not_stop_the_audit(repo, audit):
    git(repo, "branch", "we\u0085ird")
    assert audit()[0] == 0


def test_subdirectory_is_a_usage_error_because_all_of_the_repo_goes_public(repo, audit):
    commit(repo, {"proj/.project-policy.yml": CONFIG})
    assert audit(root=repo / "proj") == (2, "")


def test_mirror_clone_reads_the_config_from_head(repo, audit, tmp_path):
    commit(repo, {
        ".project-policy.yml": f"{CONFIG}secret_scan:\n  allow: ['docs/**']\n",
        "docs/a.md": f"{HOME}x\n",
    })
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--mirror", str(repo), str(mirror)], check=True)
    assert audit(root=mirror)[0] == 0
    override = tmp_path / "strict.yml"
    override.write_text(CONFIG, encoding="utf-8")
    assert audit("--config", str(override), root=mirror)[0] == 1


def test_shallow_clone_is_incomplete_not_clean(repo, audit, tmp_path):
    commit(repo, {"b.txt": "b\n"})
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth=1", repo.as_uri(), str(clone)],
                   check=True, capture_output=True)
    code, out = audit(root=clone)
    assert code == 2
    assert "partially scanned" in out
    assert "shallow clone" in out


def test_tag_on_a_file_outside_every_commit_is_reported_as_a_gap(repo, audit):
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=f"{HOME}x\n", check=True, capture_output=True, text=True,
    ).stdout.strip()
    git(repo, "tag", "-a", "loose", "-m", "loose", blob)
    code, out = audit()
    assert code == 2
    assert "point straight at a file or tree" in out


@pytest.mark.parametrize("config", [
    None,
    CONFIG + "secret_scan:\n  allow: '**'\n",
    CONFIG + "secret_scan: nope\n",
])
def test_unusable_config_is_a_usage_error(repo, audit, config):
    if config is None:
        (repo / ".project-policy.yml").unlink()
    else:
        (repo / ".project-policy.yml").write_text(config, encoding="utf-8")
    code, out = audit()
    assert (code, out) == (2, "")


def test_directory_without_git_is_a_usage_error(audit, tmp_path):
    (tmp_path / "plain").mkdir()
    assert audit(root=tmp_path / "plain") == (2, "")


# GitHub：以 PATH 上的假 gh 執行檔回放，--jq 已在 fixture 端套用完

FAKE_GH = """\
#!{python}
import json, os, sys
args = sys.argv[1:]
assert args.pop(0) == "api" and "graphql" not in args
endpoint = next(a for a in args if a.startswith("repos/"))
with open(os.environ["FAKE_GH"], encoding="utf-8") as stream:
    replies = json.load(stream)
reply = replies.get(endpoint.split("?")[0], [])
if isinstance(reply, int):
    sys.exit(f"gh: refused (HTTP {{reply}})")
if isinstance(reply, str):
    with open(reply, "rb") as stream:
        sys.stdout.buffer.write(stream.read())
else:
    for row in reply:
        print(json.dumps(row))
"""


@pytest.fixture
def github(repo, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    head = git(repo, "rev-parse", "HEAD")
    replies: dict[str, object] = {
        "git/refs": [["refs/heads/main", head], ["refs/pull/1/merge", "f" * 40]],
        "issues": [[f"https://github.com/{SLUG}/issues/1", "title", None]],
        "pulls": [1],
        "pulls/1/reviews": [[5, "looks good"]],
        "actions/runs": [[0, []]],
    }

    def _configure(**changes) -> None:
        replies.update({key.replace("__", "/"): value for key, value in changes.items()})
        path = tmp_path / "gh.json"
        path.write_text(json.dumps(
            {f"repos/{SLUG}/{key}": value for key, value in replies.items()}
        ), encoding="utf-8")
        monkeypatch.setenv("FAKE_GH", str(path))

    _configure()
    return _configure


def _log_archive(path: Path, text: str) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("0_job.txt", text)
    path.write_bytes(buffer.getvalue())
    return str(path)


def _damaged_archive(path: Path, text: str) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("0_job.txt", text)
        start = buffer.tell() + 40          # 第二個檔案的壓縮資料之內
        archive.writestr("1_job.txt", "".join(f"{n * n}\n" for n in range(900)))
    data = bytearray(buffer.getvalue())
    data[start:start + 200] = b"\xff" * 200
    path.write_bytes(data)
    return str(path)


def test_github_surfaces_all_clean_exits_zero(github, audit):
    code, out = audit("--github", SLUG)
    assert code == 0, out
    assert "NOT scanned" not in out
    assert "all 1 refs are in the local scan" in out


@pytest.mark.parametrize("endpoint, row, where", [
    ("issues", [f"https://github.com/{SLUG}/pull/3", "t", f"a\n{HOME}b"], "pull/3 body:2"),
    ("issues", [f"https://github.com/{SLUG}/issues/4", f"on {HOME}b", None], "issues/4 title:1"),
    ("issues__comments", [f"https://github.com/{SLUG}/issues/4#issuecomment-9", f"{HOME}b"],
     "issues/4#issuecomment-9 body:1"),
    ("pulls__comments", [f"https://github.com/{SLUG}/pull/3#discussion_r7", f"{HOME}b"],
     "pull/3#discussion_r7 body:1"),
    ("pulls__1__reviews", [8, f"{HOME}b"], "pull/1 review 8 body:1"),
])
def test_github_text_findings_name_the_place_only(github, audit, endpoint, row, where):
    github(**{endpoint: [row]})
    code, out = audit("--github", SLUG)
    assert code == 1
    assert f"- {where} structural" in out


def test_pull_heads_missing_locally_require_a_mirror_clone(github, audit):
    github(git__refs=[["refs/pull/9/head", "e" * 40]])
    code, out = audit("--github", SLUG)
    assert code == 2
    assert "| refs on GitHub | partially scanned | 1 of 1 refs" in out
    assert "refs/pull/9/head" in out
    assert "git clone --mirror" in out


def test_refused_endpoint_is_not_scanned_rather_than_clean(github, audit):
    github(issues__comments=403)
    code, out = audit("--github", SLUG)
    assert code == 2
    assert "| issue and PR comments | NOT scanned | HTTP 403 |" in out
    assert "| issue and PR titles and bodies | scanned |" in out


def test_missing_gh_leaves_every_github_surface_not_scanned(repo, audit, monkeypatch, tmp_path):
    git_only = tmp_path / "git-only"
    git_only.mkdir()
    real_git = subprocess.run(["sh", "-c", "command -v git"], capture_output=True, text=True)
    (git_only / "git").symlink_to(real_git.stdout.strip())
    monkeypatch.setenv("PATH", str(git_only))
    code, out = audit("--github", SLUG)
    assert code == 2
    assert "| Actions logs | NOT scanned |" in out


def test_actions_logs_are_scanned_for_every_attempt(github, audit, tmp_path):
    clean = _log_archive(tmp_path / "clean.zip", f"cd {HOSTED_HOME}work\n")
    dirty = _log_archive(tmp_path / "dirty.zip", f"cd {HOME}work\ncd {HOME}work\n")
    github(actions__runs=[[1, [[70, 2]]]], **{
        "actions/runs/70/attempts/1/logs": dirty,
        "actions/runs/70/attempts/2/logs": clean,
    })
    code, out = audit("--github", SLUG)
    assert code == 1
    assert "- actions run 70 attempt 1 log, 2 line(s) structural" in out
    assert "attempt 2" not in out


def test_damaged_log_archive_is_a_gap_and_keeps_what_was_found(github, audit, tmp_path):
    clean = _damaged_archive(tmp_path / "clean.zip", "ok\n")
    github(actions__runs=[[1, [[70, 1]]]], **{"actions/runs/70/attempts/1/logs": clean})
    code, out = audit("--github", SLUG)
    assert code == 2
    assert "| file contents and names | scanned |" in out
    assert "1 unreadable (unreadable log archive)" in out
    dirty = _damaged_archive(tmp_path / "dirty.zip", f"cd {HOME}work\n")
    github(**{"actions/runs/70/attempts/1/logs": dirty})
    code, out = audit("--github", SLUG)
    assert code == 1
    assert "- actions run 70 attempt 1 log, 1 line(s) structural" in out
    assert "1 unreadable (unreadable log archive)" in out


def test_runs_beyond_the_limit_are_counted_as_uncovered(github, audit, tmp_path):
    clean = _log_archive(tmp_path / "clean.zip", "ok\n")
    github(actions__runs=[[3, [[72, 1], [71, 1], [70, 1]]]], **{
        f"actions/runs/{run}/attempts/1/logs": clean for run in (70, 71, 72)
    })
    code, out = audit("--github", SLUG, "--max-runs", "1")
    assert code == 2
    assert "newest 1 of 3 runs: 1 logs read" in out
    assert "2 older runs left, raise --max-runs" in out
    assert audit("--github", SLUG)[0] == 0
    code, out = audit("--github", SLUG, "--max-runs", "0")
    assert code == 2
    assert "| Actions logs | NOT scanned | 3 runs" in out


def test_expired_logs_are_no_longer_public_but_unreadable_ones_are_a_gap(github, audit):
    github(actions__runs=[[1, [[70, 1]]]], **{"actions/runs/70/attempts/1/logs": 410})
    code, out = audit("--github", SLUG)
    assert code == 0
    assert "1 expired" in out
    github(**{"actions/runs/70/attempts/1/logs": 404})
    code, out = audit("--github", SLUG)
    assert code == 2
    assert "1 unreadable (HTTP 404)" in out


@pytest.mark.parametrize("args", [
    ["--github", "not-a-slug"], ["--github", "a/b/c"], ["--max-runs", "-1"],
])
def test_bad_arguments_exit_two(repo, args):
    with pytest.raises(SystemExit) as error:
        publish_audit.main(["--repo", str(repo), *args])
    assert error.value.code == 2
