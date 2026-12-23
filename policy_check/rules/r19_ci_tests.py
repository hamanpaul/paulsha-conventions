from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from policy_check.rules.base import RuleContext, RuleResult, Status
from policy_check.rules.registry import register


_TEST_FILE_GLOBS = ("test_*.py", "*_test.py")

# This is deliberately kept broad for the malformed-YAML fallback.  Parsed
# workflows use token-aware command detection below, so comments and step names
# cannot satisfy R-19.
_CI_TEST_COMMAND = re.compile(
    r"pytest"
    r"|python3?\s+-m\s+unittest"
    r"|unittest\s+discover"
    r"|npm\s+test|pnpm\s+test|yarn\s+test"
    r"|go\s+test|cargo\s+test|ctest|make\s+test",
    re.IGNORECASE,
)
# One command between unquoted ``&&`` / ``||`` / ``;``.  Quoted text stays whole, so
# neither ``-k "a; b"`` nor ``echo "a; pytest; b"`` is cut into a fake command; an
# unbalanced quote falls through to the last alternative and is left for shlex to reject.
_SHELL_COMMAND = re.compile(
    r"""(?:\\.|"(?:\\.|[^"\\])*"|'[^']*'|(?<!&)&(?!&)|(?<!\|)\|(?!\|)|[^;&|])+""",
    re.DOTALL,
)
# How engines up to 1.0.19 split a script: inside quotes and at line continuations too.
_RELEASED_SEPARATOR = re.compile(r"&&|\|\||;|\\\n")
_CONTINUED_LINE = re.compile(r"(?<!\\)(?:\\\\)*\\$")
_INSTALL_COMMAND = re.compile(
    r"^(?:(?:sudo|command)\s+)*(?:"
    r"(?:python(?:3(?:\.\d+)?)?\s+-m\s+)?pip(?:3)?\s+install"
    r"|(?:apt(?:-get)?|apk|dnf|yum)\s+install"
    r"|npm\s+(?:i|install)"
    r"|pnpm\s+(?:add|install)"
    r"|yarn\s+add"
    r")\b",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_PYTEST = frozenset({"pytest", "py.test"})
_TEST_MODULES = frozenset({"pytest", "unittest"})

# Launchers that can wrap a test command without R-19 being able to vouch for it, mapped
# to the token that must precede the wrapped command (None: it follows directly).  A
# closed list: add an entry when a real repository needs it, not to chase shell syntax.
_LAUNCHERS: dict[str, str | None] = {
    "uv": "run",
    "uvx": None,
    "poetry": "run",
    "pipenv": "run",
    "pdm": "run",
    "hatch": "run",
    "coverage": "run",
    "tox": "--",
    "nox": "--",
    "env": None,
    "time": None,
    "timeout": None,
    "xvfb-run": None,
}
_SHELLS = frozenset({"bash", "sh"})
# These print or search their arguments, so a script quoted there never runs.
_TEXT_COMMANDS = frozenset({"echo", "printf", "grep"})
_UV_VALUE_OPTIONS = frozenset({
    "-C", "-p", "-w",
    "--directory", "--env-file", "--extra", "--from", "--group", "--no-group", "--only-group",
    "--package", "--project", "--python", "--with", "--with-editable", "--with-requirements",
})
# Options that consume the next token; without this, ``uvx --with pytest ruff`` would look
# like a test run.  Per launcher, since ``-p`` takes a value for uv but not for coverage or
# time.  An unlisted option is skipped alone and its value is then read as the wrapped
# command, which can turn FAIL into WARN or the reverse, but never into PASS.
_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "uv": _UV_VALUE_OPTIONS,
    "uvx": _UV_VALUE_OPTIONS,
    "pdm": frozenset({"-p", "--project"}),
    "hatch": frozenset({"-e", "--env"}),
    "coverage": frozenset({"--data-file", "--include", "--omit", "--rcfile", "--source"}),
    "env": frozenset({"-C", "-u"}),
    "timeout": frozenset({"-s", "--signal"}),
    "xvfb-run": frozenset({"-e", "-s", "--server-args"}),
}
_NUMBER_OR_DURATION = re.compile(r"\d+(?:\.\d+)*[smhd]?")
_STEP_OUTPUT_REFERENCE = re.compile(
    r"\bsteps\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs(?:\.|\b)"
)


@dataclass(frozen=True)
class _WorkflowFinding:
    workflow: str
    kind: str
    detail: str
    location: str = ""


def _has_test_suite(ctx: RuleContext) -> bool:
    tests_dir = ctx.repo_root / "tests"
    if not tests_dir.is_dir():
        return False
    return any(
        True
        for pattern in _TEST_FILE_GLOBS
        for _ in tests_dir.rglob(pattern)
    )


def _strip_shell_comment(line: str) -> str:
    """Remove an unquoted shell comment without changing quoted ``#`` text."""
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t\n;&|()"):
            return line[:index]
    return line


def _logical_lines(run: str) -> list[str]:
    """Lines grouped with their trailing-backslash continuations, the joints kept in place.

    A comment never continues.
    """
    lines: list[str] = []
    pending = ""
    for raw_line in run.splitlines():
        line = pending + raw_line
        if _CONTINUED_LINE.search(line) and _strip_shell_comment(line) == line:
            pending = line + "\n"
            continue
        lines.append(line)
        pending = ""
    return [*lines, pending] if pending else lines


def _unfold(command: str) -> str:
    return command.replace("\\\n", "")


def _command_tokens(command: str) -> list[str]:
    try:
        tokens = shlex.split(command, comments=False, posix=True)
    except ValueError:
        return []
    while tokens and (tokens[0] in {"!", "sudo", "command"}):
        tokens.pop(0)
    while tokens and _ASSIGNMENT.fullmatch(tokens[0]):
        tokens.pop(0)
    return tokens


def _is_test_module(arguments: list[str]) -> bool:
    return len(arguments) >= 2 and arguments[0] == "-m" and arguments[1] in _TEST_MODULES


def _tokens_run_tests(tokens: list[str]) -> bool:
    if not tokens:
        return False
    executable = tokens[0].lower()
    arguments = [token.lower() for token in tokens[1:]]

    # A path names the same interpreter (``.venv/bin/python``, ``$VENV/bin/pytest``).  Only
    # these two families: ``./make`` or ``tools/go`` may well be a repository's own script.
    basename = executable.rsplit("/", 1)[-1].removesuffix(".exe")
    if basename in _PYTEST:
        return True
    if _PYTHON.fullmatch(basename):
        return _is_test_module(arguments)
    if executable == "unittest":
        return bool(arguments) and arguments[0] == "discover"
    if executable in {"npm", "pnpm", "yarn"}:
        return bool(arguments) and arguments[0] == "test"
    if executable in {"go", "cargo", "make"}:
        return bool(arguments) and arguments[0] == "test"
    return executable == "ctest"


def _command_runs_tests(command: str) -> bool:
    if _INSTALL_COMMAND.match(command.strip()):
        return False
    return _tokens_run_tests(_command_tokens(command))


def _launcher_wraps_tests(tokens: list[str]) -> bool:
    """Whether a known launcher wraps a command R-19 would accept on its own.

    Only options, assignments and numbers may stand between the two; any other word is a
    different program (``timeout 5 grep pytest``), so the command merely mentions tests.
    A program outside the list counts only when it is handed a shell script to run
    (``docker run … sh -c "pytest"``).
    """
    if not tokens:
        return False
    launcher = tokens[0].rsplit("/", 1)[-1]
    rest = tokens[1:]
    if launcher in _SHELLS:
        while rest and (rest[0].startswith("-") or rest[0] == "pipefail"):
            if re.fullmatch(r"-[A-Za-z]*c", rest[0]):
                script = rest[1] if len(rest) > 1 else ""
                return _run_has_test_command(script) or _run_has_unsupported_form(script)
            rest = rest[1:]
        return False
    if launcher not in _LAUNCHERS:
        return launcher not in _TEXT_COMMANDS and any(
            _launcher_wraps_tests(rest[index:])
            for index, token in enumerate(rest)
            if token.rsplit("/", 1)[-1] in _SHELLS
        )
    entry = _LAUNCHERS[launcher]
    if entry is not None:
        if entry not in rest:
            return False
        rest = rest[rest.index(entry) + 1:]
    while rest:
        if _tokens_run_tests(rest) or _is_test_module(rest):
            return True
        if rest[0] in _VALUE_OPTIONS.get(launcher, ()):
            rest = rest[2:]
        elif (
            rest[0].startswith("-")
            or _ASSIGNMENT.fullmatch(rest[0])
            or _NUMBER_OR_DURATION.fullmatch(rest[0])
        ):
            rest = rest[1:]
        else:
            return _launcher_wraps_tests(rest)
    return False


def _released_engine_accepted(command: str, tokens: list[str]) -> bool:
    """Whether the split used up to 1.0.19 finds a test command that parsing does not.

    ``su ci -c "a; pytest; b"`` or an unknown wrapper with ``pytest`` on a continuation line
    used to pass.  Unless the command is known to install or print its arguments, dropping
    it to "no tests" would turn a valid workflow red on upgrade.
    """
    if "install" in tokens or "add" in tokens:
        return False
    if tokens and tokens[0] in _TEXT_COMMANDS and "$(" not in command:
        return False
    return any(_command_runs_tests(part) for part in _RELEASED_SEPARATOR.split(command))


def _shell_commands(run: str) -> list[str]:
    return [
        command
        for line in _logical_lines(run)
        for command in _SHELL_COMMAND.findall(_strip_shell_comment(line))
    ]


def _run_has_test_command(run: str) -> bool:
    return any(_command_runs_tests(_unfold(command)) for command in _shell_commands(run))


def _run_has_unsupported_form(run: str) -> bool:
    for command in _shell_commands(run):
        tokens = _command_tokens(_unfold(command))
        if _launcher_wraps_tests(tokens) or _released_engine_accepted(command, tokens):
            return True
    return False


def _has_legacy_test_match(lines: list[str]) -> bool:
    """Recognize only the old comment/install false positives in parsed runs."""
    for raw_line in lines:
        clean_line = _strip_shell_comment(raw_line)
        if _INSTALL_COMMAND.match(clean_line.strip()) and _CI_TEST_COMMAND.search(clean_line):
            return True
        if len(clean_line) < len(raw_line) and _CI_TEST_COMMAND.search(raw_line[len(clean_line):]):
            return True
    return False


def _step_is_high_risk(step: dict[str, Any], step_ids: set[str]) -> bool:
    condition = step.get("if")
    if not condition:
        return False
    if not isinstance(condition, str):
        return False
    return any(match.group(1) in step_ids for match in _STEP_OUTPUT_REFERENCE.finditer(condition))


def _workflow_findings(workflow: Path) -> tuple[list[_WorkflowFinding], bool]:
    """Return findings and whether the YAML parsed as a workflow mapping."""
    text = workflow.read_text(encoding="utf-8", errors="replace")
    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError:
        if _CI_TEST_COMMAND.search(text):
            return [
                _WorkflowFinding(
                    workflow.name,
                    "parse-fallback",
                    "YAML 解析失敗，已回退整檔字串比對；此命中僅 WARN。",
                )
            ], False
        return [
            _WorkflowFinding(
                workflow.name,
                "parse-error",
                "YAML 解析失敗，未能可靠判定 workflow 內容；此檔案需修正。",
            )
        ], False

    if not isinstance(payload, dict):
        return [], True
    jobs = payload.get("jobs")
    if not isinstance(jobs, dict):
        return [], True

    findings: list[_WorkflowFinding] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        step_ids = {
            str(step.get("id"))
            for step in steps
            if isinstance(step, dict) and isinstance(step.get("id"), str)
        }
        for step_index, step in enumerate(steps):
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            run = step["run"]
            has_test = _run_has_test_command(run)
            unsupported = not has_test and _run_has_unsupported_form(run)
            legacy_match = _has_legacy_test_match(run.splitlines())
            continued_install = not legacy_match and _has_legacy_test_match(
                [_unfold(line) for line in _logical_lines(run)]
            )
            if not (has_test or unsupported or legacy_match or continued_install):
                continue
            step_label = str(step.get("name") or step.get("id") or f"step[{step_index}]")
            location = f"{workflow.name}:{job_name}/{step_label}"
            condition = ""
            if "if" in step:
                condition = "帶 if 條件，gate 可能為條件式。"
                if _step_is_high_risk(step, step_ids):
                    condition += " 可被靜默跳過的高風險樣式。"
            if unsupported:
                findings.append(
                    _WorkflowFinding(
                        workflow.name,
                        "unsupported",
                        f"{location} 的測試指令包在 R-19 不解析的 launcher 或引號內的腳本"
                        "（unsupported）：未確認實際測試執行，也不代表沒有測試。"
                        "可辨識形式見 README 的 R-19 說明。"
                        + (f" 此 step {condition}" if condition else ""),
                        location,
                    )
                )
                continue
            if not has_test:
                findings.append(
                    _WorkflowFinding(
                        workflow.name,
                        "continued-install" if continued_install else "bypass",
                        f"{location} 僅命中註解或安裝行，未確認實際測試執行；下一版將轉 FAIL。",
                    )
                )
                continue
            if condition:
                detail = f"{location} 的測試 step {condition}"
                findings.append(_WorkflowFinding(workflow.name, "conditional", detail))
            else:
                findings.append(_WorkflowFinding(workflow.name, "actual", location))
    return findings, True


def _workflow_running_tests(ctx: RuleContext) -> tuple[list[str], list[_WorkflowFinding]]:
    workflows_dir = ctx.repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return [], []
    actual: list[str] = []
    warnings: list[_WorkflowFinding] = []
    for workflow in sorted(workflows_dir.iterdir()):
        if workflow.suffix not in (".yml", ".yaml") or not workflow.is_file():
            continue
        findings, _parsed = _workflow_findings(workflow)
        for finding in findings:
            if finding.kind == "actual":
                actual.append(finding.workflow)
            else:
                warnings.append(finding)
    return actual, warnings


def _strict_mode(ctx: RuleContext) -> bool:
    r19 = ctx.config.get("r19") if isinstance(ctx.config, dict) else None
    return isinstance(r19, dict) and r19.get("strict") is True


@register
class R19CiRunsTests:
    rule_id = "R-19"
    exempt_label = "policy-exempt:ci-tests"

    def check(self, ctx: RuleContext) -> RuleResult:
        if self.exempt_label in ctx.pr_labels:
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.SKIP,
                message=f"Skipped by exemption label: {self.exempt_label}.",
                exempt_label=self.exempt_label,
            )

        if not _has_test_suite(ctx):
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message="No test suite detected (tests/ with test files); R-19 not applicable.",
            )

        workflow_dir = ctx.repo_root / ".github" / "workflows"
        actual, warnings = _workflow_running_tests(ctx)
        if actual:
            # A recognised test command elsewhere already answers the question.
            warnings = [
                finding
                for finding in warnings
                if finding.kind not in {"unsupported", "continued-install"}
            ]
        staged_warnings = [
            finding
            for finding in warnings
            if finding.kind
            in {"bypass", "conditional", "continued-install", "parse-fallback", "unsupported"}
        ]
        if staged_warnings or (actual and warnings):
            report_warnings = warnings if actual else staged_warnings
            detail = "\n".join(f"- {finding.detail}" for finding in report_warnings)
            unsupported = [
                finding.location for finding in report_warnings if finding.kind == "unsupported"
            ]
            # In the message, not only the detail: annotations show the message alone.
            note = (
                " Unsupported command form, test execution was NOT confirmed: "
                f"{', '.join(unsupported)}."
                if unsupported
                else ""
            )
            if _strict_mode(ctx):
                return RuleResult(
                    rule_id=self.rule_id,
                    status=Status.FAIL,
                    message=(
                        "R-19 strict mode rejected a bypass-prone, conditional or "
                        f"unsupported test gate.{note}"
                    ),
                    detail=detail,
                )
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.WARN,
                message=(
                    "R-19 detected a test gate that may be bypassed or was not parsed "
                    f"reliably.{note}"
                ),
                detail=detail,
            )
        if actual:
            workflows = ", ".join(dict.fromkeys(actual))
            return RuleResult(
                rule_id=self.rule_id,
                status=Status.PASS,
                message=(
                    f"Test command recognised in CI workflow: {workflows} "
                    "(static match, not evidence that the tests ran)."
                ),
            )

        return RuleResult(
            rule_id=self.rule_id,
            status=Status.FAIL,
            message=(
                "tests/ contains test files but no .github/workflows/* workflow has a "
                "recognised test command (expected e.g. pytest / unittest / npm test)."
                if workflow_dir.is_dir()
                else "tests/ contains test files but no .github/workflows/* workflow runs them."
            ),
        )
