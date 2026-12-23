"""R-21 與公開前稽核共用的掃描核心：同一組偵測器、同一套路徑豁免。"""
from __future__ import annotations

import codecs
import contextlib
import re
import subprocess
import tempfile
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import IO, Iterable, Iterator, NamedTuple

from policy_check.rules._git import GitScanError, git_call, git_output
from policy_check.rules._secret_scan_config import resolve_markers

# 結構偵測器（恆開，寫死在 code）：個人絕對路徑、私鑰。
# IGNORECASE：大寫 username 與大寫根目錄也須命中。
_STRUCTURAL = re.compile(r"/home/[a-z_][a-z0-9_-]*/", re.IGNORECASE)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
# 只有兩側都是 ASCII 英數字才算在同一個字裡：中文字也是 \w，用 \b 會漏掉緊貼中文的 token，
# 以及緊貼英數字的中文 marker。
_START = r"(?:(?<![A-Za-z0-9_])|(?![A-Za-z0-9_]))"
_END = r"(?:(?![A-Za-z0-9_])|(?<![A-Za-z0-9_]))"
_AWS_ACCESS_KEY = re.compile(rf"{_START}(?:AKIA|ASIA|A3T|AIDA|AGPA)[A-Z0-9]{{16}}{_END}")
_GITHUB_TOKEN = re.compile(
    rf"{_START}(?:gh[pousr]_[A-Za-z0-9_]{{20,}}|github_pat_[A-Za-z0-9_]{{20,}}){_END}"
)
_SIGN_OFF = re.compile(r"\s*[A-Za-z][A-Za-z-]*-by:\s", re.IGNORECASE)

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

_ABSENT = b"000000"
_GITLINK = b"160000"


def _build_marker_res(tokens: set[str]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """由 config-driven 的 marker tokens 組成不分大小寫的 (內容, 身分) regex。"""
    if not tokens:
        never = re.compile(r"(?!)")
        return never, never
    alt = "|".join(re.escape(t) for t in sorted(tokens))
    word = rf"{_START}(?:{alt}){_END}"
    # 帳號常以底線接上公司代號（``user_company``），而底線是 \w，字界擋不出來。
    joined = rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])"
    return re.compile(word, re.IGNORECASE), re.compile(f"{word}|{joined}", re.IGNORECASE)


def _decode(data: bytes) -> tuple[str, bool]:
    """(文字, 是否為 binary)。內建偵測器只認 ASCII，所以 Big5 等舊編碼仍比對得到。"""
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return data.decode("utf-16", "replace"), False
        return data.decode("utf-8", "replace"), b"\0" in data


def _is_exempt(rel: str, allow: list[str]) -> bool:
    for pat in (*_SELF_EXEMPT, *allow):
        if fnmatch(rel, pat):
            return True
        base = pat[:-2] if pat.endswith("/**") else pat
        if rel == base or rel.startswith(base.rstrip("/") + "/"):
            return True
    return False


class Hit(NamedTuple):
    line: int       # 0 表示命中的是檔名
    detector: str
    text: str       # 只供比對「是不是新內容」，任何輸出都不得帶出


class SecretScanner:
    """一份 repo config 對應的偵測器與路徑規則。"""

    def __init__(self, config: dict):
        section = (config or {}).get("secret_scan") or {}
        self._allow = section.get("allow") or []
        self._marker_re, self._identity_re = _build_marker_res(resolve_markers(config or {}))

    def exempts(self, rel: str) -> bool:
        return _is_exempt(rel, self._allow)

    def skips(self, rel: str) -> bool:
        path = PurePosixPath(rel)
        return (
            any(part in _SKIP_DIRS for part in path.parts)
            or path.suffix.lower() in _BINARY_EXT
            or self.exempts(rel)
        )

    def scan_lines(
        self, lines: Iterable[str], marker_re: re.Pattern[str] | None = None
    ) -> Iterator[Hit]:
        marker_re = marker_re or self._marker_re
        for number, line in enumerate(lines, 1):
            if _STRUCTURAL.search(line) or _PRIVATE_KEY.search(line):
                yield Hit(number, "structural", line)
            if _AWS_ACCESS_KEY.search(line) or _GITHUB_TOKEN.search(line):
                yield Hit(number, "credential", line)
            if marker_re.search(line):
                yield Hit(number, "marker", line)

    def scan_text(self, text: str) -> list[Hit]:
        return list(self.scan_lines(text.splitlines()))

    def scan_bytes(self, data: bytes, *, read_binary: bool = False) -> list[Hit] | None:
        """檔案內容的命中；沒有讀取的 binary 回 None，不得當成沒有命中。"""
        text, binary = _decode(data)
        if binary and not read_binary:
            return None
        # 沒有 BOM 的 UTF-16 在 ASCII 字元之間夾著 NUL。
        return self.scan_text(text) or (
            self.scan_text(text.replace("\0", "")) if "\0" in text else []
        )

    def scan_name(self, path: str) -> list[Hit]:
        """檔名的命中；text 只留命中的那一段，整個目錄搬移才不會變成新的名稱。"""
        hits = [Hit(0, "structural", found.group()) for found in _STRUCTURAL.finditer(path)]
        for part in path.split("/"):
            hits += [hit._replace(line=0) for hit in self.scan_text(part)]
        return hits

    def scan_metadata(self, raw: bytes) -> list[tuple[str, str]]:
        """commit／tag 原始物件的命中：(可輸出的位置, detector)。"""
        people, message = parse_metadata(raw)
        roles = [p.role for p in people if self._identity_re.search(f"{p.name} {p.email}")]
        found = [("+".join(roles), "identity")] if roles else []
        # 訊息裡的 Signed-off-by／Co-authored-by 也是身分；其他行的 marker 是一般內容。
        lines = message.splitlines()
        for hit in self.scan_lines(lines, self._identity_re):
            signed = hit.detector == "marker" and _SIGN_OFF.match(lines[hit.line - 1])
            found.append((f"message:{hit.line}", "identity" if signed else hit.detector))
        for tag in _merged_tags(raw):
            found += [(f"mergetag {place}", detector) for place, detector in self.scan_metadata(tag)]
        return found

    def redact(self, name: str) -> str:
        """可放進報告的檔名或 ref 名：名稱本身就可能是命中內容。"""
        for pattern in (_STRUCTURAL, _PRIVATE_KEY, _AWS_ACCESS_KEY, _GITHUB_TOKEN,
                        self._identity_re):
            name = pattern.sub("***", name)
        # 檔名可含換行或非 UTF-8 位元組。
        return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in name)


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
            **git_call(root, "cat-file", "--batch"),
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


def _merged_tags(raw: bytes) -> Iterator[bytes]:
    """合併簽章 tag 時，git 把整個 tag 物件以續行（行首多一個空白）嵌進 merge commit。"""
    for field in re.split(rb"\n(?! )", raw.partition(b"\n\n")[0]):
        if field.startswith(b"mergetag "):
            yield field.removeprefix(b"mergetag ").replace(b"\n ", b"\n")


class FileVersion(NamedTuple):
    path: str
    blob: str | None            # None：這個 commit 刪除了該檔，或它是 submodule
    previous: tuple[str, ...]   # 各 parent 在同一路徑上的 blob
    added: bool                 # 沒有任何 parent 有這個路徑
    merged: bool                # 來自 merge commit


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

    ``root`` 是 monorepo 的子目錄時，只列出該目錄下的檔案，路徑相對於它，與
    ``git ls-files`` 一致。``--relative`` 對 merge commit 無效，所以自行去掉前綴。
    """
    prefix = git_output(root, "rev-parse", "--show-prefix").removesuffix(b"\n")
    with tempfile.TemporaryFile() as listing:
        listing.write("".join(f"{commit}\n" for commit in commits).encode("ascii"))
        listing.seek(0)
        proc = subprocess.Popen(
            **git_call(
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
                path = next(tokens)
                if not path.startswith(prefix):
                    continue
                present = [
                    None if mode in {_ABSENT, _GITLINK} else blob.decode("ascii")
                    for mode, blob in zip(modes, blobs)
                ]
                files.append(FileVersion(
                    path=path.removeprefix(prefix).decode("utf-8", "surrogateescape"),
                    blob=present[-1],
                    previous=tuple(blob for blob in present[:-1] if blob),
                    added=modes[-1] != _ABSENT and set(modes[:-1]) == {_ABSENT},
                    merged=parents > 1,
                ))
            if files:
                yield commit, files
        finally:
            proc.stdout.close()
            returncode = proc.wait()
        if returncode != 0:
            raise GitScanError("git diff-tree failed")


def iter_index_versions(root: Path) -> Iterator[tuple[str, str]]:
    """index 內容與工作樹不同的檔案（含只在工作樹刪除的）：(路徑, index 的 blob)。"""
    raw = git_output(
        root, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--relative"
    ).split(b"\0")
    for entry, path in zip(raw[::2], raw[1::2]):
        mode, _worktree_mode, blob, *_rest = entry.removeprefix(b":").split(b" ")
        if mode not in {_ABSENT, _GITLINK}:
            yield path.decode("utf-8", "surrogateescape"), blob.decode("ascii")


class FileFinding(NamedTuple):
    commit: str
    place: str      # 已遮蔽，可直接輸出
    detector: str


class FileHistoryScan:
    """在一段歷史中找出每個 commit 新帶入的命中行與檔名。

    掃描單位是完整 blob 而不是 patch：編碼判定、行號與偵測器因此和工作樹掃描完全相同，
    也不受 ``.gitattributes`` 或使用者的 diff 設定影響。

    ``every_file``：binary、``.venv``、``node_modules`` 也讀，只跳過 allow list。
    """

    def __init__(
        self, root: Path, objects: ObjectReader, scanner: SecretScanner,
        *, every_file: bool = False,
    ):
        self._root = root
        self._objects = objects
        self._scanner = scanner
        self._every_file = every_file
        self._cache: dict[str, list[Hit]] = {}
        # 出現在 parent 端的命中，若不是這段歷史之前就有，就是已在帶入它的 commit
        # 回報過；之後搬移或還原同一行不算新的曝光。
        self._known: set[tuple[bool, str]] = set()
        self.unread: set[str] = set()       # 沒有讀取的 binary blob

    def _content_hits(self, path: str, blob: str) -> list[Hit]:
        if not self._every_file and self._scanner.skips(path):
            return []
        if blob not in self._cache:
            hits = self._scanner.scan_bytes(
                self._objects.read(blob)[1], read_binary=self._every_file
            )
            if hits is None:
                self.unread.add(blob)
            self._cache[blob] = hits or []
        return self._cache[blob]

    @staticmethod
    def _key(hit: Hit) -> tuple[bool, str]:
        return hit.line == 0, hit.text.strip()

    def _learn(self, files: list[FileVersion]) -> None:
        for version in files:
            if self._scanner.exempts(version.path):
                continue
            if not version.added:
                self._known.update(map(self._key, self._scanner.scan_name(version.path)))
            for blob in version.previous:
                self._known.update(map(self._key, self._content_hits(version.path, blob)))

    def _new_hits(self, files: list[FileVersion]) -> list[tuple[str, Hit]]:
        found = []
        for version in files:
            if self._scanner.exempts(version.path):
                continue
            hits = self._scanner.scan_name(version.path) if version.added else []
            if version.blob is not None:
                hits = hits + self._content_hits(version.path, version.blob)
            found += [(version.path, hit) for hit in hits if self._key(hit) not in self._known]
        return found

    def _learn_other_paths(self, commit: str) -> None:
        """分支改過檔名時，merge 從另一個 parent 帶入的行在該 parent 是別的路徑。"""
        first, *others = git_output(self._root, "rev-parse", f"{commit}^@").decode().split()
        pairs = [
            pair for other in others for pair in (f"{first} {other}", f"{other} {first}")
        ]
        for _commit, files in iter_file_versions(self._root, pairs):
            self._learn(files)

    def run(
        self, history: Iterable[tuple[str, list[FileVersion]]]
    ) -> Iterator[FileFinding]:
        for commit, files in history:
            self._learn(files)
            found = self._new_hits(files)
            if found and files[0].merged:
                self._learn_other_paths(commit)
                found = self._new_hits(files)
            yield from dict.fromkeys(
                FileFinding(commit, self._place(path, hit), hit.detector) for path, hit in found
            )

    def _place(self, path: str, hit: Hit) -> str:
        name = self._scanner.redact(path)
        return f"{name}:{hit.line}" if hit.line else f"file name {name}"
