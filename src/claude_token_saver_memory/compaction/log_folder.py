"""Log and test-output deduplication, ANSI stripping, and stack-frame folding."""

from __future__ import annotations

import re
from collections import OrderedDict

from claude_token_saver_memory.tokens import truncate_to_tokens

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_PASSING_TEST_RE = re.compile(
    r"^\s*(?:"
    r".*\bPASSED\b(?:\s*\[\s*\d+%\])?$|"
    r"ok\s+\d+\s+-.*|"
    r"---\s+PASS:.*|"
    r"[✓✔]\s+.*|"
    r"PASS\s+\S+.*|"
    r"test\s+\S+\s+\.\.\.\s+ok$"
    r")"
)
_INTERNAL_FRAME_RE = re.compile(
    r"(?:site-packages|dist-packages|node_modules|/usr/lib/python|\\Lib\\|"
    r"<frozen\s+|_pytest/|pluggy/|internal/modules|node:internal)"
)
_PY_FILE_FRAME_RE = re.compile(r'^\s*File ".*", line \d+')
_STACK_FRAME_RE = re.compile(
    r"(?:"
    r'^\s*File ".*", line \d+|'
    r"^\s*at\s+(?:.+?\s+\([^()]+:\d+:\d+\)|[^()\s]+:\d+:\d+)|"
    r"^\s*at\s+.+?\s+in\s+.+:line\s+\d+|"
    r"^\s*(?:\d+:\s+\S+|at\s+\S+\.rs:\d+|-->\s+\S+:\d+:\d+)|"
    r"^\s*\S+\.go:\d+(?:\s+\+0x[0-9a-fA-F]+)?\s*$"
    r")"
)
_ERROR_LINE_RE = re.compile(
    r"(?:Error|Exception|AssertionError|FAILED|FAIL\b|Traceback|panic:|error\[E\d+\]|"
    r"error TS\d+|SyntaxError|TypeError|ValueError|KeyError|ModuleNotFoundError|"
    r"^\s*E\s+)"
)
_SUMMARY_LINE_RE = re.compile(
    r"(?:\d+\s+(?:failed|passed|errors?|warnings?)|"
    r"short test summary info|FAILURES|ERRORS|BUILD FAILED|exit code)"
)
_NORMALIZE_SIG_RE = re.compile(
    r"0x[0-9a-fA-F]+|\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b|"
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def strip_ansi(text: str) -> str:
    """Remove terminal ANSI color/cursor escape sequences and carriage-return progress updates."""
    cleaned = _ANSI_RE.sub("", text)
    # Collapse terminal spinner/progress bar overwrites (`...\rfinal`).
    lines = []
    for raw_line in cleaned.replace("\r\n", "\n").split("\n"):
        if "\r" in raw_line:
            raw_line = raw_line.split("\r")[-1]
        lines.append(raw_line)
    return "\n".join(lines)


def _signature(line: str) -> str:
    return _NORMALIZE_SIG_RE.sub("<id>", " ".join(line.split()))


def fold_log_output(content: str, max_tokens: int = 600) -> str:
    """Compress verbose test/build logs while preserving errors, line numbers, and summaries."""
    cleaned = strip_ansi(content)
    raw_lines = cleaned.splitlines()
    if not raw_lines:
        return ""

    passing_count = 0
    internal_frames_collapsed = 0
    dedup_counts: OrderedDict[str, list[object]] = OrderedDict()
    py_followup = 0

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _PASSING_TEST_RE.match(line):
            passing_count += 1
            py_followup = 0
            continue
        if _INTERNAL_FRAME_RE.search(line) and not _SUMMARY_LINE_RE.search(line):
            internal_frames_collapsed += 1
            py_followup = 0
            continue

        is_frame_followup = False
        if py_followup > 0:
            if line[:1].isspace() and not _PY_FILE_FRAME_RE.match(line):
                if py_followup == 2:
                    is_frame_followup = True
                    py_followup = 1
                elif py_followup == 1 and set(stripped) <= {"~", "^", " "}:
                    is_frame_followup = True
                    py_followup = 0
                else:
                    py_followup = 0
            else:
                py_followup = 0

        if _PY_FILE_FRAME_RE.match(line):
            py_followup = 2

        is_high = bool(
            is_frame_followup
            or _STACK_FRAME_RE.search(line)
            or _ERROR_LINE_RE.search(line)
            or _SUMMARY_LINE_RE.search(line)
        )

        sig = _signature(stripped)
        if sig in dedup_counts:
            dedup_counts[sig][1] = int(dedup_counts[sig][1]) + 1
            if is_high:
                dedup_counts[sig][2] = True
        else:
            dedup_counts[sig] = [line.rstrip(), 1, is_high]

    # Prioritize error/summary/stack lines in chronological order when log is dense.
    rendered: list[str] = []
    if passing_count:
        rendered.append(f"[folded {passing_count} passing test lines]")
    if internal_frames_collapsed:
        rendered.append(f"[collapsed {internal_frames_collapsed} internal/library stack frames]")

    entries = list(dedup_counts.values())
    has_high_priority = any(bool(e[2]) for e in entries)
    if has_high_priority:
        other_indices = [idx for idx, e in enumerate(entries) if not bool(e[2])]
        keep_other = set(other_indices[-6:])
        omitted_count = len(other_indices) - len(keep_other)
        if omitted_count > 0:
            rendered.append(f"[omitted {omitted_count} verbose log lines]")
        for idx, entry in enumerate(entries):
            if bool(entry[2]) or idx in keep_other:
                text = str(entry[0])
                count = int(entry[1])
                rendered.append(f"{text} (x{count})" if count > 1 else text)
    else:
        for entry in entries:
            text = str(entry[0])
            count = int(entry[1])
            rendered.append(f"{text} (x{count})" if count > 1 else text)

    result = "\n".join(rendered)
    result, _ = truncate_to_tokens(result, max_tokens)
    return result
