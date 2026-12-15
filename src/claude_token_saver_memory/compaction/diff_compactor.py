"""Unified git diff compactor with lockfile/generated-file folding."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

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


@dataclass
class _File:
    head: str
    body: list[str]  # hunk headers and +/- lines
    first: int  # lines of this file's section in the input, from 1
    last: int
    folded: bool = False  # lockfile, generated or binary: the head says it all


def _parse_files(lines: list[str]) -> list[_File]:
    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    if not starts or starts[0] != 0:
        starts.insert(0, 0)  # text before the first file, or a diff without git headers
    files: list[_File] = []
    for start, end in zip(starts, [*starts[1:], len(lines)], strict=True):
        section = lines[start:end]
        path = "diff"
        if section[0].startswith("diff --git "):
            header = _DIFF_HEADER_RE.match(section[0])  # handles paths with spaces
            path = header.group(2) if header else section[0]
        body, adds, dels = _hunk_lines(section)
        note = _change_note(section)
        if _NOISY_FILES_RE.search(path):
            head = f"diff --git {path} [folded lockfile/generated: +{adds}/-{dels} lines]{note}"
            files.append(_File(head, [], start + 1, end, folded=True))
        elif any(ln.startswith("Binary files ") for ln in section):
            head = f"diff --git {path} [binary file changed]{note}"
            files.append(_File(head, [], start + 1, end, folded=True))
        else:
            files.append(_File(f"### {path} (+{adds}/-{dels}){note}", body, start + 1, end))
    return files


def _largest(high: int, fits: Callable[[int], bool]) -> int:
    """Largest n in 0..high for which fits(n) holds (0 if none does)."""
    low = 0
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def _fit_files(files: list[_File], max_tokens: int, need: int) -> str:
    """Name every file, show whole the files that fit, and say where the other changes are."""

    def title(cut: int) -> str:
        return (
            f"# Cut to fit max_tokens={max_tokens}: {cut} of {len(files)} files shortened; "
            f"max_tokens={need} shows all."
        )

    def render(shown: dict[int, int]) -> str:
        out: list[str] = []
        cut = 0
        for i, file in enumerate(files):
            count = shown.get(i, 0)
            where = ""
            if count < len(file.body):
                cut += 1
                where = f" [cut: lines {file.first}-{file.last}]"
            out += [file.head + where, *file.body[:count]]
        return "\n".join([title(cut), *out])

    base = estimate_tokens(render({}))
    if base > max_tokens:
        # Not even the names fit: name as many as possible, source files first.
        heads = [f.head for f in sorted(files, key=lambda f: f.folded)]

        def names(count: int) -> str:
            rest = len(heads) - count
            more = [f"[+{rest} more files]"] if rest else []
            return "\n".join([title(sum(1 for f in files if f.body)), *heads[:count], *more])

        count = _largest(len(heads), lambda n: estimate_tokens(names(n)) <= max_tokens)
        return truncate_to_tokens(names(count), max_tokens)[0]

    # Smallest first, so that as many files as possible are whole.
    costs = {i: estimate_tokens("\n".join(f.body)) + 1 for i, f in enumerate(files) if f.body}
    shown: dict[int, int] = {}
    used = base
    for i in sorted(costs, key=lambda i: costs[i]):
        if used + costs[i] > max_tokens:
            break
        shown[i] = len(files[i].body)
        used += costs[i]
    # The first file that does not fit gets what is left.
    partial = next((i for i in costs if i not in shown), None)
    if partial is not None:
        body = files[partial].body
        room = max_tokens - used - 1
        count = _largest(len(body), lambda n: estimate_tokens("\n".join(body[:n])) <= room)
        if count > 1:  # a hunk header alone says nothing
            shown[partial] = count
    result = render(shown)
    while shown and estimate_tokens(result) > max_tokens:  # sums of estimates are not exact
        shown.popitem()
        result = render(shown)
    return result


def compact_git_diff(content: str, max_tokens: int = 600) -> str:
    """Compress a unified git diff while preserving file paths, hunk headers, and key edits."""
    # Only newlines end a line here: splitlines() would also split on form feeds and U+2028.
    lines = content.replace("\r\n", "\n").removesuffix("\n").split("\n")
    if lines == [""]:
        return ""
    files = _parse_files(lines)
    full = "\n\n".join("\n".join([f.head, *f.body]) for f in files)
    need = estimate_tokens(full)
    return full if need <= max_tokens else _fit_files(files, max_tokens, need)
