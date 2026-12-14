"""Cross-platform Claude Code settings.json and CLAUDE.md installer."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

CLAUDE_MD_START = "<!-- claude-token-saver-memory:start -->"
CLAUDE_MD_END = "<!-- claude-token-saver-memory:end -->"

CLAUDE_MD_SNIPPET = f"""{CLAUDE_MD_START}
## Local Working Memory (`claude-token-saver-memory`)
- Before running broad codebase searches (`grep`/`find`) on an existing module, call `memory_recall` with a `400` token budget.
- Whenever you resolve a non-obvious bug, finalize an architectural choice, or pause mid-task, call `memory_checkpoint` with a concise summary (<=100 tokens) and affected `file_refs`.
- Use `memory_expand` only for specific `memory_id`s you need full details from, and use `compact_artifact` to outline large Python/TypeScript/JavaScript files or fold noisy test logs/diffs.
{CLAUDE_MD_END}
"""

HOOK_MARKER = "claude-token-saver-memory"


def _cli_argv(subargs: list[str]) -> list[str]:
    exe = shutil.which("claude-token-saver-memory")
    return [exe, *subargs] if exe else [sys.executable, "-m", "claude_token_saver_memory", *subargs]


def _reject_control_chars(args: list[str]) -> None:
    for a in args:
        if any(ch in a for ch in ("\n", "\r", "\x00")):
            raise ValueError(f"Refusing to quote argument containing control character: {a!r}")


def _quote_args(args: list[str]) -> str:
    _reject_control_chars(args)
    if os.name == "nt":
        return subprocess.list2cmdline(args)
    return " ".join(shlex.quote(a) for a in args)


_WINDOWS_PLAIN_ARG_RE = re.compile(r"[\w./:-][\w./:~-]*")


def _windows_hook_command(argv: list[str]) -> str:
    """Build a hook command that works in Git Bash, cmd.exe and PowerShell.

    Claude Code on Windows runs hooks in Git Bash, or in PowerShell when Git Bash is missing.
    Bash eats unquoted backslashes, so the executable uses forward slashes. It is quoted only
    when it has to be (a space, for example): PowerShell reads a leading quoted path as text.
    """
    _reject_control_chars(argv)
    args = [argv[0].replace("\\", "/"), *argv[1:]]
    return " ".join(a if _WINDOWS_PLAIN_ARG_RE.fullmatch(a) else f'"{a}"' for a in args)


def resolve_cli_command(subargs: list[str]) -> str:
    """Build a hook command string safe for both Windows and Linux."""
    argv = _cli_argv(subargs)
    return _windows_hook_command(argv) if os.name == "nt" else _quote_args(argv)


def _is_our_command(hook: Any) -> bool:
    if not isinstance(hook, dict):
        return False
    command = str(hook.get("command", ""))
    return HOOK_MARKER in command or "claude_token_saver_memory" in command


def _strip_our_commands(entries: list[Any]) -> tuple[list[Any], int]:
    """Remove only our commands from hook entries; keep other commands in shared entries.

    Returns (kept_entries, removed_command_count). An entry is dropped only when removing
    our commands leaves its `hooks` list empty.
    """
    kept: list[Any] = []
    removed = 0
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(hooks, list):
            kept.append(entry)
            continue
        others = [h for h in hooks if not _is_our_command(h)]
        removed += len(hooks) - len(others)
        if len(others) == len(hooks):
            kept.append(entry)
        elif others:
            kept.append({**entry, "hooks": others})
    return kept, removed


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a sibling temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        if path.exists():
            with contextlib.suppress(OSError):
                shutil.copymode(path, tmp_path)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _backup_settings_file(target_settings: Path) -> Path | None:
    """Create an atomic .json.bak copy of an already-validated settings file.

    `.json.bak` holds the copy from just before this run. The first backup ever made is also
    kept as `.json.bak.orig` and never overwritten, so repeated runs can't lose the original.
    """
    if not target_settings.exists():
        return None
    backup_path = target_settings.with_suffix(".json.bak")
    original_path = target_settings.with_suffix(".json.bak.orig")
    current = target_settings.read_text(encoding="utf-8")
    if not original_path.exists():
        first = backup_path.read_text(encoding="utf-8") if backup_path.exists() else current
        _atomic_write_text(original_path, first)
    _atomic_write_text(backup_path, current)
    return backup_path


def _load_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _resolve_settings_path(settings_path: Path | None) -> Path:
    return settings_path or (Path.home() / ".claude" / "settings.json")


def install_hooks(
    *,
    settings_path: Path | None = None,
    update_claude_md: bool = False,
    claude_md_path: Path | None = None,
    register_mcp: bool = False,
) -> dict[str, Any]:
    """Idempotently merge SessionStart and PreCompact hooks into ~/.claude/settings.json."""
    target_settings = _resolve_settings_path(settings_path)
    target_settings.parent.mkdir(parents=True, exist_ok=True)

    data = _load_json_file(target_settings)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' in settings.json must be a JSON object")

    backup_path = _backup_settings_file(target_settings)

    session_cmd = resolve_cli_command(["hook", "session-start"])
    compact_cmd = resolve_cli_command(["hook", "pre-compact"])

    for event_name, cmd in (("SessionStart", session_cmd), ("PreCompact", compact_cmd)):
        existing = hooks.get(event_name, [])
        if not isinstance(existing, list):
            existing = []
        filtered, _ = _strip_our_commands(existing)
        filtered.append({"matcher": "", "hooks": [{"type": "command", "command": cmd}]})
        hooks[event_name] = filtered

    _atomic_write_text(target_settings, json.dumps(data, indent=2) + "\n")

    claude_md_updated = False
    target_md = claude_md_path or (Path.home() / ".claude" / "CLAUDE.md")
    if update_claude_md:
        target_md.parent.mkdir(parents=True, exist_ok=True)
        existing_md = target_md.read_text(encoding="utf-8") if target_md.exists() else ""
        start_idx = existing_md.find(CLAUDE_MD_START)
        end_idx = (
            existing_md.find(CLAUDE_MD_END, start_idx + len(CLAUDE_MD_START))
            if start_idx != -1
            else -1
        )
        if start_idx != -1 and end_idx != -1:
            before = existing_md[:start_idx].rstrip()
            after = existing_md[end_idx + len(CLAUDE_MD_END) :].lstrip()
            pieces = [p for p in (before, CLAUDE_MD_SNIPPET.strip(), after) if p]
            new_md = "\n\n".join(pieces) + "\n"
        else:
            sep = "\n\n" if existing_md.strip() else ""
            new_md = f"{existing_md.rstrip()}{sep}{CLAUDE_MD_SNIPPET.strip()}\n"
        _atomic_write_text(target_md, new_md)
        claude_md_updated = True

    mcp_cmd = ["claude", "mcp", "add", "-s", "user", HOOK_MARKER, "--", *_cli_argv(["serve"])]
    mcp_registered = False
    mcp_message = _quote_args(mcp_cmd)
    if register_mcp:
        claude_bin = shutil.which("claude")
        if not claude_bin:
            mcp_message = f"Could not find 'claude' CLI on PATH. Run manually: {mcp_message}"
        else:
            exec_cmd = [claude_bin, *mcp_cmd[1:]]
            try:
                proc = subprocess.run(
                    exec_cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                mcp_registered = proc.returncode == 0
                if not mcp_registered:
                    detail = proc.stderr.strip() or proc.stdout.strip()
                    mcp_message = f"Failed ({proc.returncode}): {detail}"
            except subprocess.TimeoutExpired:
                mcp_message = "Timed out after 15s invoking claude CLI"
            except OSError as exc:
                mcp_message = f"Could not invoke claude CLI: {exc}"

    return {
        "settings_path": str(target_settings),
        "backup_path": str(backup_path) if backup_path else None,
        "session_start_command": session_cmd,
        "pre_compact_command": compact_cmd,
        "claude_md_updated": claude_md_updated,
        "claude_md_path": str(target_md),
        "mcp_registered": mcp_registered,
        "mcp_command": mcp_message,
    }


def _remove_claude_md_block(target_md: Path) -> bool:
    """Remove our marked guidance block from CLAUDE.md; return True if it was there."""
    if not target_md.exists():
        return False
    existing_md = target_md.read_text(encoding="utf-8")
    start_idx = existing_md.find(CLAUDE_MD_START)
    if start_idx == -1:
        return False
    end_idx = existing_md.find(CLAUDE_MD_END, start_idx + len(CLAUDE_MD_START))
    if end_idx == -1:
        return False
    before = existing_md[:start_idx].rstrip()
    after = existing_md[end_idx + len(CLAUDE_MD_END) :].lstrip()
    pieces = [p for p in (before, after) if p]
    _atomic_write_text(target_md, ("\n\n".join(pieces) + "\n") if pieces else "")
    return True


def uninstall_hooks(
    settings_path: Path | None = None,
    *,
    update_claude_md: bool = False,
    claude_md_path: Path | None = None,
) -> dict[str, Any]:
    """Remove claude-token-saver-memory hooks (and optionally the CLAUDE.md block)."""
    target_settings = _resolve_settings_path(settings_path)
    backup_path: Path | None = None
    removed = 0

    if target_settings.exists():
        data = _load_json_file(target_settings)
        hooks = data.get("hooks")
        if isinstance(hooks, dict):
            backup_path = _backup_settings_file(target_settings)
            for event_name in ("SessionStart", "PreCompact"):
                entries = hooks.get(event_name)
                if isinstance(entries, list):
                    kept, count = _strip_our_commands(entries)
                    removed += count
                    if kept:
                        hooks[event_name] = kept
                    else:
                        hooks.pop(event_name, None)
            _atomic_write_text(target_settings, json.dumps(data, indent=2) + "\n")

    result: dict[str, Any] = {
        "settings_path": str(target_settings),
        "backup_path": str(backup_path) if backup_path else None,
        "removed": removed,
    }
    if update_claude_md:
        target_md = claude_md_path or (Path.home() / ".claude" / "CLAUDE.md")
        result["claude_md_path"] = str(target_md)
        result["claude_md_block_removed"] = _remove_claude_md_block(target_md)
    return result
