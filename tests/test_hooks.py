"""Tests for SessionStart, PreCompact hooks, and cross-platform settings installer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess as sp
import sys
from pathlib import Path

import pytest

from claude_token_saver_memory.cli import main
from claude_token_saver_memory.hooks import installer as inst_mod
from claude_token_saver_memory.hooks.installer import (
    CLAUDE_MD_START,
    install_hooks,
    uninstall_hooks,
)
from claude_token_saver_memory.hooks.pre_compact import (
    extract_transcript_delta,
    handle_pre_compact,
)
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
    assert removed["backup_path"] is not None
    data_after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(data_after["hooks"]["SessionStart"]) == 1
    assert "PreCompact" not in data_after["hooks"]  # emptied event list is removed


def test_installer_keeps_user_commands_that_share_an_entry_with_ours(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    shared = {
        "matcher": "",
        "hooks": [
            {"type": "command", "command": "echo user-own-hook"},
            {"type": "command", "command": "claude-token-saver-memory hook session-start"},
        ],
    }
    settings_path.write_text(json.dumps({"hooks": {"SessionStart": [shared]}}), encoding="utf-8")

    install_hooks(settings_path=settings_path)
    entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    commands = [h["command"] for e in entries for h in e["hooks"]]
    assert "echo user-own-hook" in commands
    assert sum("hook session-start" in c for c in commands) == 1

    removed = uninstall_hooks(settings_path=settings_path)
    assert removed["removed"] == 2  # one SessionStart + one PreCompact command
    entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert [h["command"] for e in entries for h in e["hooks"]] == ["echo user-own-hook"]


def test_installer_keeps_the_first_backup_across_runs(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text('{"theme": "original"}', encoding="utf-8")
    install_hooks(settings_path=settings_path)
    install_hooks(settings_path=settings_path)
    uninstall_hooks(settings_path=settings_path)
    orig = tmp_path / "settings.json.bak.orig"
    assert json.loads(orig.read_text(encoding="utf-8")) == {"theme": "original"}


def test_uninstall_with_claude_md_removes_only_our_block(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    md_path = tmp_path / "CLAUDE.md"
    md_path.write_text("# Mine\n\nKEEP ME\n", encoding="utf-8")
    install_hooks(settings_path=settings_path, update_claude_md=True, claude_md_path=md_path)
    assert CLAUDE_MD_START in md_path.read_text(encoding="utf-8")

    res = uninstall_hooks(settings_path=settings_path, update_claude_md=True, claude_md_path=md_path)
    assert res["claude_md_block_removed"] is True
    md = md_path.read_text(encoding="utf-8")
    assert CLAUDE_MD_START not in md and "KEEP ME" in md
    assert "SessionStart" not in json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]


def test_installer_does_not_clobber_backup_on_corrupt_settings(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    backup_path = tmp_path / "settings.json.bak"
    backup_path.write_text('{"good": true}\n', encoding="utf-8")
    settings_path.write_text("{broken json", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        install_hooks(settings_path=settings_path)

    # Existing valid backup must remain untouched, and no .tmp files left behind
    assert json.loads(backup_path.read_text(encoding="utf-8")) == {"good": True}
    assert list(tmp_path.glob("*.tmp")) == []


def test_installer_register_mcp_resolves_windows_cmd_utf8_and_timeout(
    monkeypatch, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    captured: dict[str, object] = {}

    def fake_which(cmd: str) -> str | None:
        if cmd == "claude":
            return r"C:\Users\dev\AppData\Roaming\npm\claude.cmd"
        return None

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return sp.CompletedProcess(args=cmd, returncode=0, stdout="✓ Added MCP server\n", stderr="")

    monkeypatch.setattr(inst_mod.shutil, "which", fake_which)
    monkeypatch.setattr(inst_mod.subprocess, "run", fake_run)

    res = install_hooks(settings_path=settings_path, register_mcp=True)
    assert res["mcp_registered"] is True
    assert captured["cmd"][0] == r"C:\Users\dev\AppData\Roaming\npm\claude.cmd"  # type: ignore[index]
    assert captured["kwargs"]["encoding"] == "utf-8"  # type: ignore[index]
    assert captured["kwargs"]["errors"] == "replace"  # type: ignore[index]
    assert captured["kwargs"]["timeout"] == 15  # type: ignore[index]

    def fake_timeout(cmd, **kwargs):
        raise sp.TimeoutExpired(cmd=cmd, timeout=15)

    monkeypatch.setattr(inst_mod.subprocess, "run", fake_timeout)
    res_timeout = install_hooks(settings_path=settings_path, register_mcp=True)
    assert res_timeout["mcp_registered"] is False
    assert "Timed out" in res_timeout["mcp_command"]


def test_pre_compact_ignores_user_questions_and_seeks_tail(sample_repo: Path, tmp_path: Path) -> None:
    transcript = tmp_path / "large.jsonl"
    lines: list[str] = []
    # Pad > 120 KB before the last 50 lines so multi-chunk backward seek is exercised
    for idx in range(500):
        lines.append(
            json.dumps(
                {
                    "message": {
                        "role": "user",
                        "content": f"Filler line {idx}: " + ("x" * 260),
                    }
                }
            )
        )
    lines.append(
        json.dumps(
            {
                "message": {
                    "role": "user",
                    "content": "What is the root cause and what should our next step be?",
                }
            }
        )
    )
    lines.append(
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": "We decided to switch to token-bucket rate limiting for stability.",
                }
            }
        )
    )
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    delta = extract_transcript_delta(transcript, sample_repo, max_tail_lines=50)
    assert delta["notes"] == ["We decided to switch to token-bucket rate limiting for stability."]


def _tool_call(call_id: str, name: str, result: str, *, is_error: bool, **inp) -> list[dict]:
    use = {"type": "tool_use", "id": call_id, "name": name, "input": inp}
    res = {"type": "tool_result", "tool_use_id": call_id, "is_error": is_error, "content": result}
    return [
        {"message": {"role": "assistant", "content": [use]}},
        {"message": {"role": "user", "content": [res]}},
    ]


def _write_jsonl(path: Path, events: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return path


def test_pre_compact_drops_errors_the_same_tool_recovered_from(
    sample_repo: Path, tmp_path: Path
) -> None:
    events = [
        *_tool_call("1", "Bash", "Exit code 2\nls: cannot access 'x'", is_error=True),
        *_tool_call("2", "Edit", "String not found", is_error=True, file_path="src/auth.py"),
        *_tool_call("3", "Bash", "ok", is_error=False),
    ]
    path = _write_jsonl(tmp_path / "t.jsonl", events)
    assert extract_transcript_delta(path, sample_repo)["errors"] == ["String not found"]

    # Still failing at the end: kept, and "Exit code N" carries the line that explains it.
    events += _tool_call("4", "Bash", "Exit code 1\nFAILED tests/test_a.py", is_error=True)
    _write_jsonl(path, events)
    assert extract_transcript_delta(path, sample_repo)["errors"] == [
        "String not found",
        "Exit code 1: FAILED tests/test_a.py",
    ]


def test_pre_compact_error_alone_does_not_replace_task_state(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    def run(events: list[dict]) -> dict:
        path = _write_jsonl(tmp_path / "t.jsonl", events)
        payload = {"cwd": str(sample_repo), "transcript_path": str(path)}
        return handle_pre_compact(payload, config=temp_config)

    good = _tool_call("1", "Edit", "ok", is_error=False, file_path="src/auth.py")
    assert run(good)["status"] == "created"
    assert run(_tool_call("2", "Bash", "no verdict", is_error=True))["status"] == "skipped"

    ss = handle_session_start({"cwd": str(sample_repo)}, config=temp_config)
    assert "Edited: src/auth.py" in ss["hookSpecificOutput"]["additionalContext"]


def test_cli_doctor_and_status_smoke(monkeypatch, tmp_path: Path, sample_repo: Path, capsys) -> None:
    monkeypatch.setenv("CLAUDE_MEMORY_DIR", str(tmp_path / "mem"))
    assert main(["doctor"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["sqlite_fts5"] is True
    assert doc_out["tree_sitter_python"] is True

    assert main(["status", "--cwd", str(sample_repo)]) == 0
    stat_out = json.loads(capsys.readouterr().out)
    assert stat_out["db_exists"] is False


def test_hook_entry_points_do_not_import_heavy_modules() -> None:
    """Hooks run on every session start and /compact; they must not load the MCP server,
    tree-sitter grammars, fastembed, or numpy (rule 3: start in milliseconds)."""
    code = (
        "import sys\n"
        "from claude_token_saver_memory import cli\n"
        "import claude_token_saver_memory.hooks.session_start\n"
        "import claude_token_saver_memory.hooks.pre_compact\n"
        "heavy = [m for m in ('mcp', 'numpy', 'fastembed', 'tree_sitter') if m in sys.modules]\n"
        "print(','.join(heavy))\n"
    )
    out = sp.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_hook_clis_exit_zero_without_stdin(monkeypatch, capsys) -> None:
    from claude_token_saver_memory.hooks.pre_compact import run_pre_compact_cli
    from claude_token_saver_memory.hooks.session_start import run_session_start_cli

    monkeypatch.setattr(sys, "stdin", None)
    assert run_session_start_cli() == 0
    assert run_pre_compact_cli() == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("exe", "expected"),
    [
        (r"C:\Users\dev\.local\bin\tool.exe", "C:/Users/dev/.local/bin/tool.exe"),
        (r"C:\Users\Jo Doe\.local\bin\tool.exe", '"C:/Users/Jo Doe/.local/bin/tool.exe"'),
        (r"C:\R&D\tool.exe", '"C:/R&D/tool.exe"'),
    ],
)
def test_windows_hook_command_uses_forward_slashes(exe: str, expected: str) -> None:
    """Git Bash, Claude Code's default hook shell on Windows, eats unquoted backslashes."""
    cmd = inst_mod._windows_hook_command([exe, "hook", "session-start"])  # noqa: SLF001
    assert cmd == f"{expected} hook session-start"


def test_windows_hook_command_rejects_control_chars() -> None:
    with pytest.raises(ValueError):
        inst_mod._windows_hook_command(["C:\\a\nb.exe", "hook"])  # noqa: SLF001


@pytest.mark.skipif(os.name != "nt", reason="Windows shells only")
@pytest.mark.parametrize("shell", ["git-bash", "cmd"])
@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_installed_hook_command_runs_in_windows_shells(
    monkeypatch, tmp_path: Path, shell: str, folder: str
) -> None:
    # A .bat stands in for the installed .exe, so its folder name can be chosen.
    tool = tmp_path / folder / "claude-token-saver-memory.bat"
    tool.parent.mkdir()
    tool.write_text("@echo ran %*\n", encoding="utf-8")
    real_which = shutil.which
    monkeypatch.setattr(inst_mod.shutil, "which", lambda _cmd: str(tool))
    command = inst_mod.resolve_cli_command(["hook", "session-start"])

    if shell == "cmd":
        out = sp.run(command, shell=True, capture_output=True, text=True)
    else:
        git = real_which("git")
        # git.exe is in <Git>/cmd or <Git>/mingw64/bin. Plain `bash` on PATH may be WSL instead.
        candidates = [p / "bin" / "bash.exe" for p in Path(git).parents] if git else []
        bash = next((c for c in candidates if c.exists()), None)
        if bash is None:
            pytest.skip("Git Bash not found")
        out = sp.run([str(bash), "-c", command], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ran hook session-start"


def test_claude_md_guidance_says_when_to_outline_and_stays_short() -> None:
    from claude_token_saver_memory.hooks.installer import CLAUDE_MD_SNIPPET
    from claude_token_saver_memory.tokens import estimate_tokens

    assert "in any language" in CLAUDE_MD_SNIPPET and "300 lines" in CLAUDE_MD_SNIPPET
    assert estimate_tokens(CLAUDE_MD_SNIPPET) <= 300  # it is loaded in every session
