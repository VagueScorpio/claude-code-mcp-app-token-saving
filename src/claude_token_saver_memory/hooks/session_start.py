"""Cross-platform SessionStart hook handler (<300 token <session-bootstrap>)."""

from __future__ import annotations

import json
import sys
from typing import Any

from claude_token_saver_memory.config import (
    SESSION_BOOTSTRAP_MAX_TOKENS,
    Config,
    read_hook_stdin_json,
)
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.project import detect_project_context


def handle_session_start(
    payload: dict[str, Any],
    config: Config | None = None,
    max_tokens: int = SESSION_BOOTSTRAP_MAX_TOKENS,
) -> dict[str, Any]:
    """Build Claude Code SessionStart hook JSON output from local SQLite memory."""
    cfg = config or Config.from_env()
    cwd = payload.get("cwd") or None
    ctx = detect_project_context(cwd, memory_dir=cfg.memory_dir)
    db_path = cfg.db_path_for(ctx.project_hash, create_dir=False)
    if not db_path.exists():
        return {}

    # NullEmbeddingProvider: no ONNX load, so the hook finishes in well under 100-200 ms.
    store = MemoryStore(
        db_path=db_path,
        embedder=NullEmbeddingProvider(),
        busy_timeout_ms=cfg.sqlite_busy_timeout_ms,
    )
    bootstrap = store.get_bootstrap_context(
        project_hash=ctx.project_hash,
        branch=ctx.branch,
        project_root=ctx.root,
        max_tokens=max_tokens,
    )
    if not bootstrap.has_content:
        return {}

    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": bootstrap.text,
        }
    }


def run_session_start_cli(config: Config | None = None) -> int:
    """Read Claude Code hook JSON from stdin and write SessionStart output to stdout."""
    try:
        payload = read_hook_stdin_json()
        output = handle_session_start(payload, config=config)
        if output:
            sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    except Exception as exc:
        # Never block Claude Code startup on hook errors.
        sys.stderr.write(f"[claude-token-saver-memory] session-start warning: {exc}\n")
    return 0
