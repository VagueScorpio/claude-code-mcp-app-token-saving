"""Cross-platform runtime configuration and defaults."""

from __future__ import annotations

import io
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, TextIO

DEFAULT_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384

DEFAULT_SUMMARY_MAX_TOKENS = 100
DEFAULT_RECALL_BUDGET = 500
MIN_RECALL_BUDGET = 100  # smallest budget that holds the JSON around one memory
MAX_RECALL_BUDGET = 2000
DEFAULT_EXPAND_MAX_TOKENS = 1500
MAX_EXPAND_MAX_TOKENS = 8000
# Cap for raw_context after a deduplicated checkpoint merges new notes in (newest text kept).
MAX_MERGED_RAW_CONTEXT_TOKENS = MAX_EXPAND_MAX_TOKENS
DEFAULT_COMPACT_MAX_TOKENS = 600
# max_tokens=0 (the tool's default): 600, but a code outline may grow until it names every
# definition and has this much room for signatures, up to the maximum.
AUTO_COMPACT_TOKENS = 0
COMPACT_OUTLINE_SIGNATURE_TOKENS = 300
COMPACT_OUTLINE_MAX_TOKENS = 2500
# A compacted result that saves less than either of these is replaced by the whole input.
COMPACT_MIN_SAVING = 0.2
COMPACT_MIN_SAVING_TOKENS = 25
COMPACT_STATS_MIN_TOKENS = 300  # smaller inputs are sent without statistics (about 45 tokens)
# A file with no recognizable declarations (e.g. a minified bundle) is "outlined" as its own text;
# above this size only the start is kept, behind a note, so the cache doesn't store huge blobs.
GENERIC_FALLBACK_MAX_TOKENS = MAX_EXPAND_MAX_TOKENS
SESSION_BOOTSTRAP_MAX_TOKENS = 300
# Size of the four tool definitions, charged once per session by the `savings` report
# (measured, so that the report needn't load the server; a test keeps it current).
TOOL_DESCRIPTIONS_TOKENS = 1070
# Safety net for task_state rows written before the 100-token summary cap (or edited by hand);
# new summaries are already capped lower, so this normally changes nothing.
TASK_STATE_MAX_TOKENS = 150
DEDUP_COSINE_THRESHOLD = 0.92
# PreCompact: summary cap, the part of it a long hand-written note leaves for open todos, the size
# of that note's details carried along (below the merge cap, so the JSON is never cut), and how
# many transcript lines are read.
PRE_COMPACT_SUMMARY_MAX_TOKENS = 95
PRE_COMPACT_TODO_RESERVE_TOKENS = 35
PRE_COMPACT_NOTE_CONTEXT_MAX_TOKENS = 4000
PRE_COMPACT_TAIL_LINES = 2000
MAX_HOOK_STDIN_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Config:
    """Resolved runtime settings for claude-token-saver-memory."""

    memory_dir: Path
    embed_model: str
    disable_embeddings: bool
    sqlite_busy_timeout_ms: int = 5000
    dedup_threshold: float = DEDUP_COSINE_THRESHOLD
    allowed_roots: tuple[Path, ...] | None = None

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

        raw_roots = os.environ.get("CLAUDE_MEMORY_ALLOWED_ROOTS", "").strip()
        allowed_roots: tuple[Path, ...] | None = None
        if raw_roots:
            parsed = [
                Path(p.strip()).expanduser().resolve()
                for p in raw_roots.split(os.pathsep)
                if p.strip()
            ]
            if parsed:
                allowed_roots = tuple(parsed)

        return cls(
            memory_dir=memory_dir,
            embed_model=embed_model,
            disable_embeddings=disable_embeddings,
            allowed_roots=allowed_roots,
        )

    @property
    def models_dir(self) -> Path:
        """Where the embedding model is kept."""
        return self.memory_dir / "models"

    def db_path_for(self, project_hash: str, *, create_dir: bool = True) -> Path:
        if create_dir:
            self.memory_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(self.memory_dir, 0o700)
                except OSError:
                    pass
        return self.memory_dir / f"{project_hash}.db"


def claude_config_dir() -> Path:
    """Claude Code's own folder: ~/.claude, or CLAUDE_CONFIG_DIR if that is set."""
    custom = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(custom).expanduser() if custom else Path.home() / ".claude"


def configure_utf8_stdio() -> None:
    """Force UTF-8 on stdin/stdout/stderr so Windows cp1252 never breaks MCP stdio or hooks."""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


_SURROGATE_ESCAPE_RE = re.compile(rb"\\u[dD][89a-fA-F]")
# One JSON escape at a time, so an escaped backslash before "ud83d" is never taken for an escape.
_JSON_ESCAPE_RE = re.compile(
    rb"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"  # a whole pair: keep
    rb"|(\\u[dD][89a-fA-F][0-9a-fA-F]{2})"  # half a pair: replace
    rb"|\\.",
    re.DOTALL,
)


def replace_lone_surrogates(data: bytes) -> bytes:
    """Replace half-emoji escapes (a lone `\\ud83d`) in JSON text with U+FFFD.

    Text cut in the middle of an emoji produces them. They are not valid Unicode: the MCP SDK drops
    the whole request without answering it, and SQLite refuses to store them.
    """
    if not _SURROGATE_ESCAPE_RE.search(data):
        return data
    return _JSON_ESCAPE_RE.sub(lambda m: rb"\ufffd" if m[1] else m[0], data)


class _JsonLines(io.RawIOBase):
    """Reads a binary stream line by line and cleans each line."""

    def __init__(self, source: BinaryIO) -> None:
        self._source = source
        self._rest = memoryview(b"")  # slices without copying, so huge lines stay fast

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if not self._rest:
            self._rest = memoryview(replace_lone_surrogates(self._source.readline()))
        chunk = self._rest[: len(buffer)]
        self._rest = self._rest[len(chunk) :]
        buffer[: len(chunk)] = chunk
        return len(chunk)


def open_json_lines(source: BinaryIO) -> TextIO:
    """Text stream over `source` (one JSON message per line) without lone surrogate escapes."""
    return io.TextIOWrapper(io.BufferedReader(_JsonLines(source)), encoding="utf-8", errors="replace")


def prepare_stdin_for_serve() -> None:
    """Clean incoming messages, and on Windows move the pipe off the standard input handle."""
    if sys.stdin is None:
        return
    detach_stdin_for_serve()
    # detach(), not .buffer: the old wrapper closes its buffer when it is garbage-collected.
    sys.stdin = open_json_lines(sys.stdin.detach())


def detach_stdin_for_serve() -> None:
    """Windows: move the MCP input pipe off the process's standard input handle.

    The server always has a thread blocked reading stdin. Loading a native library (numpy,
    onnxruntime) or starting a child process makes the C runtime query the standard input handle,
    which waits for that read to finish, so a tool call that lazily imports numpy hangs. After
    this, `sys.stdin` reads a private copy of the pipe and the standard handle points at NUL.
    """
    if os.name != "nt" or sys.stdin is None:
        return
    private_fd = os.dup(sys.stdin.fileno())
    null_fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null_fd, 0)
    os.close(null_fd)
    sys.stdin = open(private_fd, encoding="utf-8", errors="replace")  # noqa: SIM115


def read_hook_stdin_json(max_bytes: int = MAX_HOOK_STDIN_BYTES) -> dict[str, Any]:
    """Configure UTF-8 stdio and parse a size-bounded JSON object from non-TTY stdin."""
    configure_utf8_stdio()
    stdin = sys.stdin
    try:
        if stdin is None or stdin.isatty():
            return {}
        raw = stdin.read(max_bytes + 1)
    except (OSError, ValueError):  # closed or unreadable stdin: treat as no payload
        return {}
    if len(raw) > max_bytes:
        return {}
    raw = raw.strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}
