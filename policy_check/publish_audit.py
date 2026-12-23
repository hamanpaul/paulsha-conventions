# policy_check/publish_audit.py
"""Read-only audit to run before a repository goes public (ops tool, NOT an R-xx rule).

R-21 guards what a PR adds. Flipping a repository from private to public also exposes
everything that never went through a PR check: other refs, old history, issue and PR
text, Actions logs. This tool scans those with R-21's detectors and says what it could
not read, so an empty result is never mistaken for a complete one.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

from policy_check import config as policy_config
from policy_check.rules._secret_scan import (
    FileHistoryScan,
    GitScanError,
    ObjectReader,
    SecretScanner,
    git_output,
    iter_file_versions,
    list_commits,
    parse_metadata,
    printable,
    shallow_boundary,
)

GH_TIMEOUT = 600        # --paginate walks a whole listing in one call
DEFAULT_MAX_RUNS = 100

SCANNED, PARTIAL, NOT_SCANNED = "scanned", "partially scanned", "NOT scanned"

# Surfaces that this tool never reads. They are printed every time and do not affect the
# exit code: nobody can request them here.
OUT_OF_REACH = (
    "edit histories of issues, PRs and comments (no REST API returns them; "
    "delete old revisions one by one in the web UI)",
    "wiki, discussions, projects, Actions artifacts and caches, release assets",
    "commits that no ref reaches but GitHub still serves by SHA (for example after a force-push)",
)

# (surface, endpoint, text fields)
GITHUB_TEXT = (
    ("issue and PR titles and bodies", "issues?state=all", ("title", "body")),
    ("issue and PR comments", "issues/comments", ("body",)),
    ("PR review comments", "pulls/comments", ("body",)),
    ("commit comments", "comments", ("body",)),
    ("release notes", "releases", ("name", "body")),
)

# Home directories of GitHub-hosted images. They appear in every hosted log and identify
# nobody; a self-hosted runner's home directory still counts.
_HOSTED_HOME = re.compile(r"/home/(?:runner|linuxbrew)/")


class AuditUsageError(Exception):
    pass


class GitHubReadError(Exception):
    """A gh failure; the surface being read must be reported as not scanned."""


class Coverage(NamedTuple):
    surface: str
    status: str
    detail: str


def load_scan_config(repo: Path, explicit: str | None) -> dict:
    """R-21's config: --config, else the working tree, else HEAD (bare mirror clone)."""
    bare = git_output(repo, "rev-parse", "--is-bare-repository").strip() == b"true"
    with tempfile.TemporaryDirectory(prefix="publish-audit-") as temp:
        root = repo
        if explicit or bare:
            root = Path(temp)
            if explicit:
                try:
                    data = Path(explicit).read_bytes()
                except OSError as exc:
                    raise AuditUsageError(f"cannot read --config {explicit}") from exc
                (root / policy_config.CONFIG_NAMES[0]).write_bytes(data)
            else:
                for name in policy_config.CONFIG_NAMES:
                    try:
                        data = git_output(repo, "cat-file", "blob", f"HEAD:{name}")
                    except GitScanError:
                        continue
                    (root / name).write_bytes(data)
        try:
            data = policy_config.resolve(root).data
        except policy_config.ConfigError as exc:
            raise AuditUsageError(f"{exc} Pass --config <file>.") from exc
    section = data.get("secret_scan") or {}
    if not isinstance(section, dict):
        raise AuditUsageError("secret_scan must be a mapping")
    for key in ("allow", "markers", "public_names"):
        value = section.get(key) or []
        # A bare string would be read as one pattern per character, "*" included.
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise AuditUsageError(f"secret_scan.{key} must be a list of strings")
    return data


def _gh(args: list[str], stdout=subprocess.PIPE) -> bytes:
    try:
        result = subprocess.run(
            ["gh", "api", *args], stdout=stdout, stderr=subprocess.PIPE, timeout=GH_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitHubReadError(f"gh api failed: {type(exc).__name__}") from exc
    if result.returncode != 0:
        status = re.search(rb"HTTP (\d{3})", result.stderr)
        raise GitHubReadError(
            f"HTTP {status.group(1).decode()}" if status else f"gh exit {result.returncode}"
        )
    return result.stdout or b""


def _gh_rows(endpoint: str, jq: str, *, paginate: bool = True) -> list:
    """One JSON value per output line, so paginated pages need no joining."""
    joiner = "&" if "?" in endpoint else "?"
    args = [f"{endpoint}{joiner}per_page=100", "--jq", f"{jq} | @json"]
    out = _gh(["--paginate", *args] if paginate else args)
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    except ValueError as exc:
        raise GitHubReadError("unreadable response") from exc


class Audit:
    def __init__(self, repo: Path, scanner: SecretScanner):
        self.repo = repo
        self.scanner = scanner
        self.findings: list[str] = []
        self.coverage: list[Coverage] = []
        self.objects: set[str] = set()      # scanned commits and annotated tags
        self.detached: list[str] = []       # tags whose target is not in any commit

    def _name(self, name: str, fallback: str) -> str:
        """A path or ref name can itself be the finding, so it is not always printable."""
        return fallback if self.scanner.scan_text(name) else printable(name)

    def _text(self, where: str, text: str | None) -> None:
        for hit in self.scanner.scan_text(text or ""):
            self.findings.append(f"{where}:{hit.line} {hit.detector}")

    def _cover(self, surface: str, status: str, detail: str) -> None:
        self.coverage.append(Coverage(surface, status, detail))

    def _attempt(self, surface: str, scan: Callable[[], tuple[str, str]]) -> None:
        try:
            status, detail = scan()
        except (GitScanError, GitHubReadError) as exc:
            status, detail = NOT_SCANNED, str(exc)
        self._cover(surface, status, detail)

    def scan_local(self) -> None:
        refs = [
            line.split(" ", 2)
            for line in git_output(
                self.repo, "for-each-ref", "--format=%(objecttype) %(objectname) %(refname)"
            ).decode("utf-8", "surrogateescape").splitlines()
        ]
        commits = list_commits(self.repo, "--all")
        gaps = []
        if shallow_boundary(self.repo):
            gaps.append("shallow clone, older history is missing")

        def outcome(detail: str) -> tuple[str, str]:
            return (PARTIAL if gaps else SCANNED), "; ".join([detail, *gaps])

        with ObjectReader(self.repo) as objects:
            self._attempt("commit and tag metadata", lambda: outcome(
                self._scan_metadata(objects, refs, commits)
            ))
            detached = [
                oid for kind, oid, _name in refs if kind in {"blob", "tree"}
            ] + self.detached
            if detached:
                gaps.append(f"{len(detached)} refs or tags point straight at a file or tree")
            self._attempt("file contents and names", lambda: outcome(
                self._scan_files(objects, commits)
            ))
        for _kind, oid, name in refs:
            for hit in self.scanner.scan_text(name):
                self.findings.append(f"ref name at {oid[:12]} {hit.detector}")
        self._cover("local ref names", SCANNED, f"{len(refs)} refs")

    def _scan_metadata(self, objects: ObjectReader, refs, commits: list[str]) -> str:
        pending = [("commit", oid) for oid in commits]
        pending += [("tag", oid) for kind, oid, _name in refs if kind == "tag"]
        tags = 0
        for kind, oid in pending:
            if oid in self.objects:
                continue
            _kind, raw = objects.read(oid)
            self.objects.add(oid)
            if kind == "tag":
                tags += 1
                target = re.match(rb"object ([0-9a-f]+)\ntype (\w+)\n", raw)
                if target and target.group(2) == b"tag":
                    pending.append(("tag", target.group(1).decode()))
                elif target and target.group(2) != b"commit":
                    self.detached.append(oid)
            people, message = parse_metadata(raw)
            where = f"{kind} {oid[:12]}"
            roles = [p.role for p in people if self.scanner.has_marker(f"{p.name} {p.email}")]
            if roles:
                self.findings.append(f"{where} {'+'.join(roles)} identity")
            self._text(f"{where} message", message)
        return f"identities and messages of {len(commits)} commits, {tags} annotated tags"

    def _scan_files(self, objects: ObjectReader, commits: list[str]) -> str:
        first_seen: dict[str, str] = {}
        versions = skipped = 0

        def watched():
            nonlocal versions, skipped
            for commit, files in iter_file_versions(self.repo, commits):
                for version in files:
                    first_seen.setdefault(version.path, commit)
                    if version.blob is not None:
                        versions += 1
                        skipped += self.scanner.skips(version.path)
                yield commit, files

        history = FileHistoryScan(objects, self.scanner)
        for hit in history.run(watched()):
            path = self._name(hit.path, f"blob {hit.blob[:12]}")
            self.findings.append(f"{hit.commit[:12]} {path}:{hit.line} {hit.detector}")
        for path, commit in first_seen.items():
            if not self.scanner.skips(path):
                for hit in self.scanner.scan_text(path):
                    self.findings.append(f"{commit[:12]} file name {hit.detector}")
        return (
            f"{versions} file versions in all refs; not read, as in R-21: {skipped} "
            f"allow-listed or binary by extension, {len(history.undecodable)} not UTF-8"
        )

    def scan_github(self, slug: str, max_runs: int) -> None:
        base = f"repos/{slug}"
        self._attempt("refs on GitHub", lambda: self._compare_refs(base))
        for surface, endpoint, fields in GITHUB_TEXT:
            self._attempt(surface, lambda e=endpoint, f=fields: self._scan_text(base, e, f))
        self._attempt("PR review summaries", lambda: self._scan_reviews(base))
        self._attempt("Actions logs", lambda: self._scan_logs(base, max_runs))

    def _compare_refs(self, base: str) -> tuple[str, str]:
        rows = _gh_rows(f"{base}/git/refs", ".[] | [.ref, .object.sha]")
        # refs/pull/<n>/merge is GitHub's own merge of a head that is listed as well.
        rows = [
            (ref, oid) for ref, oid in rows
            if not (ref.startswith("refs/pull/") and ref.endswith("/merge"))
        ]
        missing = [(ref, oid) for ref, oid in rows if oid not in self.objects]
        if not missing:
            return SCANNED, f"all {len(rows)} refs are in the local scan"
        names = ", ".join(self._name(ref, f"ref at {oid[:12]}") for ref, oid in missing[:5])
        more = ", ..." if len(missing) > 5 else ""
        return PARTIAL, (
            f"{len(missing)} of {len(rows)} refs are not in this clone ({names}{more}); "
            "audit a fresh `git clone --mirror` instead"
        )

    def _scan_text(self, base: str, endpoint: str, fields: tuple[str, ...]) -> tuple[str, str]:
        columns = ", ".join(f".{field}" for field in fields)
        rows = _gh_rows(f"{base}/{endpoint}", f".[] | [.html_url, {columns}]")
        for url, *values in rows:
            where = "/".join(str(url).split("/")[5:])     # drop scheme, host and owner/repo
            for field, value in zip(fields, values):
                self._text(f"{self._name(where, endpoint)} {field}", value)
        return SCANNED, f"{len(rows)} entries"

    def _scan_reviews(self, base: str) -> tuple[str, str]:
        pulls = _gh_rows(f"{base}/pulls?state=all", ".[] | .number")
        total = 0
        for number in pulls:
            for review, body in _gh_rows(f"{base}/pulls/{number}/reviews", ".[] | [.id, .body]"):
                total += 1
                self._text(f"pull/{number} review {review} body", body)
        return SCANNED, f"{total} reviews on {len(pulls)} PRs"

    def _runs(self, base: str, limit: int) -> tuple[int, list[tuple[int, int]]]:
        total, runs, page = 0, [], 1
        while True:
            pages = _gh_rows(
                f"{base}/actions/runs?page={page}",
                "[.total_count, [.workflow_runs[] | [.id, .run_attempt]]]", paginate=False,
            )
            total, rows = pages[0] if pages else (total, [])
            runs += [(run, attempt or 1) for run, attempt in rows]
            if len(runs) >= min(limit, total) or not rows:
                return total, runs[:limit]
            page += 1

    def _scan_logs(self, base: str, max_runs: int) -> tuple[str, str]:
        total, runs = self._runs(base, max_runs)
        if total and not runs:
            return NOT_SCANNED, f"{total} runs; raise --max-runs to read their logs"
        print(f"publish-audit: reading the logs of {len(runs)} runs", file=sys.stderr)
        read = expired = 0
        unread: dict[str, int] = {}
        for run, attempts in runs:
            for attempt in range(1, attempts + 1):
                try:
                    hits = self._scan_run_log(f"{base}/actions/runs/{run}/attempts/{attempt}/logs")
                except GitHubReadError as exc:
                    if str(exc) == "HTTP 410":
                        expired += 1
                    else:
                        unread[str(exc)] = unread.get(str(exc), 0) + 1
                    continue
                read += 1
                for detector, count in sorted(hits.items()):
                    self.findings.append(
                        f"actions run {run} attempt {attempt} log, {count} line(s) {detector}"
                    )
        beyond = max(total - len(runs), 0)
        detail = f"newest {len(runs)} of {total} runs: {read} logs read, {expired} expired"
        for reason, count in sorted(unread.items()):
            detail += f", {count} unreadable ({reason})"
        if beyond:
            detail += f"; {beyond} older runs left, raise --max-runs"
        if not beyond and not unread:
            return SCANNED, detail
        return (PARTIAL if read else NOT_SCANNED), detail

    def _scan_run_log(self, endpoint: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        with tempfile.TemporaryFile() as archive:
            _gh([endpoint], stdout=archive)
            archive.seek(0)
            try:
                with zipfile.ZipFile(archive) as logs:
                    for member in logs.namelist():
                        with logs.open(member) as stream:
                            for hit in self.scanner.scan_lines(_log_lines(stream)):
                                counts[hit.detector] = counts.get(hit.detector, 0) + 1
            except (zipfile.BadZipFile, NotImplementedError, OSError) as exc:
                raise GitHubReadError("unreadable log archive") from exc
        return counts


def _log_lines(stream) -> Iterator[str]:
    for raw in stream:
        yield _HOSTED_HOME.sub("/hosted/", raw.decode("utf-8", "replace"))


def report(audit: Audit) -> str:
    lines = ["# Pre-publication audit", "", f"Findings: {len(audit.findings)}"]
    lines += [f"- {finding}" for finding in audit.findings]
    lines += ["", "| Surface | Coverage | Detail |", "| --- | --- | --- |"]
    lines += [f"| {row.surface} | {row.status} | {row.detail} |" for row in audit.coverage]
    lines += ["", "Never covered by this tool; check by hand:"]
    lines += [f"- {item}" for item in OUT_OF_REACH]
    return "\n".join(lines)


def _slug(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
        raise argparse.ArgumentTypeError("must be owner/repo")
    return value


def _count(value: str) -> int:
    if not value.isdecimal():
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return int(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="policy-check-publish-audit",
        description="Scan everything that becomes readable when a repository goes public.",
        epilog="Exit codes: 0 no findings and nothing requested was left unscanned; "
               "1 findings; 2 incomplete coverage or usage error.",
    )
    parser.add_argument(
        "--repo", default=".", help="Local clone; use a fresh `git clone --mirror` to cover every ref"
    )
    parser.add_argument("--config", help="Policy config to use instead of the repository's own")
    parser.add_argument(
        "--github", metavar="OWNER/REPO", type=_slug,
        help="Also read refs, issues, PRs, comments, releases and Actions logs through gh",
    )
    parser.add_argument(
        "--max-runs", type=_count, default=DEFAULT_MAX_RUNS,
        help=f"Newest Actions runs whose logs are read (default {DEFAULT_MAX_RUNS})",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    try:
        audit = Audit(repo, SecretScanner(load_scan_config(repo, args.config)))
        audit.scan_local()
    except (AuditUsageError, GitScanError) as exc:
        print(f"publish-audit: {exc}", file=sys.stderr)
        return 2
    if args.github:
        audit.scan_github(args.github, args.max_runs)
    complete = all(row.status == SCANNED for row in audit.coverage)
    if not args.github:
        audit.coverage.append(Coverage(
            "GitHub (refs, issues, PRs, comments, releases, logs)", NOT_SCANNED,
            "not requested; pass --github OWNER/REPO",
        ))
    print(report(audit))
    if audit.findings:
        return 1
    return 0 if complete else 2


if __name__ == "__main__":
    sys.exit(main())
