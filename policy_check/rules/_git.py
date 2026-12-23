"""引擎讀取受檢 repo 的 git 呼叫：只讀 `root` 所屬的 repo，路徑原樣取回。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

# git 在 hook 裡會匯出這些變數，它們的優先序高於 `-C <root>`。
_REPO_VARS = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_SHALLOW_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
})


class GitScanError(Exception):
    """git 無法提供所需的內容；呼叫端必須回報未評估，不得當成沒有命中。"""


def _env(root: Path) -> dict[str, str]:
    """不受呼叫者所在 repo 影響的環境。

    `root` 找得到自己的 repo 時只沿用屬於它的 index：`git commit <path>` 的 hook 裡，
    即將 commit 的內容在 git 目錄下的暫存 index，不在預設的 index。
    """
    # 本機的 grafts 會改寫 parent，讓 commit 從歷史中消失。
    env = {**os.environ, "GIT_GRAFT_FILE": os.devnull}
    if not _REPO_VARS & env.keys():
        return env
    own = {name: value for name, value in env.items() if name not in _REPO_VARS}
    found = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir", "--show-cdup"],
        env=own, capture_output=True, check=False,
    )
    if found.returncode != 0:
        # 沒有 .git 可循的工作樹（git --git-dir=X --work-tree=Y）只能靠呼叫者指定。
        return env if "GIT_WORK_TREE" in env else own
    if index := env.get("GIT_INDEX_FILE"):
        git_dir, cdup = os.fsdecode(found.stdout).split("\n")[:2]
        path = Path(root, cdup, index)
        foreign = path.parent.resolve() != Path(git_dir).resolve() and (
            path.parent / "HEAD"
        ).is_file()
        if path.is_file() and not foreign:
            own["GIT_INDEX_FILE"] = str(path)
    return own


def git_call(root: Path, *args: str) -> dict:
    """`subprocess.run(**git_call(root, ...))` 所需的 args 與 env。"""
    # refs/replace 會讓 git 回報被替換過的物件，而 push 出去的是原始物件。
    return {
        "args": ["git", "--no-replace-objects", "-C", str(root), *args], "env": _env(root),
    }


def git_output(root: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(**git_call(root, *args), capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GitScanError(f"git {args[0]} failed") from exc
    return result.stdout


def git_paths(root: Path, command: str, *args: str) -> list[str]:
    """git 子命令列出的路徑。`-z` 讓任意檔名都不會被加引號，非 UTF-8 位元組也能還原。"""
    out = git_output(root, command, "-z", *args)
    return [path.decode("utf-8", "surrogateescape") for path in out.split(b"\0") if path]


def untracked_files(root: Path) -> list[str]:
    return git_paths(root, "ls-files", "--others", "--exclude-standard")
