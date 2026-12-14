"""Unified git diff compactor with lockfile/generated-file folding."""

from __future__ import annotations

import re

from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

_NOISY_FILES_RE = re.compile(
    r"(?:^|/)(?:"
    r"package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|"
    r"Cargo\.lock|Gemfile\.lock|composer\.lock|go\.sum|"
    r".*\.min\.(?:js|css)|.*\.map"
    r")$",
    re.IGNORECASE,
)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+) b/(.+)$")


def _hunk_lines(sec_lines: list[str]) -> tuple[list[str], int, int]:
    """Return (kept @@/+/- lines, adds, dels). `+++`/`---` are file headers only before the
    first `@@`; inside a hunk they are real edits (e.g. a removed `-- SQL comment`)."""
    kept: list[str] = []
    adds = dels = 0
    in_hunk = False
    for ln in sec_lines:
        if ln.startswith("@@"):
            in_hunk = True
            kept.append(ln)
        elif not in_hunk:
            continue
        elif ln.startswith("+"):
            adds += 1
            kept.append(ln)
        elif ln.startswith("-"):
            dels += 1
            kept.append(ln)
    return kept, adds, dels


def _change_note(sec_lines: list[str]) -> str:
    """Say what happened to the file itself, from git's header lines before the first hunk."""
    for ln in sec_lines:
        if ln.startswith("@@"):
            break
        if ln.startswith("deleted file mode "):
            return " [deleted]"
        if ln.startswith("new file mode "):
            return " [new file]"
        if ln.startswith("rename from "):
            return f" [renamed from {ln.removeprefix('rename from ')}]"
        if ln.startswith("copy from "):
            return f" [copied from {ln.removeprefix('copy from ')}]"
    return ""


def compact_git_diff(content: str, max_tokens: int = 600) -> str:
    """Compress a unified git diff while preserving file paths, hunk headers, and key edits."""
    lines = content.replace("\r\n", "\n").splitlines()
    if not lines:
        return ""

    sections: list[tuple[str, list[str]]] = []
    current_file = "diff"
    current_lines: list[str] = []

    for line in lines:
        if line.startswith("diff --git "):
            if current_lines:
                sections.append((current_file, current_lines))
            header = _DIFF_HEADER_RE.match(line)  # handles paths with spaces
            current_file = header.group(2) if header else line
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_file, current_lines))

    compacted_blocks: list[str] = []
    for file_path, sec_lines in sections:
        hunk_lines, adds, dels = _hunk_lines(sec_lines)
        note = _change_note(sec_lines)

        if _NOISY_FILES_RE.search(file_path):
            compacted_blocks.append(
                f"diff --git {file_path} [folded lockfile/generated: +{adds}/-{dels} lines]{note}"
            )
            continue

        if any(ln.startswith("Binary files ") for ln in sec_lines):
            compacted_blocks.append(f"diff --git {file_path} [binary file changed]{note}")
            continue

        compacted_blocks.append("\n".join([f"### {file_path} (+{adds}/-{dels}){note}", *hunk_lines]))

    full = "\n\n".join(compacted_blocks)
    if estimate_tokens(full) <= max_tokens:
        return full

    # If still over budget, summarize remaining files after fitting the first ones.
    fitted: list[str] = []
    used = 0
    overflow_files: list[str] = []
    for block in compacted_blocks:
        cost = estimate_tokens(block)
        if fitted and used + cost > max_tokens - 25:
            first_line = block.splitlines()[0]
            overflow_files.append(first_line)
            continue
        fitted.append(block)
        used += cost

    if overflow_files:
        fitted.append(f"[additional changed files omitted for budget: {', '.join(overflow_files[:10])}]")

    result = "\n\n".join(fitted)
    result, _ = truncate_to_tokens(result, max_tokens)
    return result
