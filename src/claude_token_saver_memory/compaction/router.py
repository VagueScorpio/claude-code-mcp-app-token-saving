"""Compaction dispatcher integrating AST caching, log folding, and diff compaction."""

from __future__ import annotations

import re
from dataclasses import dataclass

from claude_token_saver_memory.compaction import ast_typescript  # noqa: F401  (registers TS/JS)
from claude_token_saver_memory.compaction.ast_python import (
    detect_code_language,
    skeletonize_code,
)
from claude_token_saver_memory.compaction.diff_compactor import compact_git_diff
from claude_token_saver_memory.compaction.log_folder import fold_log_output
from claude_token_saver_memory.config import DEFAULT_COMPACT_MAX_TOKENS
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.files import compute_bytes_sha256
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

# Bump when skeleton output changes, so outlines cached by an older version are rebuilt.
# Cache key: "<language>:v<SKELETON_FORMAT>:<LF-normalized sha256>".
SKELETON_FORMAT = 2

_CODE_EXTS = (
    ".py", ".pyi", ".pyw", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    ".cs", ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".rb", ".php",
)
_DIFF_RE = re.compile(r"(?:^diff --git |^@@ -\d+,\d+ \+\d+,\d+ @@)", re.MULTILINE)
_LOG_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|^=+\s*FAILURES\s*=+|\bPASSED\b|\bFAILED\b|"
    r"\x1b\[[0-9;]*m|error\[E\d+\]|npm ERR!|pytest)",
    re.MULTILINE,
)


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

    if _DIFF_RE.search(content):
        return "diff"
    if _LOG_RE.search(content):
        return "log"
    return "code"


def compact_artifact_content(
    *,
    content: str,
    kind: str = "auto",
    file_path: str | None = None,
    max_tokens: int = DEFAULT_COMPACT_MAX_TOKENS,
    store: MemoryStore | None = None,
) -> CompactResult:
    """Compact source code, logs, or diffs with SHA-256 AST skeleton caching."""
    resolved_kind = detect_artifact_kind(content, file_path) if kind == "auto" else kind.lower()
    if resolved_kind not in {"code", "log", "diff"}:
        raise ValueError(f"Invalid kind '{kind}'. Expected 'auto', 'code', 'log', or 'diff'.")

    original_tokens = estimate_tokens(content)
    lang: str | None = None
    cache_hit = False
    metric_event = f"compact_artifact_{resolved_kind}"
    metric_recorded = False

    if resolved_kind == "code":
        content_hash = compute_bytes_sha256(content.encode("utf-8", errors="replace"))
        language = detect_code_language(file_path, content)
        cached = (
            store.get_cached_artifact(f"{language}:v{SKELETON_FORMAT}:{content_hash}") if store else None
        )
        if cached is not None and cached.language == language:
            compacted, _ = truncate_to_tokens(cached.compacted_content, max_tokens)
            lang = cached.language
            cache_hit = True
            metric_event = "compact_artifact_cache_hit"
        else:
            full_skeleton, lang = skeletonize_code(content, file_path=file_path, language=language)
            compacted, _ = truncate_to_tokens(full_skeleton, max_tokens)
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


def _savings_pct(original: int, compacted: int) -> float:
    if original <= 0:
        return 0.0
    return round(max(0.0, (1.0 - (compacted / original)) * 100.0), 1)
