"""Release helper for .github/workflows/release.yml (stdlib only, Python 3.11+).

Usage:
    python .github/scripts/release_info.py version
        Print the package version; fail if pyproject.toml and __init__.py disagree.
    python .github/scripts/release_info.py notes OUT_FILE
        Write release notes for the current version to OUT_FILE and print the release title.

Notes come from docs/releases/v<version>.md when it exists (its first "# " line is the title).
Otherwise every CHANGELOG.txt section headed "<n>. v<version> — ..." is used.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SECTION_RE = re.compile(r"^\d+\. v(\S+) — (.+)$")


def package_version() -> str:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(pyproject["project"]["version"])
    init = (ROOT / "src" / "claude_token_saver_memory" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', init, re.MULTILINE)
    if not match or match.group(1) != version:
        found = match.group(1) if match else "missing"
        raise SystemExit(f"Version mismatch: pyproject.toml={version}, __init__.py={found}")
    return version


def changelog_sections(text: str, version: str) -> list[tuple[str, str]]:
    """Return (heading, body) for each CHANGELOG section of this version, in file order."""
    lines = text.splitlines()
    sections: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        m = _SECTION_RE.match(lines[i])
        # Section headings are upper-case and underlined; table-of-contents lines are not.
        underlined = i + 1 < len(lines) and set(lines[i + 1].strip()) == {"-"}
        if m and underlined and m.group(1) == version:
            heading = m.group(2)
            j = i + 2
            while j < len(lines) and not (
                _SECTION_RE.match(lines[j]) and j + 1 < len(lines) and set(lines[j + 1].strip()) == {"-"}
            ):
                j += 1
            sections.append((heading, "\n".join(lines[i + 2 : j]).strip()))
            i = j
        else:
            i += 1
    return sections


def build_notes(version: str) -> tuple[str, str]:
    """Return (title, markdown body)."""
    custom = ROOT / "docs" / "releases" / f"v{version}.md"
    if custom.is_file():
        text = custom.read_text(encoding="utf-8").strip()
        first, _, rest = text.partition("\n")
        if first.startswith("# "):
            return first[2:].strip(), rest.strip()
        return f"v{version}", text

    changelog = (ROOT / "CHANGELOG.txt").read_text(encoding="utf-8")
    sections = changelog_sections(changelog, version)
    if not sections:
        raise SystemExit(f"No CHANGELOG.txt section for v{version} and no docs/releases/v{version}.md")
    title = f"v{version} — {sections[0][0].capitalize()}"
    body = "\n\n".join(f"## {h.capitalize()}\n\n```text\n{b}\n```" for h, b in sections)
    return title, body + "\n\nFull history: `CHANGELOG.txt`."


def main(argv: list[str]) -> int:
    if len(argv) >= 1 and argv[0] == "version":
        print(package_version())
        return 0
    if len(argv) == 2 and argv[0] == "notes":
        title, body = build_notes(package_version())
        Path(argv[1]).write_text(body + "\n", encoding="utf-8")
        print(title)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
