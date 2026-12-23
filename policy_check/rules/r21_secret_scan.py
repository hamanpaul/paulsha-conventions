from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterator

from policy_check.rules._secret_scan import (
    CONTENT_DETECTORS,
    FileHistoryScan,
    GitScanError,
    ObjectReader,
    SecretScanner,
    git_output,
    iter_file_versions,
    list_commits,
    shallow_boundary,
)
from policy_check.rules.base import RuleContext, RuleResult, Status
from policy_check.rules.registry import register

_DETAIL_LIMIT = 20
_RANK = {Status.PASS: 0, Status.WARN: 1, Status.FAIL: 2}
_REWRITE_NOTICE = (
    "Deleting the file in a later commit is NOT enough: rewrite the branch history (or "
    "re-create the PR from a clean branch), otherwise these commits land in the default "
    "branch history and stay readable through refs/pull."
)


def _normalize_visibility(value) -> str:
    if not isinstance(value, str):
        return "unknown"
    v = value.strip().lower()
    if v in {"public", "private", "internal", "unknown"}:
        return v
    return "unknown"


def _visibility_status(visibility: str, detector: str) -> Status:
    if detector in {"structural", "credential"}:
        if visibility in {"public", "unknown"}:
            return Status.FAIL
        return Status.WARN
    if visibility in {"public", "private", "internal", "unknown"}:
        return Status.WARN
    return Status.FAIL


def _git_tracked_files(root: Path) -> list[str] | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True, check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    names = result.stdout.decode("utf-8", "surrogateescape")
    return [name for name in names.split("\0") if name] or None


def _iter_files(
    root: Path, scanner: SecretScanner, changed: list[str]
) -> Iterator[tuple[str, Path]]:
    tracked = _git_tracked_files(root)
    if tracked is None:
        tracked = [p.relative_to(root).as_posix() for p in root.rglob("*")]
    # --worktree 的變更集含尚未 git add 的新檔，那正是 commit 前最後能攔下的時機。
    for rel in dict.fromkeys([*tracked, *changed]):
        if not scanner.skips(rel) and (root / rel).is_file():
            yield rel, root / rel


class _Findings:
    """命中筆數全計，位置只留前幾筆；兩者都不含命中內容。"""

    def __init__(self, detectors: tuple[str, ...]):
        self.counts = dict.fromkeys(detectors, 0)
        self.lines: list[str] = []

    def add(self, where: str, detector: str) -> None:
        self.counts[detector] += 1
        if len(self.lines) < _DETAIL_LIMIT:
            self.lines.append(f"{where} {detector}")

    def __bool__(self) -> bool:
        return any(self.counts.values())

    def summary(self) -> str:
        return ", ".join(f"{name}:{count}" for name, count in self.counts.items())


def _resolve_commit(root: Path, revision: str) -> str | None:
    try:
        return git_output(
            root, "rev-parse", "--verify", "-q", f"{revision}^{{commit}}"
        ).decode("ascii").strip()
    except GitScanError:
        return None


def _pr_commits(ctx: RuleContext) -> tuple[list[str], str, str]:
    """PR 會帶進 base 的 commits，以及範圍的 base 與 head；算不出來時拋 GitScanError。"""
    root = ctx.repo_root
    candidates = [ctx.pr_base_sha] if ctx.pr_base_sha else []
    if ctx.pr_base_ref:
        candidates.append(f"refs/remotes/origin/{ctx.pr_base_ref}")
    if not candidates:
        raise GitScanError("the PR base is unknown")
    base = next(filter(None, (_resolve_commit(root, c) for c in candidates)), None)
    if base is None:
        raise GitScanError("the PR base commit is not in this clone")
    # CI checkout 的 HEAD 是平台合成的 merge commit，不屬於 PR；優先用 event 給的 head。
    head = ctx.pr_head_sha and _resolve_commit(root, ctx.pr_head_sha)
    head = head or _resolve_commit(root, "HEAD")
    if not head:
        raise GitScanError("the PR head commit is not in this clone")
    commits = list_commits(root, head, f"^{base}")
    boundary = shallow_boundary(root) if commits else set()
    if boundary:
        # ``^base`` 排除不掉 base 被截斷的歷史，那些 commit 會被誤算成 PR 的；它們都不晚於
        # 截斷處，所以範圍內的 commit 全部比截斷處新，範圍才可信。
        listing = git_output(root, "rev-list", "--timestamp", head, base).decode("ascii")
        date = {sha: int(stamp) for stamp, sha in map(str.split, listing.splitlines())}
        cuts = [date[commit] for commit in boundary if commit in date]
        if cuts and min(date[commit] for commit in commits) <= max(cuts):
            raise GitScanError(
                "this is a shallow clone and the history of the PR or its base is truncated"
            )
    return commits, base, head


def _scan_commits(
    ctx: RuleContext, scanner: SecretScanner, commits: list[str],
    findings: _Findings, *, identities: bool,
) -> int:
    """回傳沒有讀取的 binary 檔案版本數。"""
    with ObjectReader(ctx.repo_root) as objects:
        for commit in commits:
            for place, detector in scanner.scan_metadata(objects.read(commit)[1]):
                if identities or detector != "identity":
                    findings.add(f"{commit[:12]} {place}", detector)
        history = FileHistoryScan(ctx.repo_root, objects, scanner)
        for hit in history.run(iter_file_versions(ctx.repo_root, commits)):
            findings.add(f"{hit.commit[:12]} {hit.place}", hit.detector)
    return len(history.unread)


@register
class R21SecretScan:
    rule_id = "R-21"
    exempt_label = "policy-exempt:secret-scan"

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.SKIP,
                message=f"Skipped by exemption label: {self.exempt_label}.",
                exempt_label=self.exempt_label,
            )

        config = ctx.config or {}
        tier = config.get("tier")
        visibility = _normalize_visibility(ctx.repo_visibility)
        scanner = SecretScanner(config)

        tree = _Findings(CONTENT_DETECTORS)
        unread = 0
        for rel, path in _iter_files(ctx.repo_root, scanner, ctx.changed_files):
            try:
                hits = scanner.scan_bytes(path.read_bytes())
            except OSError:
                continue
            unread += hits is None
            for hit in hits or ():
                tree.add(f"{scanner.redact(rel)}:{hit.line}", hit.detector)

        # 雇主身分（含 commit 訊息裡的署名）在私有的非 shareable repo 是正常狀態，不回報。
        identities = tier == "shareable" or visibility in {"public", "unknown"}
        history = _Findings((*CONTENT_DETECTORS, "identity"))
        floor = Status.PASS
        gap = None
        if ctx.has_pr_context:
            try:
                commits, base, head = _pr_commits(ctx)
                skipped = _scan_commits(ctx, scanner, commits, history, identities=identities)
                scope = f"{len(commits)} PR commit(s) in {base[:12]}..{head[:12]} scanned."
                if skipped:
                    scope += f" {skipped} binary file version(s) in PR commits not read."
                if ctx.pr_head_sha and head != ctx.pr_head_sha:
                    floor = Status.WARN
                    scope += (
                        f" PR head {ctx.pr_head_sha[:12]} is not in this clone, so HEAD was "
                        "scanned instead; the PR's own commits may differ."
                    )
            except GitScanError as exc:
                floor = Status.WARN
                gap = "PR commit range"
                scope = (
                    f"PR commit range NOT evaluated: {exc}; content added and later deleted "
                    "inside this PR would be missed. Fetch the full history (fetch-depth: 0)."
                )
        else:
            gap = "PR commit range"
            scope = "PR commit range not evaluated (no PR context)."
        if unread:
            scope += f" {unread} tracked binary file(s) not read."

        terms = f"tier={tier!r}, visibility={visibility!r}"
        if not tree and not history:
            return RuleResult(
                rule_id=self.rule_id,
                status=floor,
                message=f"No R-21 confidentiality hits under {terms}. {scope}",
                unevaluated_part=gap,
            )

        status = floor
        for findings in (tree, history):
            for detector, count in findings.counts.items():
                verdict = (
                    Status.FAIL if tier == "shareable"
                    else _visibility_status(visibility, detector)
                )
                if count and _RANK[verdict] > _RANK[status]:
                    status = verdict
        message = f"R-21 findings with {terms}: {tree.summary()}. {scope}"
        if history:
            message += f" Hits in PR commits: {history.summary()}. {_REWRITE_NOTICE}"
        if visibility == "unknown" and tier != "shareable":
            message += " visibility is unknown; apply least-privilege coupling."
        return RuleResult(
            rule_id=self.rule_id,
            status=status,
            message=message,
            detail="\n".join(tree.lines + history.lines),
            unevaluated_part=gap,
        )
