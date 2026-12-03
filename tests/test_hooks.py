"""Tests for SessionStart, PreCompact hooks, and cross-platform settings installer."""

from __future__ import annotations

import json
from pathlib import Path

from claude_token_saver_memory.hooks.installer import (
    CLAUDE_MD_START,
    install_hooks,
    uninstall_hooks,
)
from claude_token_saver_memory.hooks.pre_compact import handle_pre_compact
from claude_token_saver_memory.hooks.session_start import handle_session_start
from claude_token_saver_memory.tokens import estimate_tokens


def test_session_start_empty_on_fresh_repo(temp_config, sample_repo: Path) -> None:
    out = handle_session_start({"cwd": str(sample_repo)}, config=temp_config)
    assert out == {}


def test_pre_compact_flushes_transcript_and_session_start_bootstraps(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    events = [
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Edit",
                        "input": {"file_path": str(sample_repo / "src" / "auth.py")},
                    },
                    {
                        "type": "tool_use",
                        "name": "TodoWrite",
                        "input": {
                            "todos": [
                                {"content": "Fix token parsing", "status": "completed"},
                                {"content": "Add refresh rotation tests", "status": "in_progress"},
                            ]
                        },
                    },
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "is_error": True,
                        "content": "AssertionError: refresh token missing exp claim",
                    }
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "content": "Root cause was missing exp claim in refresh payload. Next step is updating tests.",
            }
        },
    ]
    transcript.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    pc = handle_pre_compact(
        {
            "cwd": str(sample_repo),
            "transcript_path": str(transcript),
            "trigger": "auto",
        },
        config=temp_config,
    )
    assert pc["status"] == "created"
    assert pc["files_hashed"] == 1

    # Now mutate src/auth.py so SessionStart reports a stale warning.
    auth = sample_repo / "src" / "auth.py"
    auth.write_text(auth.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

    ss = handle_session_start({"cwd": str(sample_repo)}, config=temp_config)
    ctx = ss["hookSpecificOutput"]["additionalContext"]
    assert "<session-bootstrap" in ctx
    assert "Add refresh rotation tests" in ctx
    assert "[STALE: src/auth.py modified]" in ctx
    assert estimate_tokens(ctx) <= 300


def test_installer_is_idempotent_preserves_existing_hooks_and_uninstalls(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    claude_md_path = tmp_path / "CLAUDE.md"

    settings_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "SessionStart": [
                        {"matcher": "", "hooks": [{"type": "command", "command": "echo existing"}]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    claude_md_path.write_text("# My Global Rules\n", encoding="utf-8")

    # Install twice -> should not duplicate entries.
    res1 = install_hooks(
        settings_path=settings_path,
        update_claude_md=True,
        claude_md_path=claude_md_path,
    )
    assert res1["backup_path"] is not None
    install_hooks(
        settings_path=settings_path,
        update_claude_md=True,
        claude_md_path=claude_md_path,
    )

    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert len(data["hooks"]["SessionStart"]) == 2  # existing + ours
    assert len(data["hooks"]["PreCompact"]) == 1

    md = claude_md_path.read_text(encoding="utf-8")
    assert md.count(CLAUDE_MD_START) == 1

    removed = uninstall_hooks(settings_path=settings_path)
    assert removed["removed"] == 2
    data_after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(data_after["hooks"]["SessionStart"]) == 1
    assert len(data_after["hooks"]["PreCompact"]) == 0


def test_cli_doctor_and_status_smoke(monkeypatch, tmp_path: Path, sample_repo: Path, capsys) -> None:
    from claude_token_saver_memory.cli import main

    monkeypatch.setenv("CLAUDE_MEMORY_DIR", str(tmp_path / "mem"))
    assert main(["doctor"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["sqlite_fts5"] is True
    assert doc_out["tree_sitter_python"] is True

    assert main(["status", "--cwd", str(sample_repo)]) == 0
    stat_out = json.loads(capsys.readouterr().out)
    assert stat_out["db_exists"] is False
