from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from policy_check.rules import registry
from policy_check.rules.base import RuleContext, Status

ROOT = Path(__file__).resolve().parent.parent


def make_ctx(
    repo_root: Path,
    labels: list[str] | None = None,
    config: dict | None = None,
) -> RuleContext:
    return RuleContext(
        repo_root=repo_root,
        profile="flat",
        policy_version="1.0.2",
        config=config or {},
        pr_labels=labels or [],
    )


def get_rule():
    loaded = {rule.rule_id: rule for rule in registry.load_all()}
    assert "R-19" in loaded, "R-19 is not registered"
    return loaded["R-19"]


def test_r19_pass_when_suite_and_ci(fixture_repo):
    repo = fixture_repo("ci-tests/with-suite-and-ci")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.PASS
    assert "tests.yml" in result.message


def test_r19_fail_when_suite_without_ci(fixture_repo):
    repo = fixture_repo("ci-tests/with-suite-no-ci")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.FAIL
    assert "no .github/workflows" in result.message


def test_r19_pass_vacuously_without_suite(fixture_repo):
    repo = fixture_repo("ci-tests/no-suite")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.PASS
    assert "not applicable" in result.message


def test_r19_fail_when_workflows_dir_missing(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_sample.py").write_text(
        "def test_sample():\n    assert True\n", encoding="utf-8"
    )
    result = get_rule().check(make_ctx(tmp_path))
    assert result.status == Status.FAIL


def test_r19_skip_with_exemption_label(fixture_repo):
    repo = fixture_repo("ci-tests/with-suite-no-ci")
    result = get_rule().check(make_ctx(repo, labels=["policy-exempt:ci-tests"]))
    assert result.status == Status.SKIP
    assert result.exempt_label == "policy-exempt:ci-tests"


def test_r19_warns_when_only_comment_mentions_pytest(fixture_repo):
    repo = fixture_repo("ci-tests/comment-only")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.WARN
    assert "下一版將轉 FAIL" in result.detail


def test_r19_warns_when_only_install_line_mentions_pytest(fixture_repo):
    repo = fixture_repo("ci-tests/install-only")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.WARN
    assert "安裝行" in result.detail


def test_r19_warns_when_test_step_has_conditional_guard(fixture_repo):
    repo = fixture_repo("ci-tests/conditional-skip")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.WARN
    assert "條件式" in result.detail
    assert "可被靜默跳過的高風險樣式" in result.detail


def test_r19_strict_mode_fails_bypass_warning(fixture_repo):
    repo = fixture_repo("ci-tests/comment-only")
    result = get_rule().check(make_ctx(repo, config={"r19": {"strict": True}}))
    assert result.status == Status.FAIL
    assert "strict mode" in result.message


def test_r19_pass_when_run_line_has_quoted_pipe(fixture_repo):
    # Regression: a single `|` used to be treated as a shell separator, so a
    # quoted pipe inside a run line's own arguments (e.g. `-k "a|b"`) split the
    # command mid-quote. shlex then failed on both unbalanced-quote halves and
    # the real `pytest` invocation went undetected (false negative). Only
    # `&&` / `||` / `;` are separators now.
    repo = fixture_repo("ci-tests/quoted-pipe")
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.PASS
    assert "tests.yml" in result.message


def test_r19_falls_back_to_string_matching_for_invalid_yaml(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text("def test_sample():\n    assert True\n", encoding="utf-8")
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "broken.yml").write_text(
        "jobs:\n  test: [\n    run: pytest\n", encoding="utf-8"
    )
    result = get_rule().check(make_ctx(tmp_path))
    assert result.status == Status.WARN
    assert "回退整檔字串比對" in result.detail


def make_workflow_repo(root: Path, *runs: str) -> Path:
    """A repo with a test suite whose only workflow has one named step per ``runs``."""
    (root / "tests").mkdir()
    (root / "tests" / "test_sample.py").write_text(
        "def test_sample():\n    assert True\n", encoding="utf-8"
    )
    workflow_dir = root / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    steps = [{"name": f"step {index}", "run": run} for index, run in enumerate(runs, start=1)]
    workflow = {"name": "CI", "on": "pull_request", "jobs": {"unit": {"steps": steps}}}
    (workflow_dir / "ci.yml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    return root


def run_cli(repo: Path) -> subprocess.CompletedProcess[str]:
    """R-19 through the real CLI, with ``repo`` turned into a real git repository."""
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    (repo / ".project-policy.yml").write_text(
        f"policy_profile: flat\npolicy_version: {version}\ncode_paths: []\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "CI_"))}
    return subprocess.run(
        [sys.executable, "-m", "policy_check", "--repo", str(repo), "--only", "R-19"],
        cwd=ROOT, capture_output=True, text=True, env=env, check=False,
    )


def test_r19_accepts_downstream_venv_invocation_end_to_end(fixture_repo):
    # The exact line from issue #83.
    result = run_cli(fixture_repo("ci-tests/venv-path-qualified"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "R-19 — pass" in result.stdout
    assert "ci.yml" in result.stdout


def test_r19_does_not_block_tests_run_inside_a_container(tmp_path):
    # Passed up to 1.0.19; an upgrade may warn about it but must not turn it red.
    repo = make_workflow_repo(
        tmp_path,
        'docker run --rm -v "$PWD:/w" -w /w python:3.12 '
        'sh -c "pip install -e .[test] && pytest -q && echo done"',
    )
    result = run_cli(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "R-19 — warn" in result.stdout
    assert "NOT confirmed: ci.yml:unit/step 1." in result.stdout


@pytest.mark.parametrize(
    "run",
    [
        ".venv/bin/python -m pytest -q tests",
        ".venv/bin/python3 -m pytest",
        ".venv/bin/python3.11 -m unittest",
        "./.venv/bin/pytest -q",
        '"$VENV/bin/pytest" -q',
        '"${VENV}/bin/python" -m pytest',
        "/opt/venv/bin/py.test tests",
        "PYTHONPATH=src .venv/bin/python -m pytest",
        ".venv/bin/pip install pytest && .venv/bin/python -m pytest",
        # A separator inside quotes belongs to the test command, it does not end it.
        'pytest -q -k "a; b"',
        "pytest \\\n  -q tests",
        ".venv/bin/python \\\n  -m pytest \\\n  # no arguments",
        # Neither a comment nor an escaped backslash continues onto the next line.
        "# see docs \\\npytest -q",
        "echo a\\\\\npytest -q",
        ".venv/Scripts/python.exe -m pytest",
        ".venv/Scripts/pytest.exe -q",
        '"${{ github.workspace }}/.venv/bin/python" -m pytest',
    ],
)
def test_r19_recognises_direct_test_command(tmp_path, run):
    result = get_rule().check(make_ctx(make_workflow_repo(tmp_path, run)))
    assert result.status == Status.PASS, result.detail
    assert "not evidence" in result.message


@pytest.mark.parametrize(
    "run",
    [
        # Installs stay installs, whatever the path in front of pip or python.
        ".venv/bin/pip install pytest",
        ".venv/bin/python -m pip install pytest",
        '"$VENV/bin/pip" install -U pytest',
        "uv pip install pytest",
        "uv add --dev pytest",
        "uv tool install pytest",
        "poetry add --group test pytest",
        "pipenv install pytest",
        ".venv/Scripts/pip.exe install pytest",
        "uv pip install \"pytest; python_version < '4'\"",
        # One command over several lines is still that command.
        ".venv/bin/pip install \\\n  ruff \\\n  pytest",
        "uv pip install \\\n  -e git+https://example.com/x#egg=x \\\n  pytest",
        "echo \\\n  pytest",
        # Naming a test tool is not running it, launcher or not.
        'echo "run pytest"',
        'echo "first; pytest -q; done"',
        "grep pytest setup.cfg",
        "cat .venv/bin/pytest",
        "which pytest",
        "timeout 60 grep pytest build.log",
        "time -p cat pytest",
        "env | grep pytest",
        "uv run ruff check pytest",
        "uvx --with pytest ruff check .",
        "uvx -w pytest ruff check .",
        "uv run --only-group pytest mkdocs build",
        "uv run --no-group pytest ruff check .",
        'echo bash -c "pytest"',
        'docker run img sh -c "echo pytest"',
        'docker run img sh -c "pip install pytest"',
        'bash -c "echo pytest"',
        'bash -c "pip install pytest"',
        "bash scripts/pytest",
        "coverage report --include pytest",
        "tox -e pytest",
        # Basename matching covers python and pytest only.
        "tools/go test",
        "./make test",
        # The interpreter alone proves nothing.
        ".venv/bin/python scripts/build.py",
        ".venv/bin/python -m build",
    ],
)
def test_r19_fails_when_tests_are_only_installed_or_mentioned(tmp_path, run):
    result = get_rule().check(make_ctx(make_workflow_repo(tmp_path, run)))
    assert result.status == Status.FAIL, result.message
    assert "recognised test command" in result.message


UNSUPPORTED_FORMS = [
    "uv run pytest -q",
    "uv run --frozen --extra dev python -m pytest",
    "uv run --with pytest-cov -- pytest",
    "uv run -m pytest",
    "uv tool run pytest",
    "uvx --from pytest pytest",
    "poetry run pytest",
    "poetry -C pkg run python -m unittest",
    "pipenv run pytest",
    "pdm run pytest",
    "hatch -e test run pytest",
    "tox -e py311 -- pytest tests",
    "nox -s tests -- pytest",
    "env -u DISPLAY FOO=1 pytest",
    'bash -c "pytest -q"',
    'bash -euo pipefail -c "cd pkg && .venv/bin/python -m pytest"',
    "sh -c 'uv run pytest'",
    "time pytest",
    "timeout -k 10 5m .venv/bin/python -m pytest",
    "timeout --signal KILL 600 cargo test --workspace",
    'xvfb-run -a -s "-screen 0 1024x768x24" pytest',
    ".venv/bin/coverage run --source src -m pytest",
    "uv run coverage run -m unittest discover",
    # ``-p`` takes a value for uv, but not for coverage or time.
    "uv run -p python3.12 pytest",
    "coverage run -p -m pytest",
    "time -p pytest",
    "uv run --only-group test pytest -q",
    "uv run --env-file .env --with-requirements requirements-dev.txt pytest",
    "coverage run --data-file .cov --omit setup.py -m pytest",
    "uv run \\\n  pytest",
    # A script handed to another program, or a wrapper outside the list that used to pass.
    'docker exec app sh -c "pytest -q"',
    'docker compose exec -T app sh -c "cd /app; pytest -q; coverage xml"',
    'docker run img sh -c "cd /app && \\\n  pytest -q && \\\n  coverage xml"',
    'timeout 600 docker run img bash -c "make deps && make test && make lint"',
    'nix develop -c bash -c "true && cargo test && true"',
    'su ci -c "cd /src && pytest -q && true"',
    'eval "cd a; pytest; cd -"',
    'echo "result: $(cd pkg && pytest -q && echo ok)"',
    "docker run --rm \\\n  python:3.12 \\\n  pytest -q",
]


@pytest.mark.parametrize("run", UNSUPPORTED_FORMS)
def test_r19_reports_launcher_form_as_unsupported_not_as_no_tests(tmp_path, run):
    repo = make_workflow_repo(tmp_path, "pip install pytest", run)
    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.WARN
    assert "NOT confirmed: ci.yml:unit/step 2." in result.message
    assert "unsupported" in result.detail

    strict = get_rule().check(make_ctx(repo, config={"r19": {"strict": True}}))
    assert strict.status == Status.FAIL
    assert "NOT confirmed: ci.yml:unit/step 2." in strict.message


def test_r19_recognised_command_outweighs_unsupported_form(tmp_path):
    # Repositories that already pass must not turn WARN (or FAIL under strict).
    repo = make_workflow_repo(tmp_path, "uv run pytest", ".venv/bin/pytest")
    result = get_rule().check(make_ctx(repo, config={"r19": {"strict": True}}))
    assert result.status == Status.PASS


def test_r19_multi_line_install_is_not_a_test_run(tmp_path):
    install = "pip install \\\n  ruff \\\n  pytest"
    result = get_rule().check(make_ctx(make_workflow_repo(tmp_path, install)))
    assert result.status == Status.WARN
    assert "安裝行" in result.detail


def test_r19_multi_line_install_adds_no_noise_next_to_real_tests(tmp_path):
    repo = make_workflow_repo(tmp_path, "pip install \\\n  ruff \\\n  pytest", "pytest -q")
    result = get_rule().check(make_ctx(repo, config={"r19": {"strict": True}}))
    assert result.status == Status.PASS


@pytest.mark.parametrize(
    ("condition", "high_risk"),
    [("steps.cache.outputs.cache-hit != 'true'", True), ("github.event_name == 'push'", False)],
)
def test_r19_unsupported_form_keeps_the_condition_notice(tmp_path, condition, high_risk):
    repo = make_workflow_repo(tmp_path, "timeout 900 cargo test")
    path = repo / ".github" / "workflows" / "ci.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["unit"]["steps"]
    steps[0]["if"] = condition
    steps.insert(0, {"id": "cache", "uses": "actions/cache@v4"})
    path.write_text(yaml.safe_dump(workflow), encoding="utf-8")

    result = get_rule().check(make_ctx(repo))
    assert result.status == Status.WARN
    assert "unsupported" in result.detail and "帶 if 條件" in result.detail
    assert ("可被靜默跳過的高風險樣式" in result.detail) is high_risk


def test_r19_unsupported_form_does_not_hide_other_findings(tmp_path):
    repo = make_workflow_repo(tmp_path, "python -m pip install pytest", "uv run pytest")
    detail = get_rule().check(make_ctx(repo)).detail
    assert "step 1" in detail and "安裝行" in detail
    assert "step 2" in detail and "unsupported" in detail
