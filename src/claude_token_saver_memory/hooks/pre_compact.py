"""Cross-platform PreCompact hook handler that flushes unsaved state from transcript JSONL."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from claude_token_saver_memory.config import Config, configure_utf8_stdio
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.files import normalize_rel_path
from claude_token_saver_memory.project import detect_project_context
from claude_token_saver_memory.tokens import truncate_to_tokens

_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_DECISION_CUE_RE = re.compile(
    r"(?:decided to|root cause|fixed by|workaround|switched to|using .* instead of|next step)",
    re.IGNORECASE,
)


def extract_transcript_delta(
    transcript_path: Path,
    project_root: Path,
    max_tail_lines: int = 300,
) -> dict[str, Any]:
    """Deterministically extract touched files, blockers, todos, and key notes from JSONL."""
    if not transcript_path.is_file():
        return {"files": [], "errors": [], "todos": [], "notes": []}

    raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    tail = raw_lines[-max_tail_lines:] if len(raw_lines) > max_tail_lines else raw_lines

    touched_files: list[str] = []
    seen_files: set[str] = set()
    recent_errors: list[str] = []
    latest_todos: list[dict[str, Any]] = []
    decision_notes: list[str] = []

    for line in tail:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        content = msg.get("content")
        blocks: list[Any] = content if isinstance(content, list) else (
            [{"type": "text", "text": content}] if isinstance(content, str) else []
        )

        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")

            if btype == "tool_use":
                name = str(block.get("name", ""))
                inp = block.get("input") or {}
                if not isinstance(inp, dict):
                    continue
                if name in _EDIT_TOOLS:
                    fp = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
                    if isinstance(fp, str) and fp.strip():
                        norm = normalize_rel_path(fp, project_root)
                        if norm not in seen_files:
                            seen_files.add(norm)
                            touched_files.append(norm)
                elif name == "TodoWrite" and isinstance(inp.get("todos"), list):
                    latest_todos = [t for t in inp["todos"] if isinstance(t, dict)]

            elif btype == "tool_result" and block.get("is_error"):
                err_content = block.get("content", "")
                if isinstance(err_content, list):
                    err_text = " ".join(
                        str(c.get("text", "")) for c in err_content if isinstance(c, dict)
                    )
                else:
                    err_text = str(err_content)
                first_line = next((ln.strip() for ln in err_text.splitlines() if ln.strip()), "")
                if first_line and first_line not in recent_errors:
                    recent_errors.append(first_line[:160])

            elif btype == "text":
                text = str(block.get("text", ""))
                for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
                    s = sentence.strip()
                    if 20 <= len(s) <= 200 and _DECISION_CUE_RE.search(s):
                        if s not in decision_notes:
                            decision_notes.append(s)

    return {
        "files": touched_files[-12:],
        "errors": recent_errors[-4:],
        "todos": latest_todos[-8:],
        "notes": decision_notes[-5:],
    }


def handle_pre_compact(
    payload: dict[str, Any],
    config: Config | None = None,
) -> dict[str, Any]:
    """Flush pre-compaction state delta into SQLite so details survive /compact."""
    cfg = config or Config.from_env()
    cwd = payload.get("cwd") or None
    ctx = detect_project_context(cwd)
    transcript_raw = payload.get("transcript_path")
    if not transcript_raw:
        return {"status": "skipped", "reason": "no transcript_path provided"}

    transcript_path = Path(str(transcript_raw)).expanduser()
    delta = extract_transcript_delta(transcript_path, ctx.root)

    if not any(delta.values()):
        return {"status": "skipped", "reason": "no extractable state in transcript"}

    completed = [
        str(t.get("content", ""))
        for t in delta["todos"]
        if t.get("status") == "completed" and t.get("content")
    ]
    pending = [
        str(t.get("content", ""))
        for t in delta["todos"]
        if t.get("status") in {"in_progress", "pending"} and t.get("content")
    ]

    summary_parts: list[str] = []
    if completed:
        summary_parts.append(f"Done: {'; '.join(completed[-2:])}")
    if pending:
        summary_parts.append(f"Next: {'; '.join(pending[:2])}")
    if delta["files"]:
        summary_parts.append(f"Edited: {', '.join(delta['files'][-4:])}")
    if delta["errors"]:
        summary_parts.append(f"Blocker: {delta['errors'][-1][:80]}")
    if not summary_parts and delta["notes"]:
        summary_parts.append(delta["notes"][-1])

    summary, _ = truncate_to_tokens(" | ".join(summary_parts), 95)
    structured_raw = json.dumps(
        {
            "trigger": payload.get("trigger", "auto"),
            "completed_steps": completed,
            "pending_steps": pending,
            "active_blockers": delta["errors"],
            "next_target_file": delta["files"][-1] if delta["files"] else None,
            "touched_files": delta["files"],
            "notes": delta["notes"],
        },
        indent=2,
    )

    store = MemoryStore(
        db_path=cfg.db_path_for(ctx.project_hash),
        embedder=NullEmbeddingProvider(),
        busy_timeout_ms=cfg.sqlite_busy_timeout_ms,
    )
    cp = store.checkpoint(
        project_hash=ctx.project_hash,
        branch=ctx.branch,
        project_root=ctx.root,
        category="task_state",
        summary=summary,
        raw_context=structured_raw,
        file_refs=delta["files"],
    )
    return {
        "status": cp.status,
        "memory_id": cp.id,
        "branch": ctx.branch,
        "files_hashed": len(cp.file_refs),
    }


def run_pre_compact_cli(config: Config | None = None) -> int:
    """Read Claude Code PreCompact hook JSON from stdin and flush state to SQLite."""
    configure_utf8_stdio()
    raw = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    try:
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except json.JSONDecodeError:
        payload = {}

    try:
        res = handle_pre_compact(payload, config=config)
        sys.stderr.write(
            f"[claude-token-saver-memory] pre-compact: {res.get('status')} "
            f"(id={res.get('memory_id', '-')})\n"
        )
    except Exception as exc:
        sys.stderr.write(f"[claude-token-saver-memory] pre-compact warning: {exc}\n")
    return 0
