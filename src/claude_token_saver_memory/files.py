"""Cross-platform path normalization, LF-normalized SHA-256 hashing, and staleness checks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any


def normalize_rel_path(path_str: str, project_root: Path) -> str:
    """Normalize a file path to a POSIX relative path (forward slashes) under project_root."""
    cleaned = path_str.strip().replace("\\", "/")
    candidate = Path(path_str)
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(project_root.resolve())
            return rel.as_posix()
        except ValueError:
            return PurePosixPath(cleaned).as_posix()

    # Handle Windows-style relative paths cleanly on both Windows and Linux.
    posix = PurePosixPath(cleaned)
    parts = [p for p in posix.parts if p not in ("", ".")]
    return "/".join(parts)


def resolve_project_path(path_str: str, project_root: Path) -> Path:
    """Resolve a stored POSIX relative path (or absolute path) against project_root."""
    p = Path(path_str)
    if p.is_absolute():
        return p
    return project_root / Path(*PurePosixPath(path_str.replace("\\", "/")).parts)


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
    stored_sha256: str | None
    current_sha256: str | None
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
        norm = normalize_rel_path(raw, project_root)
        if norm in seen:
            continue
        seen.add(norm)
        resolved = resolve_project_path(norm, project_root)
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
        resolved = resolve_project_path(path, project_root)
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
                stored_sha256=stored,
                current_sha256=current,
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
