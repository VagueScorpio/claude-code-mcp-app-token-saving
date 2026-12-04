"""Cross-platform path normalization, LF-normalized SHA-256 hashing, and staleness checks."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def resolve_project_path(path_str: str, project_root: Path) -> Path:
    """Resolve a relative or absolute path and enforce confinement within project_root."""
    raw = path_str.strip()
    if not raw:
        raise ValueError("File path must not be empty.")

    root_resolved = project_root.resolve()
    if os.name != "nt" and (_WIN_DRIVE_RE.match(raw) or raw.startswith("\\\\")):
        raise ValueError(f"Path '{path_str}' is outside project root '{root_resolved}'.")

    candidate = Path(raw)
    if candidate.is_absolute() or candidate.anchor:
        resolved = candidate.resolve()
    else:
        posix_parts = [p for p in PurePosixPath(raw.replace("\\", "/")).parts if p not in ("", ".")]
        resolved = (root_resolved / Path(*posix_parts)).resolve() if posix_parts else root_resolved

    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path '{path_str}' resolves outside project root '{root_resolved}'.")
    return resolved


def normalize_rel_path(path_str: str, project_root: Path) -> str:
    """Normalize a file path to a POSIX relative path (forward slashes) confined under project_root."""
    root_resolved = project_root.resolve()
    resolved = resolve_project_path(path_str, root_resolved)
    rel = resolved.relative_to(root_resolved)
    if rel == Path("."):
        raise ValueError(f"Path '{path_str}' must reference a file inside project root.")
    return rel.as_posix()


def compute_bytes_sha256(data: bytes) -> str:
    """Compute SHA-256 with CRLF/CR -> LF normalization for valid UTF-8 text.

    This guarantees identical hashes across Windows (CRLF) and Linux (LF)
    checkouts of the same source file, while hashing binary files verbatim.
    """
    if b"\x00" not in data[:8192]:
        try:
            text = data.decode("utf-8")
            normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
            return hashlib.sha256(normalized).hexdigest()
        except UnicodeDecodeError:
            pass
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(file_path: Path) -> str | None:
    """Return normalized SHA-256 hex digest for a file, or None if missing/unreadable."""
    try:
        if not file_path.is_file():
            return None
        return compute_bytes_sha256(file_path.read_bytes())
    except OSError:
        return None


@dataclass(frozen=True)
class FileRefStatus:
    path: str
    status: str  # "fresh" | "stale" | "missing" | "unhashed"


def build_file_refs(paths: list[str] | None, project_root: Path) -> list[dict[str, str | None]]:
    """Convert user-provided file paths into normalized [{path, sha256}] records."""
    if not paths:
        return []
    seen: set[str] = set()
    refs: list[dict[str, str | None]] = []
    for raw in paths:
        if not raw or not raw.strip():
            continue
        try:
            norm = normalize_rel_path(raw, project_root)
            resolved = resolve_project_path(norm, project_root)
        except ValueError:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        refs.append({"path": norm, "sha256": compute_file_sha256(resolved)})
    return refs


def check_file_refs_staleness(
    file_refs: list[dict[str, Any]] | None,
    project_root: Path,
) -> list[FileRefStatus]:
    """Compare stored file_refs hashes against current files on disk."""
    if not file_refs:
        return []
    statuses: list[FileRefStatus] = []
    for ref in file_refs:
        path = str(ref.get("path", "")).strip()
        if not path:
            continue
        stored = ref.get("sha256")
        try:
            resolved = resolve_project_path(path, project_root)
        except ValueError:
            continue
        current = compute_file_sha256(resolved)
        if current is None:
            status = "missing"
        elif not stored:
            status = "unhashed"
        elif current != stored:
            status = "stale"
        else:
            status = "fresh"
        statuses.append(
            FileRefStatus(
                path=path,
                status=status,
            )
        )
    return statuses


def format_staleness_flags(statuses: list[FileRefStatus]) -> list[str]:
    """Format compact staleness tags for memory_recall and SessionStart."""
    flags: list[str] = []
    for s in statuses:
        if s.status == "stale":
            flags.append(f"[STALE: {s.path} modified]")
        elif s.status == "missing":
            flags.append(f"[MISSING: {s.path}]")
    return flags
