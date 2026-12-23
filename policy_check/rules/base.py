# policy_check/rules/base.py
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol, Optional


class Status(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"       # 豁免 label 生效，或缺 context 而未評估（見 not_evaluated）
    WARN = "warn"       # 未來 MINOR 新 rule 的過渡期


@dataclass
class RuleResult:
    rule_id: str
    status: Status
    message: str
    detail: str = ""      # 供 report 展開（例 diff）
    exempt_label: Optional[str] = None
    # 規則有評估、但缺 context 而沒看到的部分；報告會列出，不讓 PASS 看起來像全部看過。
    unevaluated_part: Optional[str] = None

    @property
    def is_not_evaluated(self) -> bool:
        """SKIP 但沒有豁免依據：規則根本沒被評估，不得當成通過。"""
        return self.status == Status.SKIP and not self.exempt_label


def not_evaluated(rule_id: str, missing: str) -> RuleResult:
    """缺少必要 context 時的唯一回報形式：SKIP + 明確原因，絕不回 PASS。"""
    return RuleResult(rule_id, Status.SKIP, f"{missing} absent — not evaluated.")


def not_adopted(rule_id: str) -> RuleResult:
    """規則檢查的是導入 conventions 才會有的檔案；未導入的 repo 沒有可評估的對象。"""
    return RuleResult(
        rule_id,
        Status.SKIP,
        "repository has not adopted conventions — not evaluated.",
    )


@dataclass
class RuleContext:
    repo_root: Path
    profile: str                          # stage-driven | flat
    policy_version: str
    config: dict = field(default_factory=dict)     # parsed project policy manifest
    pr_title: Optional[str] = None
    pr_body: Optional[str] = None
    pr_labels: list[str] = field(default_factory=list)
    pr_base_ref: Optional[str] = None              # e.g. main
    pr_head_ref: Optional[str] = None              # e.g. feature/foo
    repo_visibility: Optional[str] = None
    changed_files: list[str] = field(default_factory=list)
    latest_tag: Optional[str] = None
    provider: Optional[str] = None                 # "github" | "gitlab" | None
    pr_body_truncated: bool = False                # provider 只給了內文的前段
    # False：base 未知或 diff 算不出來，此時 changed_files 的空值不代表「沒有變動」。
    changes_known: bool = True
    # --worktree 且工作樹有未 commit 的變更；只看 commit 的規則須回報這部分未評估。
    uncommitted: bool = False
    pr_head_sha: Optional[str] = None              # PR head commit（event 提供時）
    pr_base_sha: Optional[str] = None              # diff base commit（provider 提供時）
    context_source: str = "none"                   # PR context 的來源，供報告呈現
    labels_source: str = "none"                    # labels 的來源，供報告呈現
    adopted: bool = True                           # False：config 來自 repo 外部，repo 沒有 manifest
    selected_engine: Optional[str] = None          # repo 外部指定的引擎版本；None＝依 policy_version

    @property
    def has_pr_context(self) -> bool:
        return self.provider is not None or any(
            value is not None
            for value in (self.pr_title, self.pr_body, self.pr_base_ref, self.pr_head_ref)
        )


class Rule(Protocol):
    rule_id: str                                   # 例 "R-01"
    exempt_label: Optional[str]                    # 例 "policy-exempt:readme-sections" 或 None

    def check(self, ctx: RuleContext) -> RuleResult: ...
