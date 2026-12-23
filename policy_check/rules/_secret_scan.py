"""R-21 與公開前稽核共用的掃描核心：同一組偵測器、同一套路徑豁免。"""
from __future__ import annotations

import contextlib
import re
import subprocess
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import IO, Iterable, Iterator, NamedTuple

from policy_check.rules._secret_scan_config import resolve_markers

# 結構偵測器（恆開，寫死在 code）：個人絕對路徑、私鑰。
# IGNORECASE：大寫 username 與大寫根目錄也須命中。
_STRUCTURAL = re.compile(r"/home/[a-z_][a-z0-9_-]*/", re.IGNORECASE)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA|A3T|AIDA|AGPA)[A-Z0-9]{16}\b")
_GITHUB_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")

CONTENT_DETECTORS = ("structural", "credential", "marker")

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv"}
_BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip",
               ".gz", ".bin", ".ico", ".woff", ".woff2"}

_SELF_EXEMPT = (
    "policy_check/rules/r21_secret_scan.py",
    "policy_check/rules/_secret_scan_config.py",
    "policy_check/data/secret_scan_defaults.yml",
    "tests/test_rule_r21_secret_scan.py",
    "tests/test_secret_scan_config.py",
    "tests/fixtures/secret-scan/**",
)

_GITLINK = b"160000"


class GitScanError(Exception):
    """git 無法提供掃描所需的內容；呼叫端必須回報未評估，不得當成沒有命中。"""


def _build_marker_re(tokens: set[str]) -> re.Pattern[str] | None:
    """由 config-driven 的 marker tokens 組成單一不分大小寫的字界 regex。"""
    if not tokens:
        return None
    alt = "|".join(re.escape(t) for t in sorted(tokens))
    return re.compile(rf"\b({alt})\b", re.IGNORECASE)


def _is_exempt(rel: str, allow: list[str]) -> bool:
    for pat in (*_SELF_EXEMPT, *allow):
        if fnmatch(rel, pat):
            return True
        base = pat[:-2] if pat.endswith("/**") else pat
        if rel == base or rel.startswith(base.rstrip("/") + "/"):
            return True
    return False


class Hit(NamedTuple):
    line: int
    detector: str
    text: str       # 只供比對「是不是新內容」，任何輸出都不得帶出


class SecretScanner:
    """一份 repo config 對應的偵測器與路徑規則。"""

    def __init__(self, config: dict):
        section = (config or {}).get("secret_scan") or {}
        self._allow = section.get("allow") or []
        self._marker_re = _build_marker_re(resolve_markers(config or {}))

    def skips(self, rel: str) -> bool:
        path = PurePosixPath(rel)
        return (
            any(part in _SKIP_DIRS for part in path.parts)
            or path.suffix.lower() in _BINARY_EXT
            or _is_exempt(rel, self._allow)
        )

    def has_marker(self, text: str) -> bool:
        return self._marker_re is not None and self._marker_re.search(text) is not None

    def scan_lines(self, lines: Iterable[str]) -> Iterator[Hit]:
        for number, line in enumerate(lines, 1):
            if _STRUCTURAL.search(line) or _PRIVATE_KEY.search(line):
                yield Hit(number, "structural", line)
            if _AWS_ACCESS_KEY.search(line) or _GITHUB_TOKEN.search(line):
                yield Hit(number, "credential", line)
            if self.has_marker(line):
                yield Hit(number, "marker", line)

    def scan_text(self, text: str) -> list[Hit]:
        return list(self.scan_lines(text.splitlines()))

    def scan_bytes(self, data: bytes) -> list[Hit] | None:
        """檔案內容的命中；不是 UTF-8 文字時回 None（視為 binary，不掃描）。"""
        try:
            return self.scan_text(data.decode("utf-8"))
        except UnicodeDecodeError:
            return None


def git_argv(root: Path, *args: str) -> list[str]:
    # refs/replace 會讓 git 回報被替換過的物件，而 push 出去的是原始物件。
    return ["git", "--no-replace-objects", "-C", str(root), *args]


def git_output(root: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(git_argv(root, *args), capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GitScanError(f"git {args[0]} failed") from exc
    return result.stdout


def list_commits(root: Path, *revisions: str) -> list[str]:
    """parent 在前的 commit 清單；FileHistoryScan 的「新內容」判定依賴這個順序。"""
    out = git_output(root, "rev-list", "--topo-order", "--reverse", *revisions)
    return out.decode("ascii").split()


def shallow_boundary(root: Path) -> set[str]:
    """shallow clone 截斷處的 commit；它們的 parent 不在本機，不能當成 root commit。"""
    raw = git_output(root, "rev-parse", "--git-path", "shallow").decode().rstrip("\n")
    path = Path(raw) if Path(raw).is_absolute() else root / raw
    try:
        return set(path.read_text(encoding="ascii").split())
    except FileNotFoundError:
        return set()


class ObjectReader:
    """以單一 ``git cat-file --batch`` 逐一讀取原始物件；mailmap 與 attributes 都不介入。"""

    def __init__(self, root: Path):
        self._proc = subprocess.Popen(
            git_argv(root, "cat-file", "--batch"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )

    def __enter__(self) -> "ObjectReader":
        return self

    def __exit__(self, *_exc) -> None:
        # git 已先結束時，關閉 stdin 會再 flush 一次而拋 BrokenPipeError，蓋掉真正的原因。
        with contextlib.suppress(OSError):
            self._proc.stdin.close()
        self._proc.stdout.close()
        self._proc.wait()

    def read(self, oid: str) -> tuple[str, bytes]:
        """回傳 (物件類型, 原始內容)。"""
        try:
            self._proc.stdin.write(oid.encode("ascii") + b"\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise GitScanError("git cat-file stopped") from exc
        header = self._proc.stdout.readline().split()
        if len(header) != 3:
            raise GitScanError(f"object {oid[:12]} is not available in this clone")
        size = int(header[2])
        body = self._proc.stdout.read(size)
        self._proc.stdout.read(1)
        if len(body) != size:
            raise GitScanError(f"object {oid[:12]} could not be read")
        return header[1].decode("ascii"), body


class Identity(NamedTuple):
    role: str       # author | committer | tagger
    name: str
    email: str


def parse_metadata(raw: bytes) -> tuple[list[Identity], str]:
    """commit／tag 原始物件的身分列與訊息。"""
    header, _, message = raw.partition(b"\n\n")
    identities = []
    for line in header.split(b"\n"):
        role, _, value = line.partition(b" ")
        if role in {b"author", b"committer", b"tagger"}:
            text = value.decode("utf-8", "replace")
            identities.append(Identity(
                role.decode("ascii"),
                text[:text.rfind("<")].strip(),
                text[text.rfind("<") + 1:text.rfind(">")],
            ))
    return identities, message.decode("utf-8", "replace")


class FileVersion(NamedTuple):
    path: str
    blob: str | None            # None：這個 commit 刪除了該檔
    previous: tuple[str, ...]   # 各 parent 在同一路徑上的 blob


def _nul_tokens(stream: IO[bytes]) -> Iterator[bytes]:
    rest = b""
    while chunk := stream.read(1 << 16):
        *tokens, rest = (rest + chunk).split(b"\0")
        yield from tokens


def iter_file_versions(
    root: Path, commits: Iterable[str]
) -> Iterator[tuple[str, list[FileVersion]]]:
    """逐 commit 列出內容有變的檔案版本。

    ``-c``：merge commit 只列出與所有 parent 都不同的檔案，所以把 main 併進分支不會
    把 main 的內容算成這個分支新增的。``-z`` 讓任意檔名都不需要解引號。
    """
    with tempfile.TemporaryFile() as listing:
        listing.write("".join(f"{commit}\n" for commit in commits).encode("ascii"))
        listing.seek(0)
        proc = subprocess.Popen(
            git_argv(
                root, "diff-tree", "--stdin", "--root", "-r", "-c", "--raw", "-z",
                "--no-renames", "--no-abbrev",
            ),
            stdin=listing, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        commit, files = "", []
        try:
            tokens = _nul_tokens(proc.stdout)
            for token in tokens:
                if not token.startswith(b":"):
                    if files:
                        yield commit, files
                    commit, files = token.decode("ascii").strip(), []
                    continue
                parents = len(token) - len(token.lstrip(b":"))
                fields = token[parents:].split(b" ")
                modes, blobs = fields[:parents + 1], fields[parents + 1:2 * parents + 2]
                path = next(tokens).decode("utf-8", "surrogateescape")
                present = [
                    None if mode in {b"000000", _GITLINK} else blob.decode("ascii")
                    for mode, blob in zip(modes, blobs)
                ]
                files.append(FileVersion(
                    path, present[-1], tuple(blob for blob in present[:-1] if blob),
                ))
            if files:
                yield commit, files
        finally:
            proc.stdout.close()
            returncode = proc.wait()
        if returncode != 0:
            raise GitScanError("git diff-tree failed")


@dataclass(frozen=True)
class FileFinding:
    commit: str
    path: str
    blob: str
    line: int
    detector: str


class FileHistoryScan:
    """在一段歷史中找出每個 commit 新帶入的命中行。

    掃描單位是完整 blob 而不是 patch：編碼判定、行號與偵測器因此和工作樹掃描完全相同，
    也不受 ``.gitattributes`` 或使用者的 diff 設定影響。
    """

    def __init__(self, objects: ObjectReader, scanner: SecretScanner):
        self._objects = objects
        self._scanner = scanner
        self._hits: dict[str, list[Hit]] = {}
        self.undecodable: set[str] = set()

    def _blob_hits(self, blob: str) -> list[Hit]:
        if blob not in self._hits:
            hits = self._scanner.scan_bytes(self._objects.read(blob)[1])
            if hits is None:
                self.undecodable.add(blob)
            self._hits[blob] = hits or []
        return self._hits[blob]

    def run(
        self, history: Iterable[tuple[str, list[FileVersion]]]
    ) -> Iterator[FileFinding]:
        # 出現在 parent 端的命中行，若不是這段歷史之前就有，就是已在帶入它的 commit
        # 回報過；之後搬移或還原同一行不算新的曝光。
        known: set[str] = set()
        for commit, files in history:
            scanned = [f for f in files if not self._scanner.skips(f.path)]
            for version in scanned:
                for blob in version.previous:
                    known.update(hit.text.strip() for hit in self._blob_hits(blob))
            for version in scanned:
                if version.blob is None:
                    continue
                for hit in self._blob_hits(version.blob):
                    if hit.text.strip() not in known:
                        yield FileFinding(
                            commit, version.path, version.blob, hit.line, hit.detector
                        )


def printable(text: str) -> str:
    """檔名可含換行或非 UTF-8 位元組；轉義後才能安全放進報告。"""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)
