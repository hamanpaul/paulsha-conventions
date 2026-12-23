from __future__ import annotations

from fnmatch import fnmatch

from policy_check.rules._doc_scope import is_canonical_doc
from policy_check.rules.base import RuleContext, RuleResult, Status, not_evaluated
from policy_check.rules.registry import register


@register
class R18DocsSync:
    rule_id = "R-18"
    exempt_label = "policy-exempt:docs-sync"

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.SKIP,
                message=f"R-18 exempted by label: {self.exempt_label}",
                exempt_label=self.exempt_label,
            )
        if not ctx.changes_known:
            if ctx.has_pr_context:
                return RuleResult(
                    rule_id=self.rule_id,
                    status=Status.WARN,
                    message=(
                        "PR context is present but this checkout cannot show the PR's change "
                        "set (shallow clone, missing base, or HEAD is not the PR) — not evaluated."
                    ),
                    unevaluated_part="PR change set",
                )
            return not_evaluated(self.rule_id, "PR diff context")

        code_paths = ctx.config.get("code_paths") or []
        has_code_change = any(
            any(changed_file and fnmatch(changed_file, pattern) for pattern in code_paths)
            for changed_file in ctx.changed_files
        )
        if not has_code_change:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message="No code path files changed.",
            )
        if any(is_canonical_doc(changed_file, ctx.config) for changed_file in ctx.changed_files):
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message="Code change detected and canonical docs were updated.",
            )
        return RuleResult(
            rule_id=self.rule_id,
            status=Status.WARN,
            message=(
                "Code changed but no canonical docs update detected (advisory). "
                "Update docs if behavior changed, or apply the policy-exempt:docs-sync label."
            ),
        )
