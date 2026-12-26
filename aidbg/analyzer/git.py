"""Asks Git who changed the failing line last."""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_git(root: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    # A repository can define programs that Git starts. These settings switch them off.
    return subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args], cwd=root, input=stdin, capture_output=True, text=True, errors="replace", timeout=10)


def line_history(root: Path, relative: str, line: int, limit: int = 3) -> list[dict]:
    """The last commits that touched this line, newest first."""
    try:
        blame = run_git(root, "blame", "--porcelain", "-L", f"{line},{line}", "--", relative)
        if blame.returncode:
            return []
        first = blame.stdout.split(maxsplit=1)[0]
        result = []
        if set(first) == {"0"}:
            result.append({"commit": "uncommitted", "subject": "your current changes", "author": "", "when": "not committed yet"})
        log = run_git(root, "log", f"-n{limit}", "--no-patch", "--format=%h%x1f%s%x1f%an%x1f%as", f"-L{line},{line}:{relative}")
        for row in log.stdout.splitlines():
            parts = row.split("\x1f")
            if len(parts) == 4:
                result.append(dict(zip(("commit", "subject", "author", "when"), parts)))
        return result
    except (OSError, subprocess.SubprocessError, IndexError):
        return []


def patch_applies(root: Path, patch: str) -> bool:
    try:
        return run_git(root, "apply", "--check", "-", stdin=patch).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
