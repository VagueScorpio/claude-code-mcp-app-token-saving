"""Cross-platform PreCompact hook handler that flushes unsaved state from transcript JSONL."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_token_saver_memory.config import (
    PRE_COMPACT_NOTE_CONTEXT_MAX_TOKENS,
    PRE_COMPACT_SUMMARY_MAX_TOKENS,
    PRE_COMPACT_TAIL_LINES,
    PRE_COMPACT_TODO_RESERVE_TOKENS,
    Config,
    read_hook_stdin_json,
    replace_lone_surrogates,
)
from claude_token_saver_memory.db.store import RAW_CONTEXT_SEPARATOR, MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.files import normalize_rel_path
from claude_token_saver_memory.project import changed_files_since, detect_project_context
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_SHELL_TOOLS = {"Bash", "PowerShell"}
_MAX_FILES = 12
_TASK_ID_RE = re.compile(r"Task #(\w+)")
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


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content)


def _timestamp(entry: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(str(entry["timestamp"])).timestamp()
    except (KeyError, ValueError, OSError, OverflowError):
        return None


class _TodoTracker:
    """Follows whichever task list the session uses; the one updated last wins.

    Knows Claude Code's TodoWrite, its newer TaskCreate/TaskUpdate, and the desktop app's
    update_plan. Every entry is {"content": ..., "status": pending | in_progress | completed}.
    """

    def __init__(self) -> None:
        self.todos: list[dict[str, Any]] = []
        self._tasks: dict[str, dict[str, Any]] = {}  # task id -> todo
        self._new_tasks: dict[str, dict[str, Any]] = {}  # tool_use id -> todo without an id yet
        self._plan: list[dict[str, Any]] = []

    def tool_use(self, name: str, use_id: str, inp: dict[str, Any]) -> None:
        if name == "TodoWrite" and isinstance(inp.get("todos"), list):
            self.todos = [t for t in inp["todos"] if isinstance(t, dict)]
        elif name == "TaskCreate" and inp.get("subject"):
            self._new_tasks[use_id] = {"content": str(inp["subject"]), "status": "pending"}
        elif name == "TaskUpdate":
            self._update_task(str(inp.get("taskId", "")), inp)
        elif name.endswith("__update_plan"):
            self._update_plan(inp)
        elif name.endswith("__wrap_up"):  # the desktop app checks off the current step
            for todo in self._plan:
                if todo.get("status") == "in_progress":
                    todo["status"] = "completed"

    def tool_result(self, use_id: str, text: str) -> None:
        """TaskCreate reports the new task's id only in its result."""
        task = self._new_tasks.pop(use_id, None)
        match = _TASK_ID_RE.search(text) if task else None
        if task and match:
            self._tasks[match.group(1)] = task
            self.todos = list(self._tasks.values())

    def _update_task(self, task_id: str, inp: dict[str, Any]) -> None:
        task = self._tasks.get(task_id)
        if task is None:  # created before the part of the transcript we read
            return
        if inp.get("status") == "deleted":
            del self._tasks[task_id]
        else:
            task["status"] = inp.get("status") or task["status"]
            task["content"] = str(inp.get("subject") or task["content"])
        self.todos = list(self._tasks.values())

    def _update_plan(self, inp: dict[str, Any]) -> None:
        if isinstance(inp.get("items"), list):
            self._plan = [dict(t) for t in inp["items"] if isinstance(t, dict)]
        done = inp.get("done") if isinstance(inp.get("done"), list) else []
        for number in done:
            self._set_step(number, "completed")
        self._set_step(inp.get("start"), "in_progress")
        if inp.get("advance") is True:
            for todo in self._plan:
                if todo.get("status") == "in_progress":
                    todo["status"] = "completed"
            for todo in self._plan:
                if todo.get("status") == "pending":
                    todo["status"] = "in_progress"
                    break
        if self._plan:
            self.todos = self._plan

    def _set_step(self, number: Any, status: str) -> None:
        if isinstance(number, int) and 1 <= number <= len(self._plan):
            self._plan[number - 1]["status"] = status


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
    text = replace_lone_surrogates(data).decode("utf-8", errors="replace")
    # splitlines() would also split at U+2028 and the like, which JSON allows inside a record.
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    return lines[-max_lines:] if len(lines) > max_lines else lines


def extract_transcript_delta(
    transcript_path: Path,
    project_root: Path,
    max_tail_lines: int = PRE_COMPACT_TAIL_LINES,
) -> dict[str, Any]:
    """Deterministically extract touched files, blockers, todos, and key notes from JSONL.

    `shell_since` is the time of the first entry read if a shell tool was used, else None.
    """
    if not transcript_path.is_file():
        return {"files": [], "errors": [], "todos": [], "notes": [], "shell_since": None}

    tail = _read_tail_lines(transcript_path, max_tail_lines)

    touched_files: list[str] = []
    seen_files: set[str] = set()
    tool_names: dict[str, str] = {}  # tool_use id -> tool name
    open_errors: list[tuple[str, str]] = []  # (tool name, first line), oldest first
    todos = _TodoTracker()
    decision_notes: list[str] = []
    first_time: float | None = None
    shell_used = False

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

        if first_time is None:
            first_time = _timestamp(entry)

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
                use_id = str(block.get("id", ""))
                if use_id and use_id in tool_names:
                    continue  # transcripts can log one call twice; "advance" must count once
                tool_names[use_id] = name
                shell_used = shell_used or name in _SHELL_TOOLS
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
                else:
                    todos.tool_use(name, use_id, inp)

            elif btype == "tool_result":
                use_id = str(block.get("tool_use_id", ""))
                tool = tool_names.get(use_id, "")
                if not block.get("is_error"):
                    if tool == "TaskCreate":
                        todos.tool_result(use_id, _result_text(block.get("content", "")))
                    # The same tool works again, so its earlier errors are no longer blockers.
                    if tool:
                        open_errors = [e for e in open_errors if e[0] != tool]
                    continue
                err_text = _result_text(block.get("content", ""))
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
        "files": touched_files[-_MAX_FILES:],
        "errors": [text for _, text in open_errors[-4:]],
        "todos": _recent_todos(todos.todos),
        "notes": decision_notes[-5:],
        "shell_since": first_time if shell_used else None,
    }


def _recent_todos(todos: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    """At most `limit` todos: the open ones first in line, then the latest completed ones."""
    if len(todos) <= limit:
        return todos
    open_idx = [i for i, t in enumerate(todos) if t.get("status") != "completed"][:limit]
    done_idx = [i for i, t in enumerate(todos) if t.get("status") == "completed"]
    room = limit - len(open_idx)
    keep = set(open_idx) | set(done_idx[-room:] if room else [])
    return [t for i, t in enumerate(todos) if i in keep]


def _hand_written_note(summary: str, raw_context: str) -> tuple[str, str]:
    """(summary, raw context) of the last note saved by memory_checkpoint, or ("", "").

    A state this hook wrote is recognised by its JSON, which carries the hand-written note it was
    built on. Merged contexts are joined by a separator, so the newest JSON is the last part.
    """
    try:
        state = json.loads(raw_context.rsplit(RAW_CONTEXT_SEPARATOR, 1)[-1])
    except ValueError:
        state = None
    if isinstance(state, dict) and "touched_files" in state and "completed_steps" in state:
        return str(state.get("saved_note") or ""), str(state.get("saved_note_context") or "")
    return summary, raw_context


def _join_note_and_delta(note: str, delta: str, has_todos: bool) -> str:
    """One summary within the cap. The note is kept whole unless open todos need some room."""
    cap = PRE_COMPACT_SUMMARY_MAX_TOKENS
    if not note:
        return truncate_to_tokens(delta, cap)[0]
    separator = " | Since then: "
    reserve = min(PRE_COMPACT_TODO_RESERVE_TOKENS, estimate_tokens(separator + delta))
    note, _ = truncate_to_tokens(note, cap - reserve if has_todos else cap)
    room = cap - estimate_tokens(note + separator)
    return f"{note}{separator}{truncate_to_tokens(delta, room)[0]}" if room >= 8 else note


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

    # Edits made through shell commands leave no file path in the transcript; git knows them.
    if delta["shell_since"] is not None:
        changed = changed_files_since(ctx.root, delta["shell_since"])
        edited = [f for f in delta["files"] if f not in changed]
        delta["files"] = (edited + changed)[-_MAX_FILES:]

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

    store = MemoryStore(
        db_path=cfg.db_path_for(ctx.project_hash),
        embedder=NullEmbeddingProvider(),
        busy_timeout_ms=cfg.sqlite_busy_timeout_ms,
    )
    # A new task_state retires the previous one, so a note saved on purpose is carried along.
    active = store.get_active_task_state(project_hash=ctx.project_hash, branch=ctx.branch)
    note, note_context = _hand_written_note(*active) if active else ("", "")
    note_context, _ = truncate_to_tokens(note_context, PRE_COMPACT_NOTE_CONTEXT_MAX_TOKENS)
    summary = _join_note_and_delta(note, " | ".join(summary_parts), bool(pending))
    structured_raw = json.dumps(
        {
            "trigger": payload.get("trigger", "auto"),
            "completed_steps": completed,
            "pending_steps": pending,
            "active_blockers": delta["errors"],
            "next_target_file": delta["files"][-1] if delta["files"] else None,
            "touched_files": delta["files"],
            "notes": delta["notes"],
            "saved_note": note,
            "saved_note_context": note_context,
        },
        indent=2,
        ensure_ascii=False,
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
