"""Cross-platform PreCompact hook handler that flushes unsaved state from transcript JSONL."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from claude_token_saver_memory.config import Config, read_hook_stdin_json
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


def _first_error_line(text: str) -> str:
    """First useful line of a tool error; a bare "Exit code N" is joined with the line after it."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1 and re.fullmatch(r"Exit code \d+", lines[0]):
        return f"{lines[0]}: {lines[1]}"
    return lines[0] if lines else ""


def _read_tail_lines(
    transcript_path: Path,
    max_lines: int,
    max_bytes: int = 8 * 1024 * 1024,
) -> list[str]:
    """Read up to the last max_lines lines from a JSONL file by seeking backward from EOF."""
    if max_lines <= 0:
        return []
    chunk_size = 65536
    chunks: list[bytes] = []
    bytes_read = 0
    newlines_found = 0

    with transcript_path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        while pos > 0 and newlines_found <= max_lines and bytes_read < max_bytes:
            step = min(chunk_size, pos, max_bytes - bytes_read)
            pos -= step
            fh.seek(pos, os.SEEK_SET)
            buf = fh.read(step)
            chunks.append(buf)
            bytes_read += len(buf)
            newlines_found += buf.count(b"\n")

    if not chunks:
        return []
    data = b"".join(reversed(chunks))
    if pos > 0 and b"\n" in data:
        data = data.split(b"\n", 1)[1]
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-max_lines:] if len(lines) > max_lines else lines


def extract_transcript_delta(
    transcript_path: Path,
    project_root: Path,
    max_tail_lines: int = 300,
) -> dict[str, Any]:
    """Deterministically extract touched files, blockers, todos, and key notes from JSONL."""
    if not transcript_path.is_file():
        return {"files": [], "errors": [], "todos": [], "notes": []}

    tail = _read_tail_lines(transcript_path, max_tail_lines)

    touched_files: list[str] = []
    seen_files: set[str] = set()
    tool_names: dict[str, str] = {}  # tool_use id -> tool name
    open_errors: list[tuple[str, str]] = []  # (tool name, first line), oldest first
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
        role = str(msg.get("role") or entry.get("role") or entry.get("type") or "").lower()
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
                tool_names[str(block.get("id", ""))] = name
                inp = block.get("input") or {}
                if not isinstance(inp, dict):
                    continue
                if name in _EDIT_TOOLS:
                    fp = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
                    if isinstance(fp, str) and fp.strip():
                        try:
                            norm = normalize_rel_path(fp, project_root)
                        except ValueError:
                            continue
                        if norm not in seen_files:
                            seen_files.add(norm)
                            touched_files.append(norm)
                elif name == "TodoWrite" and isinstance(inp.get("todos"), list):
                    latest_todos = [t for t in inp["todos"] if isinstance(t, dict)]

            elif btype == "tool_result":
                tool = tool_names.get(str(block.get("tool_use_id", "")), "")
                if not block.get("is_error"):
                    # The same tool works again, so its earlier errors are no longer blockers.
                    if tool:
                        open_errors = [e for e in open_errors if e[0] != tool]
                    continue
                err_content = block.get("content", "")
                if isinstance(err_content, list):
                    err_text = " ".join(
                        str(c.get("text", "")) for c in err_content if isinstance(c, dict)
                    )
                else:
                    err_text = str(err_content)
                error = (tool, _first_error_line(err_text)[:160])
                if error[1] and error not in open_errors:
                    open_errors.append(error)

            elif btype == "text" and role == "assistant":
                text = str(block.get("text", ""))
                for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
                    s = sentence.strip()
                    if 20 <= len(s) <= 200 and _DECISION_CUE_RE.search(s):
                        if s not in decision_notes:
                            decision_notes.append(s)

    return {
        "files": touched_files[-12:],
        "errors": [text for _, text in open_errors[-4:]],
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
    ctx = detect_project_context(cwd, memory_dir=cfg.memory_dir)
    transcript_raw = payload.get("transcript_path")
    if not transcript_raw:
        return {"status": "skipped", "reason": "no transcript_path provided"}

    transcript_path = Path(str(transcript_raw)).expanduser()
    delta = extract_transcript_delta(transcript_path, ctx.root)

    # An error alone is not progress, and saving it would retire the branch's last real task_state.
    if not (delta["files"] or delta["todos"] or delta["notes"]):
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
    if not summary_parts and delta["notes"]:
        summary_parts.append(delta["notes"][-1])
    if summary_parts and delta["errors"]:
        summary_parts.append(f"Blocker: {delta['errors'][-1][:80]}")
    if not summary_parts:
        return {"status": "skipped", "reason": "no extractable state in transcript"}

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
    try:
        payload = read_hook_stdin_json()
        res = handle_pre_compact(payload, config=config)
        sys.stderr.write(
            f"[claude-token-saver-memory] pre-compact: {res.get('status')} "
            f"(id={res.get('memory_id', '-')})\n"
        )
    except Exception as exc:
        sys.stderr.write(f"[claude-token-saver-memory] pre-compact warning: {exc}\n")
    return 0
