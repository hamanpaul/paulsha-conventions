import os
import secrets
import sys
from typing import Iterable, Sequence

from policy_check.rules.base import RuleResult, Status
from policy_check.rules.families import OTHER, ordered_families

_ICON = {
    "pass": ":white_check_mark:",
    "fail": ":x:",
    "skip": ":warning:",
    "warn": ":warning:",
}


def _render_rule(r: RuleResult) -> list[str]:
    block = [f"## {_ICON[r.status.value]} {r.rule_id} — {r.status.value}", r.message]
    if r.exempt_label:
        block.append(f"exempt via: `{r.exempt_label}`")
    if r.detail:
        block.append(f"\n<details><summary>detail</summary>\n\n```\n{r.detail}\n```\n\n</details>")
    block.append("")
    return block


def render(
    results: Iterable[RuleResult],
    family_map: dict | None = None,
    *,
    engine_version_line: str | None = None,
    context_lines: Sequence[str] = (),
) -> str:
    """組出唯一的報告文字；stdout 與 Step Summary 都用這一份，不各自產生。"""
    # 參數刻意命名 family_map（非 families）以免遮蔽 policy_check.rules.families 模組。
    results = list(results)
    lines = ["# Policy Check Report\n"]
    header = [line for line in (engine_version_line, *context_lines) if line]
    if header:
        # 行尾兩空白＝markdown 換行，stdout 與 Step Summary 讀起來一致
        lines.append("  \n".join(header))
        lines.append("")
    fails = [r for r in results if r.status == Status.FAIL]
    unevaluated = [r for r in results if r.is_not_evaluated]
    skips = [r for r in results if r.status == Status.SKIP and not r.is_not_evaluated]
    passes = [r for r in results if r.status == Status.PASS]
    warns = [r for r in results if r.status == Status.WARN]

    partial = [r for r in results if r.unevaluated_part]
    partial_passes = sum(r.status == Status.PASS for r in partial)
    note = f" ({partial_passes} only partly evaluated)" if partial_passes else ""
    lines.append(f"- pass: {len(passes)}{note}")
    lines.append(f"- fail: {len(fails)}")
    lines.append(f"- warn: {len(warns)}")
    lines.append(f"- skip (exempt): {len(skips)}")
    lines.append(f"- skip (not evaluated): {len(unevaluated)}\n")
    if unevaluated or partial:
        gaps = sorted(r.rule_id for r in unevaluated)
        gaps += sorted(f"{r.rule_id} ({r.unevaluated_part})" for r in partial)
        lines.append(
            f"> NOT evaluated: {', '.join(gaps)}. Required context was absent (see each rule), so this "
            "result does not predict the CI verdict; run `policy-preflight` to evaluate PR rules "
            "locally.\n"
        )

    if family_map is None:
        # 向後相容：無 family map 時依 rule_id 平鋪
        for r in sorted(results, key=lambda x: x.rule_id):
            lines += _render_rule(r)
    else:
        by_family: dict[str, list[RuleResult]] = {}
        for r in results:
            by_family.setdefault(family_map.get(r.rule_id, OTHER), []).append(r)
        # 用 id(r) 追蹤已輸出者：RuleResult 是可變 dataclass、不可 hash，且 results=list(...)
        # 已把所有物件釘活整個 render()，故 id 唯一且不會被回收重用。
        emitted: set[int] = set()
        for fam in ordered_families():
            group = by_family.get(fam)
            if not group:
                continue
            lines.append(f"### {fam}")
            lines.append("")
            for r in sorted(group, key=lambda x: x.rule_id):
                lines += _render_rule(r)
                emitted.add(id(r))
        # OTHER catch-all：family 不在 ordered_families()（含未分類）者，確保不被漏印
        leftovers = [r for r in results if id(r) not in emitted]
        if leftovers:
            lines.append(f"### {OTHER}")
            lines.append("")
            for r in sorted(leftovers, key=lambda x: x.rule_id):
                lines += _render_rule(r)
    return printable("\n".join(lines))


def printable(text: str) -> str:
    """非 UTF-8 檔名以 surrogate 帶進來，直接輸出會拋 UnicodeEncodeError 而失去整份報告。"""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _escape_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _print_for_actions(report: str, fails: Sequence[RuleResult]) -> None:
    """在 Actions log 印報告，並把每個 FAIL 轉成 annotation。

    報告含 PR 內文、檔名等外部可控文字；先停用 workflow command 解析，避免其中的
    ``::`` 行被 runner 當成指令執行。
    """
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}")
    print(report)
    print(f"::{token}::")
    for r in sorted(fails, key=lambda x: x.rule_id):
        title = _escape_property(f"policy-check {r.rule_id}")
        print(f"::error title={title}::{_escape_data(printable(r.message))}")


def emit(
    results: Iterable[RuleResult],
    family_map: dict | None = None,
    *,
    engine_version_line: str | None = None,
    context_lines: Sequence[str] = (),
) -> int:
    results = list(results)
    report = render(
        results,
        family_map,
        engine_version_line=engine_version_line,
        context_lines=context_lines,
    )
    fails = [r for r in results if r.status == Status.FAIL]

    # stdout 恆有完整 verdict：只寫 Step Summary 會讓 log 只剩 exit code。
    if os.environ.get("GITHUB_ACTIONS") == "true":
        _print_for_actions(report, fails)
    else:
        print(report)
    sys.stdout.flush()

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

    return 1 if fails else 0
