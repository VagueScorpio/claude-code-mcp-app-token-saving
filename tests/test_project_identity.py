"""Project hashes: folders that differ only by letter case (audit finding F-021)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from claude_token_saver_memory.project import _hash_identity, detect_project_context

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="needs a case-sensitive filesystem"
)


def _legacy_hash(folder: Path) -> str:
    """The hash v0.2.3 and older used for a folder outside git."""
    return _hash_identity(f"dir:{folder.resolve().as_posix().lower()}")


def _hash(folder: Path, memory_dir: Path) -> str:
    return detect_project_context(folder, memory_dir=memory_dir).project_hash


@pytest.fixture()
def memory_dir(tmp_path: Path) -> Path:
    path = tmp_path / "mem"
    path.mkdir()
    return path


def test_lowercase_path_keeps_its_old_hash(tmp_path: Path, memory_dir: Path) -> None:
    folder = tmp_path / "app"
    folder.mkdir()
    if sys.platform.startswith("linux") and folder.as_posix() != folder.as_posix().lower():
        pytest.skip("temp folder has uppercase letters")
    assert _hash(folder, memory_dir) == _legacy_hash(folder)


@pytest.mark.skipif(sys.platform not in {"win32", "darwin"}, reason="case-insensitive systems")
def test_windows_and_macos_hash_ignores_case(tmp_path: Path, memory_dir: Path) -> None:
    folder = tmp_path / "App"
    folder.mkdir()
    assert _hash(folder, memory_dir) == _legacy_hash(folder)


@linux_only
def test_linux_folders_differing_by_case_get_separate_databases(
    tmp_path: Path, memory_dir: Path
) -> None:
    upper, lower = tmp_path / "App", tmp_path / "app"
    upper.mkdir()
    lower.mkdir()
    assert _hash(upper, memory_dir) != _hash(lower, memory_dir)
    # Still separate once the lowercase folder has created its database.
    (memory_dir / f"{_hash(lower, memory_dir)}.db").touch()
    assert _hash(upper, memory_dir) != _hash(lower, memory_dir)


@linux_only
def test_linux_existing_legacy_database_is_still_used(tmp_path: Path, memory_dir: Path) -> None:
    folder = tmp_path / "App"
    folder.mkdir()
    fresh = _hash(folder, memory_dir)
    assert fresh != _legacy_hash(folder)
    (memory_dir / f"{_legacy_hash(folder)}.db").touch()
    assert _hash(folder, memory_dir) == _legacy_hash(folder)
    # A database under the new hash wins.
    (memory_dir / f"{fresh}.db").touch()
    assert _hash(folder, memory_dir) == fresh
