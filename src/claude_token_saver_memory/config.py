"""Cross-platform runtime configuration and defaults."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384

DEFAULT_SUMMARY_MAX_TOKENS = 100
DEFAULT_RECALL_BUDGET = 500
MAX_RECALL_BUDGET = 2000
DEFAULT_EXPAND_MAX_TOKENS = 1500
DEFAULT_COMPACT_MAX_TOKENS = 600
SESSION_BOOTSTRAP_MAX_TOKENS = 300
TASK_STATE_MAX_TOKENS = 150
DEDUP_COSINE_THRESHOLD = 0.92


@dataclass(frozen=True)
class Config:
    """Resolved runtime settings for claude-token-saver-memory."""

    memory_dir: Path
    embed_model: str
    disable_embeddings: bool
    sqlite_busy_timeout_ms: int = 5000
    dedup_threshold: float = DEDUP_COSINE_THRESHOLD

    @classmethod
    def from_env(cls) -> Config:
        raw_dir = os.environ.get("CLAUDE_MEMORY_DIR", "").strip()
        if raw_dir:
            memory_dir = Path(raw_dir).expanduser()
        else:
            memory_dir = Path.home() / ".claude" / "mcp-memory"

        embed_model = (
            os.environ.get("CLAUDE_MEMORY_EMBED_MODEL", DEFAULT_EMBED_MODEL).strip()
            or DEFAULT_EMBED_MODEL
        )
        disable_flag = os.environ.get("CLAUDE_MEMORY_DISABLE_EMBEDDINGS", "").strip().lower()
        disable_embeddings = disable_flag in {"1", "true", "yes", "on"}

        return cls(
            memory_dir=memory_dir,
            embed_model=embed_model,
            disable_embeddings=disable_embeddings,
        )

    def db_path_for(self, project_hash: str, *, create_dir: bool = True) -> Path:
        if create_dir:
            self.memory_dir.mkdir(parents=True, exist_ok=True)
        return self.memory_dir / f"{project_hash}.db"


def configure_utf8_stdio() -> None:
    """Force UTF-8 on stdin/stdout/stderr so Windows cp1252 never breaks MCP stdio or hooks."""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def read_hook_stdin_json() -> dict[str, Any]:
    """Configure UTF-8 stdio and parse an optional JSON object from non-TTY stdin."""
    configure_utf8_stdio()
    raw = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}
