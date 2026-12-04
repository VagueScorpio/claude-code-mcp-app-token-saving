"""Tests for cross-platform path normalization, CRLF/LF SHA-256 parity, and staleness."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_token_saver_memory.files import (
    build_file_refs,
    check_file_refs_staleness,
    compute_bytes_sha256,
    format_staleness_flags,
    normalize_rel_path,
    resolve_project_path,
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


def test_path_traversal_and_external_paths_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    with pytest.raises(ValueError, match="outside project root"):
        resolve_project_path("../secret.txt", repo)

    with pytest.raises(ValueError, match="outside project root"):
        normalize_rel_path(str(secret), repo)

    # Out-of-repo file_refs are skipped without hashing external files
    inside = repo / "ok.py"
    inside.write_text("x = 1\n", encoding="utf-8")
    refs = build_file_refs(["ok.py", "../secret.txt", str(secret)], repo)
    assert [r["path"] for r in refs] == ["ok.py"]


def test_remote_url_normalization_matches_across_https_tokens_ssh_and_ports() -> None:
    from claude_token_saver_memory.project import _normalize_remote_url

    expected = "github.com/vaguescorpio/repo"
    variants = [
        "https://github.com/VagueScorpio/Repo.git",
        "https://VagueScorpio:ghp_secret@github.com/VagueScorpio/Repo.GIT/",
        "git@github.com:VagueScorpio/Repo.git",
        "GIT@GitHub.COM:VagueScorpio/Repo.GIT",
        "ssh://git@github.com:22/VagueScorpio/Repo.git",
    ]
    for url in variants:
        assert _normalize_remote_url(url) == expected
