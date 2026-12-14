"""Git repository & branch detection for cross-platform project partitioning."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ProjectContext:
    root: Path
    project_hash: str
    branch: str


def _run_git(args: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,  # never share the MCP server's stdin pipe with git
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            out = proc.stdout.strip()
            return out or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def changed_files_since(root: Path, since: float) -> list[str]:
    """Uncommitted and new (not ignored) files modified at or after `since`, oldest first.

    Paths are relative to `root`, which must be the repository root. Empty outside a repository.
    """
    listed = [
        _run_git(["diff", "--name-only", "-z", "HEAD"], root),
        _run_git(["ls-files", "--others", "--exclude-standard", "-z"], root),
    ]
    found: list[tuple[float, str]] = []
    for name in {n for out in listed if out for n in out.split("\0") if n}:
        try:
            mtime = (root / name).stat().st_mtime
        except OSError:  # deleted
            continue
        if mtime >= since:
            found.append((mtime, name))
    return [name for _, name in sorted(found)]


_SCP_REMOTE_RE = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$")
_WIN_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")


def _normalize_remote_url(url: str) -> str:
    """Normalize git remote URLs (https/ssh, userinfo, port, .git suffix, case) across OSes."""
    u = url.strip().rstrip("/")
    if not u:
        return ""
    if u.lower().endswith(".git"):
        u = u[:-4].rstrip("/")

    if "://" in u:
        parts = urlsplit(u)
        host = (parts.hostname or "").lower()
        path = parts.path.lstrip("/")
        if host:
            return f"{host}/{path}".rstrip("/").lower()

    scp_match = _SCP_REMOTE_RE.match(u)
    if scp_match and not _WIN_PATH_RE.match(u):
        host, path = scp_match.group(1), scp_match.group(2).lstrip("/")
        return f"{host}/{path}".rstrip("/").lower()

    return u.lower()


def _hash_identity(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def _project_hash(root: Path, prefix: str, memory_dir: Path | None) -> str:
    """Hash `<prefix><root path>`, telling apart folders that differ only by letter case.

    Up to v0.2.3 the path was always lowercased, so on Linux `~/Work/app` and `~/work/app` shared
    one database. The lowercased (legacy) hash is still used on Windows and macOS, on any
    case-insensitive filesystem, and for a project whose legacy database already exists in
    `memory_dir`. The last case stops applying when the lowercase path is a different, existing
    folder: that folder owns the legacy database.
    """
    path = root.as_posix()
    legacy = _hash_identity(prefix + path.lower())
    if os.name == "nt" or sys.platform == "darwin" or path == path.lower():
        return legacy
    exact = _hash_identity(prefix + path)
    lower_root = Path(path.lower())
    try:
        return legacy if lower_root.samefile(root) else exact
    except OSError:  # no folder at the lowercase path
        pass
    if memory_dir is None or (memory_dir / f"{exact}.db").exists():
        return exact
    return legacy if (memory_dir / f"{legacy}.db").exists() else exact


def detect_project_context(
    cwd: str | Path | None = None, *, memory_dir: Path | None = None
) -> ProjectContext:
    """Detect Git repository root, stable project hash, and active branch.

    Pass `memory_dir` whenever the hash is used to open a database, so databases made by older
    versions are still found (see `_project_hash`).
    """
    if cwd is not None:
        raw_cwd = str(cwd)
        if "\x00" in raw_cwd:
            raise ValueError("cwd must not contain null bytes.")
        start = Path(raw_cwd).expanduser().resolve()
        if not start.exists():
            raise ValueError(f"cwd does not exist: {raw_cwd}")
    else:
        start = Path.cwd().resolve()
    if start.is_file():
        start = start.parent

    top = _run_git(["rev-parse", "--show-toplevel"], start)
    if top:
        root = Path(top).resolve()
        remote = _run_git(["config", "--get", "remote.origin.url"], root)
        share_by_remote = os.environ.get("CLAUDE_MEMORY_SHARE_BY_REMOTE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if remote:
            norm_remote = _normalize_remote_url(remote)
            project_hash = (
                _hash_identity(f"remote:{norm_remote}")
                if share_by_remote
                else _project_hash(root, f"remote:{norm_remote}|path:", memory_dir)
            )
        else:
            project_hash = _project_hash(root, "path:", memory_dir)
        branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root)
        if not branch or branch == "HEAD":
            sha = _run_git(["rev-parse", "--short", "HEAD"], root)
            branch = f"detached-{sha}" if sha else "default"
    else:
        root = start
        project_hash = _project_hash(root, "dir:", memory_dir)
        branch = "default"

    return ProjectContext(root=root, project_hash=project_hash, branch=branch)
