from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

import yaml

from policy_check import config as policy_config
from policy_check.identity import DistributionIdentity, IdentityError, identity
from policy_check.runtime_bundle import manager as runtime_manager
from policy_check.runtime_bundle.integrity import (
    BundleError,
    load_and_verify_bundle,
)
from policy_check.runtime_bundle.verification import (
    verify_installed_wheel_payload as verify_installed_bundle_wheels,
)


FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ENGINE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
REMOTE_WORKFLOW_RE = re.compile(
    r"^(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/"
    r"\.github/workflows/[^@]+@(?P<ref>[0-9a-f]{40})$"
)
DEFAULT_STEP_TIMEOUT = 300
POLICY_TIMEOUT = 300
MANIFEST_SCHEMA = 1
# Runs a source engine from its own checkout (the working directory) with
# distribution metadata of the checkout's version ahead of whatever policy-check
# the interpreter has installed. sys.path rather than PYTHONPATH, so commands the
# engine spawns for the target repository do not inherit it.
SOURCE_ENGINE_BOOT = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('policy_check', run_name='__main__', alter_sys=True)"
)
# Version, PEP 610 `dir_info` and distribution of the policy-check that an isolated
# interpreter would run, one per line.
INSTALLED_ENGINE_PROBE = (
    "import importlib.metadata, json; "
    "package = importlib.metadata.distribution('policy-check'); print(package.version); "
    "origin = json.loads(package.read_text('direct_url.json') or '{}'); "
    "print(json.dumps(origin.get('dir_info'))); "
    "from policy_check.identity import identity; "
    "print(identity().engine_repo, identity().remote_base)"
)


class PreflightUsageError(ValueError):
    """Invalid CLI/config/context input (exit 2)."""


class PreflightGateError(RuntimeError):
    """A resolver or execution gate failed (exit 1)."""


def _identity() -> DistributionIdentity:
    """Load distribution identity, normalizing failures to `PreflightGateError`.

    `identity()` is fail-closed by design: a missing/unreadable/invalid
    `distribution.yml` raises `IdentityError`. That type is not one
    `main()` catches, so left unguarded it would surface as a raw
    traceback instead of a clean `PREFLIGHT FAIL`. Every call site in this
    module should go through this wrapper rather than calling `identity()`
    directly.
    """
    try:
        return identity()
    except IdentityError as exc:
        raise PreflightGateError(f"distribution identity unavailable: {exc}") from exc


@dataclass(frozen=True)
class PullRequestContext:
    title: str
    body: str
    labels: tuple[str, ...]
    base: str
    head: str
    visibility: str
    head_sha: str | None = None  # the PR's own head commit; None without --pr


@dataclass(frozen=True)
class PreflightStep:
    name: str
    kind: str
    argv: tuple[str, ...]
    cwd: str
    when_path_exists: str | None
    timeout_seconds: int


@dataclass(frozen=True)
class EngineIdentity:
    kind: str
    display: str
    root: Path | None
    artifact: str = ""
    version: str | None = None


@dataclass(frozen=True)
class InstalledEngine:
    version: str | None  # None: missing, unreadable, or another distribution's
    description: str
    # False: the metadata is frozen at install time, but the code is whatever the
    # directory contains, so the version does not say what runs.
    release: bool = False


@dataclass(frozen=True)
class EngineRequest:
    """Which engine this run asks for, before it is known where to get it."""

    source: runtime_manager.SourceChoice
    version: runtime_manager.VersionChoice
    runtime_root: Path
    # False: the repository alone decides, exactly as without these options.
    explicit: bool


def _sanitized_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    allowed = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "VIRTUAL_ENV",
        "SYSTEMROOT",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.setdefault("LC_ALL", "C")
    if extra:
        env.update(extra)
    return env


def _github_cli_env() -> dict[str, str]:
    auth = {
        key: os.environ[key]
        for key in ("GH_TOKEN", "GITHUB_TOKEN")
        if key in os.environ
    }
    return _sanitized_env(auth)


def _run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: int,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(env or _sanitized_env()),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _run_or_error(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: int = 60,
    gate: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        result = _run_command(argv, cwd=cwd, timeout=timeout)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        error_type = PreflightGateError if gate else PreflightUsageError
        raise error_type(
            f"command unavailable, unreadable, or timed out: {argv[0]}"
        ) from exc
    if result.returncode != 0:
        error_type = PreflightGateError if gate else PreflightUsageError
        raise error_type(f"command failed ({result.returncode}): {argv[0]}")
    return result


def _safe_ref(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PreflightUsageError(f"{field} must be a non-empty ref")
    ref = value.strip()
    if (
        SAFE_REF_RE.fullmatch(ref) is None
        or ref.startswith("-")
        or ".." in ref
        or "//" in ref
    ):
        raise PreflightUsageError(f"{field} is not a safe git ref")
    return ref


def _repo_relative_path(value: object, *, field: str, allow_dot: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PreflightUsageError(f"{field} must be a non-empty repo-relative path")
    raw = value.strip()
    if "\\" in raw:
        raise PreflightUsageError(f"{field} must use POSIX separators")
    raw_parts = raw.split("/")
    if (
        any(part in {"", ".."} for part in raw_parts)
        or ("." in raw_parts and raw != ".")
    ):
        raise PreflightUsageError(f"{field} contains an unsafe path segment")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        raise PreflightUsageError(f"{field} must not escape the repository")
    normalized = path.as_posix()
    if normalized == "." and not allow_dot:
        raise PreflightUsageError(f"{field} must not be the repository root")
    return normalized


def _resolve_inside(repo_root: Path, relative: str, *, field: str) -> Path:
    target = (repo_root / relative).resolve()
    try:
        target.relative_to(repo_root)
    except ValueError as exc:
        raise PreflightUsageError(f"{field} resolves outside the repository") from exc
    return target


def _parse_labels(raw: str | None) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    return tuple(label.strip() for label in raw.split(",") if label.strip())


def _default_base(repo_root: Path) -> str:
    try:
        symbolic = _run_command(
            ["git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            cwd=repo_root,
            timeout=30,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise PreflightUsageError("cannot derive base; git is unavailable") from exc
    if symbolic.returncode == 0 and symbolic.stdout.strip().startswith("origin/"):
        return _safe_ref(symbolic.stdout.strip()[len("origin/"):], field="base")
    try:
        main_ref = _run_command(
            ["git", "show-ref", "--verify", "--quiet", "refs/remotes/origin/main"],
            cwd=repo_root,
            timeout=30,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise PreflightUsageError("cannot derive base; git is unavailable") from exc
    if main_ref.returncode == 0:
        return "main"
    raise PreflightUsageError("cannot derive base; pass --base explicitly")


def _default_head(repo_root: Path) -> str:
    result = _run_or_error(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo_root,
        timeout=30,
        gate=False,
    )
    return _safe_ref(result.stdout.strip(), field="head")


def _json_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    try:
        result = _run_command(argv, cwd=cwd, timeout=60, env=env)
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise PreflightUsageError(
            f"command unavailable, unreadable, or timed out: {argv[0]}"
        ) from exc
    if result.returncode != 0:
        raise PreflightUsageError(f"command failed ({result.returncode}): {argv[0]}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PreflightUsageError(f"{argv[0]} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise PreflightUsageError(f"{argv[0]} returned a non-object JSON payload")
    return payload


def _manual_context(args: argparse.Namespace, repo_root: Path) -> PullRequestContext:
    if not isinstance(args.pr_title, str) or not args.pr_title.strip():
        raise PreflightUsageError("manual mode requires --pr-title")
    if args.pr_body_file is None:
        raise PreflightUsageError("manual mode requires --pr-body-file")
    body_path = Path(args.pr_body_file).expanduser()
    try:
        body = body_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PreflightUsageError(f"cannot read --pr-body-file: {body_path}") from exc
    return PullRequestContext(
        title=args.pr_title.strip(),
        body=body,
        labels=_parse_labels(args.pr_labels),
        base=_safe_ref(args.base or _default_base(repo_root), field="base"),
        head=_safe_ref(args.head or _default_head(repo_root), field="head"),
        visibility=args.repo_visibility or "unknown",
    )


def _github_context(args: argparse.Namespace, repo_root: Path) -> PullRequestContext:
    if any(
        value is not None
        for value in (
            args.pr_title,
            args.pr_body_file,
            args.pr_labels,
            args.base,
            args.head,
            args.repo_visibility,
        )
    ):
        raise PreflightUsageError("--pr cannot be combined with manual PR context arguments")
    pr = _json_command(
        [
            "gh",
            "pr",
            "view",
            str(args.pr),
            "--json",
            "title,body,labels,baseRefName,headRefName,headRefOid,url",
        ],
        cwd=repo_root,
        env=_github_cli_env(),
    )
    repo = _json_command(
        ["gh", "repo", "view", "--json", "visibility,url"],
        cwd=repo_root,
        env=_github_cli_env(),
    )
    repo_url = str(repo.get("url") or "")
    if not str(pr.get("url") or "").lower().startswith(f"{repo_url}/pull/".lower()):
        raise PreflightUsageError(
            f"--pr names a pull request outside {repo_url or 'this repository'}, which gh "
            "resolves for this checkout (see `gh repo set-default`)"
        )
    head_sha = str(pr.get("headRefOid") or "")
    if FULL_SHA_RE.fullmatch(head_sha) is None:
        raise PreflightUsageError("gh PR metadata is missing the head commit")
    labels = pr.get("labels")
    if not isinstance(labels, list):
        raise PreflightUsageError("gh PR metadata is missing labels")
    label_names = tuple(
        str(entry["name"]).strip()
        for entry in labels
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    )
    visibility = str(repo.get("visibility") or "unknown").strip().lower()
    if visibility not in {"public", "private", "internal"}:
        visibility = "unknown"
    return PullRequestContext(
        title=str(pr.get("title") or "").strip(),
        body=str(pr.get("body") or ""),
        labels=label_names,
        base=_safe_ref(pr.get("baseRefName"), field="base"),
        head=_safe_ref(pr.get("headRefName"), field="head"),
        visibility=visibility,
        head_sha=head_sha,
    )


def _load_context(args: argparse.Namespace, repo_root: Path) -> PullRequestContext:
    context = _github_context(args, repo_root) if args.pr else _manual_context(args, repo_root)
    if not context.title:
        raise PreflightUsageError("PR title must not be empty")
    return context


def _validate_git_context(repo_root: Path, context: PullRequestContext) -> str:
    """Check the checkout against the context; returns the revision this run judges."""
    current_branch = _run_or_error(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo_root,
        timeout=30,
        gate=False,
    ).stdout.strip()
    if current_branch != context.head:
        raise PreflightUsageError(
            f"head context {context.head!r} does not match checkout {current_branch!r}"
        )
    _run_or_error(
        [
            "git",
            "rev-parse",
            "--verify",
            f"refs/remotes/origin/{context.base}^{{commit}}",
        ],
        cwd=repo_root,
        timeout=30,
        gate=False,
    )
    _run_or_error(
        ["git", "merge-base", f"origin/{context.base}", "HEAD"],
        cwd=repo_root,
        timeout=30,
        gate=False,
    )
    revision = _run_or_error(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, timeout=30, gate=False
    ).stdout.strip()
    if context.head_sha is not None:
        try:
            _run_or_error(
                ["git", "merge-base", "--is-ancestor", context.head_sha, "HEAD"],
                cwd=repo_root,
                gate=False,
            )
        except PreflightUsageError as exc:
            raise PreflightUsageError(
                f"PR head {context.head_sha} is not contained in the local HEAD "
                f"{revision}; update this checkout to the pushed branch, or, if you rewrote "
                "the branch and have not pushed it, use --pr-title and --pr-body-file"
            ) from exc
    if _run_or_error(
        # Quoted, because a file name need not be UTF-8.
        ["git", "-c", "core.quotePath=true", "status", "--porcelain", "--untracked-files=normal"],
        cwd=repo_root,
        gate=False,
    ).stdout.strip():
        revision += (
            " + uncommitted changes, which are in the files that rules and steps read "
            "but not in the PR diff; commit them and rerun for a verdict on one revision"
        )
    return revision


def _parse_steps(config: Mapping[str, Any], repo_root: Path) -> list[PreflightStep]:
    block = config.get("preflight")
    if block is None:
        return []
    if not isinstance(block, dict):
        raise PreflightUsageError("preflight must be a mapping")
    raw_steps = block.get("steps")
    if raw_steps is None:
        return []
    if not isinstance(raw_steps, list):
        raise PreflightUsageError("preflight.steps must be a list")
    names: set[str] = set()
    steps: list[PreflightStep] = []
    for index, raw in enumerate(raw_steps):
        prefix = f"preflight.steps[{index}]"
        if not isinstance(raw, dict):
            raise PreflightUsageError(f"{prefix} must be a mapping")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise PreflightUsageError(f"{prefix}.name must be a non-empty string")
        name = name.strip()
        if name in names:
            raise PreflightUsageError(f"duplicate preflight step name: {name}")
        names.add(name)
        kind = raw.get("kind")
        if kind not in {"validation", "tests"}:
            raise PreflightUsageError(f"{prefix}.kind must be validation or tests")
        argv = raw.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(item, str) or not item for item in argv)
        ):
            raise PreflightUsageError(f"{prefix}.argv must be a non-empty list of strings")
        timeout = raw.get("timeout_seconds", DEFAULT_STEP_TIMEOUT)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            raise PreflightUsageError(f"{prefix}.timeout_seconds must be a positive integer")
        cwd = _repo_relative_path(
            raw.get("cwd", "."),
            field=f"preflight step {name} cwd",
        )
        _resolve_inside(repo_root, cwd, field=f"preflight step {name} cwd")
        when = raw.get("when_path_exists")
        if when is not None:
            when = _repo_relative_path(
                when,
                field=f"preflight step {name} when_path_exists",
                allow_dot=False,
            )
            _resolve_inside(
                repo_root,
                when,
                field=f"preflight step {name} when_path_exists",
            )
        steps.append(
            PreflightStep(
                name=name,
                kind=kind,
                argv=tuple(argv),
                cwd=cwd,
                when_path_exists=when,
                timeout_seconds=timeout,
            )
        )
    return steps


def _normalized_version(value: str) -> str:
    return re.sub(r"-fix\.(\d+)$", r".post\1", value.strip().lstrip("v"))


def _installed_version() -> str | None:
    try:
        return importlib.metadata.version("policy-check")
    except importlib.metadata.PackageNotFoundError:
        return None


def _installed_engine() -> InstalledEngine:
    """The policy-check that this interpreter has installed.

    This process may run from a source checkout while the interpreter has another
    distribution's policy-check of the same version, so the version alone does not say
    whose code would run. Ask the interpreter exactly the way `_run_policy` starts it.
    """
    try:
        result = _run_command(
            [sys.executable, "-P", "-I", "-c", INSTALLED_ENGINE_PROBE],
            cwd=Path(sys.prefix),
            timeout=30,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return InstalledEngine(None, "unreadable")
    found = result.stdout.splitlines()
    if not found:
        return InstalledEngine(None, "none")
    if len(found) != 3:
        return InstalledEngine(None, f"{found[0]} (unreadable)")
    version, directory, whose = found[0], json.loads(found[1]), found[2].split()
    own = _identity()
    if whose != [own.engine_repo, own.remote_base]:
        return InstalledEngine(None, f"{version} from {whose[0]}")
    if directory is None:
        return InstalledEngine(version, version, release=True)
    kind = "editable" if directory.get("editable") else "local-directory"
    return InstalledEngine(version, f"{version} ({kind} install, not a release)")


def _version_matches(installed: str | None, policy_version: str) -> bool:
    return installed is not None and _normalized_version(installed) == _normalized_version(
        policy_version
    )


def _is_canonical_checkout(repo_root: Path) -> bool:
    try:
        remote = _run_command(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_root,
            timeout=30,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return False
    normalized_remote = remote.stdout.strip().removesuffix(".git")
    return remote.returncode == 0 and normalized_remote in _identity().remote_urls()


def _checkout_version(root: Path) -> str | None:
    version_file = root / "VERSION"
    if not version_file.is_file():
        return None
    return version_file.read_text(encoding="utf-8").strip() or None


def _source_engine(
    engine_root: Path,
    config: Mapping[str, Any],
    *,
    display_prefix: str,
) -> EngineIdentity:
    engine_config = config.get("conventions_engine")
    if engine_config is not None and not isinstance(engine_config, dict):
        raise PreflightUsageError("conventions_engine must be a mapping")
    configured_repo = engine_config.get("repo") if isinstance(engine_config, dict) else None
    engine_repo = _identity().engine_repo
    if configured_repo and not runtime_manager.same_repository(
        str(configured_repo), engine_repo
    ):
        raise PreflightGateError(
            "source engine disagrees with conventions_engine.repo: "
            f"distribution={engine_repo!r}, repo declared={configured_repo!r}"
        )
    if not (engine_root / "policy_check" / "preflight.py").is_file():
        raise PreflightGateError("source engine is missing policy_check/preflight.py")
    if not _is_canonical_checkout(engine_root):
        raise PreflightGateError(
            f"source engine must be a checkout of {engine_repo}"
        )
    version_file = engine_root / "VERSION"
    if not version_file.is_file():
        raise PreflightGateError("source engine is missing VERSION")
    actual = version_file.read_text(encoding="utf-8").strip()
    expected = str(config.get("policy_version") or "").strip()
    if actual != expected:
        raise PreflightGateError(
            f"source engine VERSION mismatch: expected {expected!r}, got {actual!r}; "
            "no other engine is used instead. Pass "
            f"--conventions-version {expected} to use an installed runtime of the "
            "pinned version (with --fetch-engine also a verified source checkout), or "
            f"--conventions-version {actual} to override the pin for this run only"
        )
    status = _run_or_error(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=engine_root,
        timeout=30,
    ).stdout.strip()
    if status:
        raise PreflightGateError("source engine checkout must be clean")
    head = _run_or_error(
        ["git", "rev-parse", "HEAD"],
        cwd=engine_root,
        timeout=30,
    ).stdout.strip()
    if FULL_SHA_RE.fullmatch(head) is None:
        raise PreflightGateError("source engine HEAD is not a full SHA")
    return EngineIdentity(
        "source",
        f"{display_prefix}:{engine_repo}@{head}",
        engine_root,
        artifact=f"source-checkout@{head}",
        version=actual,
    )


def _self_engine(repo_root: Path, config: Mapping[str, Any]) -> EngineIdentity | None:
    engine_config = config.get("conventions_engine")
    if engine_config is not None and not isinstance(engine_config, dict):
        raise PreflightUsageError("conventions_engine must be a mapping")
    if isinstance(engine_config, dict) and engine_config.get("repo"):
        return None
    if not (repo_root / "policy_check" / "preflight.py").is_file():
        return None
    if not _is_canonical_checkout(repo_root):
        return None
    return _source_engine(repo_root, config, display_prefix="self")


def _workflow_pin(repo_root: Path, config: Mapping[str, Any]) -> tuple[str, str]:
    workflow = repo_root / ".github" / "workflows" / "policy-check.yml"
    if not workflow.is_file():
        raise PreflightGateError("missing .github/workflows/policy-check.yml")
    try:
        payload = yaml.safe_load(workflow.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise PreflightGateError("cannot parse policy-check workflow") from exc
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, dict):
        raise PreflightGateError("policy-check workflow has no jobs mapping")
    candidates: list[tuple[str, str, str]] = []
    for job in jobs.values():
        if not isinstance(job, dict) or not isinstance(job.get("uses"), str):
            continue
        match = REMOTE_WORKFLOW_RE.fullmatch(job["uses"].strip())
        if match is None:
            continue
        inputs = job.get("with")
        engine_ref = inputs.get("policy_engine_ref") if isinstance(inputs, dict) else None
        candidates.append((match.group("repo"), match.group("ref"), str(engine_ref or "")))
    if len(candidates) != 1:
        raise PreflightGateError("expected exactly one pinned remote policy workflow")
    engine_repo, uses_ref, engine_ref = candidates[0]
    if FULL_SHA_RE.fullmatch(engine_ref) is None:
        raise PreflightGateError("policy_engine_ref must be a full lowercase SHA")
    if uses_ref != engine_ref:
        raise PreflightGateError("workflow uses ref and policy_engine_ref do not match")
    configured = (config.get("conventions_engine") or {}).get("repo")
    if configured and not runtime_manager.same_repository(str(configured), engine_repo):
        raise PreflightGateError("workflow engine repo disagrees with conventions_engine.repo")
    return engine_repo, engine_ref


def _git_value(repo: Path, *args: str) -> str:
    return _run_or_error(["git", *args], cwd=repo, timeout=60).stdout.strip()


def _manifest_payload(
    engine_repo: str, sha: str, checkout: Path, url: str | None = None
) -> dict[str, Any]:
    payload = {
        "schema_version": MANIFEST_SCHEMA,
        "engine_repo": engine_repo,
        "commit": sha,
        "tree": _git_value(checkout, "rev-parse", "HEAD^{tree}"),
        "checkout": "repo",
    }
    if url is not None:
        payload["url"] = url
    return payload


def _manifest_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verify_cache(
    artifact: Path, engine_repo: str, sha: str, url: str | None = None
) -> Path | None:
    manifest_path = artifact / "manifest.json"
    checkout = artifact / "repo"
    if not manifest_path.is_file() or not checkout.is_dir():
        return None
    try:
        envelope = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(envelope, dict):
        return None
    payload = envelope.get("payload")
    if not isinstance(payload, dict):
        return None
    if envelope.get("sha256") != _manifest_digest(payload):
        return None
    if (
        payload.get("schema_version") != MANIFEST_SCHEMA
        or payload.get("engine_repo") != engine_repo
        or payload.get("commit") != sha
        or payload.get("checkout") != "repo"
        or payload.get("url") != url
    ):
        return None
    try:
        if _git_value(checkout, "rev-parse", "HEAD") != sha:
            return None
        if _git_value(checkout, "rev-parse", "HEAD^{tree}") != payload.get("tree"):
            return None
        if _git_value(
            checkout,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignored=matching",
        ):
            return None
    except PreflightGateError:
        return None
    return checkout


def _cache_artifact(cache_dir: Path, engine_repo: str, sha: str) -> Path:
    if ENGINE_REPO_RE.fullmatch(engine_repo) is None or FULL_SHA_RE.fullmatch(sha) is None:
        raise PreflightGateError("unsafe engine repo or SHA")
    owner, repo = engine_repo.split("/", 1)
    if any(
        segment in {"", ".", ".."} or not segment[0].isalnum()
        for segment in (owner, repo)
    ):
        raise PreflightGateError("unsafe engine repo or SHA")
    root = cache_dir.resolve()
    artifact = root / owner / repo / sha
    try:
        artifact.relative_to(root)
    except ValueError as exc:
        raise PreflightGateError("cache artifact escapes cache root") from exc
    return artifact


def _hosted_cache_dir(cache_dir: Path, url: str) -> Path:
    """Cache directory of one engine repository on one host.

    The leading "@" cannot start an owner, so these entries never meet the
    host-less `<owner>/<repo>` ones used for workflow pins.
    """
    parts = urlsplit(url)
    segments = parts.path.strip("/").split("/")
    if (
        re.fullmatch(r"[A-Za-z0-9.-]+(?::\d+)?", parts.netloc) is None
        or len(segments) < 2
        or any(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", segment) is None
            for segment in segments
        )
    ):
        raise PreflightGateError("unsafe engine repository URL")
    host = parts.netloc.lower().replace(":", "_")
    return cache_dir.resolve() / f"@{host}" / Path(*segments)


def _populate_cache(
    cache_dir: Path, engine_repo: str, sha: str, url: str | None = None
) -> Path:
    if url is None:
        artifact = _cache_artifact(cache_dir, engine_repo, sha)
        remote = f"{_identity().remote_base.rstrip('/')}/{engine_repo}.git"
    else:
        artifact = _hosted_cache_dir(cache_dir, url) / sha
        remote = f"{url}.git"
    if artifact.exists():
        # Possibly published by another process after the caller looked.
        verified = _verify_cache(artifact, engine_repo, sha, url)
        if verified is not None:
            return verified
        raise PreflightGateError(
            f"invalid cache artifact already exists for {engine_repo}@{sha}; remove it explicitly"
        )
    artifact.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".preflight-", dir=artifact.parent) as temp:
        temp_root = Path(temp)
        checkout = temp_root / "repo"
        _run_or_error(["git", "init", "--quiet", str(checkout)], cwd=temp_root, timeout=60)
        _run_or_error(
            [
                "git",
                "-C",
                str(checkout),
                "remote",
                "add",
                "origin",
                remote,
            ],
            cwd=temp_root,
            timeout=60,
        )
        _run_or_error(
            ["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", sha],
            cwd=temp_root,
            timeout=300,
        )
        _run_or_error(
            ["git", "-C", str(checkout), "checkout", "--detach", sha],
            cwd=temp_root,
            timeout=60,
        )
        if _git_value(checkout, "rev-parse", "HEAD") != sha:
            raise PreflightGateError("fetched engine did not resolve to the requested SHA")
        payload = _manifest_payload(engine_repo, sha, checkout, url)
        (temp_root / "manifest.json").write_text(
            json.dumps(
                {"payload": payload, "sha256": _manifest_digest(payload)},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        try:
            os.replace(temp_root, artifact)
        except OSError:
            # Another process published the same commit first. Its rename was atomic
            # too, so that copy is complete and is verified below like our own.
            if not artifact.is_dir():
                raise
    verified = _verify_cache(artifact, engine_repo, sha, url)
    if verified is None:
        raise PreflightGateError("new engine cache failed verification")
    return verified


def _resolve_release_tag(source: runtime_manager.EngineSource, version: str, cwd: Path) -> str:
    """Full commit SHA the release tag points at on the source remote right now."""
    ref = f"refs/tags/v{version}"
    try:
        result = _run_command(
            ["git", "ls-remote", f"{source.url}.git", ref, f"{ref}^{{}}"],
            cwd=cwd,
            timeout=60,
            env=_sanitized_env({"GIT_TERMINAL_PROMPT": "0"}),
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise PreflightGateError(f"cannot query {source.label()} for tag v{version}") from exc
    if result.returncode != 0:
        raise PreflightGateError(
            f"cannot reach {source.label()} to resolve tag v{version} "
            "(no network, no access, or no such repository)"
        )
    refs = {
        name: sha
        for sha, separator, name in (
            line.partition("\t") for line in result.stdout.splitlines()
        )
        if separator
    }
    commit = refs.get(f"{ref}^{{}}") or refs.get(ref)
    if commit is None:
        raise PreflightGateError(f"{source.label()} has no release tag v{version}")
    if FULL_SHA_RE.fullmatch(commit) is None:
        raise PreflightGateError(f"tag v{version} did not resolve to a full SHA")
    return commit


def _recorded_commit(
    record: Path, source: runtime_manager.EngineSource, version: str
) -> str | None:
    """Commit an earlier verified fetch bound to this version, None if never fetched."""
    if not os.path.lexists(record):
        return None
    problem = PreflightGateError(
        f"cached release record is invalid: {record}; inspect and remove that file"
    )
    try:
        envelope = json.loads(record.read_text(encoding="utf-8"))
        payload = envelope["payload"]
        commit = payload["commit"]
        intact = (
            envelope["sha256"] == _manifest_digest(payload)
            and payload["url"] == source.url
            and payload["version"] == version
            and FULL_SHA_RE.fullmatch(commit) is not None
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise problem from exc
    if not intact:
        raise problem
    return commit


def _fetched_engine(
    source: runtime_manager.EngineSource,
    version: str,
    *,
    offline: bool,
    cache_dir: Path,
) -> EngineIdentity:
    """Verified source checkout of one release, from the cache or the network."""
    directory = _hosted_cache_dir(cache_dir, str(source.url))
    record = directory / f"v{version}.json"
    commit = _recorded_commit(record, source, version)
    if offline:
        if commit is None:
            raise PreflightGateError(
                f"offline engine missing: {source.label()} {version} is not cached; "
                "run once online with --fetch-engine"
            )
    else:
        directory.mkdir(parents=True, exist_ok=True)
        resolved = _resolve_release_tag(source, version, directory)
        if commit is not None and commit != resolved:
            raise PreflightGateError(
                f"tag v{version} of {source.label()} moved: cached {commit}, "
                f"remote now {resolved}; refusing both"
            )
        commit = resolved
    checkout = _verify_cache(directory / commit, source.repo, commit, source.url)
    if checkout is None:
        if offline:
            raise PreflightGateError(
                f"offline engine unusable: cached {source.label()} {version} "
                f"({commit}) is missing or fails verification"
            )
        checkout = _populate_cache(cache_dir, source.repo, commit, source.url)
    if not (checkout / "policy_check" / "__main__.py").is_file():
        raise PreflightGateError(f"{source.label()}@{commit} is not a policy engine")
    actual = _checkout_version(checkout)
    if actual != version:
        raise PreflightGateError(
            f"tag v{version} of {source.label()} contains VERSION {actual!r}"
        )
    if not record.exists():
        payload = {"url": source.url, "version": version, "commit": commit}
        runtime_manager._write_json_atomic(
            record, {"payload": payload, "sha256": _manifest_digest(payload)}
        )
    return EngineIdentity(
        "source",
        f"{source.repo}@{commit}",
        checkout,
        artifact=f"cache@{commit}",
        version=version,
    )


def _installed_manifest_engine(
    manifest_path: Path,
    config: Mapping[str, Any],
) -> EngineIdentity:
    path = manifest_path.resolve()
    if path.name != "manifest.json" or not path.is_file():
        raise PreflightGateError("installed manifest path is invalid")
    try:
        manifest = load_and_verify_bundle(
            path.parent, expected_repository=_identity().engine_repo
        )
    except BundleError as exc:
        raise PreflightGateError(f"installed bundle verification failed: {exc}") from exc
    expected = str(config.get("policy_version") or "").strip()
    if manifest.get("policy_version") != expected:
        raise PreflightGateError(
            f"installed manifest version mismatch: need {expected}, "
            f"the launcher supplied {manifest.get('policy_version')}"
        )
    installed = _installed_version()
    if not _version_matches(installed, expected):
        raise PreflightGateError(
            f"installed policy-check version mismatch: need {expected}"
        )
    package_root = Path(__file__).resolve().parent
    prefix = Path(sys.prefix).resolve()
    try:
        package_root.relative_to(prefix)
    except ValueError as exc:
        raise PreflightGateError(
            "imported policy_check is outside the selected installed environment"
        ) from exc
    wheel_hashes = {
        str(entry.get("sha256"))
        for entry in manifest.get("wheels", [])
        if isinstance(entry, dict)
    }
    if not wheel_hashes or any(len(digest) != 64 for digest in wheel_hashes):
        raise PreflightGateError("installed manifest wheel identity is incomplete")
    _verify_installed_wheel_payload(path.parent, manifest)
    return EngineIdentity(
        "installed-bundle",
        (
            f"policy-check=={installed} "
            f"{manifest['release_tag']}@{manifest['release_commit']}"
        ),
        None,
        artifact=(
            f"installed-bundle {manifest['release_tag']}@{manifest['release_commit']}"
        ),
        version=expected,
    )


def _verify_installed_wheel_payload(
    bundle_root: Path,
    manifest: Mapping[str, Any],
) -> None:
    try:
        distribution = importlib.metadata.distribution("policy-check")
    except importlib.metadata.PackageNotFoundError as exc:
        raise PreflightGateError(
            "installed policy-check distribution is missing"
        ) from exc
    installed_root = Path(distribution.locate_file("")).resolve()
    try:
        verified = verify_installed_bundle_wheels(
            bundle_root,
            installed_root,
            dict(manifest),
            expected_repository=_identity().engine_repo,
        )
    except BundleError as exc:
        raise PreflightGateError(str(exc)) from exc
    if verified.get("wheels") != manifest.get("wheels"):
        raise PreflightGateError("installed manifest wheel identity changed")
    expected_preflight = Path(
        distribution.locate_file("policy_check/preflight.py")
    ).resolve()
    if Path(__file__).resolve() != expected_preflight:
        raise PreflightGateError(
            "imported preflight module does not belong to "
            "the installed distribution"
        )


def _resolve_engine(
    repo_root: Path,
    config: Mapping[str, Any],
    *,
    offline: bool,
    cache_dir: Path,
    engine_source: Path | None = None,
    installed_manifest: Path | None = None,
) -> EngineIdentity:
    if installed_manifest is not None:
        return _installed_manifest_engine(installed_manifest, config)
    if engine_source is not None:
        return _source_engine(
            engine_source.resolve(),
            config,
            display_prefix="skill",
        )
    self_identity = _self_engine(repo_root, config)
    if self_identity is not None:
        return self_identity
    policy_version = str(config.get("policy_version") or "")
    engine_config = config.get("conventions_engine") or {}
    if not isinstance(engine_config, dict):
        raise PreflightUsageError("conventions_engine must be a mapping")
    mode = engine_config.get("mode", "workflow")
    installed = _installed_engine()
    if mode == "pip":
        if not _version_matches(installed.version, policy_version):
            raise PreflightGateError(
                f"installed policy-check version mismatch: need {policy_version}, "
                f"got {installed.description}; pass --conventions-version "
                f"{policy_version} to use an installed runtime of it, or --fetch-engine "
                "for a verified source checkout"
            )
        return _pip_engine(installed)
    engine_repo, sha = _workflow_pin(repo_root, config)
    own_repo = _identity().engine_repo
    if not runtime_manager.same_repository(engine_repo, own_repo):
        # A target repository must not be able to make this machine fetch and run
        # code from a repository of its choosing.
        raise PreflightGateError(
            f"workflow pins an engine from {engine_repo}, but the running "
            f"distribution is {own_repo}; name the source yourself with "
            "--conventions-source to use it"
        )
    artifact = _cache_artifact(cache_dir, engine_repo, sha)
    cached = _verify_cache(artifact, engine_repo, sha)
    if cached is not None:
        return _workflow_engine(engine_repo, sha, cached)
    if offline and installed.release and _version_matches(installed.version, policy_version):
        return _pip_engine(installed)
    if offline:
        raise PreflightGateError(
            f"offline artifact missing: repo={engine_repo} sha={sha} "
            f"version={policy_version}; installed policy-check: {installed.description}"
        )
    checkout = _populate_cache(cache_dir, engine_repo, sha)
    return _workflow_engine(engine_repo, sha, checkout)


def _pip_engine(installed: InstalledEngine) -> EngineIdentity:
    return EngineIdentity(
        "installed",
        f"policy-check=={installed.description}",
        None,
        artifact=f"pip policy-check=={installed.description}",
        version=installed.version,
    )


def _workflow_engine(engine_repo: str, sha: str, checkout: Path) -> EngineIdentity:
    return EngineIdentity(
        "source",
        f"{engine_repo}@{sha}",
        checkout,
        artifact=f"cache@{sha}",
        version=_checkout_version(checkout),
    )


def _deployed_root() -> Path | None:
    """Runtime root when this interpreter is an installed release's venv."""
    prefix = Path(sys.prefix)
    if prefix.name == "venv" and prefix.parent.parent.name == "releases":
        return prefix.parent.parent.parent
    return None


def _available_versions(engine_source: str | None, runtime_root: Path) -> list[str]:
    versions = set(runtime_manager.installed_versions(runtime_root))
    if engine_source:
        versions.add(_checkout_version(Path(engine_source).expanduser()) or "")
    elif (installed := _installed_engine()).release:
        versions.add(re.sub(r"\.post(\d+)$", r"-fix.\1", str(installed.version)))
    return sorted(
        filter(runtime_manager.VERSION_RE.fullmatch, versions),
        key=runtime_manager._version_key,
    )


def _load_config(repo_root: Path, project_config: Path | None) -> dict[str, Any] | None:
    """Manifest in effect; None when the repository has none and none was supplied."""
    if project_config is not None:
        return policy_config.load_external(repo_root, project_config)
    try:
        return policy_config.load(repo_root)
    except policy_config.MissingManifestError:
        return None


def _yaml_documents(path: Path) -> list[yaml.Node | None]:
    """Composed, not loaded: GitLab's own tags have no constructor, and nodes keep
    their line. A file no YAML parser accepts yields nothing; the line-based
    reading of it still counts.
    """
    try:
        text = path.read_text(encoding="utf-8")
        return list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except (OSError, UnicodeError, yaml.YAMLError):
        return []


def _yaml_mapping(node: yaml.Node | None) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    # Composing leaves `<<` alone. This puts merged keys before the mapping's own.
    with contextlib.suppress(yaml.YAMLError):
        yaml.constructor.SafeConstructor().flatten_mapping(node)
    return {
        key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)
    }


def _parsed_references(
    repo_root: Path, config: Mapping[str, Any] | None, manifest_name: str
) -> Iterator[runtime_manager.Reference]:
    """The source references the line-based selector looks for, as YAML has them."""
    engine = (config or {}).get("conventions_engine")
    if isinstance(engine, dict) and engine.get("repo"):
        yield manifest_name, "conventions_engine.repo", str(engine["repo"])

    workflows = repo_root / ".github" / "workflows"
    for path in sorted(workflows.iterdir()) if workflows.is_dir() else ():
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        if b"reusable-policy-check" not in path.read_bytes():
            continue
        for document in _yaml_documents(path):
            for job in _yaml_mapping(_yaml_mapping(document).get("jobs")).values():
                uses = _yaml_mapping(job).get("uses")
                if isinstance(uses, yaml.ScalarNode):
                    line = uses.start_mark.line + 1
                    yield f".github/workflows/{path.name}:{line}", "uses", uses.value.strip()

    for document in _yaml_documents(repo_root / ".gitlab-ci.yml"):
        include = _yaml_mapping(document).get("include")
        entries = include.value if isinstance(include, yaml.SequenceNode) else [include]
        for entry in entries:
            found = _yaml_mapping(entry)
            if isinstance(entry, yaml.ScalarNode) and "://" in entry.value:
                found = {"remote": entry}
            for key in ("project", "component", "remote"):
                value = found.get(key)
                if isinstance(value, yaml.ScalarNode):
                    line = value.start_mark.line + 1
                    yield f".gitlab-ci.yml:{line}", f"include {key}", value.value.strip()


def _engine_request(
    args: argparse.Namespace,
    repo_root: Path,
    config: Mapping[str, Any] | None,
    project_config: Path | None,
) -> EngineRequest:
    """Decide source and version, or hand the run to the source's own launcher."""
    adopted = config is not None and project_config is None
    explicit = (
        not adopted
        or args.fetch_engine
        or args.conventions_version is not None
        or args.conventions_source is not None
    )
    own = runtime_manager.own_source()
    runtime_root = _deployed_root() or runtime_manager._default_root()
    pin = None
    if config is not None:
        name = (
            policy_config.config_path(repo_root).name
            if project_config is None
            else f"--project-config {project_config.name}"
        )
        pin = (str(config.get("policy_version") or ""), name)
    source = runtime_manager.resolve_source(
        repo_root,
        args.conventions_source,
        own,
        runtime_root,
        project_config,
        _parsed_references(repo_root, config, pin[1] if pin else ""),
    )
    if not source.own:
        runtime = runtime_manager.find_runtime(source.source, runtime_root, repo_root)
        if runtime is not None:
            runtime_manager.delegate(
                runtime, repo_root, source, pin, args, _launcher_arguments(args)
            )
        # A bare owner/repo does not say which host serves it. Assuming ours could
        # fetch and execute a same-named repository somewhere else.
        if not (source.explicit and args.fetch_engine and source.source.url):
            raise PreflightUsageError(
                runtime_manager.missing_source_message(source, own, runtime_root)
            )
    elif explicit:
        runtime_root = runtime_manager.own_root(runtime_root, own)
    version = runtime_manager.choose_version(
        args.conventions_version,
        pin,
        adopted=adopted,
        available=(
            _available_versions(args.engine_source, runtime_root) if source.own else ()
        ),
    )
    runtime_manager.require_external_selection_support(version)
    return EngineRequest(source, version, runtime_root, explicit)


def _launcher_arguments(args: argparse.Namespace) -> list[str]:
    """This run's options for another launcher.

    `--repo` and the engine authority options are the launcher's own business, and
    the selection options are added by the caller only if the launcher knows them.
    """
    arguments = [
        f"--{name.replace('_', '-')}={value}"
        for name in (
            "pr",
            "pr_title",
            "pr_body_file",
            "pr_labels",
            "base",
            "head",
            "repo_visibility",
            "cache_dir",
        )
        if (value := getattr(args, name)) is not None
    ]
    arguments.extend(
        f"--{name.replace('_', '-')}"
        for name in ("offline", "skip_tests", "policy_only")
        if getattr(args, name)
    )
    return arguments


def _uses_designated_engine(
    args: argparse.Namespace,
    repo_root: Path,
    config: Mapping[str, Any],
    request: EngineRequest,
) -> bool:
    """Whether the calling skill or launcher, or the target being the engine's own
    checkout, already designates the requested engine.

    Always true without an external choice, even if resolving it then fails: a
    mismatch against the pin must never quietly turn into another engine.
    """
    version = request.version
    if not request.source.own:
        return False
    if args.installed_manifest or not request.explicit:
        return True
    if args.engine_source:
        return (
            _checkout_version(Path(args.engine_source).expanduser()) == version.version
        )
    if not version.adopted or version.override or _deployed_root() is not None:
        return False
    try:
        return _self_engine(repo_root, config) is not None
    except PreflightGateError:
        return False


def _workflow_pinned_engine(
    args: argparse.Namespace,
    repo_root: Path,
    config: Mapping[str, Any],
    request: EngineRequest,
    cache_dir: Path,
) -> tuple[EngineIdentity | None, str]:
    """The engine the repository's workflow pins if it is the requested one, else why not."""
    version = request.version
    engine_config = config.get("conventions_engine")
    if (
        not version.adopted
        or version.override
        or args.engine_source
        or _deployed_root() is not None
        or (isinstance(engine_config, dict) and engine_config.get("mode") == "pip")
        or not (repo_root / ".github" / "workflows" / "policy-check.yml").is_file()
    ):
        return None, ""
    try:
        engine = _resolve_engine(
            repo_root, config, offline=args.offline, cache_dir=cache_dir
        )
    except PreflightGateError as exc:
        return None, str(exc)
    if _version_matches(engine.version, version.version):
        return engine, ""
    return None, (
        f"{engine.display} is version {engine.version}, not the requested {version.version}"
    )


def _selected_engine(
    args: argparse.Namespace,
    repo_root: Path,
    config: Mapping[str, Any],
    request: EngineRequest,
    cache_dir: Path,
) -> EngineIdentity:
    """Engine for an external choice: installed, then the repository's own workflow
    pin if it is that version, then a verified checkout of the release tag.
    """
    source, version = request.source, request.version.version
    unusable = ""
    if source.own:
        installed = _installed_engine()
        if not args.engine_source and _version_matches(installed.version, version):
            if installed.release:
                return _pip_engine(installed)
            unusable = f"\nNot used: policy-check {installed.description}"
        if runtime_manager.release_present(request.runtime_root, version):
            runtime_manager.run_release(
                request.runtime_root,
                repo_root,
                source,
                request.version,
                args,
                _launcher_arguments(args),
            )
        engine, problem = _workflow_pinned_engine(
            args, repo_root, config, request, cache_dir
        )
        if engine is not None:
            return engine
        if problem:
            unusable += f"\nThe engine the repository's workflow pins was not used: {problem}"
    if not args.fetch_engine:
        raise PreflightGateError(
            runtime_manager.missing_engine_message(
                source.source, version, request.runtime_root
            )
            + unusable
        )
    return _fetched_engine(
        source.source, version, offline=args.offline, cache_dir=cache_dir
    )


def _selection_line(request: EngineRequest, engine: EngineIdentity | None) -> str:
    version, basis = request.version.version, request.version.basis
    if engine is not None and engine.version and not _version_matches(
        engine.version, version
    ):
        basis = f"workflow policy_engine_ref; the repository declares {version}"
        version = engine.version
    return runtime_manager.selection_line(
        request.source.source,
        request.source.basis,
        version,
        basis,
        engine.artifact if engine is not None else "unresolved",
    )


def _write_engine_metadata(directory: Path, version: str) -> None:
    dist_info = directory / f"policy_check-{_normalized_version(version)}.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: policy-check\n"
        f"Version: {_normalized_version(version)}\n",
        encoding="utf-8",
    )


def _gate_result(name: str, status: str, started: float, detail: str = "") -> None:
    duration = time.monotonic() - started
    suffix = f" ({detail})" if detail else ""
    print(f"{name}: {status} {duration:.2f}s{suffix}")


def _bounded_command_diagnostic(
    result: subprocess.CompletedProcess[str],
) -> str:
    # 失敗的規則列在 stdout；stderr 可能只有一則警告，不能讓它蓋掉規則名稱。
    text = result.stdout if ":x:" in result.stdout else result.stderr or result.stdout
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    failure_lines = [line for line in lines if ":x:" in line]
    if failure_lines:
        selected = failure_lines[:3]
        selected.extend(line for line in lines[-2:] if line not in selected)
    else:
        selected = lines[-4:]
    diagnostic = " | ".join(selected)
    if len(diagnostic) > 800:
        diagnostic = diagnostic[-800:]
    return diagnostic


def _run_policy(
    repo_root: Path,
    context: PullRequestContext,
    engine: EngineIdentity,
    policy_arguments: Sequence[str] = (),
) -> bool:
    policy_cwd = engine.root or repo_root
    extra = {"PYTHONDONTWRITEBYTECODE": "1"}
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="policy-preflight-context-") as temp:
            argv = [sys.executable]
            if engine.root is None:
                argv.extend(["-P", "-I", "-m", "policy_check"])
            elif engine.version is None:
                argv.extend(["-m", "policy_check"])
            else:
                metadata = Path(temp) / "metadata"
                _write_engine_metadata(metadata, engine.version)
                argv.extend(["-c", SOURCE_ENGINE_BOOT, str(metadata)])
            argv.extend(["--repo", str(repo_root), *policy_arguments])
            event_path = Path(temp) / "event.json"
            event_path.write_text(
                json.dumps(
                    {
                        "pull_request": {
                            "title": context.title,
                            "body": context.body,
                            "labels": [{"name": label} for label in context.labels],
                            "base": {"ref": context.base},
                            "head": {"ref": context.head},
                        },
                        "repository": {"visibility": context.visibility},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            event_path.chmod(0o600)
            extra["GITHUB_EVENT_PATH"] = str(event_path)
            result = _run_command(
                argv,
                cwd=policy_cwd,
                timeout=POLICY_TIMEOUT,
                env=_sanitized_env(extra),
            )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        _gate_result(
            "policy",
            "FAIL",
            started,
            "command unavailable, invalid output, or timeout",
        )
        return False
    ok = result.returncode == 0
    detail = f"exit={result.returncode}"
    if not ok:
        diagnostic = _bounded_command_diagnostic(result)
        if diagnostic:
            detail += f"; output={diagnostic}"
    unevaluated = re.search(r"^> NOT evaluated: ([^.]+)\.", result.stdout, re.MULTILINE)
    if unevaluated:
        detail += f"; not evaluated: {unevaluated.group(1)}"
    _gate_result("policy", "PASS" if ok else "FAIL", started, detail)
    return ok


def _run_steps(
    repo_root: Path,
    steps: Sequence[PreflightStep],
    *,
    skip_tests: bool,
    policy_only: bool,
) -> bool:
    all_passed = True
    executed = 0
    conditionally_skipped = 0
    explicitly_skipped_tests = 0
    for step in steps:
        if policy_only:
            print(f"{step.name}: SKIP (policy-only)")
            continue
        if skip_tests and step.kind == "tests":
            print(f"{step.name}: SKIP (skip-tests)")
            explicitly_skipped_tests += 1
            continue
        if step.when_path_exists is not None and not _resolve_inside(
            repo_root,
            step.when_path_exists,
            field=f"preflight step {step.name}",
        ).exists():
            print(f"{step.name}: SKIP (when_path_exists missing)")
            conditionally_skipped += 1
            continue
        cwd = _resolve_inside(repo_root, step.cwd, field=f"preflight step {step.name}")
        executed += 1
        started = time.monotonic()
        try:
            result = _run_command(
                step.argv,
                cwd=cwd,
                timeout=step.timeout_seconds,
            )
        except OSError:
            _gate_result(
                step.name,
                "FAIL",
                started,
                "command unavailable or not executable",
            )
            all_passed = False
            continue
        except UnicodeError:
            _gate_result(step.name, "FAIL", started, "invalid output encoding")
            all_passed = False
            continue
        except subprocess.TimeoutExpired:
            _gate_result(step.name, "FAIL", started, "timeout")
            all_passed = False
            continue
        ok = result.returncode == 0
        _gate_result(
            step.name,
            "PASS" if ok else "FAIL",
            started,
            f"exit={result.returncode}",
        )
        all_passed = all_passed and ok
    if not policy_only and executed == 0:
        if (
            steps
            and explicitly_skipped_tests > 0
            and explicitly_skipped_tests + conditionally_skipped == len(steps)
        ):
            return all_passed
        if not steps:
            print("repo-gates: FAIL (no preflight steps declared)")
        else:
            print("repo-gates: FAIL (all eligible preflight steps were conditional skips)")
        return False
    return all_passed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="policy-preflight")
    parser.add_argument("--repo", default=".", help="Repository root")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--pr", help="GitHub PR number or URL")
    source.add_argument(
        "--offline",
        action="store_true",
        help="Disable network-capable resolver operations",
    )
    parser.add_argument("--pr-title")
    parser.add_argument("--pr-body-file")
    parser.add_argument("--pr-labels", help="Comma-separated; empty means no labels")
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument(
        "--repo-visibility",
        choices=("public", "private", "internal", "unknown"),
    )
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--policy-only", action="store_true")
    parser.add_argument("--cache-dir")
    runtime_manager.add_selection_arguments(parser)
    engine = parser.add_mutually_exclusive_group()
    engine.add_argument(
        "--engine-source",
        help="Canonical paulsha-conventions checkout supplied by the owning skill",
    )
    engine.add_argument(
        "--installed-manifest",
        help="Verified deployed bundle manifest supplied by the stable selector",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if sys.version_info < (3, 11):
        print(
            "PREFLIGHT ERROR: policy-preflight requires Python 3.11 or newer",
            file=sys.stderr,
        )
        return 2
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        parser.error(f"repository does not exist: {repo_root}")
    cache_dir = (
        Path(args.cache_dir).expanduser().resolve()
        if args.cache_dir
        else Path.home() / ".cache" / "paulsha-conventions" / "preflight"
    )
    try:
        project_config = (
            Path(args.project_config).expanduser().resolve()
            if args.project_config is not None
            else None
        )
        loaded = _load_config(repo_root, project_config)
        if loaded is None or project_config is not None:
            runtime_manager.require_unadopted_root(repo_root)
        request = _engine_request(args, repo_root, loaded, project_config)
        config = loaded or {
            "policy_profile": "flat",
            "policy_version": request.version.version,
        }
        context = _load_context(args, repo_root)
        revision = _validate_git_context(repo_root, context)
        steps = _parse_steps(config, repo_root)
        if not args.policy_only and not steps:
            if not request.version.adopted:
                raise PreflightUsageError(
                    "the repository has no manifest, so no preflight steps are declared; "
                    "use --policy-only for an explicit policy-only run, or declare "
                    "preflight.steps in a --project-config file"
                )
            if args.engine_source or args.installed_manifest:
                raise PreflightUsageError(
                    "skill-driven full preflight requires at least one preflight step; "
                    "use --policy-only for an explicit policy-only run"
                )
    except (policy_config.ConfigError, PreflightUsageError, BundleError) as exc:
        print(f"PREFLIGHT ERROR: {exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError) as exc:
        print(
            f"PREFLIGHT ERROR: engine selection I/O failure: {exc.__class__.__name__}",
            file=sys.stderr,
        )
        return 2

    engine_started = time.monotonic()
    engine: EngineIdentity | None = None
    failure = ""
    # Resolved before anything is printed: an installed release replaces this process
    # and reports for itself.
    try:
        if _uses_designated_engine(args, repo_root, config, request):
            engine = _resolve_engine(
                repo_root,
                {**config, "policy_version": request.version.version},
                offline=args.offline,
                cache_dir=cache_dir,
                engine_source=(
                    Path(args.engine_source).expanduser()
                    if args.engine_source
                    else None
                ),
                installed_manifest=(
                    Path(args.installed_manifest).expanduser()
                    if args.installed_manifest
                    else None
                ),
            )
            if args.conventions_version is not None and not _version_matches(
                engine.version, args.conventions_version
            ):
                raise PreflightGateError(
                    f"the engine this repository refers to ({engine.display}) is version "
                    f"{engine.version}, not the requested {args.conventions_version}"
                )
        else:
            engine = _selected_engine(args, repo_root, config, request, cache_dir)
    except PreflightUsageError as exc:
        print(f"PREFLIGHT ERROR: {exc}", file=sys.stderr)
        return 2
    except (PreflightGateError, BundleError, OSError, UnicodeError) as exc:
        engine = None
        failure = (
            f"engine I/O failure: {exc.__class__.__name__}"
            if isinstance(exc, (OSError, UnicodeError))
            else str(exc)
        )

    print(
        "context:"
        f" base={context.base} head={context.head}"
        f" labels={len(context.labels)} visibility={context.visibility}"
    )
    print(f"revision: {revision}")
    print(_selection_line(request, engine))
    if engine is None:
        _gate_result("engine", "FAIL", engine_started, failure)
        print("PREFLIGHT FAIL")
        return 1
    _gate_result("engine", "PASS", engine_started, engine.display)
    if args.offline:
        print(
            "offline: resolver network disabled; repo-owned commands remain under repo authority"
        )
    with tempfile.TemporaryDirectory(prefix="policy-preflight-config-") as temp:
        policy_arguments: list[str] = []
        if request.version.override:
            policy_arguments.extend(["--engine-version", request.version.version])
        if not request.version.adopted:
            if project_config is None:
                project_config = Path(temp) / "builtin-project-policy.yml"
                project_config.write_text(yaml.safe_dump(config), encoding="utf-8")
            policy_arguments.extend(["--project-config", str(project_config)])
        policy_passed = _run_policy(repo_root, context, engine, policy_arguments)
    steps_passed = _run_steps(
        repo_root,
        steps,
        skip_tests=args.skip_tests,
        policy_only=args.policy_only,
    )
    if policy_passed and steps_passed:
        print(_pass_verdict(request.version))
        return 0
    print("PREFLIGHT FAIL")
    return 1


def _pass_verdict(version: runtime_manager.VersionChoice) -> str:
    """An overridden pass must not read like the gate the repository pins."""
    if not version.override:
        return "PREFLIGHT PASS"
    owner = "repo" if version.adopted else "project config"
    return f"PREFLIGHT PASS (override: {version.version}; {owner} pins {version.pin})"


if __name__ == "__main__":
    sys.exit(main())
