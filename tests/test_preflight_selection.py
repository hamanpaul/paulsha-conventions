"""#95：外部指定版本、多來源選擇、未導入 repo 的端到端行為（真 git、真 launcher）。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.runtime_fixtures import ARC, OLD_PREFLIGHT, UPSTREAM, Workspace, activate, add_release

URL = f"{UPSTREAM['remote_base']}/{UPSTREAM['engine_repo']}"
ARC_URL = f"{ARC['remote_base']}/{ARC['engine_repo']}"


@pytest.fixture(scope="module")
def deployed(tmp_path_factory):
    """Two distributions side by side; both have a 9.8.0."""
    work = Workspace(tmp_path_factory.mktemp("deployed"))
    root = work.share / "paulsha-conventions"
    add_release(root, "1.0.19", preflight=OLD_PREFLIGHT)
    add_release(root, "9.8.0")
    add_release(root, "9.8.1")
    add_release(work.share / "arc-conventions", "9.8.0", ARC)
    return work, root


@pytest.fixture
def work(tmp_path):
    return Workspace(tmp_path / "work")


def _selection(result) -> str:
    lines = [line for line in result.stdout.splitlines() if line.startswith("selection: ")]
    assert len(lines) == 1, result.stdout + result.stderr
    return lines[0]


def _last(result) -> str:
    return result.stdout.rstrip().splitlines()[-1]


def _state(root: Path) -> tuple[str, str]:
    return (root / "state.json").read_text(), str((root / "current").resolve())


# --- installed releases: versions and sources in one session ------------------------


def test_one_session_uses_each_repository_own_version_and_source(deployed):
    work, root = deployed
    first = work.target("first", "9.8.0")
    second = work.target("second", "9.8.1")
    gitlab = work.target(
        "gitlab",
        "9.8.0",
        files={
            ".gitlab-ci.yml": "include:\n"
            f"  - project: '{ARC['engine_repo']}'\n    ref: v9.8.0\n    file: gate.yml\n"
        },
    )
    before = _state(root)

    for repo, source, version, basis in (
        (first, URL, "9.8.0", "running distribution"),
        (second, URL, "9.8.1", "running distribution"),
        (gitlab, ARC_URL, "9.8.0", ".gitlab-ci.yml:2 include project"),
    ):
        result = work.launcher(root, repo, "--offline")
        assert result.returncode == 0, result.stdout + result.stderr
        line = _selection(result)
        assert f"source={source} ({basis}" in line
        assert f"version={version} (.project-policy.yml policy_version)" in line
        assert f"artifact=installed-bundle v{version}@" in line
        assert _last(result) == "PREFLIGHT PASS"

    # Same version number, different distribution: never the same artifact.
    artifacts = {
        re.search(r"artifact=(.*)", _selection(work.launcher(root, repo, "--offline")))[1]
        for repo in (first, gitlab)
    }
    assert len(artifacts) == 2
    assert _state(root) == before
    assert work.network_commands() == []


def test_explicit_version_wins_for_this_run_only_and_says_so(deployed):
    work, root = deployed
    repo = work.target("override", "9.8.0")
    before = _state(root)

    result = work.launcher(root, repo, "--conventions-version", "9.8.1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "version=9.8.1 (--conventions-version; overrides .project-policy.yml "
        "policy_version 9.8.0 for this run only)" in _selection(result)
    )
    assert "not evaluated: R-23" in result.stdout  # the repo's own pip pin is not what ran
    assert _last(result) == "PREFLIGHT PASS (override: 9.8.1; repo pins 9.8.0)"

    # Nothing persisted: the next plain run is the pinned gate again.
    assert work.git(repo, "status", "--porcelain") == ""
    assert _state(root) == before
    again = work.launcher(root, repo)
    assert "version=9.8.0 (.project-policy.yml" in _selection(again)
    assert _last(again) == "PREFLIGHT PASS"


def test_an_override_never_softens_a_failure(deployed):
    work, root = deployed
    repo = work.target("override-fails", "9.8.0")
    (repo / "README.md").unlink()
    result = work.launcher(root, repo, "--conventions-version", "9.8.1")
    assert result.returncode == 1
    assert _last(result) == "PREFLIGHT FAIL"
    assert "PREFLIGHT PASS" not in result.stdout


def test_explicit_version_equal_to_the_pin_is_not_an_override(deployed):
    work, root = deployed
    repo = work.target("same", "9.8.0")
    result = work.launcher(root, repo, "--conventions-version=9.8.0")
    assert "same as .project-policy.yml policy_version" in _selection(result)
    assert _last(result) == "PREFLIGHT PASS"


def test_old_release_still_serves_its_pin_but_not_external_selection(deployed):
    work, root = deployed
    repo = work.target("old", "1.0.19")
    result = work.launcher(
        root, repo, "--offline", "--conventions-version", "1.0.19", "--fetch-engine"
    )
    assert result.returncode == 0, result.stderr
    assert "artifact=installed-bundle v1.0.19@" in _selection(result)
    arguments = json.loads(
        next(line for line in result.stdout.splitlines() if line.startswith("old preflight: "))[15:]
    )
    assert "--offline" in arguments
    assert not [
        value for value in arguments if value.startswith(("--conventions-", "--fetch-engine"))
    ]

    newer = work.target("old-override", "9.8.0")
    refused = work.launcher(root, newer, "--conventions-version", "1.0.19")
    assert refused.returncode == 1
    assert "1.0.19 cannot run in place of the version a repository pins" in refused.stderr
    assert "needs 1.0.20 or newer" in refused.stderr

    bare = work.target("old-unadopted", None)
    refused = work.launcher(root, bare, "--conventions-version", "1.0.19")
    assert refused.returncode == 1
    assert "no project policy manifest" in refused.stderr


def test_missing_version_fails_without_network_or_substitute(deployed):
    work, root = deployed
    repo = work.target("missing", "9.9.9")
    work.network_commands()
    result = work.launcher(root, repo)
    assert result.returncode == 1
    assert "9.9.9 is not installed" in result.stderr
    assert "installed: 1.0.19, 9.8.0, 9.8.1" in result.stderr
    assert "install.sh --root" in result.stderr and "--fetch-engine" in result.stderr
    assert "PASS" not in result.stdout
    assert work.network_commands() == []


# --- source conflicts ----------------------------------------------------------------


def _workflow(repo: str, ref: str = "a" * 40) -> str:
    return (
        "jobs:\n  policy:\n"
        f"    uses: {repo}/.github/workflows/reusable-policy-check.yml@{ref}\n"
        f"    with:\n      policy_engine_ref: {ref}\n"
    )


def test_source_conflicts_are_errors_with_their_evidence(deployed):
    work, root = deployed
    repo = work.target(
        "conflict",
        "9.8.0",
        files={
            ".github/workflows/gate.yaml": _workflow("someone/other-conventions"),
            ".gitlab-ci.yml": f"include:\n- project: {ARC['engine_repo']}\n",
        },
    )
    result = work.launcher(root, repo)
    assert result.returncode == 1
    assert "more than one conventions source" in result.stderr
    assert "someone/other-conventions (.github/workflows/gate.yaml:3 uses)" in result.stderr
    assert f"{ARC['engine_repo']} (.gitlab-ci.yml:2 include project)" in result.stderr

    declared = work.target(
        "contradiction", "9.8.0", files={".gitlab-ci.yml": f"include:\n- project: {ARC['engine_repo']}\n"}
    )
    result = work.launcher(root, declared, "--conventions-source", "paulsha-conventions")
    assert result.returncode == 1
    assert "contradicts the target repository" in result.stderr


def test_explicit_source_by_installed_name_runs_that_distribution(deployed):
    work, root = deployed
    repo = work.target("by-name", "9.8.0")
    result = work.launcher(root, repo, "--conventions-source", "arc-conventions")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"source={ARC_URL} (--conventions-source)" in _selection(result)

    unknown = work.launcher(root, repo, "--conventions-source", "nobody-conventions")
    assert unknown.returncode == 1
    assert "installed: arc-conventions, paulsha-conventions" in unknown.stderr


def test_declared_source_is_never_fetched_on_the_repository_word(deployed):
    work, root = deployed
    other = "someone/other-conventions"
    repo = work.target("declared", "9.8.0", files={".github/workflows/gate.yml": _workflow(other)})
    work.network_commands()
    for args in ((), ("--fetch-engine",)):
        for run in (lambda *a: work.launcher(root, repo, *a), lambda *a: work.cli(repo, *a)):
            result = run(*args)
            assert result.returncode != 0
            assert f"no installed runtime of conventions source {other}" in result.stderr
            assert "never authorises fetching" in result.stderr
            assert "PASS" not in result.stdout
    assert work.network_commands() == []


def test_foreign_workflow_pin_is_not_fetched(work):
    """policy-check.yml may call any workflow file name; the pin resolver sees it too."""
    text = _workflow("someone/other-conventions").replace("reusable-policy-check", "gate")
    repo = work.target(
        "foreign-pin",
        "9.8.0",
        manifest="",
        files={".github/workflows/policy-check.yml": text},
    )
    config = repo / ".project-policy.yml"
    config.write_text(config.read_text().replace("conventions_engine:\n  mode: pip\n", ""))
    work.network_commands()
    result = work.cli(repo, "--policy-only")
    assert result.returncode == 1
    assert "workflow pins an engine from someone/other-conventions" in result.stdout
    assert work.network_commands() == []


# --- repositories that have not adopted conventions ----------------------------------


def test_unadopted_repository_needs_an_explicit_version(deployed):
    work, root = deployed
    repo = work.target("bare", None)
    for result in (work.launcher(root, repo, "--policy-only"), work.cli(repo, "--policy-only")):
        assert result.returncode != 0
        assert "pass --conventions-version X.Y.Z" in result.stderr
        assert "9.8.0, 9.8.1" in result.stderr
        assert "PASS" not in result.stdout


def test_unadopted_repository_runs_with_the_builtin_config(deployed):
    work, root = deployed
    repo = work.target("builtin", None)
    result = work.launcher(root, repo, "--conventions-version", "9.8.0", "--policy-only")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "the repository has not adopted conventions" in _selection(result)
    assert "not evaluated: R-08, R-13, R-14" in result.stdout
    assert _last(result) == "PREFLIGHT PASS"
    assert work.git(repo, "status", "--porcelain", "--ignored") == ""

    # Every other rule is judged as usual.
    (repo / "README.md").write_text("# x\n")
    failed = work.launcher(root, repo, "--conventions-version", "9.8.0", "--policy-only")
    assert failed.returncode == 1
    assert _last(failed) == "PREFLIGHT FAIL"

    full = work.launcher(root, repo, "--conventions-version", "9.8.0")
    assert full.returncode == 2
    assert "--policy-only" in full.stderr and "--project-config" in full.stderr


def test_unadopted_repository_runs_steps_from_an_external_config(deployed, tmp_path):
    work, root = deployed
    repo = work.target("external", None)
    config = tmp_path / "external.yml"
    config.write_text(
        "policy_profile: flat\npolicy_version: 9.8.0\npreflight:\n  steps:\n"
        "    - name: where\n      kind: validation\n      "
        + 'argv: ["python3", "-c", "import os, sys; sys.exit(not os.path.samefile('
        + f"'{repo}', os.getcwd()))\"]\n"
    )
    args = ("--project-config", str(config))
    result = work.launcher(root, repo, "--conventions-version", "9.8.0", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "where: PASS" in result.stdout
    assert _last(result) == "PREFLIGHT PASS"

    # The external manifest pins like a manifest does: used alone, overridden loudly.
    alone = work.launcher(root, repo, *args)
    assert "version=9.8.0 (--project-config external.yml policy_version)" in _selection(alone)
    override = work.launcher(root, repo, "--conventions-version", "9.8.1", *args)
    assert _last(override) == "PREFLIGHT PASS (override: 9.8.1; project config pins 9.8.0)"

    config.write_text("policy_profile: flat\npolicy_version: 9.8.0\nsecret_scan: 3\n")
    invalid = work.launcher(root, repo, "--policy-only", *args)
    assert invalid.returncode == 1
    assert _last(invalid) == "PREFLIGHT FAIL"


def test_project_config_does_not_replace_a_manifest(deployed, tmp_path):
    work, root = deployed
    repo = work.target("has-manifest", "9.8.0")
    config = tmp_path / "external.yml"
    config.write_text("policy_profile: flat\npolicy_version: 9.8.1\n")
    for run in (lambda *a: work.launcher(root, repo, *a), lambda *a: work.cli(repo, *a)):
        result = run("--project-config", str(config))
        assert result.returncode != 0
        assert "only for a repository without a manifest" in result.stderr


# --- engines that are not installed --------------------------------------------------


def test_fetch_then_offline_cache_then_moved_tag(work):
    root = work.share / "paulsha-conventions"
    add_release(root, "9.8.0")
    commits = work.engine_remote("9.8.1", "9.8.2")
    repo = work.target("fetch", "9.8.1")
    before = _state(root)

    absent = work.launcher(root, repo, "--fetch-engine", "--offline")
    assert absent.returncode == 1
    assert f"{URL} 9.8.1 is not cached" in absent.stdout
    assert _last(absent) == "PREFLIGHT FAIL"
    assert work.network_commands() == []

    fetched = work.launcher(root, repo, "--fetch-engine")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr
    assert f"artifact=cache@{commits['9.8.1']}" in _selection(fetched)
    assert _last(fetched) == "PREFLIGHT PASS"
    commands = work.network_commands()
    assert any("ls-remote" in command for command in commands)
    assert any(f"fetch --depth 1 origin {commits['9.8.1']}" in command for command in commands)
    assert _state(root) == before  # the runtime and its active release are untouched

    offline = work.launcher(root, repo, "--fetch-engine", "--offline")
    assert offline.returncode == 0, offline.stdout + offline.stderr
    assert f"artifact=cache@{commits['9.8.1']}" in _selection(offline)
    assert work.network_commands() == []

    # Without the option the cache is not consulted either.
    assert "is not installed" in work.launcher(root, repo, "--offline").stderr

    override = work.launcher(root, repo, "--fetch-engine", "--conventions-version", "9.8.2")
    assert override.returncode == 0, override.stdout + override.stderr
    assert _last(override) == "PREFLIGHT PASS (override: 9.8.2; repo pins 9.8.1)"

    bare = work.remotes / "github.com" / f"{UPSTREAM['engine_repo']}.git"
    work.git(bare, "tag", "-f", "-a", "v9.8.1", "-m", "moved", commits["9.8.2"])
    moved = work.launcher(root, repo, "--fetch-engine")
    assert moved.returncode == 1
    assert "moved" in moved.stdout and commits["9.8.1"] in moved.stdout
    assert _last(moved) == "PREFLIGHT FAIL"


def test_installed_release_is_preferred_and_a_damaged_one_is_not_bypassed(work):
    root = work.share / "paulsha-conventions"
    release = add_release(root, "9.8.0")
    add_release(root, "9.8.1")
    work.engine_remote("9.8.0")
    repo = work.target("installed", "9.8.0")

    result = work.launcher(root, repo, "--fetch-engine")
    assert "artifact=installed-bundle v9.8.0@" in _selection(result)
    module = next(release.glob("venv/lib/python*/site-packages/policy_check/cli.py"))
    module.write_text(module.read_text() + "# tampered\n")
    damaged = work.launcher(root, repo, "--fetch-engine")
    assert damaged.returncode == 1
    assert "installed file" in damaged.stderr
    assert "PASS" not in damaged.stdout
    assert work.network_commands() == []


def test_fetch_failures_name_the_source_and_version(work):
    repo = work.target("failures", "9.8.0")
    unreachable = work.cli(repo, "--fetch-engine")
    assert unreachable.returncode == 1
    assert f"cannot reach {URL} to resolve tag v9.8.0" in unreachable.stdout

    work.engine_remote("9.8.1")
    missing = work.cli(repo, "--fetch-engine")
    assert missing.returncode == 1
    assert f"{URL} has no release tag v9.8.0" in missing.stdout

    bare = work.remotes / "github.com" / f"{UPSTREAM['engine_repo']}.git"
    work.git(bare, "tag", "-a", "v9.8.0", "-m", "wrong", "v9.8.1^{}")
    mislabelled = work.cli(repo, "--fetch-engine")
    assert mislabelled.returncode == 1
    assert "contains VERSION '9.8.1'" in mislabelled.stdout
    offline = work.cli(repo, "--fetch-engine", "--offline")
    assert "is not cached" in offline.stdout  # a rejected fetch leaves no usable record


def test_damaged_cache_fails_offline(work):
    commits = work.engine_remote("9.8.0")
    repo = work.target("damaged", "9.8.0")
    assert work.cli(repo, "--fetch-engine").returncode == 0
    cache = (
        work.home / ".cache/paulsha-conventions/preflight/@github.com" / UPSTREAM["engine_repo"]
    )
    checkout = cache / commits["9.8.0"] / "repo"
    (checkout / "VERSION").write_text("9.8.0 \n")
    work.network_commands()
    result = work.cli(repo, "--fetch-engine", "--offline")
    assert result.returncode == 1
    assert "missing or fails verification" in result.stdout

    (cache / "v9.8.0.json").write_text("{}")
    result = work.cli(repo, "--fetch-engine", "--offline")
    assert result.returncode == 1
    assert "cached release record is invalid" in result.stdout
    assert work.network_commands() == []


def test_same_repository_path_on_two_hosts_never_shares_a_cache(work):
    path = UPSTREAM["engine_repo"]
    first = work.engine_remote("9.8.0", marker="github")
    second = work.engine_remote("9.8.0", host="gitlab.example.com", marker="gitlab")
    repo = work.target("hosts", "9.8.0")

    own = work.cli(repo, "--fetch-engine")
    other = work.cli(
        repo, "--fetch-engine", "--conventions-source", f"https://gitlab.example.com/{path}.git"
    )
    assert own.returncode == other.returncode == 0, own.stdout + other.stdout + other.stderr
    assert f"source=https://github.com/{path} " in _selection(own)
    assert f"source=https://gitlab.example.com/{path} " in _selection(other)
    assert f"cache@{first['9.8.0']}" in _selection(own)
    assert f"cache@{second['9.8.0']}" in _selection(other)
    cache = work.home / ".cache/paulsha-conventions/preflight"
    for host, commit in (("github.com", first), ("gitlab.example.com", second)):
        assert (cache / f"@{host}" / path / commit["9.8.0"] / "repo" / "MARKER").is_file()


def test_named_nested_gitlab_source_can_be_fetched(work):
    commits = work.engine_remote("9.8.0", host="gitlab.example.com", repo=ARC["engine_repo"])
    repo = work.target(
        "nested",
        "9.8.0",
        files={".gitlab-ci.yml": f"include:\n  project: {ARC['engine_repo']}\n"},
    )
    result = work.cli(repo, "--fetch-engine", "--conventions-source", ARC_URL)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"source={ARC_URL} (--conventions-source)" in _selection(result)
    assert f"cache@{commits['9.8.0']}" in _selection(result)

    # Naming it without permission to fetch reaches no network.
    work.network_commands()
    refused = work.cli(repo, "--conventions-source", ARC_URL)
    assert refused.returncode == 2
    assert "add --fetch-engine" in refused.stderr
    assert work.network_commands() == []


def test_workflow_pinned_engine_passes_its_own_version_gate(work):
    """The interpreter's installed policy-check has another version than the cached engine."""
    commits = work.engine_remote("9.8.0")
    repo = work.target("workflow", "9.8.0", manifest="tier: shareable\n")
    config = repo / ".project-policy.yml"
    config.write_text(config.read_text().replace("tier: shareable\n", "", 1))
    workflow = repo / ".github/workflows/policy-check.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(_workflow(UPSTREAM["engine_repo"], commits["9.8.0"]))
    result = work.cli(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"version=9.8.0 (.project-policy.yml policy_version) artifact=cache@{commits['9.8.0']}" in (
        _selection(result)
    )
    assert work.network_commands()

    # The gate still does its job: a pin that is not that engine fails.
    config.write_text(config.read_text().replace("policy_version: 9.8.0", "policy_version: 9.8.5"))
    skewed = work.cli(repo)
    assert skewed.returncode == 1
    assert "version=9.8.0 (workflow policy_engine_ref; the repository declares 9.8.5)" in (
        _selection(skewed)
    )
    assert "running policy-check engine is 9.8.0" in skewed.stdout
    requested = work.cli(repo, "--conventions-version", "9.8.5")
    assert requested.returncode == 1
    assert "is version 9.8.0, not the requested 9.8.5" in requested.stdout
    assert "policy:" not in requested.stdout


# --- the skill in a source checkout --------------------------------------------------


@pytest.fixture
def skill(work):
    """The wrapper inside a clean canonical checkout of 9.8.1."""
    work.engine_remote("9.8.0", "9.8.1")
    checkout = work.base / "checkout"
    work.git(work.base, "clone", "-q", f"{URL}.git", str(checkout))
    # The ssh form, because `git remote get-url` would show the fixture's rewritten URL.
    work.git(checkout, "remote", "set-url", "origin", f"git@github.com:{UPSTREAM['engine_repo']}")
    work.network_commands()
    return [str(checkout / "skills/preflight-ci/scripts/preflight.sh")]


def test_skill_checkout_serves_its_version_and_refuses_another_pin(work, skill):
    repo = work.target("match", "9.8.1")
    result = work.run(skill, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "artifact=source-checkout@" in _selection(result)

    add_release(work.share / "paulsha-conventions", "9.8.0")
    skewed = work.run(skill, work.target("skewed", "9.8.0"))
    assert skewed.returncode == 1
    assert "VERSION mismatch: expected '9.8.0', got '9.8.1'" in skewed.stdout
    assert "--conventions-version 9.8.0" in skewed.stdout
    assert "artifact=unresolved" in _selection(skewed)
    assert work.network_commands() == []


def test_skill_checkout_reaches_installed_then_cached_engines(work, skill):
    repo = work.target("request", "9.8.0")
    request = ("--conventions-version", "9.8.0")

    missing = work.run(skill, repo, *request)
    assert missing.returncode == 1
    assert "9.8.0 is not installed" in missing.stdout
    assert work.network_commands() == []

    fetched = work.run(skill, repo, *request, "--fetch-engine")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr
    assert "artifact=cache@" in _selection(fetched)

    root = work.share / "paulsha-conventions"
    add_release(root, "9.8.0")
    installed = work.run(skill, repo, *request, "--fetch-engine")
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert "artifact=installed-bundle v9.8.0@" in _selection(installed)

    override = work.run(skill, repo, "--conventions-version", "9.8.1")
    assert "artifact=source-checkout@" in _selection(override)
    assert _last(override) == "PREFLIGHT PASS (override: 9.8.1; repo pins 9.8.0)"

    unadopted = work.target("skill-bare", None)
    result = work.run(skill, unadopted, "--conventions-version", "9.8.1", "--policy-only")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "artifact=source-checkout@" in _selection(result)


def test_skill_checkout_hands_a_foreign_source_to_its_own_runtime(work, skill):
    add_release(work.share / "arc-conventions", "9.8.0", ARC)
    repo = work.target(
        "foreign", "9.8.0", files={".gitlab-ci.yml": f"include:\n- project: {ARC['engine_repo']}\n"}
    )
    result = work.run(skill, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"source={ARC_URL} (.gitlab-ci.yml:2 include project)" in _selection(result)
    assert "artifact=installed-bundle v9.8.0@" in _selection(result)


def test_activating_an_older_release_does_not_change_what_a_pin_selects(work):
    root = work.share / "paulsha-conventions"
    add_release(root, "9.8.0")
    add_release(root, "9.8.1")
    repo = work.target("pinned", "9.8.1")
    activate(root, "9.8.0")
    result = work.launcher(root, repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "version=9.8.1 (.project-policy.yml policy_version)" in _selection(result)
