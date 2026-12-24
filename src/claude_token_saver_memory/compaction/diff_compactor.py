"""Unified git diff compactor with lockfile/generated-file folding."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens

_NOISY_FILES_RE = re.compile(
    r"(?:^|/)(?:"
    r"package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|"
    r"Cargo\.lock|Gemfile\.lock|composer\.lock|go\.sum|"
    r".*\.min\.(?:js|css)|.*\.map"
    r")$",
    re.IGNORECASE,
)
_GIT_START_RE = re.compile(r"^diff --(?:git|cc|combined) ")
_GIT_PATHS_RE = re.compile(r'^diff --git (?:"a/.+"|a/.+) (?:"b/(.+)"|b/(.+))$')
_HUNK_RE = re.compile(r"^(@@+) ((?:-\d+(?:,\d+)? )+)\+\d+(?:,(\d+))? @@+")
_COMMIT_RE = re.compile(r"^(?:commit|From) [0-9a-f]{7,64}\b")
_MESSAGE_LINES = 12


class _Hunk:
    """Counts down the lines a hunk header announces, so `--- note` inside is read as an edit.

    A merge conflict (`@@@`) has one marker column for each parent.
    """

    def __init__(self, header: str) -> None:
        match = _HUNK_RE.match(header)
        self.columns = len(match[1]) - 1 if match else 1
        sizes = [part.partition(",")[2] or "1" for part in match[2].split()] if match else []
        self.old = [int(size) for size in sizes]
        self.new = int(match[3] or 1) if match else 0

    @property
    def is_open(self) -> bool:
        return self.new > 0 or any(size > 0 for size in self.old)

    def take(self, line: str) -> None:
        marks = line[: self.columns].ljust(self.columns)
        if line.startswith("\\"):  # "\\ No newline at end of file"
            return
        removed = "-" in marks
        self.new -= not removed
        for i, mark in enumerate(marks[: len(self.old)]):
            self.old[i] -= mark == ("-" if removed else " ")


def _change_note(sec_lines: list[str]) -> str:
    """Say what happened to the file itself, from git's header lines before the first hunk."""
    mode = ""
    for ln in sec_lines:
        if ln.startswith("old mode "):
            mode = ln.removeprefix("old mode ")
        if ln.startswith("new mode ") and mode:
            mode = f" [mode {mode} -> {ln.removeprefix('new mode ')}]"
        if ln.startswith("deleted file mode "):
            return " [deleted]"
        if ln.startswith("new file mode "):
            return " [new file]"
        if ln.startswith("rename from "):
            return f" [renamed from {ln.removeprefix('rename from ')}]{mode}"
        if ln.startswith("copy from "):
            return f" [copied from {ln.removeprefix('copy from ')}]{mode}"
    return mode


@dataclass
class _File:
    head: str
    body: list[str]  # hunk headers and +/- lines
    first: int  # lines of this file's section in the input, from 1
    last: int
    folded: bool = False  # lockfile, generated or binary: the head says it all
    is_message: bool = False  # text outside any file, such as a commit message


@dataclass
class _Section:
    first: int
    path: str | None  # None: text outside any file
    header: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    adds: int = 0
    dels: int = 0


def _unquote(name: str) -> str:
    """Undo git's quoting of unusual names (`caf\\303\\251` is `café`)."""
    try:
        return name.encode().decode("unicode_escape").encode("latin-1").decode("utf-8")
    except UnicodeError:
        return name


def _git_path(line: str) -> str:
    match = _GIT_PATHS_RE.match(line)  # handles paths with spaces
    if match:
        return _unquote(match[1]) if match[1] else match[2]
    if line.startswith("diff --git "):
        return line
    name = line.split(" ", 2)[2]  # diff --cc <path>
    return _unquote(name[1:-1]) if name.startswith('"') else name


def _plain_path(old: str, new: str) -> str:
    """File name from the `---` and `+++` lines of a diff without git headers."""
    names = [ln[4:].split("\t")[0].strip() for ln in (old, new)]
    names = [_unquote(n[1:-1]) if n.startswith('"') else n for n in names]
    if names[1] == "/dev/null":
        return names[0].removeprefix("a/")
    return names[1].removeprefix("b/") if names[0].startswith(("a/", "/dev/null")) else names[1]


def _split_sections(lines: list[str]) -> list[_Section]:
    sections: list[_Section] = []
    hunk: _Hunk | None = None

    def start(index: int, path: str | None) -> _Section:
        nonlocal hunk
        hunk = None
        sections.append(_Section(index + 1, path))
        return sections[-1]

    def is_plain_start(i: int) -> bool:
        return (
            lines[i].startswith("--- ")
            and i + 2 < len(lines)
            and lines[i + 1].startswith("+++ ")
            and lines[i + 2].startswith("@@")
        )

    for i, line in enumerate(lines):
        current = sections[-1] if sections else None
        inside = hunk is not None and hunk.is_open and line[:1] in {"", " ", "+", "-", "\\"}
        if not inside:
            if _GIT_START_RE.match(line):
                current = start(i, _git_path(line))
            elif is_plain_start(i) and (current is None or current.path is None or current.body):
                current = start(i, _plain_path(line, lines[i + 1]))
            elif _COMMIT_RE.match(line) or current is None:
                current = start(i, "diff" if line.startswith("@@") else None)
            elif current.path is None and line.startswith("@@"):
                current = start(i, "diff")
            if line.startswith("@@"):
                hunk = _Hunk(line)
                current.body.append(line)
                continue
        if hunk is None:
            current.header.append(line)
            continue
        if inside:
            hunk.take(line)
        marks = line[: hunk.columns]
        if marks.strip(" +-") or line == "-- ":  # "-- " starts the signature of an e-mailed patch
            continue
        if "+" in marks or "-" in marks:
            current.body.append(line)
            current.adds += "+" in marks
            current.dels += "+" not in marks
    return sections


def _message(header: list[str]) -> str:
    text = [ln.strip() for ln in header if ln.strip(" =") and not ln.startswith("Index: ")]
    more = [f"[+{len(text) - _MESSAGE_LINES} lines]"] if len(text) > _MESSAGE_LINES else []
    return "\n".join([*(ln[:200] for ln in text[:_MESSAGE_LINES]), *more])


def _parse_files(lines: list[str]) -> list[_File]:
    sections = _split_sections(lines)
    ends = [*(section.first - 1 for section in sections[1:]), len(lines)]
    files: list[_File] = []
    for section, end in zip(sections, ends, strict=True):
        path, first = section.path, section.first
        if path is None:
            if message := _message(section.header):
                files.append(_File(message, [], first, end, is_message=True))
            continue
        counts = f"+{section.adds}/-{section.dels}"
        note = _change_note(section.header)
        if _NOISY_FILES_RE.search(path):
            head = f"diff --git {path} [folded lockfile/generated: {counts} lines]{note}"
            files.append(_File(head, [], first, end, folded=True))
        elif any(ln.startswith("Binary files ") for ln in section.header):
            head = f"diff --git {path} [binary file changed]{note}"
            files.append(_File(head, [], first, end, folded=True))
        else:
            files.append(_File(f"### {path} ({counts}){note}", section.body, first, end))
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

    total = sum(1 for f in files if not f.is_message)

    def title(cut: int) -> str:
        return (
            f"# Cut to fit max_tokens={max_tokens}: {cut} of {total} files shortened; "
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
        heads = [f.head for f in sorted(files, key=lambda f: f.folded) if not f.is_message]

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
