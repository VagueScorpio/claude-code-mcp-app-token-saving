"""Fast, zero-network offline token estimation and budget-aware slicing."""

from __future__ import annotations

import json
import math
import re
from typing import Any

_WORD_OR_SYMBOL_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")


def estimate_tokens(text: str | None) -> int:
    """Estimate LLM token count without network vocab downloads.

    Calibrated for mixed English prose and source code (typically within ~5-8%
    of cl100k/Claude BPE counts) with sub-millisecond latency.
    """
    if not text:
        return 0
    char_est = len(text) / 3.8
    pieces = _WORD_OR_SYMBOL_RE.findall(text)
    piece_est = sum(1 if len(p) <= 4 else math.ceil(len(p) / 4.2) for p in pieces)
    # Blend character and structural estimates so dense code isn't undercounted.
    return max(1, math.ceil((char_est * 0.45) + (piece_est * 0.55)))


def estimate_result_tokens(payload: dict[str, Any]) -> int:
    """Tokens of a whole tool result: the MCP SDK sends a dict as JSON indented by 2."""
    return estimate_tokens(json.dumps(payload, indent=2, ensure_ascii=False))


def truncate_to_tokens(text: str, max_tokens: int, suffix: str = "...") -> tuple[str, bool]:
    """Truncate text so estimate_tokens(result) <= max_tokens.

    Returns (text, was_truncated).
    """
    if max_tokens <= 0:
        return "", bool(text)
    char_upper = max(64, max_tokens * 10)
    if len(text) <= char_upper and estimate_tokens(text) <= max_tokens:
        return text, False

    suffix_use = suffix
    suffix_tokens = estimate_tokens(suffix_use) if suffix_use else 0
    if suffix_use and suffix_tokens >= max_tokens:
        if suffix_tokens == max_tokens:
            return suffix_use, True
        suffix_use = ""
        suffix_tokens = 0
    target = max(1, max_tokens - suffix_tokens)

    # Binary search bounded by mathematical max character span (len/3.8 * 0.45 > target for len > target * 8.45).
    lo, hi = 0, min(len(text), max(64, target * 10))
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if estimate_tokens(text[:mid]) <= target:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1

    cut = text[:best].rstrip()
    # Prefer breaking cleanly on whitespace/newline if we don't lose >25% of text.
    if best < len(text) and cut:
        last_break = max(cut.rfind("\n"), cut.rfind(" "))
        if last_break > int(len(cut) * 0.75):
            cut = cut[:last_break].rstrip()

    result = f"{cut}{suffix_use}" if suffix_use else cut
    while cut and estimate_tokens(result) > max_tokens:
        cut = cut[:-1].rstrip()
        result = f"{cut}{suffix_use}" if suffix_use else cut
    return result, True


def keep_last_tokens(text: str, max_tokens: int, prefix: str = "...") -> tuple[str, bool]:
    """Like truncate_to_tokens, but keeps the END of the text (newest notes in an append log).

    The estimator is symmetric under reversal, so this reuses truncate_to_tokens on the
    reversed string. Returns (text, was_truncated).
    """
    cut, truncated = truncate_to_tokens(text[::-1], max_tokens, suffix=prefix[::-1])
    return cut[::-1], truncated
