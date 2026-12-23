# policy_check/pr_context.py
import json
import os
import subprocess
from pathlib import Path

from policy_check.rules._git import (
    GitScanError, git_call, git_output, git_paths, untracked_files,
)


def load_event_payload() -> dict:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path or not Path(path).exists():
        return {}
    return json.loads(Path(path).read_text())


def _normalize_visibility(value) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    if v in {"public", "private", "internal", "unknown"}:
        return v
    return None


def pr_meta_from_event(event: dict) -> dict:
    pr = event.get("pull_request") or {}
    has_pr = bool(pr)
    # GitHub 對空白內文給 null；PR 存在時那是「內文為空」，不是「沒有 PR context」。
    body = pr.get("body")
    if has_pr and body is None:
        body = ""
    repo_visibility = _normalize_visibility((event.get("repository") or {}).get("visibility"))
    if repo_visibility is None:
        private = (event.get("repository") or {}).get("private")
        if isinstance(private, bool):
            repo_visibility = "private" if private else "public"
    return {
        "pr_title": pr.get("title"),
        "pr_body": body,
        "pr_labels": [l["name"] for l in pr.get("labels", [])] if has_pr else None,
        "pr_base_ref": (pr.get("base") or {}).get("ref"),
        "pr_head_ref": (pr.get("head") or {}).get("ref"),
        "repo_visibility": repo_visibility,
        "provider": "github" if has_pr else None,
        # 不用 event 的 base.sha：base 前進後它比 merge ref 的 base 舊，diff 會混入別的 PR。
        "pr_base_sha": None,
        "pr_head_sha": (pr.get("head") or {}).get("sha"),
        "context_source": "GitHub pull_request event" if has_pr else "none",
        "labels_source": "GitHub event snapshot" if has_pr else "none",
    }


def _live_labels(event: dict) -> tuple[list[str] | None, str]:
    """讀 workflow 事先抓好的即時 labels（``POLICY_PR_LABELS_FILE``）。

    event payload 的 labels 是觸發當下的快照，可能早於補上的豁免 label。引擎自己不
    呼叫 GitHub API：由 workflow step 用只給該 step 的 token 抓取並寫檔。檔案缺漏或
    對不上這個 PR 時退回快照，並在報告註明，不靜默改用任何一方。
    """
    path = os.environ.get("POLICY_PR_LABELS_FILE")
    if not path:
        return None, "GitHub event snapshot"
    fallback = "GitHub event snapshot (live lookup unavailable)"
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None, fallback
    if not isinstance(payload, dict):
        return None, fallback
    labels = payload.get("labels")
    number = (event.get("pull_request") or {}).get("number")
    if (
        number is None
        or payload.get("pull_number") != number
        or not isinstance(labels, list)
        or not all(isinstance(label, str) for label in labels)
    ):
        return None, fallback
    return list(labels), f"live GitHub API at {payload.get('fetched_at') or 'unknown time'}"


def _diff_range(base_ref: str | None, base_sha: str | None) -> str | None:
    if base_sha:
        return f"{base_sha}...HEAD"
    if base_ref:
        return f"origin/{base_ref}...HEAD"
    return None


def changes_known(
    base_ref: str | None,
    repo_root: Path,
    base_sha: str | None = None,
    head_sha: str | None = None,
) -> bool:
    """diff 範圍是否真的算得出來；區分「沒有變動」與「不知道有沒有變動」。

    `head_sha` 不在 HEAD 的歷史裡時（例如 pull_request_target 預設 checkout base），
    ``base...HEAD`` 是別的東西的 diff，同樣算不知道。
    """
    rng = _diff_range(base_ref, base_sha)
    if rng is None:
        return False
    if head_sha and subprocess.run(
        **git_call(repo_root, "merge-base", "--is-ancestor", head_sha, "HEAD"),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode != 0:
        return False
    return subprocess.run(
        **git_call(repo_root, "diff", "--quiet", rng),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode in (0, 1)


def changed_files(
    base_ref: str | None, repo_root: Path, base_sha: str | None = None
) -> list[str]:
    """PR 變更的檔案，路徑相對於 `repo_root`；它是子目錄時只含該目錄下的檔案。"""
    rng = _diff_range(base_ref, base_sha)
    if rng is None:
        return []
    try:
        return git_paths(repo_root, "diff", "--name-only", "--relative", rng)
    except GitScanError:
        return []


def default_base(repo_root: Path) -> str | None:
    """origin 的預設分支名；clone 沒有記錄時為 None。"""
    try:
        ref = git_output(
            repo_root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"
        )
    except GitScanError:
        return None
    return ref.decode("utf-8", "replace").strip().removeprefix("origin/") or None


def worktree_changes(base_ref: str, repo_root: Path) -> list[str] | None:
    """相對 `origin/<base_ref>` 分岔點的變更，含未 commit 與未追蹤檔；算不出來回 None。"""
    try:
        fork = git_output(repo_root, "merge-base", f"origin/{base_ref}", "HEAD")
        changed = git_paths(
            repo_root, "diff", "--name-only", "--relative", fork.decode("ascii").strip()
        )
        return sorted({*changed, *untracked_files(repo_root)})
    except GitScanError:
        return None


def has_uncommitted_changes(repo_root: Path) -> bool:
    """工作樹是否有未 commit 的變更；git 答不出來時視為有。"""
    try:
        # reusable workflow 把引擎 checkout 在 .policy-engine，那不是被測 repo 的變更。
        return bool(git_output(
            repo_root, "status", "--porcelain", "--untracked-files=normal",
            "--", ".", ":(exclude).policy-engine",
        ))
    except GitScanError:
        return True


def tested_revision(repo_root: Path) -> str:
    """被測 revision；工作樹有未提交變更時註明，避免把結果誤認成該 commit 的結果。"""
    try:
        head = git_output(repo_root, "rev-parse", "HEAD").decode("ascii").strip()
    except GitScanError:
        return "unknown (not a git commit)"
    return f"{head} + uncommitted changes" if has_uncommitted_changes(repo_root) else head


def latest_tag(repo_root: Path) -> str | None:
    try:
        tag = git_output(repo_root, "describe", "--tags", "--abbrev=0")
    except GitScanError:
        return None
    return tag.decode("utf-8", "replace").strip() or None


def gitlab_pr_meta() -> dict:
    """從 GitLab merge_request pipeline 的 CI_MERGE_REQUEST_* 組與 GitHub 等效的 meta。"""

    def _env(k):
        v = os.environ.get(k)
        return v if v not in (None, "") else None

    labels_raw = os.environ.get("CI_MERGE_REQUEST_LABELS")
    labels = (
        [t.strip() for t in labels_raw.split(",") if t.strip()]
        if labels_raw is not None else []
    )
    return {
        "pr_title": _env("CI_MERGE_REQUEST_TITLE"),
        # 變數不存在（舊版 GitLab）是「不知道」，存在但為空才是「內文為空」。
        "pr_body": os.environ.get("CI_MERGE_REQUEST_DESCRIPTION"),
        "pr_body_truncated": (
            os.environ.get("CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED") == "true"
        ),
        "pr_labels": labels,
        "pr_base_ref": _env("CI_MERGE_REQUEST_TARGET_BRANCH_NAME"),
        "pr_head_ref": _env("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME"),
        # merged results pipeline 的 HEAD 是 target tip 與 MR 的合併結果，而且只有它提供 target
        # 的 SHA；從分岔點比較會混入 target 上別人的變更。
        "pr_base_sha": (
            _env("CI_MERGE_REQUEST_TARGET_BRANCH_SHA") or _env("CI_MERGE_REQUEST_DIFF_BASE_SHA")
        ),
        "repo_visibility": _normalize_visibility(os.environ.get("CI_PROJECT_VISIBILITY")),
        "provider": "gitlab",
        "pr_head_sha": _env("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA") or _env("CI_COMMIT_SHA"),
        "context_source": "GitLab merge request pipeline",
        "labels_source": "GitLab pipeline variables",
    }


def load_pr_meta() -> dict:
    """provider 分派：GitLab MR > GitHub event > 空 {}（恆為 dict）。"""
    if os.environ.get("CI_MERGE_REQUEST_IID"):
        return gitlab_pr_meta()
    event = load_event_payload()
    if event:
        meta = pr_meta_from_event(event)
        if meta["provider"] == "github":
            labels, meta["labels_source"] = _live_labels(event)
            if labels is not None:
                meta["pr_labels"] = labels
        return meta
    return {}
