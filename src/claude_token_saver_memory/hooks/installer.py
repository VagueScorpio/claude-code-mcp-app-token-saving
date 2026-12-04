"""Cross-platform Claude Code settings.json and CLAUDE.md installer."""

from __future__ import annotations

import contextlib
import json
import os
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
- Use `memory_expand` only for specific `memory_id`s you need full details from, and use `compact_artifact` to skeletonize large Python files or fold noisy test logs/diffs.
{CLAUDE_MD_END}
"""

HOOK_MARKER = "claude-token-saver-memory"


def resolve_cli_command(subargs: list[str]) -> str:
    """Build a cross-platform command string safe for both Windows and Linux."""
    exe = shutil.which("claude-token-saver-memory")
    if exe:
        base = f'"{exe}"' if " " in exe else exe
        return " ".join([base, *subargs])
    py = sys.executable
    quoted_py = f'"{py}"' if " " in py else py
    return " ".join([quoted_py, "-m", "claude_token_saver_memory", *subargs])


def _is_our_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    for h in hooks:
        if isinstance(h, dict):
            cmd = str(h.get("command", ""))
            if HOOK_MARKER in cmd or "claude_token_saver_memory" in cmd:
                return True
    return False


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
    """Create an atomic .json.bak copy of an already-validated settings file."""
    if not target_settings.exists():
        return None
    backup_path = target_settings.with_suffix(".json.bak")
    _atomic_write_text(backup_path, target_settings.read_text(encoding="utf-8"))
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


def install_hooks(
    *,
    settings_path: Path | None = None,
    update_claude_md: bool = False,
    claude_md_path: Path | None = None,
    register_mcp: bool = False,
) -> dict[str, Any]:
    """Idempotently merge SessionStart and PreCompact hooks into ~/.claude/settings.json."""
    target_settings = settings_path or (Path.home() / ".claude" / "settings.json")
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
        filtered = [entry for entry in existing if not _is_our_hook_entry(entry)]
        filtered.append(
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": cmd,
                    }
                ],
            }
        )
        hooks[event_name] = filtered

    _atomic_write_text(target_settings, json.dumps(data, indent=2) + "\n")

    claude_md_updated = False
    target_md = claude_md_path or (Path.home() / ".claude" / "CLAUDE.md")
    if update_claude_md:
        target_md.parent.mkdir(parents=True, exist_ok=True)
        existing_md = target_md.read_text(encoding="utf-8") if target_md.exists() else ""
        if CLAUDE_MD_START in existing_md and CLAUDE_MD_END in existing_md:
            before = existing_md.split(CLAUDE_MD_START, 1)[0].rstrip()
            after = existing_md.split(CLAUDE_MD_END, 1)[1].lstrip()
            pieces = [p for p in (before, CLAUDE_MD_SNIPPET.strip(), after) if p]
            new_md = "\n\n".join(pieces) + "\n"
        else:
            sep = "\n\n" if existing_md.strip() else ""
            new_md = f"{existing_md.rstrip()}{sep}{CLAUDE_MD_SNIPPET.strip()}\n"
        _atomic_write_text(target_md, new_md)
        claude_md_updated = True

    mcp_cmd = ["claude", "mcp", "add", "-s", "user", "claude-token-saver-memory", "--"]
    exe = shutil.which("claude-token-saver-memory")
    if exe:
        mcp_cmd.extend([exe, "serve"])
    else:
        mcp_cmd.extend([sys.executable, "-m", "claude_token_saver_memory", "serve"])

    mcp_registered = False
    mcp_message = " ".join(f'"{c}"' if " " in c else c for c in mcp_cmd)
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


def uninstall_hooks(settings_path: Path | None = None) -> dict[str, Any]:
    """Remove claude-token-saver-memory hooks from ~/.claude/settings.json."""
    target_settings = settings_path or (Path.home() / ".claude" / "settings.json")
    if not target_settings.exists():
        return {"settings_path": str(target_settings), "backup_path": None, "removed": 0}

    data = _load_json_file(target_settings)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return {"settings_path": str(target_settings), "backup_path": None, "removed": 0}

    backup_path = _backup_settings_file(target_settings)

    removed = 0
    for event_name in ("SessionStart", "PreCompact"):
        entries = hooks.get(event_name)
        if isinstance(entries, list):
            kept = [e for e in entries if not _is_our_hook_entry(e)]
            removed += len(entries) - len(kept)
            hooks[event_name] = kept

    _atomic_write_text(target_settings, json.dumps(data, indent=2) + "\n")
    return {
        "settings_path": str(target_settings),
        "backup_path": str(backup_path) if backup_path else None,
        "removed": removed,
    }
