from __future__ import annotations

import re

from policy_check.rules.base import RuleContext, RuleResult, Status, not_evaluated
from policy_check.rules.registry import register


@register
class R17PrIssueLink:
    rule_id = "R-17"
    exempt_label = "policy-exempt:issue-link"

    # Bare issue reference, e.g. "#12". ATX headings ("# Title") never match
    # because a digit must immediately follow the hash.
    _issue_ref_pattern = re.compile(r"#\d+")

    # GitHub-recognized closing keywords + an issue reference, e.g. "Closes #12",
    # "Fixes: #3", "resolved #45". Presence of any one auto-closes the issue and
    # records a cross-reference on the issue timeline when merged into the default branch.
    _closing_pattern = re.compile(
        r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b[:\s]+#\d+"
    )

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.SKIP,
                message=f"R-17 exempted by label: {self.exempt_label}",
                exempt_label=self.exempt_label,
            )

        if ctx.pr_body is None:
            return not_evaluated(self.rule_id, "PR context (body)")

        if self._closing_pattern.search(ctx.pr_body):
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message="PR body links an issue with a closing keyword.",
            )

        if ctx.pr_body_truncated:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.WARN,
                message="PR body was truncated by the provider; the rest was not evaluated.",
                unevaluated_part="truncated PR body",
            )

        if not self._issue_ref_pattern.search(ctx.pr_body):
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message="No issue reference in PR body; nothing to link.",
            )

        return RuleResult(
            rule_id=self.rule_id,
            # Advisory by design: a reference-only PR is legitimate, and the worst case
            # of a missed keyword is an issue that has to be closed by hand. See
            # docs/rule-disposition.md for the evidence behind the downgrade.
            status=Status.WARN,
            message=(
                "PR body references an issue (#N) but uses no closing keyword (advisory). "
                "If this PR is meant to close the issue, write Closes/Fixes/Resolves #N; "
                "a reference-only PR needs no change."
            ),
        )
