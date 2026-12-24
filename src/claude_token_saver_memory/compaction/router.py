"""Compaction dispatcher integrating AST caching, log folding, and diff compaction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from claude_token_saver_memory.compaction import ast_typescript  # noqa: F401  (registers TS/JS)
from claude_token_saver_memory.compaction.ast_python import (
    detect_code_language,
    skeletonize_code,
)
from claude_token_saver_memory.compaction.diff_compactor import compact_git_diff
from claude_token_saver_memory.compaction.log_folder import fold_log_output
from claude_token_saver_memory.compaction.outline_fit import fit_outline
from claude_token_saver_memory.config import AUTO_COMPACT_TOKENS, DEFAULT_COMPACT_MAX_TOKENS
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.files import compute_bytes_sha256
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

# Bump when skeleton output changes, so outlines cached by an older version are rebuilt.
# Cache key: "<language>:v<SKELETON_FORMAT>:<LF-normalized sha256>".
SKELETON_FORMAT = 4

_CODE_EXTS = (
    ".py", ".pyi", ".pyw", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    ".cs", ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".rb", ".php",
)
# Documents and data have no declarations to outline: these get their first lines instead.
_DOCUMENT_LANGUAGES = frozenset(
    "md markdown rst adoc txt json jsonl json5 yml yaml toml ini cfg conf csv tsv xml html htm svg".split()
)
# Names that say nothing about the kind of text, so the content decides.
_OUTPUT_EXTS = frozenset({"", ".txt", ".output", ".stdout", ".stderr", ".err"})
_DIFF_RE = re.compile(r"(?:^diff --(?:git|cc|combined) |^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)", re.MULTILINE)
_LOG_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|^=+\s*FAILURES\s*=+|\bPASSED\b|\bFAILED\b|"
    r"\x1b\[[0-9;]*m|error\[E\d+\]|npm ERR!|pytest)",
    re.MULTILINE,
)

# Lines of a plain log: a severity word right after a timestamp, at the start of the line, or in a
# `level` field. `ERROR = 1`, `ERROR,` and `ERROR: int = 1` are code.
_LEVEL = r"(?:TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|FATAL|CRITICAL)"
_STAMPED_LINE_RE = re.compile(
    rf"^\W?(?:\d{{4}}[-/]\d\d[-/]\d\d|\d\d:\d\d:\d\d).{{0,80}}?\b{_LEVEL}\b"
)
_LEVEL_LINE_RE = re.compile(
    rf"^(?:\[{_LEVEL}\]|{_LEVEL}(?::(?!\s*\w+\s+=\s)|\s+[^\s=:({{,])|"
    r"(?:\{|\S+=).{0,200}?\blevel\W{1,4}(?i:trace|debug|info|warn|error|fatal|critical))"
)
_SEVERE_RE = re.compile(r"ERROR|FATAL|CRITICAL")
_CODE_LINE_RE = re.compile(r"[;{}]\s*$|^\s*(?:def|class|import|from|function|const|let|var|#include)\b")


@dataclass(frozen=True)
class CompactResult:
    kind: str
    language: str | None
    compacted_content: str
    original_tokens: int
    compacted_tokens: int
    savings_pct: float
    cache_hit: bool


def detect_artifact_kind(content: str, file_path: str | None = None) -> str:
    if file_path:
        low = file_path.lower()
        if low.endswith((".diff", ".patch")):
            return "diff"
        if low.endswith((".log", ".out")):
            return "log"
        if low.endswith(_CODE_EXTS):
            return "code"

        if not _may_be_log(low):
            return "code"  # a script or document that only mentions PASSED, pytest or a diff

    if _DIFF_RE.search(content):
        return "diff"
    if _LOG_RE.search(content) or _looks_like_plain_log(content):
        return "log"
    return "code"


def _may_be_log(file_path: str) -> bool:
    """Whether the name leaves the kind open: no extension, `out.txt`, `run.stderr`, `app.log.1`."""
    suffixes = PurePosixPath(file_path.replace("\\", "/")).suffixes
    last = suffixes[-1] if suffixes else ""
    return last in _OUTPUT_EXTS or last[1:].isdigit() or ".log" in suffixes


def _looks_like_plain_log(content: str) -> bool:
    """Spot logs that only have level words. One WARNING or INFO line without a timestamp is not
    enough, because documents use those as callouts."""
    score = code_lines = 0
    for line in content.splitlines():
        if _STAMPED_LINE_RE.match(line):
            score += 2
        elif _LEVEL_LINE_RE.match(line):
            score += 2 if _SEVERE_RE.match(line.lstrip("[")) else 1
        elif _CODE_LINE_RE.search(line):
            code_lines += 1
    return score >= 2 and score > code_lines


def compact_artifact_content(
    *,
    content: str,
    kind: str = "auto",
    file_path: str | None = None,
    max_tokens: int = AUTO_COMPACT_TOKENS,
    store: MemoryStore | None = None,
) -> CompactResult:
    """Compact source code, logs, or diffs with SHA-256 AST skeleton caching."""
    resolved_kind = detect_artifact_kind(content, file_path) if kind == "auto" else kind.lower()
    if resolved_kind not in {"code", "log", "diff"}:
        raise ValueError(f"Invalid kind '{kind}'. Expected 'auto', 'code', 'log', or 'diff'.")

    original_tokens = estimate_tokens(content)
    lang: str | None = None
    if resolved_kind == "code":
        lang = detect_code_language(file_path, content)
    is_document = lang in _DOCUMENT_LANGUAGES
    if max_tokens <= 0 and (resolved_kind != "code" or is_document):
        max_tokens = DEFAULT_COMPACT_MAX_TOKENS  # fit_outline picks the size for code
    cache_hit = False
    metric_event = f"compact_artifact_{resolved_kind}"
    metric_recorded = False

    if is_document:
        compacted = _fit_document(content, max_tokens)
    elif resolved_kind == "code":
        content_hash = compute_bytes_sha256(content.encode("utf-8", errors="replace"))
        cached = (
            store.get_cached_artifact(f"{lang}:v{SKELETON_FORMAT}:{content_hash}") if store else None
        )
        if cached is not None:
            compacted = fit_outline(cached.compacted_content, content, max_tokens)
            cache_hit = True
            metric_event = "compact_artifact_cache_hit"
        else:
            full_skeleton, lang = skeletonize_code(content, file_path=file_path, language=lang)
            compacted = fit_outline(full_skeleton, content, max_tokens)
            if store is not None:
                store.put_cached_artifact(
                    file_hash=f"{lang}:v{SKELETON_FORMAT}:{content_hash}",
                    file_path=file_path,
                    language=lang,
                    compacted_content=full_skeleton,
                    original_tokens=original_tokens,
                    compacted_tokens=estimate_tokens(full_skeleton),
                    metric=(metric_event, original_tokens, estimate_tokens(compacted)),
                )
                metric_recorded = True
    elif resolved_kind == "log":
        compacted = fold_log_output(content, max_tokens=max_tokens)
    else:
        compacted = compact_git_diff(content, max_tokens=max_tokens)

    comp_tokens = estimate_tokens(compacted)
    if store is not None and not metric_recorded:
        store.record_metric(metric_event, original_tokens, comp_tokens)
    return CompactResult(
        kind=resolved_kind,
        language=lang,
        compacted_content=compacted,
        original_tokens=original_tokens,
        compacted_tokens=comp_tokens,
        savings_pct=_savings_pct(original_tokens, comp_tokens),
        cache_hit=cache_hit,
    )


def _fit_document(content: str, max_tokens: int) -> str:
    """The start of a document or data file, saying how much of it is shown."""
    need = estimate_tokens(content)
    if need <= max_tokens:
        return content
    text = content.replace("\r\n", "\n").removesuffix("\n")
    total = text.count("\n") + 1

    def note(shown: int) -> str:
        return f"[not source code: lines 1-{shown} of {total}; max_tokens={need} shows all]"

    room = max(1, max_tokens - estimate_tokens(note(total)) - 2)
    head, _ = truncate_to_tokens(text, room, suffix="")
    return truncate_to_tokens(f"{note(head.count(chr(10)) + 1)}\n{head}", max_tokens)[0]


def _savings_pct(original: int, compacted: int) -> float:
    if original <= 0:
        return 0.0
    return round(max(0.0, (1.0 - (compacted / original)) * 100.0), 1)
