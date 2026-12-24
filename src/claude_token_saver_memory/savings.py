"""Savings report: what the tools kept out of Claude's context, minus what they cost.

Both sides come from Claude Code's own transcripts (`~/.claude/projects/**/*.jsonl`), so they always
cover the same calls. Read-only. Every figure is an estimate (see tokens.py).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_token_saver_memory.config import TOOL_DESCRIPTIONS_TOKENS, claude_config_dir
from claude_token_saver_memory.tokens import estimate_tokens

_TOOL_RE = re.compile(
    r"^mcp__(?:.*_)?claude-token-saver-memory__"
    r"(memory_checkpoint|memory_recall|memory_expand|compact_artifact)$"
)
_BOOTSTRAP_TAG = "<session-bootstrap"
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_VIEW_COMMAND_RE = re.compile(
    r"\b(?:cat|sed|head|tail|awk|less|more|nl|bat|grep|rg|type|Get-Content|gc|Select-String)\b", re.I
)
_SHELL_WORD_RE = re.compile(r"\"([^\"\n]+)\"|'([^'\n]+)'|([^\s\"'|;&<>()]+)")
_FILE_NAME_RE = re.compile(r"[\w-]\.[A-Za-z]\w{0,7}$")
_GIT_BASH_DRIVE_RE = re.compile(r"^/([A-Za-z])/")


@dataclass
class ProjectSavings:
    """Token totals for one project folder."""

    project: str
    sessions: int = 0
    calls: dict[str, int] = field(default_factory=dict)
    original_tokens: int = 0  # what compacted files, logs and diffs would have cost whole
    compact_tokens: int = 0  # compact_artifact: arguments + results
    memory_tokens: int = 0  # the three memory tools: arguments + results
    follow_up_tokens: int = 0  # later reads of a file that had been compacted
    startup_tokens: int = 0  # notes added by the SessionStart hook
    description_tokens: int = 0  # tool descriptions, once per session that used a tool

    @property
    def cost_tokens(self) -> int:
        return (
            self.compact_tokens
            + self.memory_tokens
            + self.follow_up_tokens
            + self.startup_tokens
            + self.description_tokens
        )

    @property
    def net_tokens(self) -> int:
        return self.original_tokens - self.cost_tokens

    def add(self, other: ProjectSavings) -> None:
        self.sessions += other.sessions
        for tool, count in other.calls.items():
            self.calls[tool] = self.calls.get(tool, 0) + count
        self.original_tokens += other.original_tokens
        self.compact_tokens += other.compact_tokens
        self.memory_tokens += other.memory_tokens
        self.follow_up_tokens += other.follow_up_tokens
        self.startup_tokens += other.startup_tokens
        self.description_tokens += other.description_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "sessions": self.sessions,
            "calls": dict(sorted(self.calls.items())),
            "original_tokens": self.original_tokens,
            "cost_tokens": {
                "compact_artifact": self.compact_tokens,
                "memory_tools": self.memory_tokens,
                "follow_up_reads": self.follow_up_tokens,
                "startup_notes": self.startup_tokens,
                "tool_descriptions": self.description_tokens,
                "total": self.cost_tokens,
            },
            "net_tokens_saved": self.net_tokens,
        }


@dataclass
class SavingsReport:
    transcripts_dir: str
    transcripts_read: int = 0
    transcripts_failed: int = 0
    first_used: str | None = None
    last_used: str | None = None
    projects: list[ProjectSavings] = field(default_factory=list)

    @property
    def total(self) -> ProjectSavings:
        total = ProjectSavings(project="All projects")
        for item in self.projects:
            total.add(item)
        return total

    def as_dict(self) -> dict[str, Any]:
        total = self.total.as_dict()
        del total["project"]
        return {
            "transcripts_dir": self.transcripts_dir,
            "transcripts_read": self.transcripts_read,
            "transcripts_failed": self.transcripts_failed,
            "first_used": self.first_used,
            "last_used": self.last_used,
            "total": total,
            "projects": [p.as_dict() for p in self.projects],
        }


def default_transcripts_dir() -> Path:
    """Where Claude Code keeps its transcripts (it honors CLAUDE_CONFIG_DIR)."""
    return claude_config_dir() / "projects"


def _result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    return ""


def _original_tokens(result_text: str) -> int:
    """Size of the input a compact_artifact result stands for; 0 for an error."""
    try:
        data = json.loads(result_text)
    except (ValueError, RecursionError):
        return 0
    if not isinstance(data, dict) or not isinstance(data.get("content"), str):
        return 0
    original = data.get("original_tokens")
    # Small inputs come back without statistics, and whole (or nearly so).
    return original if isinstance(original, int) else estimate_tokens(data["content"])


def _path_key(path: Any, cwd: str) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    return os.path.normcase(os.path.normpath(os.path.join(cwd, path)))


def _viewed_files(command: str, outlined: dict[str, int]) -> tuple[list[str], int]:
    """Outlined files a shell command prints, and how many files it names in all."""
    if not _VIEW_COMMAND_RE.search(command):
        return [], 0
    names: set[str] = set()
    for groups in _SHELL_WORD_RE.findall(command):
        word = next((group for group in groups if group), "")
        if _FILE_NAME_RE.search(word):
            word = _GIT_BASH_DRIVE_RE.sub(r"\1:/", word)
            names.add(os.path.normcase(os.path.normpath(word)))
    # The command may have changed folder first, so a relative name matches by its last parts.
    found = [
        key for key in outlined if any(key == n or key.endswith(os.sep + n) for n in names)
    ]
    return found, len(names)


def _blocks(record: dict[str, Any]) -> Iterator[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        yield from (block for block in content if isinstance(block, dict))


@dataclass
class _Pending:
    """A call whose result hasn't been read yet."""

    tool: str
    files: list[str] = field(default_factory=list)  # path keys
    named: int = 1  # files the call names, outlined or not; they share its output
    counted: bool = True  # False for a record copied from an earlier session


class _Collector:
    def __init__(self) -> None:
        self.projects: dict[str, ProjectSavings] = {}
        self.first: str | None = None
        self.last: str | None = None
        # A resumed or forked session copies older records into its own file: count each once.
        self._seen: set[str] = set()
        self._sessions_with_calls: set[str] = set()
        self._sessions: set[str] = set()

    def _is_new(self, key: Any) -> bool:
        if not isinstance(key, str) or key in self._seen:
            return False
        self._seen.add(key)
        return True

    def _used(self, project: ProjectSavings, session: str, record: dict[str, Any]) -> None:
        if session not in self._sessions:
            self._sessions.add(session)
            project.sessions += 1
        stamp = record.get("timestamp")
        if isinstance(stamp, str) and stamp:
            self.first = min(self.first or stamp, stamp)
            self.last = max(self.last or stamp, stamp)

    def read_file(self, path: Path) -> None:
        start_cwd = ""
        pending: dict[str, _Pending] = {}  # by tool_use id
        outlined: dict[str, int] = {}  # file path key -> tokens a later read can still take back
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                # Transcripts are large: parse only the lines that can matter.
                if not (
                    "claude-token-saver-memory__" in line
                    or _BOOTSTRAP_TAG in line
                    or (not start_cwd and '"cwd"' in line)
                    or (outlined and any(f'"{name}"' in line for name in ("Read", *_SHELL_TOOLS)))
                    or (pending and "tool_result" in line)
                ):
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # a line still being written, or damaged
                if not isinstance(record, dict):
                    continue
                cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else ""
                start_cwd = start_cwd or cwd
                folder = start_cwd or path.parent.name
                key = os.path.normcase(folder)
                project = self.projects.setdefault(key, ProjectSavings(project=folder))
                session = str(record.get("sessionId") or path.stem)

                attachment = record.get("attachment")
                if (
                    isinstance(attachment, dict)
                    and attachment.get("type") == "hook_additional_context"
                ):
                    self._count_startup(project, session, record, attachment)
                for block in _blocks(record):
                    if block.get("type") == "tool_use":
                        self._count_call(
                            project, session, record, block, cwd or folder, pending, outlined
                        )
                    elif block.get("type") == "tool_result":
                        self._count_result(project, block, pending, outlined)

    def _count_startup(
        self,
        project: ProjectSavings,
        session: str,
        record: dict[str, Any],
        attachment: dict[str, Any],
    ) -> None:
        content = attachment.get("content")
        parts = content if isinstance(content, list) else [content]
        texts = [p for p in parts if isinstance(p, str) and p.lstrip().startswith(_BOOTSTRAP_TAG)]
        if texts and self._is_new(record.get("uuid")):
            self._used(project, session, record)
            project.startup_tokens += sum(estimate_tokens(text) for text in texts)

    def _count_call(
        self,
        project: ProjectSavings,
        session: str,
        record: dict[str, Any],
        block: dict[str, Any],
        cwd: str,
        pending: dict[str, _Pending],
        outlined: dict[str, int],
    ) -> None:
        name = str(block.get("name") or "")
        args = block.get("input") if isinstance(block.get("input"), dict) else {}
        match = _TOOL_RE.match(name)
        if match is None:
            view = _Pending("view")
            if name == "Read":
                path_key = _path_key(args.get("file_path"), cwd)
                view.files = [path_key] if path_key in outlined else []
            elif name in _SHELL_TOOLS and outlined:
                view.files, view.named = _viewed_files(str(args.get("command") or ""), outlined)
            if view.files and isinstance(block.get("id"), str):
                view.counted = self._is_new(block["id"])
                pending[block["id"]] = view
            return
        tool = match.group(1)
        if not self._is_new(block.get("id")):
            if tool == "compact_artifact" and isinstance(block.get("id"), str):
                # Copied from an earlier session: not counted again, but later reads here are.
                base = args.get("cwd") if isinstance(args.get("cwd"), str) else cwd
                key = _path_key(args.get("file_path"), base)
                pending[block["id"]] = _Pending(tool, [key] if key else [], counted=False)
            return
        self._used(project, session, record)
        if session not in self._sessions_with_calls:
            self._sessions_with_calls.add(session)
            project.description_tokens += TOOL_DESCRIPTIONS_TOKENS
        project.calls[tool] = project.calls.get(tool, 0) + 1
        tokens = estimate_tokens(json.dumps(args, ensure_ascii=False))
        if tool == "compact_artifact":
            project.compact_tokens += tokens
            base = args.get("cwd") if isinstance(args.get("cwd"), str) else cwd
            key = _path_key(args.get("file_path"), base)
            pending[block["id"]] = _Pending(tool, [key] if key else [])
        else:
            project.memory_tokens += tokens
            pending[block["id"]] = _Pending(tool)

    def _count_result(
        self,
        project: ProjectSavings,
        block: dict[str, Any],
        pending: dict[str, _Pending],
        outlined: dict[str, int],
    ) -> None:
        call = pending.pop(str(block.get("tool_use_id")), None)
        if call is None:
            return
        text = _result_text(block)
        tokens = estimate_tokens(text)
        if call.tool == "view":
            # Without the outline the file would have been read once, so never take back more.
            for path_key in call.files:
                taken = min(tokens // call.named, outlined[path_key])
                if call.counted:
                    project.follow_up_tokens += taken
                outlined[path_key] -= taken
        elif call.tool == "compact_artifact":
            path_key = call.files[0] if call.files else None
            original = _original_tokens(text)
            if call.counted:
                project.compact_tokens += tokens
            # A second outline of a file replaces no second full read: credit the file once.
            if path_key is None or path_key not in outlined:
                if call.counted:
                    project.original_tokens += original
                if path_key and original:
                    outlined[path_key] = original
        else:
            project.memory_tokens += tokens


def build_savings_report(transcripts_dir: Path) -> SavingsReport:
    """Read every transcript under `transcripts_dir`; an unreadable file is counted, not fatal."""
    report = SavingsReport(transcripts_dir=str(transcripts_dir))
    collector = _Collector()
    files = sorted(transcripts_dir.rglob("*.jsonl")) if transcripts_dir.is_dir() else []
    for path in files:
        try:
            collector.read_file(path)
            report.transcripts_read += 1
        except OSError:
            report.transcripts_failed += 1
    report.projects = sorted(
        (p for p in collector.projects.values() if p.sessions),
        key=lambda p: (-p.net_tokens, p.project),
    )
    report.first_used, report.last_used = collector.first, collector.last
    return report


def format_savings_report(report: SavingsReport) -> str:
    """Plain-text version of the report for a terminal."""
    if not report.projects:
        return (
            f"No use of the tools found in {report.transcripts_dir} "
            f"({report.transcripts_read} transcripts read)."
        )
    total = report.total
    calls = sum(total.calls.values())
    lines = [
        "Estimated token savings (all projects)",
        f"{(report.first_used or '?')[:10]} to {(report.last_used or '?')[:10]}, "
        f"{total.sessions} sessions, {calls} tool calls",
        "",
        f"  {'Files, logs and diffs, if read whole':<40}{total.original_tokens:>12,}",
        f"  {'- compact_artifact calls and results':<40}{-total.compact_tokens:>12,}",
        f"  {'- later reads of the same files':<40}{-total.follow_up_tokens:>12,}",
        f"  {'- saving and looking up memories':<40}{-total.memory_tokens:>12,}",
        f"  {'- notes loaded at session start':<40}{-total.startup_tokens:>12,}",
        f"  {'- tool descriptions':<40}{-total.description_tokens:>12,}",
        f"  {'= NET ' + ('SAVING' if total.net_tokens >= 0 else 'COST'):<40}{total.net_tokens:>12,}",
        "",
        "By project (net tokens, compact_artifact calls, memory calls):",
    ]
    for item in report.projects:
        compact = item.calls.get("compact_artifact", 0)
        memory = sum(item.calls.values()) - compact
        lines.append(f"  {item.net_tokens:>10,}  {compact:>4}  {memory:>4}  {item.project}")
    lines += [
        "",
        "Not counted: work a saved memory spared Claude (it can't be measured), and re-sending",
        "the same text on later turns. Claude Code deletes old transcripts, so this covers only",
        "the sessions it still has.",
    ]
    if report.transcripts_failed:
        lines.append(f"{report.transcripts_failed} transcript(s) could not be read.")
    return "\n".join(lines)
