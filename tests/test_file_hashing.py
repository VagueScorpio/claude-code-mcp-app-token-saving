"""Tests for cross-platform path normalization, CRLF/LF SHA-256 parity, and staleness."""

from __future__ import annotations

from pathlib import Path

from claude_token_saver_memory.files import (
    build_file_refs,
    check_file_refs_staleness,
    compute_bytes_sha256,
    format_staleness_flags,
    normalize_rel_path,
)


def test_crlf_and_lf_text_produce_identical_sha256() -> None:
    lf_bytes = b"def greet():\n    return 'hello'\n"
    crlf_bytes = b"def greet():\r\n    return 'hello'\r\n"
    assert compute_bytes_sha256(lf_bytes) == compute_bytes_sha256(crlf_bytes)


def test_binary_files_hash_verbatim() -> None:
    a = b"\x00\x01\r\n\x02"
    b = b"\x00\x01\n\x02"
    assert compute_bytes_sha256(a) != compute_bytes_sha256(b)


def test_windows_style_paths_normalize_to_posix(tmp_path: Path) -> None:
    assert normalize_rel_path(r"src\auth\login.py", tmp_path) == "src/auth/login.py"
    assert normalize_rel_path(r".\src\auth\login.py", tmp_path) == "src/auth/login.py"


def test_file_staleness_detects_fresh_stale_and_missing(sample_repo: Path) -> None:
    refs = build_file_refs([r"src\auth.py"], sample_repo)
    assert len(refs) == 1
    assert refs[0]["path"] == "src/auth.py"
    assert refs[0]["sha256"] is not None

    statuses = check_file_refs_staleness(refs, sample_repo)
    assert statuses[0].status == "fresh"
    assert format_staleness_flags(statuses) == []

    # Modify file -> stale
    auth_file = sample_repo / "src" / "auth.py"
    auth_file.write_text(auth_file.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    stale_statuses = check_file_refs_staleness(refs, sample_repo)
    assert stale_statuses[0].status == "stale"
    assert format_staleness_flags(stale_statuses) == ["[STALE: src/auth.py modified]"]

    # Delete file -> missing
    auth_file.unlink()
    missing_statuses = check_file_refs_staleness(refs, sample_repo)
    assert missing_statuses[0].status == "missing"
    assert format_staleness_flags(missing_statuses) == ["[MISSING: src/auth.py]"]
