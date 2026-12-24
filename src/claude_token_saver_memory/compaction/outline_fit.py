"""Fit a code outline into max_tokens without silently dropping definitions.

Order of steps: the whole outline if it fits; else without docstrings and `...` stubs; else the
start of that, followed by the definitions that were cut, each with its line in the source file.
"""

from __future__ import annotations

import re

from claude_token_saver_memory.compaction.ast_python import TYPED_MEMBER_RE
from claude_token_saver_memory.config import (
    COMPACT_OUTLINE_MAX_TOKENS,
    COMPACT_OUTLINE_SIGNATURE_TOKENS,
    DEFAULT_COMPACT_MAX_TOKENS,
)
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

_KEYWORD_DEF_RE = re.compile(
    r"^\s*(?:(?:\[[^\]]*\]|@[\w.]+(?:\([^)]*\))?)\s*)*"  # attributes, decorators
    r"(?:(?:pub(?:\([^)]*\))?|public|private|protected|internal|static|sealed|abstract|partial|"
    r"virtual|override|readonly|final|async|unsafe|extern(?:\s+\"\w+\")?|const|new|export|default|"
    r"declare|data|open|inner|inline|annotation|value|file|ref|typedef|template\s*<[^>]*>)\s+)*"
    r"(?:(?:def|class|function|interface|enum|type|struct|trait|fn|func|record|class_name|signal)\s+)+"
    r"(?:(?<=func )\([^)]*\)\s*)?"  # Go: func (r *Repo) Save
    r"(?!(?:is|in|or|and|not|for|from|import|as|of|if)\b)"
    r"([A-Za-z_$][\w$]*(?:-[\w$]+)*)"  # PowerShell: Verb-Noun
)
_MEMBER_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|readonly|abstract|override|get|set|"
    r"export|default|declare)\s+)*\*?\s*([A-Za-z_$][\w$]*)\s*[<(]"
)
_NOT_NAMES = frozenset(
    {"if", "for", "while", "switch", "catch", "return", "with", "elif", "else", "super", "new"}
)
_LINE_NO_RE = re.compile(r"^L(\d+): ")
_FILLER_RE = re.compile(r"^\s*(?:\.\.\.|# \.\.\. \(\d+ lines omitted\))\s*$")
_NAMES_LABEL = "# Not shown (name:line): "
_PY_DOC_RE = re.compile(r"^\s*[rRbBuU]?(\"\"\"|''')")


def _def_name(line: str) -> str | None:
    """Name defined on an outline or source line, if any."""
    text = _LINE_NO_RE.sub("", line)
    found = _KEYWORD_DEF_RE.match(text)
    if found:
        return found.group(1)
    member = _MEMBER_RE.match(text)
    if member and member.group(1) not in _NOT_NAMES and text.rstrip().endswith(("{ ... }", ":")):
        return member.group(1)
    typed = TYPED_MEMBER_RE.match(text)
    if typed:
        return typed.group("method") or typed.group("property")
    return None


def _dense_lines(outline: str) -> list[str]:
    """Outline lines without docstrings, JSDoc blocks and `...` stubs."""
    kept: list[str] = []
    closing: str | None = None
    for line in outline.split("\n"):
        if closing is not None:
            if closing in line:
                closing = None
            continue
        if _FILLER_RE.match(line):
            continue
        stripped = _LINE_NO_RE.sub("", line).strip()
        doc = _PY_DOC_RE.match(stripped)
        if doc:
            if stripped.count(doc.group(1)) < 2:
                closing = doc.group(1)
            continue
        if stripped.startswith("/**"):
            if "*/" not in stripped:
                closing = "*/"
            continue
        kept.append(line)
    return kept


def _source_lines(source: str, names: list[str]) -> list[int | None]:
    """Line number of each definition, matched in order against the source."""
    defs = [
        (name, number)
        for number, line in enumerate(source.split("\n"), start=1)  # as editors count, unlike splitlines()
        if (name := _def_name(line))
    ]
    found: list[int | None] = []
    cursor = 0
    for name in names:
        for idx in range(cursor, len(defs)):
            if defs[idx][0] == name:
                found.append(defs[idx][1])
                cursor = idx + 1
                break
        else:
            found.append(None)
    return found


def _header(cut: int, limit: int, need: int) -> str:
    return f"# Cut to fit max_tokens={limit}: {cut} more definitions; max_tokens={need} shows all."


def _footer(hidden: list[tuple[str, int | None]], limit: int, need: int, room: int) -> str | None:
    header = _header(len(hidden), limit, need)
    if estimate_tokens(header) > room:
        return None
    names: list[str] = []
    best = header
    for name, number in hidden:
        names.append(f"{name}:{number}" if number else name)
        rest = len(hidden) - len(names)
        text = f"{header}\n{_NAMES_LABEL}{', '.join(names)}" + (
            f", +{rest} more" if rest else ""
        )
        if estimate_tokens(text) > room:
            break
        best = text
    return best


def fit_outline(outline: str, source: str, max_tokens: int) -> str:
    """Return the outline within max_tokens, saying what was cut and where it is.

    max_tokens <= 0 picks the size: the default, or as much as naming every definition takes.
    """
    auto = max_tokens <= 0
    if auto:
        max_tokens = DEFAULT_COMPACT_MAX_TOKENS
    need = estimate_tokens(outline)
    if need <= max_tokens:
        return outline
    lines = _dense_lines(outline)
    dense = "\n".join(lines)
    if estimate_tokens(dense) <= max_tokens:
        return dense

    def_rows = [(i, name) for i, line in enumerate(lines) if (name := _def_name(line))]
    numbers = _source_lines(source, [name for _, name in def_rows])
    defs = [(i, name, number) for (i, name), number in zip(def_rows, numbers, strict=True)]

    def every_name(count: int) -> str:
        """The footer for an outline cut after `count` lines, however long it gets."""
        hidden = [(name, number) for i, name, number in defs if i >= count]
        listed = ", ".join(f"{name}:{number}" if number else name for name, number in hidden)
        return f"{_header(len(hidden), max_tokens, need)}\n{_NAMES_LABEL}{listed}"

    if auto:
        wanted = estimate_tokens(every_name(0)) + COMPACT_OUTLINE_SIGNATURE_TOKENS
        max_tokens = min(max(max_tokens, wanted), COMPACT_OUTLINE_MAX_TOKENS)
        if need <= max_tokens:
            return outline
        if estimate_tokens(dense) <= max_tokens:
            return dense

    def head(count: int) -> str:
        return "\n".join(lines[:count])

    # Names first: the start of the outline gets what a full list of the cut names leaves over.
    # If not every name fits anyway, it takes up to half.
    all_named = estimate_tokens(every_name(0)) <= max_tokens

    def fits(count: int) -> bool:
        if all_named:
            return estimate_tokens(f"{head(count)}\n{every_name(count)}") < max_tokens
        return estimate_tokens(head(count)) <= max_tokens // 2

    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    shown = lo

    def build(count: int) -> str | None:
        hidden = [(name, number) for i, name, number in defs if i >= count]
        text = head(count)
        room = max_tokens - estimate_tokens(text) - 1
        while room > 0:
            footer = _footer(hidden, max_tokens, need, room)
            if footer is None:
                return None
            out = f"{text}\n{footer}" if text else footer
            if estimate_tokens(out) <= max_tokens:
                return out
            room -= 2
        return None

    result = build(shown)
    if result is None:
        return truncate_to_tokens(dense, max_tokens)[0]
    return result
