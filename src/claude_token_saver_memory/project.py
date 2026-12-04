"""Git repository & branch detection for cross-platform project partitioning."""

from __future__ import annotations

import hashlib
import re
import subprocess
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


def detect_project_context(cwd: str | Path | None = None) -> ProjectContext:
    """Detect Git repository root, stable project hash, and active branch."""
    start = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    if start.is_file():
        start = start.parent
    if not start.exists():
        start = Path.cwd().resolve()

    top = _run_git(["rev-parse", "--show-toplevel"], start)
    if top:
        root = Path(top).resolve()
        remote = _run_git(["config", "--get", "remote.origin.url"], root)
        if remote:
            identity = f"remote:{_normalize_remote_url(remote)}"
        else:
            identity = f"path:{root.as_posix().lower()}"

        branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root)
        if not branch or branch == "HEAD":
            sha = _run_git(["rev-parse", "--short", "HEAD"], root)
            branch = f"detached-{sha}" if sha else "default"

        project_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        return ProjectContext(
            root=root,
            project_hash=project_hash,
            branch=branch,
        )

    identity = f"dir:{start.as_posix().lower()}"
    project_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return ProjectContext(
        root=start,
        project_hash=project_hash,
        branch="default",
    )
