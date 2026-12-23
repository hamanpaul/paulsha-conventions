# policy_check/cli.py
import argparse
import sys
from pathlib import Path

from policy_check import config as cfg
from policy_check import engine_gate
from policy_check import pr_context as prc
from policy_check.rules import registry
from policy_check.rules import families
from policy_check.rules.base import RuleContext
from policy_check.report import emit


def _first_known(*values):
    """第一個非 None 的值；空字串是已知值，不得當成缺漏而落到下一個來源。"""
    return next((value for value in values if value is not None), None)


def build_context(
    args: argparse.Namespace,
    *,
    project_config: Path | None = None,
    selected_engine: str | None = None,
) -> RuleContext:
    repo_root = Path(args.repo).resolve()
    if project_config is None:
        conf = cfg.load(repo_root)
    else:
        conf = cfg.load_external(repo_root, project_config)
    pr_meta = prc.load_pr_meta()
    # 真的 PR 不會有空白的標題或分支；push pipeline 照樣傳空字串時，那就是沒有 PR。
    title, base_arg, head_arg = (
        value or None for value in (args.pr_title, args.pr_base_ref, args.pr_head_ref)
    )
    cli_context = any((title, base_arg, head_arg, args.pr_body))
    body = args.pr_body if cli_context else None
    base_ref = _first_known(pr_meta.get("pr_base_ref"), base_arg)
    worktree = getattr(args, "worktree", False)
    if worktree and pr_meta.get("provider"):
        raise cfg.ConfigError("--worktree is for local runs and conflicts with a PR event")
    base_note = ""
    if worktree and base_ref is None:
        base_ref = prc.default_base(repo_root)
        if base_ref is None:
            base_ref = "main"
            base_note = " (assumed: this clone does not record origin's default branch)"
    base_sha = pr_meta.get("pr_base_sha")
    repo_visibility = (
        pr_meta.get("repo_visibility")
        or args.repo_visibility
        or "unknown"
    )
    if worktree:
        changed = prc.worktree_changes(base_ref, repo_root)
        known, changed = changed is not None, changed or []
    else:
        changed = prc.changed_files(base_ref, repo_root, base_sha)
        known = prc.changes_known(base_ref, repo_root, base_sha, pr_meta.get("pr_head_sha"))
    if pr_meta.get("pr_labels") is not None:
        labels = pr_meta["pr_labels"]
        labels_source = pr_meta.get("labels_source") or "provider metadata"
    else:
        labels = args.pr_labels.split(",") if args.pr_labels else []
        labels_source = "command line" if args.pr_labels is not None else "none"
    return RuleContext(
        repo_root=repo_root,
        profile=conf["policy_profile"],
        policy_version=conf["policy_version"],
        config=conf,
        pr_title=_first_known(pr_meta.get("pr_title"), title),
        pr_body=_first_known(pr_meta.get("pr_body"), body),
        pr_body_truncated=bool(pr_meta.get("pr_body_truncated")),
        pr_labels=labels,
        pr_base_ref=base_ref,
        pr_head_ref=_first_known(pr_meta.get("pr_head_ref"), head_arg),
        repo_visibility=repo_visibility,
        changed_files=changed,
        changes_known=known,
        uncommitted=worktree and prc.has_uncommitted_changes(repo_root),
        latest_tag=prc.latest_tag(repo_root),
        provider=pr_meta.get("provider"),
        pr_head_sha=pr_meta.get("pr_head_sha"),
        pr_base_sha=base_sha,
        context_source=(
            pr_meta.get("context_source")
            if pr_meta.get("provider")
            else f"local working tree against origin/{base_ref}{base_note}" if worktree
            else ("command line" if cli_context else "none")
        ) or "provider metadata",
        labels_source=labels_source,
        adopted=project_config is None,
        selected_engine=selected_engine,
    )


def context_lines(ctx: RuleContext) -> list[str]:
    """報告抬頭：結果綁定哪個 revision、PR context 與 labels 從哪裡來。"""
    revision = f"Revision: {prc.tested_revision(ctx.repo_root)}"
    if ctx.pr_head_sha:
        revision += f" (PR head {ctx.pr_head_sha})"
    lines = [
        revision,
        f"PR context: {ctx.context_source}",
        f"PR labels: {len(ctx.pr_labels)} from {ctx.labels_source}",
    ]
    if ctx.selected_engine:
        lines.append(
            f"Engine selected externally: {ctx.selected_engine} "
            f"(repository declares policy_version {ctx.policy_version})"
        )
    if not ctx.adopted:
        lines.append("Project config: external (repository has not adopted conventions)")
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="policy-check")
    p.add_argument("--repo", default=".", help="Repository root")
    p.add_argument("--pr-title", default=None)
    p.add_argument("--pr-body", default=None)
    p.add_argument("--pr-labels", default=None, help="Comma-separated")
    p.add_argument("--pr-base-ref", default=None)
    p.add_argument("--pr-head-ref", default=None)
    p.add_argument(
        "--repo-visibility",
        choices=["public", "private", "internal", "unknown"],
        default=None,
    )
    p.add_argument(
        "--worktree",
        action="store_true",
        help="Local hooks: R-09, R-18 and R-21 also judge uncommitted and untracked "
        "changes since the base branch",
    )
    p.add_argument("--only", default=None, help="Comma-separated rule IDs (e.g. R-01,R-09)")
    p.add_argument(
        "--project-config",
        default=None,
        metavar="PATH",
        help="Manifest for a repository that has none of its own",
    )
    p.add_argument(
        "--engine-version",
        default=None,
        metavar="X.Y.Z",
        help="Engine version selected outside the repository; replaces the policy_version "
        "comparison and fails unless the running engine is exactly this version",
    )
    args = p.parse_args(argv)

    try:
        ctx = build_context(
            args,
            project_config=Path(args.project_config) if args.project_config else None,
            selected_engine=args.engine_version,
        )
        gate = engine_gate.check(
            ctx.policy_version, ctx.pr_labels, selected_version=args.engine_version
        )
    except cfg.ConfigError as exc:
        print(f"policy-check: configuration error: {exc}", file=sys.stderr)
        return 2
    if gate.status == "warn":
        print(f"policy-check: warning: {gate.message}", file=sys.stderr)
    rules = registry.load_all()
    if args.only:
        wanted = {x.strip() for x in args.only.split(",")}
        rules = [r for r in rules if r.rule_id in wanted]
    # 規則會執行 repo 宣告的命令，可能留下檔案；抬頭描述的是執行前的工作樹。
    header = context_lines(ctx)
    results = [r.check(ctx) for r in rules]
    family_map = {r.rule_id: families.family_of(r.rule_id) for r in rules}
    return emit(
        results,
        family_map,
        engine_version_line=engine_gate.format_report_header(gate.engine_version),
        context_lines=header,
    )


if __name__ == "__main__":
    sys.exit(main())
