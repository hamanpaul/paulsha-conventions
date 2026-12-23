from __future__ import annotations

import os
import re
from pathlib import Path

from policy_check.rules._git import GitScanError, git_output, git_paths
from policy_check.rules.base import RuleContext

LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_CODE_EXTS = (".py", ".sh", ".yml", ".yaml", ".toml", ".js", ".ts",
              ".json", ".cfg", ".ini", ".md")


def looks_like_path(tok: str) -> bool:
    tok = tok.strip()
    if not tok or " " in tok or any(c in tok for c in "<>{}*$"):
        return False
    if tok.startswith(("./", "../")):
        return True
    return tok.endswith(_CODE_EXTS)


def path_candidates(doc_rel: str, target: str) -> list[str]:
    target = target.split("#", 1)[0].strip()
    if not target or target.startswith(("http://", "https://", "mailto:")):
        return []
    doc_dir = Path(doc_rel).parent
    cands: list[str] = []
    for base in (doc_dir / target, Path(target)):
        norm = os.path.normpath(base.as_posix())
        if norm == "." or norm.startswith("..") or norm.startswith("/"):
            continue
        posix = Path(norm).as_posix()
        if posix not in cands:
            cands.append(posix)
    return cands


def git_tracked(root: Path, rev: str | None = None) -> set[str]:
    args = ("ls-tree", "-r", "--name-only", rev) if rev else ("ls-files",)
    try:
        return set(git_paths(root, *args))
    except GitScanError:
        return set()


def resolve_base(
    root: Path, base_ref: str | None, base_sha: str | None = None
) -> str | None:
    """diff 的 base commit（與 HEAD 的 merge-base）；算不出來時為 None，不改用其他 commit。

    `base_sha` 是 provider 直接給的 commit，優先於 ref 名稱。本機的同名分支可能早已過期，
    所以 `origin/<base_ref>` 優先。
    """
    if base_sha:
        candidates = [base_sha]
    else:
        candidates = [f"origin/{base_ref}", base_ref] if base_ref else []
    for cand in candidates:
        try:
            sha = git_output(root, "rev-parse", "--verify", "-q", f"{cand}^{{commit}}")
        except GitScanError:
            continue
        try:
            return git_output(
                root, "merge-base", sha.decode("ascii").strip(), "HEAD"
            ).decode("ascii").strip()
        except GitScanError:
            return None
    return None


def change_base(ctx: RuleContext) -> str | None:
    """本次變更的 base commit；checkout 看不到這個 PR 的變更時為 None，規則須回報未評估。"""
    if ctx.provider and not ctx.changes_known:
        return None
    return resolve_base(ctx.repo_root, ctx.pr_base_ref, ctx.pr_base_sha)
