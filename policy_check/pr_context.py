# policy_check/pr_context.py
import json
import os
import subprocess
from pathlib import Path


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
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", head_sha, "HEAD"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode != 0:
        return False
    return subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--quiet", rng],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode in (0, 1)


def changed_files(
    base_ref: str | None, repo_root: Path, base_sha: str | None = None
) -> list[str]:
    rng = _diff_range(base_ref, base_sha)
    if rng is None:
        return []
    cmd = ["git", "-C", str(repo_root), "diff", "--name-only", rng]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        return []
    return [l.strip() for l in out.splitlines() if l.strip()]


def default_base(repo_root: Path) -> str:
    """origin 的預設分支名；clone 沒有記錄時用 main。"""
    result = subprocess.run(
        ["git", "-C", str(repo_root), "symbolic-ref", "--quiet", "--short",
         "refs/remotes/origin/HEAD"],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip().removeprefix("origin/") or "main"


def worktree_changes(base_ref: str, repo_root: Path) -> list[str] | None:
    """相對 `origin/<base_ref>` 分岔點的變更，含未 commit 與未追蹤檔；算不出來回 None。"""
    def _lines(*args: str) -> list[str]:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), *args], text=True, stderr=subprocess.DEVNULL
        )
        return [line.strip() for line in out.splitlines() if line.strip()]

    try:
        fork = _lines("merge-base", f"origin/{base_ref}", "HEAD")[0]
        changed = _lines("diff", "--name-only", fork)
        untracked = _lines("ls-files", "--others", "--exclude-standard", "--full-name")
    except (OSError, IndexError, subprocess.CalledProcessError):
        return None
    return sorted({*changed, *untracked})


def tested_revision(repo_root: Path) -> str:
    """被測 revision；工作樹有未提交變更時註明，避免把結果誤認成該 commit 的結果。"""
    def _git(*args: str) -> str | None:
        try:
            return subprocess.check_output(
                ["git", "-C", str(repo_root), *args],
                text=True, stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    head = _git("rev-parse", "HEAD")
    if not head:
        return "unknown (not a git commit)"
    # reusable workflow 把引擎 checkout 在 .policy-engine，那不是被測 repo 的變更。
    changes = _git("status", "--porcelain", "--", ".", ":(exclude).policy-engine")
    return f"{head} + uncommitted changes" if changes else head


def latest_tag(repo_root: Path) -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_root), "describe", "--tags", "--abbrev=0"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip() or None
    except subprocess.CalledProcessError:
        return None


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
        "pr_base_sha": _env("CI_MERGE_REQUEST_DIFF_BASE_SHA"),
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
