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
_ERROR_LINE_RE = re.compile(
    r"(?:Error|Exception|AssertionError|FAILED|FAIL\b|Traceback|panic:|error\[E\d+\]|"
    r"error TS\d+|SyntaxError|TypeError|ValueError|KeyError|ModuleNotFoundError|"
    r"File \".*\", line \d+|^\s*E\s+)"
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

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _PASSING_TEST_RE.match(line):
            passing_count += 1
            continue
        if _INTERNAL_FRAME_RE.search(line) and not _SUMMARY_LINE_RE.search(line):
            internal_frames_collapsed += 1
            continue

        sig = _signature(stripped)
        if sig in dedup_counts:
            dedup_counts[sig][1] = int(dedup_counts[sig][1]) + 1
        else:
            dedup_counts[sig] = [line.rstrip(), 1]

    # Prioritize error/summary lines if log is still dense.
    rendered: list[str] = []
    if passing_count:
        rendered.append(f"[folded {passing_count} passing test lines]")
    if internal_frames_collapsed:
        rendered.append(f"[collapsed {internal_frames_collapsed} internal/library stack frames]")

    high_priority: list[str] = []
    other_lines: list[str] = []
    for _sig, pair in dedup_counts.items():
        text = str(pair[0])
        count = int(pair[1])
        formatted = f"{text} (x{count})" if count > 1 else text
        if _ERROR_LINE_RE.search(text) or _SUMMARY_LINE_RE.search(text):
            high_priority.append(formatted)
        else:
            other_lines.append(formatted)

    if high_priority:
        rendered.extend(high_priority)
        # Keep up to a handful of surrounding/tail non-error lines if budget permits.
        if other_lines:
            tail = other_lines[-6:]
            if len(other_lines) > 6:
                rendered.append(f"[omitted {len(other_lines) - 6} verbose log lines]")
            rendered.extend(tail)
    else:
        rendered.extend(other_lines)

    result = "\n".join(rendered)
    result, _ = truncate_to_tokens(result, max_tokens)
    return result
