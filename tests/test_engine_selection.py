"""#95：選擇規則本身——來源偵測、優先序、交棒與舊版相容的正反例。"""
from __future__ import annotations

import os
import re
from argparse import Namespace
from pathlib import Path

import pytest

from policy_check import cli, config, engine_gate, preflight
from policy_check.rules.base import RuleContext, Status
from policy_check.rules.r08_policy_config_schema import R08PolicyConfigSchema
from policy_check.rules.r13_agent_files_exist import R13AgentFilesExist
from policy_check.rules.r14_agent_files_version import R14AgentFilesVersion
from policy_check.rules.r23_engine_pin_attestation import R23EnginePinAttestation
from policy_check.runtime_bundle import builder, manager
from tests.runtime_fixtures import ARC, UPSTREAM, fake_runtime

OWN = manager.EngineSource(
    UPSTREAM["engine_repo"],
    f"{UPSTREAM['remote_base']}/{UPSTREAM['engine_repo']}",
    UPSTREAM["distribution_name"],
)
USES = "    uses: {}/.github/workflows/reusable-policy-check.yml@v1.0.0"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("XDG_DATA_HOME", "PSC_CONVENTIONS_ROOT", "PSC_PREFLIGHT_DELEGATED"):
        monkeypatch.delenv(name, raising=False)


def _write(repo: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8")
    return repo


# --- detection -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({}, {}),
        (
            {".project-policy.yml": "policy_version: 1.0.0\nconventions_engine:\n  mode: pip\n  repo: 'a/b'  # x\n"},
            {"a/b": [".project-policy.yml:4 conventions_engine.repo"]},
        ),
        (
            {".project-policy.yml": "conventions_engine: {mode: pip, repo: a/b/c-conventions}\n"},
            {"a/b/c-conventions": [".project-policy.yml:1 conventions_engine.repo"]},
        ),
        ({".project-policy.yml": 'conventions_engine:\n  repo: ""\n'}, {}),
        ({".project-policy.yml": "conventions_engine:\n  # repo: a/b\n  mode: pip\nother:\n  repo: x/y\n"}, {}),
        ({".paul-project.yml": "conventions_engine:\n  repo: a/b\n"}, {"a/b": [".paul-project.yml:2 conventions_engine.repo"]}),
        (
            {".github/workflows/one.yml": USES.format("a/b"), ".github/workflows/two.yaml": USES.format("a/b")},
            {"a/b": [".github/workflows/one.yml:1 uses", ".github/workflows/two.yaml:1 uses"]},
        ),
        (
            {
                ".github/workflows/one.yml": "#" + USES.format("a/b"),
                ".github/workflows/two.yml": "    uses: ./.github/workflows/reusable-policy-check.yml",
                ".github/workflows/three.yml": "    uses: a/b/.github/workflows/other.yml@v1",
                ".github/workflows/notes.md": USES.format("a/b"),
            },
            {},
        ),
        (
            {".gitlab-ci.yml": 'include:\n  - local: x.yml\n  - project: "g/h/i/arc-conventions"\n    ref: v1\n'},
            {"g/h/i/arc-conventions": [".gitlab-ci.yml:3 include project"]},
        ),
        ({".gitlab-ci.yml": "include: {project: g/arc-conventions, file: a.yml}\n"}, {"g/arc-conventions": [".gitlab-ci.yml:1 include project"]}),
        (
            {
                ".gitlab-ci.yml": "include:\n# - project: g/arc-conventions\n- project: g/templates\n"
                "deploy:\n  trigger:\n    project: g/arc-conventions\n"
            },
            {},
        ),
    ],
)
def test_declared_sources(tmp_path, files, expected):
    assert manager.declared_sources(_write(tmp_path, files)) == expected


def test_malformed_engine_repo_is_an_error_not_an_absent_declaration(tmp_path):
    _write(tmp_path, {".project-policy.yml": "conventions_engine:\n  repo: a/b/\n"})
    with pytest.raises(manager.RuntimeBundleError, match=":2 conventions_engine.repo is not"):
        manager.declared_sources(tmp_path)


def test_declaration_only_yaml_can_see_stops_the_run(tmp_path):
    """The line-based selector must not silently ignore what the manifest really says."""
    repo = _write(
        tmp_path / "repo",
        {
            ".project-policy.yml": "policy_profile: flat\npolicy_version: 9.8.0\n"
            "x: &engine {repo: someone/other-conventions}\nconventions_engine: *engine\n"
        },
    )
    args = Namespace(conventions_source=None, conventions_version=None, fetch_engine=False)
    with pytest.raises(preflight.PreflightUsageError, match="someone/other-conventions"):
        preflight._engine_request(args, repo, config.load(repo), None)


# --- source --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "paulsha-conventions",
        "hamanpaul/paulsha-conventions",
        "https://github.com/hamanpaul/paulsha-conventions",
        "https://GitHub.com/hamanpaul/paulsha-conventions.git",
    ],
)
def test_every_form_of_the_own_source_is_recognised(tmp_path, value):
    choice = manager.resolve_source(tmp_path, value, OWN, tmp_path / "root")
    assert choice.own and choice.explicit and choice.source == OWN


def test_same_path_on_another_host_is_another_source(tmp_path):
    choice = manager.resolve_source(
        tmp_path, f"https://gitlab.example.com/{OWN.repo}", OWN, tmp_path / "root"
    )
    assert not choice.own


@pytest.mark.parametrize(
    "value",
    [
        "https://user:secret@github.com/a/b",
        "http://github.com/a/b",
        "ssh://git@github.com/a/b",
        "git@github.com:a/b",
        "https://github.com/a/b?token=secret",
        "https://github.com/only",
        "https://github.com:secret/a/b",
        "a/../b",
        "/a/b",
        "-a/b",
    ],
)
def test_unsafe_sources_are_refused_without_echoing_them(tmp_path, value):
    with pytest.raises(manager.RuntimeBundleError) as error:
        manager.resolve_source(tmp_path, value, OWN, tmp_path / "root")
    assert "secret" not in str(error.value)


def test_selection_line_never_shows_credentials():
    source = manager.EngineSource("a/b", "https://user:secret@host/a/b")
    line = manager.selection_line(source, "x", "9.8.0", "y", "z")
    assert "https://host/a/b" in line and "secret" not in line


# --- version -------------------------------------------------------------------------


def test_version_precedence():
    pin = ("9.8.0", ".project-policy.yml")
    pinned = manager.choose_version(None, pin, adopted=True, available=())
    assert (pinned.version, pinned.override) == ("9.8.0", False)
    explicit = manager.choose_version("9.8.1", pin, adopted=True, available=())
    assert (explicit.version, explicit.override) == ("9.8.1", True)
    with pytest.raises(manager.RuntimeBundleError, match="installed: 9.8.0, 9.8.1"):
        manager.choose_version(None, None, adopted=False, available=["9.8.0", "9.8.1"])


@pytest.mark.parametrize("value", ["latest", "v9.8.0", "9.8", "9.8.0.post1", "../9.8.0", ""])
def test_only_exact_versions_are_accepted(value):
    with pytest.raises(manager.RuntimeBundleError, match="one exact version"):
        manager.choose_version(value, ("9.8.0", "m"), adopted=True, available=())


@pytest.mark.parametrize(
    ("version", "pin", "adopted", "supported"),
    [
        ("1.0.19", "1.0.19", True, True),
        ("1.0.19", "1.0.20", True, False),
        ("1.0.19-fix.9", "1.0.18", True, False),
        ("1.0.20", "1.0.18", True, True),
        ("1.0.100", "1.0.18", True, True),
        ("1.0.19", None, False, False),
        ("1.0.19", "1.0.19", False, False),
        ("1.0.20", None, False, True),
    ],
)
def test_old_engines_only_serve_their_own_pin(version, pin, adopted, supported):
    choice = manager.VersionChoice(version, "", pin, adopted)
    if supported:
        manager.require_external_selection_support(choice)
    else:
        with pytest.raises(manager.RuntimeBundleError, match="needs 1.0.20 or newer"):
            manager.require_external_selection_support(choice)


# --- other distributions -------------------------------------------------------------


def _options(**values):
    return Namespace(
        **{
            "conventions_version": None,
            "conventions_source": None,
            "project_config": None,
            "fetch_engine": False,
            **values,
        }
    )


def test_runtime_discovery_locations_and_ambiguity(tmp_path, monkeypatch):
    root = tmp_path / "opt" / "paulsha-conventions"
    arc = manager.EngineSource(ARC["engine_repo"])
    assert manager.find_runtime(arc, root) is None

    sibling = fake_runtime(tmp_path / "opt" / "arc-conventions", "9.8.0", ARC)
    fake_runtime(tmp_path / "opt" / "unrelated", "9.8.0", {**ARC, "engine_repo": "x/y"})
    broken = fake_runtime(tmp_path / "opt" / "broken", "9.8.0", ARC)
    (broken / "current/artifact/manifest.json").write_text("{")
    assert manager.find_runtime(arc, root).root == sibling

    data_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    data_home.mkdir()
    (data_home / "same").symlink_to(sibling)
    assert manager.find_runtime(arc, root).root == sibling  # one root seen twice

    other = fake_runtime(data_home / "arc-conventions", "9.8.1", ARC)
    with pytest.raises(manager.RuntimeBundleError) as error:
        manager.find_runtime(arc, root)
    assert str(sibling) in str(error.value) and str(other) in str(error.value)
    # From inside one of them, only the other is a candidate.
    assert manager.find_runtime(arc, sibling).root == other


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="needs POSIX ownership")
def test_runtime_owned_by_someone_else_is_ignored(tmp_path, monkeypatch):
    runtime = fake_runtime(tmp_path / "opt" / "arc-conventions", "9.8.0", ARC)
    if os.geteuid() == 0:
        os.chown(runtime, 54321, 54321)
    else:
        monkeypatch.setattr(manager.os, "geteuid", lambda: os.getuid() + 1)
    assert manager.installed_runtimes(tmp_path / "opt" / "x") == []


def _delegated(monkeypatch, runtime, options, pin):
    calls = []

    def execve(path, argv, env):
        calls.append((path, argv, env))
        raise SystemExit

    monkeypatch.setattr(manager.os, "execve", execve)
    with pytest.raises(SystemExit):
        manager.delegate(runtime, Path("/repo"), options, ["--offline"], pin)
    return calls[0]


def test_delegation_passes_only_what_the_other_launcher_understands(tmp_path, monkeypatch):
    source = manager.EngineSource(ARC["engine_repo"])
    new = manager.InstalledRuntime(tmp_path / "new", source, "9.8.0")
    old = manager.InstalledRuntime(tmp_path / "old", source, "1.0.19")
    options = _options(conventions_version="9.8.0", conventions_source="arc-conventions")

    path, argv, env = _delegated(monkeypatch, new, options, None)
    assert path == str(tmp_path / "new" / "bin" / "policy-preflight")
    assert argv[1:] == [
        "--repo", "/repo", "--offline",
        "--conventions-version=9.8.0", "--conventions-source=arc-conventions",
    ]
    assert _delegated(monkeypatch, old, options, "9.8.0")[1][1:] == ["--repo", "/repo", "--offline"]

    for refused, pin in (
        (options, "9.8.1"),
        (_options(), None),
        (_options(project_config="x.yml"), "9.8.0"),
    ):
        with pytest.raises(manager.RuntimeBundleError, match="only runs the version"):
            manager.delegate(old, Path("/repo"), refused, [], pin)

    monkeypatch.setattr(manager.os, "environ", env)
    with pytest.raises(manager.RuntimeBundleError, match="tried to hand it on"):
        manager.delegate(new, Path("/repo"), options, [], None)


def test_available_versions_are_listed_in_version_order(tmp_path, monkeypatch):
    for version in ("9.10.0", "9.8.0", "9.8.0-fix.2"):
        (tmp_path / "releases" / version).mkdir(parents=True)
        (tmp_path / "releases" / version / "VERIFIED").touch()
    (tmp_path / "releases" / "9.9.9").mkdir()  # never verified
    monkeypatch.setattr(preflight, "_installed_version", lambda: "9.8.1.post3")
    assert preflight._available_versions(None, tmp_path) == [
        "9.8.0", "9.8.0-fix.2", "9.8.1-fix.3", "9.10.0",
    ]


def test_every_preflight_option_is_forwarded_or_owned_by_a_launcher():
    parser = preflight.build_parser()
    handled = {
        "help", "repo", "engine_source", "installed_manifest",
        "conventions_version", "conventions_source", "project_config", "fetch_engine",
    }
    options = {action.dest for action in parser._actions} - handled
    argv = []
    for action in parser._actions:
        if action.dest in options - {"offline"}:
            argv.append(action.option_strings[0])
            if action.nargs != 0:
                argv.append(action.choices[0] if action.choices else "value")
    forwarded = preflight._launcher_arguments(parser.parse_args(argv))
    names = {argument.split("=", 1)[0].lstrip("-").replace("-", "_") for argument in forwarded}
    assert names == options - {"offline"}
    assert "--offline" in preflight._launcher_arguments(parser.parse_args(["--offline"]))
    # An empty label list is a statement, not an absent option.
    assert "--pr-labels=" in preflight._launcher_arguments(parser.parse_args(["--pr-labels", ""]))


def test_vendored_manager_trusts_its_build_identity_over_the_host_python(tmp_path):
    """The host may have another distribution's policy-check installed."""
    vendored = tmp_path / "runtime_manager.py"
    builder._vendor_runtime_manager(
        Path(manager.__file__), vendored, expected_repository=ARC["engine_repo"]
    )
    namespace = {"__name__": "vendored", "__file__": str(vendored)}
    (tmp_path / "runtime_verifier.py").write_bytes(
        Path(manager.__file__).with_name("verification.py").read_bytes()
    )
    import sys
    import types

    module = types.ModuleType("vendored")
    sys.modules["vendored"] = module
    try:
        module.__dict__.update(namespace)
        exec(compile(vendored.read_text(encoding="utf-8"), str(vendored), "exec"), module.__dict__)
        assert module._identity is not None
        assert module._expected_repository() == ARC["engine_repo"]
    finally:
        del sys.modules["vendored"]


# --- cache keys ----------------------------------------------------------------------


def test_cache_directories_separate_hosts_ports_and_groups(tmp_path):
    urls = [
        "https://a.example/g/r",
        "https://b.example/g/r",
        "https://a.example:8443/g/r",
        "https://a.example/g/h/r",
    ]
    directories = {preflight._hosted_cache_dir(tmp_path, url) for url in urls}
    assert len(directories) == len(urls)
    assert preflight._cache_artifact(tmp_path, "g/r", "a" * 40).parent not in directories
    for unsafe in ("https://a.example/../r", "https://a.example/r", "https://u@a.example/g/r"):
        with pytest.raises(preflight.PreflightGateError, match="unsafe"):
            preflight._hosted_cache_dir(tmp_path, unsafe)


# --- the engine side of an external selection ----------------------------------------


def test_engine_gate_accepts_only_the_engine_that_was_selected(monkeypatch):
    monkeypatch.setattr(engine_gate, "_installed_version", lambda: "9.8.1")
    assert engine_gate.check("9.8.0", selected_version="9.8.1").status == "pass"
    with pytest.raises(engine_gate.EngineVersionError, match="9.8.0 was selected"):
        engine_gate.check("9.8.1", selected_version="9.8.0")
    with pytest.raises(engine_gate.EngineVersionError):
        engine_gate.check("9.8.1", ["release:patch"], selected_version="9.8.0")
    with pytest.raises(engine_gate.EngineVersionError):
        engine_gate.check("9.8.0")  # the default is still the repository's own pin


def _policy(capsys, *args):
    code = cli.main([*map(str, args), "--only", "R-08,R-13,R-14"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_policy_check_without_a_manifest(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.prc, "load_pr_meta", lambda: {})
    monkeypatch.setattr(engine_gate, "_installed_version", lambda: "9.8.0")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    code, _out, err = _policy(capsys, "--repo", repo)
    assert code == 2 and "Missing .project-policy.yml" in err

    external = tmp_path / "external.yml"
    external.write_text("policy_profile: flat\npolicy_version: 9.8.0\n")
    code, out, _err = _policy(capsys, "--repo", repo, "--project-config", external)
    assert code == 0
    assert "- pass: 0" in out and "- skip (not evaluated): 3" in out
    assert "repository has not adopted conventions" in out
    assert re.search(r"^Project config: external", out, re.MULTILINE)

    external.write_text("policy_profile: flat\npolicy_version: 9.8.0\nsecret_scan: 3\n")
    code, out, _err = _policy(capsys, "--repo", repo, "--project-config", external)
    assert code == 1 and "secret_scan must be a mapping" in out

    (repo / ".project-policy.yml").symlink_to("nowhere")  # broken is not absent
    code, _out, err = _policy(capsys, "--repo", repo, "--project-config", external)
    assert code == 2 and "without a manifest" in err
    assert _policy(capsys, "--repo", repo)[0] == 2


@pytest.mark.parametrize(
    "rule", [R08PolicyConfigSchema, R13AgentFilesExist, R14AgentFilesVersion]
)
def test_adoption_rules_still_judge_a_repository_that_adopted(tmp_path, rule):
    context = RuleContext(tmp_path, "flat", "9.8.0", {})
    assert rule().check(context).status != Status.SKIP


def test_pip_attestation_is_not_claimed_for_an_externally_selected_engine(tmp_path):
    pip = {"conventions_engine": {"mode": "pip"}}
    selected = RuleContext(tmp_path, "flat", "9.8.0", pip, selected_engine="9.8.1")
    result = R23EnginePinAttestation().check(selected)
    assert result.is_not_evaluated and "9.8.1 was selected externally" in result.message
    own = RuleContext(tmp_path, "flat", "9.8.0", pip, selected_engine="9.8.0")
    assert R23EnginePinAttestation().check(own).status == Status.FAIL


@pytest.mark.parametrize(("mode", "status"), [("pip", Status.PASS), ("workflow", Status.FAIL)])
def test_nested_groups_are_valid_where_r23_does_not_compare_them(tmp_path, mode, status):
    (tmp_path / ".project-policy.yml").write_text(
        "policy_profile: flat\npolicy_version: 9.8.0\n"
        f"conventions_engine:\n  mode: {mode}\n  repo: {ARC['engine_repo']}\n"
    )
    context = RuleContext(tmp_path, "flat", "9.8.0", {})
    assert R08PolicyConfigSchema().check(context).status == status
