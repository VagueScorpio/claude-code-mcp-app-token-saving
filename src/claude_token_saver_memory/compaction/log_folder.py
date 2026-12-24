"""Log and test-output deduplication, ANSI stripping, and stack-frame folding."""

from __future__ import annotations

import re

from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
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
# "Total: 2 FAILED, 5 PASSED" is a result, not a passing test.
_TOTAL_RE = re.compile(r"\bFAILED\b|(?i:\b\d+\s+(?:failed|passed|errors?)\b)")
_INTERNAL_FRAME_RE = re.compile(
    r"(?:site-packages|dist-packages|node_modules|/usr/lib/python|\\Lib\\|"
    r"<frozen\s+|_pytest/|pluggy/|internal/modules|node:internal)"
)
_PY_FILE_FRAME_RE = re.compile(r'^\s*File ".*", line \d+')
_STACK_FRAME_RE = re.compile(
    r"(?:"
    r'^\s*File "[^"\r\n]{1,512}", line \d+|'
    r"^\s*at\s+(?:[^\r\n()]{1,200}\s+\([^()\r\n]{1,300}:\d+:\d+\)|[^()\s]{1,300}:\d+:\d+)|"
    r"^\s*at\s+\S[^\r\n]{0,200}?\s+in\s+[^\r\n:]{1,260}:line\s+\d+|"
    r"^\s*(?:\d+:\s+\S+|at\s+\S+\.rs:\d+|-->\s+\S+:\d+:\d+)|"
    r"^\s*\S+\.go:\d+(?:\s+\+0x[0-9a-fA-F]+)?\s*$"
    r")"
)
_ERROR_LINE_RE = re.compile(
    r"(?:Error|Exception|AssertionError|FAILED|FAIL\b|Traceback|panic:|error\[E\d+\]|"
    r"error TS\d+|SyntaxError|TypeError|ValueError|KeyError|ModuleNotFoundError|"
    # Log levels, compilers, git, npm, linkers. Bare lowercase "error" is not enough: "0 error(s)".
    r"\b(?:ERROR|FATAL|CRITICAL)\b|\b(?:error|fatal)(?:\s+[A-Z]+\d+)?\s*:|"
    r"\[(?:error|fatal|critical)\]|\blevel\W{1,4}(?:error|fatal|critical)\b|"
    r"\bnpm (?:ERR!|error)|\bpanicked at\b|undefined reference|Segmentation fault|"
    r"\b[Ff]ailed to\b|"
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
    cleaned = _ANSI_RE.sub("", text).replace("\r\n", "\n")
    return "\n".join(ln.rsplit("\r", 1)[-1] for ln in cleaned.split("\n"))


def _is_stack_frame(line: str) -> bool:
    return len(line) <= 1024 and bool(_STACK_FRAME_RE.search(line))


def _is_internal_noise(line: str) -> bool:
    """Library/runtime lines to collapse. An error message that merely names a library path
    (e.g. `ImportError: ... (site-packages/foo.py)`) is kept; frames are collapsed even when a
    function name contains "Error"."""
    if not _INTERNAL_FRAME_RE.search(line) or _SUMMARY_LINE_RE.search(line):
        return False
    return _is_stack_frame(line) or not _ERROR_LINE_RE.search(line)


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
    dedup_counts: dict[str, list[object]] = {}
    py_followup = 0

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _PASSING_TEST_RE.match(line) and not _TOTAL_RE.search(line):
            passing_count += 1
            py_followup = 0
            continue
        if _is_internal_noise(line):
            internal_frames_collapsed += 1
            py_followup = 0
            continue

        prev_followup = py_followup
        py_followup = 0
        is_frame_followup = False
        if prev_followup > 0 and line[:1].isspace() and not _PY_FILE_FRAME_RE.match(line):
            if prev_followup == 2:
                is_frame_followup = True
                py_followup = 1
            elif set(stripped) <= {"~", "^", " "}:
                is_frame_followup = True

        if _PY_FILE_FRAME_RE.match(line):
            py_followup = 2

        is_high = bool(
            is_frame_followup
            or _is_stack_frame(line)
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
    if any(bool(e[2]) for e in entries):
        other_indices = [idx for idx, e in enumerate(entries) if not bool(e[2])]
        keep_other = set(other_indices[-6:])
        omitted_count = len(other_indices) - len(keep_other)
        if omitted_count > 0:
            rendered.append(f"[omitted {omitted_count} verbose log lines]")
        entries = [e for idx, e in enumerate(entries) if bool(e[2]) or idx in keep_other]

    rendered.extend(f"{e[0]} (x{e[1]})" if int(e[1]) > 1 else str(e[0]) for e in entries)

    result = "\n".join(rendered)
    if estimate_tokens(result) <= max_tokens:
        return result
    return _fit_keeping_summary(rendered, max_tokens)


_CUT_MARKER = "[... log cut to fit token budget ...]"


def _fit_keeping_summary(lines: list[str], max_tokens: int) -> str:
    """Cut an over-budget log from the middle so the final summary lines (e.g. `3 failed`) survive."""
    tail_idx = [i for i, ln in enumerate(lines) if _SUMMARY_LINE_RE.search(ln)][-4:]
    if len(lines) == 1:
        return truncate_to_tokens(lines[0], max_tokens)[0]
    if not tail_idx:  # no summary: the end still says how the run finished
        count = 1
        while count < len(lines) - 1 and (
            estimate_tokens("\n".join(lines[-count - 1 :])) <= max_tokens // 3
        ):
            count += 1
        tail_idx = list(range(len(lines) - count, len(lines)))
    tail, _ = truncate_to_tokens("\n".join(lines[i] for i in tail_idx), max(1, max_tokens // 3))
    skip = set(tail_idx)
    body = "\n".join(ln for i, ln in enumerate(lines) if i not in skip)
    head_budget = max_tokens - estimate_tokens(tail) - estimate_tokens(_CUT_MARKER) - 2
    head = truncate_to_tokens(body, head_budget, suffix="")[0] if head_budget > 0 else ""
    out = "\n".join(part for part in (head, _CUT_MARKER, tail) if part)
    return truncate_to_tokens(out, max_tokens)[0]
