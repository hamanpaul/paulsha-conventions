from __future__ import annotations

import re

from policy_check.rules.base import RuleContext, RuleResult, Status, not_evaluated
from policy_check.rules.registry import register


@register
class R11PrBodyChecklist:
    rule_id = "R-11"
    exempt_label = "wip"

    _unchecked_checkbox_pattern = re.compile(r"(?mi)^\s*[-*]\s+\[\s\]\s*.*$")

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.SKIP,
                message="R-11 skipped for wip PR.",
                exempt_label=self.exempt_label,
            )

        if ctx.pr_body is None:
            return not_evaluated(self.rule_id, "PR context (body)")

        unchecked = self._unchecked_checkbox_pattern.findall(ctx.pr_body)
        if unchecked:
            preview = "\n".join(line.strip() for line in unchecked[:5])
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.FAIL,
                message=f"PR body contains unchecked checklist items: {len(unchecked)}.",
                detail=preview,
            )

        if ctx.pr_body_truncated:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.WARN,
                message="PR body was truncated by the provider; the rest was not evaluated.",
                unevaluated_part="truncated PR body",
            )

        return RuleResult(
            rule_id=self.rule_id,
            status=Status.PASS,
            message="PR body checklist is fully checked.",
        )
