"""#95：選擇規則本身——來源偵測、優先序、交棒與舊版相容的正反例。"""
from __future__ import annotations

import os
import re
import shutil
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from policy_check import cli, config, engine_gate, preflight
from policy_check import identity as ident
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


def _declared(repo: Path, **options) -> dict[str, list[str]]:
    found = manager.declared_sources(repo, **options)
    return {source.label(): places for source, places in found.items()}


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
        # Another project that happens to be called "*-conventions" is no engine.
        ({".gitlab-ci.yml": "include:\n- project: devops/coding-conventions\n  file: lint.yml\n"}, {}),
        (
            {".gitlab-ci.yml": "include:\n- project: arc-conventions/lint\n  file: /arc-conventions/a.yml\n- local: ci/arc-conventions/a.yml\n"},
            {},
        ),
        # Text a script writes is not the workflow's own reference; what follows it is.
        (
            {
                ".github/workflows/gen.yml": "jobs:\n  a:\n    steps:\n      - run: |  # writes one\n"
                "          cat > x.yml <<E\n\n"
                + "      " + USES.format("a/generated") + "\n          E\n        shell: bash\n"
                "  b:\n" + USES.format("a/b") + "\n"
            },
            {"a/b": [".github/workflows/gen.yml:11 uses"]},
        ),
        (
            {".github/workflows/one.yml": USES.format("Own/Repo"), ".github/workflows/two.yml": USES.format("own/repo")},
            {"Own/Repo": [".github/workflows/one.yml:1 uses", ".github/workflows/two.yml:1 uses"]},
        ),
        (
            {".github/workflows/flow.yml": "jobs:\n  p: {" + USES.format("a/b").strip() + "}\n"},
            {"a/b": [".github/workflows/flow.yml:2 uses"]},
        ),
        ({".gitlab-ci.yml": 'include:\n- "project": "/g/h/arc-conventions"\n'}, {"g/h/arc-conventions": [".gitlab-ci.yml:2 include project"]}),
        (
            {".gitlab-ci.yml": "include:\n- component: $CI_SERVER_FQDN/g/h/arc-conventions/gate@1.0.0\n"},
            {"g/h/arc-conventions": [".gitlab-ci.yml:2 include component"]},
        ),
        (
            {".gitlab-ci.yml": "include: 'https://gitlab.example.com/g/h/arc-conventions/-/raw/v1/gate.yml'\n"},
            {"https://gitlab.example.com/g/h/arc-conventions": [".gitlab-ci.yml:1 include remote"]},
        ),
        (
            {".gitlab-ci.yml": "include:\n- remote: https://u:secret@Raw.GitHubusercontent.com/g/arc-conventions/v1/a.yml\n"},
            {"https://github.com/g/arc-conventions": [".gitlab-ci.yml:2 include remote"]},
        ),
        (
            {
                ".gitlab-ci.yml": "include:\n- project: g/arc-conventions\n"
                "- component: a.example:8443/g/arc-conventions/x@1\n- component: b.example/g/arc-conventions/x@1\n"
            },
            {
                "g/arc-conventions": [".gitlab-ci.yml:2 include project"],
                "https://a.example:8443/g/arc-conventions": [".gitlab-ci.yml:3 include component"],
                "https://b.example/g/arc-conventions": [".gitlab-ci.yml:4 include component"],
            },
        ),
        (
            {".gitlab-ci.yml": "include:\n- project: $GROUP/arc-conventions\n"},
            {"$GROUP/arc-conventions": [".gitlab-ci.yml:2 include project"]},
        ),
    ],
)
def test_declared_sources(tmp_path, files, expected):
    repo = _write(tmp_path, files)
    assert _declared(repo) == expected
    # The YAML reading agrees, so it adds nothing here.
    manifest = config.config_path(repo)
    loaded = yaml.safe_load(manifest.read_text()) if manifest.is_file() else {}
    parsed = list(preflight._parsed_references(repo, loaded, manifest.name))
    assert _declared(repo, parsed=parsed) == expected


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                ".github/workflows/fold.yml": "jobs:\n  p:\n    uses: >-\n"
                "      a/b/.github/workflows/reusable-policy-check.yml@v1\n"
            },
            {"a/b": [".github/workflows/fold.yml:3 uses"]},
        ),
        (
            {
                ".gitlab-ci.yml": "spec:\n  inputs: {}\n---\n.gate: &gate\n  - project: g/arc-conventions\n"
                "    file: gate.yml\ninclude: *gate\nx:\n  script: !reference [.y, script]\n"
            },
            {"g/arc-conventions": [".gitlab-ci.yml:5 include project"]},
        ),
        # Merge keys, where the mapping's own value and the earlier merge win.
        (
            {
                ".gitlab-ci.yml": ".a: &a\n  project: g/arc-conventions\n.b: &b {project: g/lint, ref: v1}\n"
                "include:\n- <<: *a\n  file: gate.yml\n- <<: [*a, *b]\n- {<<: *a, project: g/lint}\n"
            },
            {"g/arc-conventions": [".gitlab-ci.yml:2 include project"]},
        ),
        # No loader accepts these two; reading them must still end.
        ({".gitlab-ci.yml": "include:\n- &a {<<: *a, file: x}\n- <<: text\n"}, {}),
        # A child pipeline's include does not select this repository's engine.
        ({".gitlab-ci.yml": "x:\n  trigger:\n    include:\n      - project: g/arc-conventions\n"}, {}),
        ({".gitlab-ci.yml": "include: [\n", ".github/workflows/a.yml": "reusable-policy-check: {\n"}, {}),
    ],
)
def test_yaml_shows_references_the_lines_hide(tmp_path, files, expected):
    repo = _write(tmp_path, files)
    assert manager.declared_sources(repo) == {}
    parsed = preflight._parsed_references(repo, None, "")
    assert _declared(repo, parsed=parsed) == expected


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


def test_letter_case_does_not_make_another_source(tmp_path):
    _write(tmp_path, {".github/workflows/a.yml": USES.format("HamanPaul/Paulsha-Conventions")})
    for requested in (None, OWN.repo, f"https://github.com/{OWN.repo.upper()}"):
        choice = manager.resolve_source(tmp_path, requested, OWN, tmp_path / "root")
        assert choice.own and choice.source == OWN


def test_explicit_source_settles_a_conflict_it_is_part_of(tmp_path):
    _write(
        tmp_path,
        {
            ".project-policy.yml": f"conventions_engine:\n  repo: {OWN.repo}\n",
            ".gitlab-ci.yml": f"include:\n- project: {ARC['engine_repo']}\n",
        },
    )

    def resolve(requested):
        return manager.resolve_source(tmp_path, requested, OWN, tmp_path / "root")

    with pytest.raises(manager.RuntimeBundleError, match="choose one of them"):
        resolve(None)
    own = resolve(OWN.repo)
    assert own.own
    assert f"also refers to {ARC['engine_repo']} (.gitlab-ci.yml:2 include project)" in own.basis
    assert resolve(ARC["engine_repo"]).source.repo == ARC["engine_repo"]
    with pytest.raises(manager.RuntimeBundleError, match="contradicts"):
        resolve("someone/other-conventions")


def test_reference_with_a_ci_variable_is_asked_about_not_ignored(tmp_path):
    _write(tmp_path, {".gitlab-ci.yml": "include:\n- project: $GROUP/arc-conventions\n"})

    def resolve(requested=None):
        return manager.resolve_source(tmp_path, requested, OWN, tmp_path / "root")

    with pytest.raises(manager.RuntimeBundleError) as error:
        resolve()
    assert "$GROUP/arc-conventions (.gitlab-ci.yml:2 include project)" in str(error.value)
    assert "name it with --conventions-source" in str(error.value)
    assert resolve(ARC["engine_repo"]).source.repo == ARC["engine_repo"]
    with pytest.raises(manager.RuntimeBundleError, match="contradicts"):
        resolve(OWN.repo)
    # An exact declaration of an engine with that name resolves the variable.
    _write(tmp_path, {".project-policy.yml": f"conventions_engine:\n  repo: {ARC['engine_repo']}\n"})
    assert resolve().source.repo == ARC["engine_repo"]


def test_same_path_on_another_host_is_another_source(tmp_path):
    def resolve(requested=None):
        return manager.resolve_source(tmp_path, requested, OWN, tmp_path / "root")

    elsewhere = f"https://gitlab.example.com/{OWN.repo}"
    assert not resolve(elsewhere).own

    ci = f"include:\n- project: {OWN.repo}\n- component: gitlab.example.com/{OWN.repo}/gate@1\n"
    _write(tmp_path, {".gitlab-ci.yml": ci})
    declared = resolve()
    assert (declared.own, declared.source.url) == (False, elsewhere)
    with pytest.raises(manager.RuntimeBundleError) as error:
        raise manager.RuntimeBundleError(manager.missing_source_message(declared, OWN, tmp_path))
    assert f"name that one without a host: --conventions-source {OWN.repo}" in str(error.value)
    assert resolve(OWN.repo).own  # a mirror, on the user's word
    plain = manager.EngineSource(OWN.repo, elsewhere.replace("https:", "http:"))
    assert manager.resolve_source(tmp_path, None, plain, tmp_path / "root").own  # same host

    _write(tmp_path, {".gitlab-ci.yml": ci + f"- component: github.com/{OWN.repo}/gate@1\n"})
    with pytest.raises(manager.RuntimeBundleError, match="more than one conventions source"):
        resolve()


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
    target = tmp_path / "target"
    arc = manager.EngineSource(ARC["engine_repo"])
    assert manager.find_runtime(arc, root, target) is None

    sibling = fake_runtime(tmp_path / "opt" / "arc-conventions", "9.8.0", ARC)
    fake_runtime(tmp_path / "opt" / "unrelated", "9.8.0", {**ARC, "engine_repo": "x/y"})
    broken = fake_runtime(tmp_path / "opt" / "broken", "9.8.0", ARC)
    (broken / "current/artifact/manifest.json").write_text("{")
    unverified = fake_runtime(tmp_path / "opt" / "unverified", "9.8.0", ARC)
    (unverified / "releases/9.8.0/VERIFIED").unlink()
    copied = fake_runtime(tmp_path / "opt" / "copied", "9.8.0", ARC)
    (copied / "current").unlink()
    shutil.copytree(copied / "releases/9.8.0", copied / "current")
    assert manager.find_runtime(arc, root, target).root == sibling

    data_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    data_home.mkdir()
    (data_home / "same").symlink_to(sibling)
    assert manager.find_runtime(arc, root, target).root == sibling  # one root seen twice

    other = fake_runtime(data_home / "arc-conventions", "9.8.1", ARC)
    with pytest.raises(manager.RuntimeBundleError) as error:
        manager.find_runtime(arc, root, target)
    assert str(sibling) in str(error.value) and str(other) in str(error.value)


def test_a_repository_cannot_bring_its_own_runtime(tmp_path, monkeypatch):
    arc = manager.EngineSource(ARC["engine_repo"])
    root = tmp_path / "proj" / "paulsha-conventions"
    planted = fake_runtime(tmp_path / "proj" / "planted", "9.8.0", ARC)

    def find(target):
        return manager.find_runtime(arc, root, target)

    assert find(tmp_path / "elsewhere").root == planted
    assert find(planted) is None  # the target itself, even without .git
    assert find(planted.parent) is None
    assert find(planted / "sub") is None
    (planted / ".git").touch()  # as in a linked work tree
    assert find(tmp_path / "elsewhere") is None
    (planted / ".git").unlink()
    (planted.parent / ".git").mkdir()
    assert find(tmp_path / "elsewhere") is None

    # Dotfiles kept in git do not turn an installed runtime into repository content.
    home = Path.home()
    (home / ".git").mkdir(parents=True)
    installed = fake_runtime(home / ".local" / "share" / "arc-conventions", "9.8.0", ARC)
    assert find(tmp_path / "elsewhere").root == installed


def test_root_of_another_distribution_is_not_taken_for_ours(tmp_path, capsys):
    root = fake_runtime(tmp_path / "opt" / "arc-conventions", "9.8.0", ARC)
    # It is a runtime of its own distribution, although it is the configured root.
    found = manager.find_runtime(manager.EngineSource(ARC["engine_repo"]), root, tmp_path / "t")
    assert found is not None and found.root == root

    default = Path.home() / ".local" / "share" / "paulsha-conventions"
    assert manager.own_root(root, OWN) == default
    note = capsys.readouterr().err
    assert f"{root} is the runtime of {ARC['engine_repo']}" in note and str(default) in note
    message = manager.missing_engine_message(OWN, "9.8.7", default)
    assert "installed: none" in message and f"--root {default}" in message

    ours = fake_runtime(tmp_path / "opt" / "ours", "9.8.0", UPSTREAM)
    for unchanged in (ours, tmp_path / "nothing-here"):
        assert manager.own_root(unchanged, OWN) == unchanged
    fake_runtime(default, "9.8.0", ARC)
    with pytest.raises(manager.RuntimeBundleError, match="set PSC_CONVENTIONS_ROOT"):
        manager.own_root(default, OWN)


def test_target_without_a_manifest_must_be_a_repository_root(tmp_path):
    repo = tmp_path / "a repo"
    (repo / "svc").mkdir(parents=True)
    with pytest.raises(manager.RuntimeBundleError, match="not a git repository"):
        manager.require_unadopted_root(repo)
    (repo / ".git").mkdir()
    manager.require_unadopted_root(repo)
    with pytest.raises(manager.RuntimeBundleError) as error:
        manager.require_unadopted_root(repo / "svc")
    assert f"--repo '{repo}'" in str(error.value)


@pytest.mark.parametrize(
    ("missing", "active", "reactivates"),
    [("1.0.19", "9.8.0", True), ("1.0.20", "9.8.0", False), ("1.0.18", "1.0.19", False), ("1.0.19", None, False)],
)
def test_install_advice_keeps_the_launcher_that_gave_it(tmp_path, missing, active, reactivates):
    root = tmp_path / "root"
    if active:
        fake_runtime(root, active, UPSTREAM)
    message = manager.missing_engine_message(OWN, missing, root)
    command = message.splitlines()[1]
    assert "policy-runtime-bundle extract --archive" in command and "tar " not in command
    assert f"install.sh --root {root}" in command
    assert ("activate --version" in command) == reactivates
    if reactivates:
        assert command.endswith(f"&& {root}/bin/policy-runtime-bundle activate --version {active}")


def test_install_advice_works_beside_a_foreign_skill_link(tmp_path):
    root = tmp_path / "root"
    fake_runtime(root, "9.8.0", UPSTREAM)
    link = manager._default_skill_target()
    link.parent.mkdir(parents=True)

    link.symlink_to(root / "current" / "artifact" / "skills" / "preflight-ci")
    assert "--skill-target" not in manager.missing_engine_message(OWN, "1.0.19", root)

    link.unlink()
    link.symlink_to(tmp_path / "some-checkout" / "skills" / "preflight-ci")
    command = manager.missing_engine_message(OWN, "1.0.19", root).splitlines()[1]
    own_target = f"--skill-target {root}/skills/preflight-ci"
    assert command.count(own_target) == 2  # install.sh 與後續的 activate
    # 建議的位置必須是 installer 真的會接受的。
    manager._ensure_skill_target(root / "skills" / "preflight-ci", root)
    with pytest.raises(manager.RuntimeBundleError, match="outside runtime root"):
        manager._ensure_skill_target(link, root)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="needs POSIX ownership")
def test_runtime_owned_by_someone_else_is_ignored(tmp_path, monkeypatch):
    runtime = fake_runtime(tmp_path / "opt" / "arc-conventions", "9.8.0", ARC)
    if os.geteuid() == 0:
        os.chown(runtime, 54321, 54321)
    else:
        monkeypatch.setattr(manager.os, "geteuid", lambda: os.getuid() + 1)
    assert manager.installed_runtimes(tmp_path / "opt" / "x", tmp_path / "target") == []


def _delegated(monkeypatch, runtime, options, pin):
    calls = []

    def execve(path, argv, env):
        calls.append((path, argv, env))
        raise SystemExit

    monkeypatch.setattr(manager.os, "execve", execve)
    with pytest.raises(SystemExit):
        manager.delegate(runtime, Path("/repo"), _choice(runtime), pin, options, ["--offline"])
    return calls[0]


def _choice(runtime):
    return manager.SourceChoice(runtime.source, "why this source", False, False)


def test_delegation_passes_only_what_the_other_launcher_understands(tmp_path, monkeypatch, capsys):
    source = manager.EngineSource(ARC["engine_repo"])
    new = manager.InstalledRuntime(fake_runtime(tmp_path / "new", "9.8.0", ARC), source, "9.8.0")
    old = manager.InstalledRuntime(fake_runtime(tmp_path / "old", "1.0.19", ARC), source, "1.0.19")
    (old.root / "releases" / "9.8.0").mkdir()
    options = _options(conventions_version="9.8.0", conventions_source="arc-conventions")
    pin = ("9.8.0", ".project-policy.yml")

    path, argv, env = _delegated(monkeypatch, new, options, None)
    assert path == str(tmp_path / "new" / "bin" / "policy-preflight")
    assert argv[1:] == [
        "--repo", "/repo", "--offline",
        "--conventions-version=9.8.0", "--conventions-source=arc-conventions",
    ]
    assert _delegated(monkeypatch, old, options, pin)[1][1:] == ["--repo", "/repo", "--offline"]
    # Both the new launcher and a new release run by an old one report for themselves.
    assert capsys.readouterr().out == ""
    _delegated(monkeypatch, old, _options(fetch_engine=True), ("1.0.19", pin[1]))
    assert capsys.readouterr().out == (
        f"selection: source={ARC['engine_repo']} (why this source) version=1.0.19 "
        f"(.project-policy.yml policy_version) artifact=installed-bundle v1.0.19@{'c' * 40}\n"
    )

    for refused, other in (
        (options, ("9.8.1", pin[1])),
        (_options(), None),
        (_options(project_config="x.yml"), pin),
    ):
        with pytest.raises(manager.RuntimeBundleError, match="only runs the version"):
            manager.delegate(old, Path("/repo"), _choice(old), other, refused, [])
    with pytest.raises(manager.RuntimeBundleError) as error:
        manager.delegate(
            old, Path("/repo"), _choice(old), ("1.0.18", pin[1]), _options(fetch_engine=True), []
        )
    assert "1.0.18 is not installed" in str(error.value)
    assert "--fetch-engine is not available: the active release 1.0.19" in str(error.value)

    monkeypatch.setattr(manager.os, "environ", env)
    with pytest.raises(manager.RuntimeBundleError, match="tried to hand it on"):
        manager.delegate(new, Path("/repo"), _choice(new), None, options, [])


def test_available_versions_are_listed_in_version_order(tmp_path, monkeypatch):
    for version in ("9.10.0", "9.8.0", "9.8.0-fix.2"):
        (tmp_path / "releases" / version).mkdir(parents=True)
        (tmp_path / "releases" / version / "VERIFIED").touch()
    (tmp_path / "releases" / "9.9.9").mkdir()  # never verified
    for release in (True, False):
        engine = preflight.InstalledEngine("9.8.1.post3", "x", release=release)
        monkeypatch.setattr(preflight, "_installed_engine", lambda engine=engine: engine)
        assert preflight._available_versions(None, tmp_path) == [
            "9.8.0", "9.8.0-fix.2", *(["9.8.1-fix.3"] if release else []), "9.10.0",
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


@pytest.mark.parametrize(("installed_repo", "usable"), [(None, True), ("grp/arc-conventions", False)])
def test_installed_engine_must_belong_to_this_distribution(tmp_path, monkeypatch, installed_repo, usable):
    """A checkout may run in an interpreter that has another distribution's same version."""
    package = tmp_path / "site" / "policy_check"
    shutil.copytree(Path(preflight.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__"))
    if installed_repo:
        data = package / "data" / "distribution.yml"
        data.write_text(
            data.read_text(encoding="utf-8").replace(ident.identity().engine_repo, installed_repo),
            encoding="utf-8",
        )
    metadata = package.parent / "policy_check-9.8.1.dist-info" / "METADATA"
    metadata.parent.mkdir()
    metadata.write_text("Metadata-Version: 2.1\nName: policy-check\nVersion: 9.8.1\n")
    real = preflight._run_command

    def isolated(argv, **options):
        # Stand in for a second interpreter: same command, but its site-packages is ours.
        code = f"import sys; sys.path.insert(0, {str(package.parent)!r}); " + argv[-1]
        return real([*argv[:-1], code], **options)

    monkeypatch.setattr(preflight, "_run_command", isolated)
    installed = preflight._installed_engine()
    assert installed.version == ("9.8.1" if usable else None)
    assert installed.description == ("9.8.1" if usable else f"9.8.1 from {installed_repo}")
    (package / "identity.py").write_text("raise RuntimeError\n")
    broken = preflight._installed_engine()
    assert (broken.version, broken.description) == (None, "9.8.1 (unreadable)")
