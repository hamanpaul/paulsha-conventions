from __future__ import annotations

import re
from fnmatch import fnmatch

from policy_check.rules.base import RuleContext, RuleResult, Status
from policy_check.rules.registry import register
from policy_check.rules._doc_links import (
    LINK_RE, change_base, looks_like_path, path_candidates, git_tracked,
)
from policy_check.doc_drift import coverage

_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")


@register
class R24MocAlignment:
    rule_id = "R-24"
    exempt_label = "policy-exempt:moc-alignment"

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(self.rule_id, Status.SKIP,
                              f"Skipped by exemption label: {self.exempt_label}.",
                              exempt_label=self.exempt_label)

        moc = (ctx.config or {}).get("moc") or {}
        if not isinstance(moc, dict) or not moc:
            return RuleResult(self.rule_id, Status.PASS, "No moc declared; R-24 not applicable.")

        fails: list[str] = []
        warns: list[str] = []

        changed = set(ctx.changed_files or [])
        static = moc.get("static")
        triggers = [t for t in (moc.get("triggers") or []) if isinstance(t, str)]
        gaps: list[str] = []
        if isinstance(static, str) and static and triggers and not ctx.changes_known:
            gaps.append("static MOC freshness")
            if ctx.has_pr_context:
                warns.append("無法計算本次變更（checkout 缺 base commit），static MOC 鮮度未評估")
        elif isinstance(static, str) and static and triggers and changed:
            hit = sorted(f for f in changed if any(fnmatch(f, g) for g in triggers))
            if hit and static not in changed:
                warns.append(
                    f"static MOC '{static}' 未隨 trigger 變更同步；命中：{', '.join(hit[:5])}"
                )

        governed = moc.get("governed_prefixes")
        if isinstance(governed, (list, tuple)) and governed:
            prefixes = tuple(str(p) for p in governed)
        else:
            prefixes = coverage.DEFAULT_GOVERNED_PREFIXES

        map_rel = moc.get("map")
        root = ctx.repo_root
        head_files = git_tracked(root)
        if isinstance(map_rel, str) and map_rel:
            if map_rel not in head_files:
                warns.append(f"moc.map '{map_rel}' 已宣告但 repo 中找不到")
            else:
                try:
                    text = (root / map_rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                base = change_base(ctx)
                base_files = git_tracked(root, base) if base else set()
                dangling = False
                for token, cands in self._map_refs(map_rel, text, prefixes):
                    if any(c in head_files for c in cands):
                        continue
                    dangling = True
                    if base and any(c in base_files for c in cands):
                        fails.append(f"{map_rel} -> {token}（本次移除）")
                    else:
                        warns.append(f"{map_rel} -> {token}")

                if base is None and (dangling or ctx.has_pr_context):
                    gaps.append("whether dangling references are new")
                    if ctx.has_pr_context:
                        warns.append("無法取得本次變更的 base commit，未評估懸空連結是否為本次新增")
                if ctx.uncommitted:
                    gaps.append("uncommitted changes")
                    warns.append("只比對已 commit 或已 git add 的檔案清單，其餘未 commit 的變更未評估")

                linked = {c for _t, cs in self._map_refs(map_rel, text, prefixes) for c in cs}
                # plans / specs：精確檔路徑須被 link（openspec change 的目錄級判定下面另算）
                file_prefixes = tuple(p for p in prefixes if not p.startswith("openspec/changes/"))
                for orphan in coverage.orphans(head_files, linked, prefixes=file_prefixes):
                    warns.append(f"孤兒：{orphan} 未被 {map_rel} 連結")
                # active openspec changes：change dir 下任一連結即算（共用核心，避免與
                # standalone moc mode drift）
                for name in coverage.openspec_change_orphans(head_files, linked):
                    warns.append(f"孤兒：openspec change '{name}' 未被 {map_rel} 連結")

        result = self._verdict(fails, warns)
        result.unevaluated_part = ", ".join(gaps) or None
        return result

    @staticmethod
    def _map_refs(map_rel: str, text: str, prefixes: tuple[str, ...]):
        """yield (token, candidates)：markdown link 與 backtick path token，僅取指向受治理產物者。"""
        seen: set[str] = set()
        tokens = [m.group(1) for m in LINK_RE.finditer(text)]
        tokens += [t for t in (m.group(1).strip() for m in _CODE_SPAN_RE.finditer(text))
                   if looks_like_path(t)]
        for tok in tokens:
            if tok in seen:
                continue
            cands = [c for c in path_candidates(map_rel, tok)
                     if c.startswith(tuple(prefixes))]
            if cands:
                seen.add(tok)
                yield tok, cands

    def _verdict(self, fails, warns) -> RuleResult:
        if fails:
            return RuleResult(self.rule_id, Status.FAIL,
                              f"MOC map has {len(fails)} dangling reference(s) introduced by this change.",
                              detail="\n".join(fails[:20]))
        if warns:
            return RuleResult(self.rule_id, Status.WARN,
                              f"MOC alignment: {len(warns)} advisory item(s).",
                              detail="\n".join(warns[:20]))
        return RuleResult(self.rule_id, Status.PASS, "MOC aligned with this change.")
