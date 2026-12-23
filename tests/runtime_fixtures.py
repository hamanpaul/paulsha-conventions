"""Real, quickly built conventions runtimes and engine remotes for selection tests.

Everything the selector verifies is genuine (wheel RECORDs, checksums, VERIFIED
marker, vendored manager, launchers, git objects); only the slow parts of a
release build (pip, ensurepip, install smoke) are left out.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import venv
import zipfile
from pathlib import Path

import yaml

from policy_check.runtime_bundle import builder, integrity, manager

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = {
    "canonical_org": "hamanpaul",
    "engine_repo": "hamanpaul/paulsha-conventions",
    "remote_base": "https://github.com",
    "distribution_name": "paulsha-conventions",
    "provider": "github",
}
ARC = {
    "canonical_org": "platform",
    "engine_repo": "platform/tools/arc-conventions",
    "remote_base": "https://gitlab.example.com",
    "distribution_name": "arc-conventions",
    "provider": "gitlab",
}
# Stands in for a release that predates external selection: it reports its argv.
OLD_PREFLIGHT = (
    "import json, sys\n"
    "print('old preflight: ' + json.dumps(sys.argv[1:]))\n"
    "print('PREFLIGHT PASS')\n"
)
# What `exec` did up to 1.0.19: the manifest's pin, no selection line, and every
# option handed to the release as it came.
OLD_EXECUTE = '''
def _execute(root, repo, forwarded):
    release, _manifest = select_release(root, repo)
    python = str(_venv_python(release / "venv"))
    manifest = str(release / "artifact" / "manifest.json")
    os.execve(
        python,
        [python, "-I", "-m", "policy_check.preflight", "--repo", str(repo),
         "--installed-manifest", manifest, *forwarded],
        {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}},
    )


'''


def package_files(source: Path, prefix: str) -> dict[str, bytes]:
    return {
        f"{prefix}/{path.relative_to(source).as_posix()}": path.read_bytes()
        for path in sorted(source.rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix not in {".so", ".pyd", ".pyc"}
    }


def _write_wheel(directory: Path, name: str, version: str, files: dict[str, bytes]) -> Path:
    stem = f"{name.replace('-', '_')}-{version}"
    files = {
        **files,
        f"{stem}.dist-info/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        ).encode(),
    }
    record = "".join(
        f"{path},sha256="
        + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        + f",{len(content)}\n"
        for path, content in files.items()
    )
    wheel = directory / f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
        archive.writestr(f"{stem}.dist-info/RECORD", record)
    return wheel


def add_release(
    root: Path,
    version: str,
    distribution: dict[str, str] = UPSTREAM,
    *,
    preflight: str | None = None,
) -> Path:
    """Install one release into a runtime root and make it the active one."""
    release = root / "releases" / version
    artifact = release / "artifact"
    wheels = artifact / "wheels"
    wheels.mkdir(parents=True)
    engine = package_files(ROOT / "policy_check", "policy_check")
    if preflight is not None:
        engine["policy_check/preflight.py"] = preflight.encode()
    package_version = integrity.normalized_package_version(version)
    built = [
        _write_wheel(wheels, "policy-check", package_version, engine),
        _write_wheel(
            wheels, "PyYAML", yaml.__version__, package_files(Path(yaml.__file__).parent, "yaml")
        ),
    ]
    shutil.copytree(ROOT / "skills" / "preflight-ci", artifact / "skills" / "preflight-ci")
    runtime = artifact / "runtime"
    runtime.mkdir()
    sources = ROOT / "policy_check" / "runtime_bundle"
    builder._vendor_runtime_manager(
        sources / "manager.py",
        runtime / "runtime_manager.py",
        expected_repository=distribution["engine_repo"],
    )
    if not manager.supports_external_selection(version):
        vendored = runtime / "runtime_manager.py"
        before, main, after = vendored.read_text(encoding="utf-8").rpartition(
            'if __name__ == "__main__":\n'
        )
        vendored.write_text(before + OLD_EXECUTE.lstrip() + main + after, encoding="utf-8")
    shutil.copy2(sources / "verification.py", runtime / "runtime_verifier.py")
    manifest = {
        "schema_version": 1,
        "policy_version": version,
        "skill_version": version,
        "package": {
            "name": "policy-check",
            "version": package_version,
            "requires_python": ">=3.11",
        },
        "repository": distribution["engine_repo"],
        "release_tag": f"v{version}",
        "release_commit": hashlib.sha1(
            f"{distribution['engine_repo']}@{version}".encode()
        ).hexdigest(),
        "distribution": distribution,
        "wheels": [
            {"path": f"wheels/{wheel.name}", "sha256": integrity.sha256_file(wheel)}
            for wheel in built
        ],
        "skill": {
            "path": "skills/preflight-ci",
            "sha256": integrity.tree_sha256(artifact / "skills" / "preflight-ci"),
        },
        "runtime": {
            "path": "runtime/runtime_manager.py",
            "sha256": integrity.sha256_file(runtime / "runtime_manager.py"),
            "verifier_path": "runtime/runtime_verifier.py",
            "verifier_sha256": integrity.sha256_file(runtime / "runtime_verifier.py"),
        },
        "runtime_compatibility": {
            "implementation": sys.implementation.name,
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "abi": str(sysconfig.get_config_var("SOABI") or ""),
            "platform": sysconfig.get_platform(),
        },
        "prerequisites": ["git"],
    }
    (artifact / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    integrity.write_checksums(artifact)

    environment = release / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    for wheel in built:
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(manager._venv_site_packages(environment))
    manager._write_distribution_identity(environment, manifest)
    (release / "VERIFIED").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "policy_version": version,
                "manifest_sha256": integrity.sha256_file(artifact / "manifest.json"),
                "python_sha256": integrity.sha256_file(
                    manager._venv_python(environment).resolve()
                ),
                "pyvenv_cfg_sha256": integrity.sha256_file(environment / "pyvenv.cfg"),
            }
        ),
        encoding="utf-8",
    )
    activate(root, version)
    return release


def activate(root: Path, version: str) -> None:
    """Through the release's own vendored manager, as a deployed host would."""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(root / "releases" / version / "artifact/runtime/runtime_manager.py"),
            "activate",
            "--root",
            str(root),
            "--skill-target",
            str(root.parent / f"{root.name}-skill"),
            "--version",
            version,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def fake_runtime(root: Path, version: str, distribution: dict[str, str]) -> Path:
    """Only what discovery looks at, with a launcher that reports its arguments."""
    launcher = root / "bin" / "policy-preflight"
    launcher.parent.mkdir(parents=True)
    launcher.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "launched: $0" "$@"\n')
    launcher.chmod(0o755)
    release = root / "releases" / version
    manifest = release / "artifact" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    (release / "VERIFIED").touch()
    (root / "current").symlink_to(f"releases/{version}")
    manifest.write_text(
        json.dumps(
            {
                "policy_version": version,
                "repository": distribution["engine_repo"],
                "release_tag": f"v{version}",
                "release_commit": "c" * 40,
                "distribution": distribution,
            }
        ),
        encoding="utf-8",
    )
    return root


class Workspace:
    """An isolated HOME with its own git remotes, target repositories and git log."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.home = base / "home"
        self.remotes = base / "remotes"
        self.git_log = base / "git.log"
        self.home.mkdir(parents=True)
        self.remotes.mkdir()
        self.body = base / "body.md"
        self.body.write_text("Selection test.\n", encoding="utf-8")
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = t\n\temail = t@example.com\n"
            + "".join(
                f'[url "file://{self.remotes}/{host}/"]\n\tinsteadOf = https://{host}/\n'
                for host in ("github.com", "gitlab.example.com")
            ),
            encoding="utf-8",
        )
        shims = base / "shims"
        shims.mkdir()
        git = shims / "git"
        git.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{self.git_log}"\n'
            f'exec "{shutil.which("git")}" "$@"\n'
        )
        git.chmod(0o755)
        for name in ("gh", "curl", "wget"):
            shim = shims / name
            shim.write_text(
                f'#!/usr/bin/env bash\nprintf "%s\\n" "{name} $*" >> "{self.git_log}"\nexit 9\n'
            )
            shim.chmod(0o755)
        self.env = {
            "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home),
            "LC_ALL": "C",
            "PYTHON_BIN": sys.executable,
            "PSC_PREFLIGHT_PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    @property
    def share(self) -> Path:
        return self.home / ".local" / "share"

    def network_commands(self) -> list[str]:
        """Logged commands that could reach a network, then forget them."""
        lines = self.git_log.read_text().splitlines() if self.git_log.exists() else []
        self.git_log.unlink(missing_ok=True)
        verbs = {"fetch", "clone", "pull", "push", "ls-remote", "gh", "curl", "wget"}
        return [line for line in lines if verbs & set(line.split())]

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def engine_remote(
        self,
        *versions: str,
        host: str = "github.com",
        repo: str = UPSTREAM["engine_repo"],
        marker: str = "",
    ) -> dict[str, str]:
        """Publish an engine repository with one annotated tag per version."""
        work = self.base / "engines" / host / repo
        work.mkdir(parents=True)
        self.git(work, "init", "-q", "-b", "main")
        shutil.copytree(
            ROOT / "policy_check",
            work / "policy_check",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copytree(ROOT / "skills", work / "skills")
        (work / ".gitignore").write_text("__pycache__/\n")
        if marker:
            (work / "MARKER").write_text(marker)
        commits = {}
        for version in versions:
            (work / "VERSION").write_text(f"{version}\n")
            self.git(work, "add", "-A")
            self.git(work, "commit", "-qm", version)
            self.git(work, "tag", "-a", f"v{version}", "-m", f"v{version}")
            commits[version] = self.git(work, "rev-parse", "HEAD")
        bare = self.remotes / host / f"{repo}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        self.git(work, "clone", "-q", "--bare", str(work), str(bare))
        self.network_commands()
        return commits

    def target(
        self,
        name: str,
        pin: str | None,
        *,
        files: dict[str, str] | None = None,
        manifest: str = "",
    ) -> Path:
        """A repository that satisfies every rule; without a pin it is not adopted."""
        base = self.base / "targets" / name
        base.mkdir(parents=True)
        repo, _body = manager._make_smoke_repo(base, pin or "3.2.1")
        config = repo / ".project-policy.yml"
        if pin is None:
            config.unlink()
            for agent in ("CLAUDE.md", "AGENTS.md", "GEMINI.md", ".github/copilot-instructions.md"):
                (repo / agent).unlink()
        elif manifest:
            text = config.read_text(encoding="utf-8")
            config.write_text(
                text.replace("conventions_engine:\n  mode: pip\n", manifest), encoding="utf-8"
            )
        for path, content in (files or {}).items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(content, encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "--allow-empty", "--amend", "-m", "chore: baseline")
        self.git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.git(repo, "tag", "-f", "-a", f"v{pin or '3.2.1'}", "-m", "baseline")
        return repo

    def run(self, command: list[str], repo: Path, *args: str, **env: str):
        """Run a preflight entry point against `repo` with complete PR context."""
        return subprocess.run(
            [
                *command,
                *args,
                "--pr-title",
                "chore: selection",
                "--pr-body-file",
                str(self.body),
                "--base",
                "main",
                "--repo-visibility",
                "private",
            ],
            cwd=repo,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def launcher(self, root: Path, repo: Path, *args: str, **env: str):
        return self.run(
            [str(root / "bin" / "policy-preflight"), "--repo", str(repo)], repo, *args, **env
        )

    def cli(self, repo: Path, *args: str, **env: str):
        return self.run(
            [sys.executable, "-P", "-m", "policy_check.preflight", "--repo", str(repo)],
            repo,
            *args,
            **env,
        )
