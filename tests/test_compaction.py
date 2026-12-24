"""Tests for Tree-sitter Python AST skeletonization, caching, log folding, and diff compaction."""

from __future__ import annotations

import ast
import re
import time
from pathlib import Path

import pytest

from claude_token_saver_memory.compaction.router import compact_artifact_content
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider

SAMPLE_PYTHON = '''"""Order processing module."""

from dataclasses import dataclass
from typing import Iterable

DEFAULT_TAX_RATE = 0.0825


@dataclass
class LineItem:
    """Single item in an order."""
    sku: str
    price_cents: int
    qty: int = 1


class OrderCalculator:
    """Computes totals, discounts, and taxes."""

    def calculate_total(self, items: Iterable[LineItem], discount_pct: float = 0.0) -> int:
        """Return total order price in cents after discount and tax."""
        subtotal = 0
        for item in items:
            if item.qty < 0:
                raise ValueError("negative quantity")
            subtotal += item.price_cents * item.qty
        discounted = int(round(subtotal * (1.0 - discount_pct)))
        tax = int(round(discounted * DEFAULT_TAX_RATE))
        total = discounted + tax
        if total < 0:
            return 0
        return total

    async def persist_order(self, order_id: str, total_cents: int) -> bool:
        """Persist computed order total."""
        payload = {"order_id": order_id, "total_cents": total_cents}
        records = [payload for _ in range(5)]
        return len(records) > 0
'''


def test_python_ast_skeletonizer_keeps_signatures_and_caches(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=NullEmbeddingProvider())

    first = compact_artifact_content(
        content=SAMPLE_PYTHON,
        kind="auto",
        file_path="src/orders.py",
        store=store,
    )
    assert first.kind == "code"
    assert first.language == "python"
    assert first.cache_hit is False
    assert first.compacted_tokens < first.original_tokens
    assert "class OrderCalculator:" in first.compacted_content
    assert "def calculate_total(" in first.compacted_content
    assert "async def persist_order(" in first.compacted_content
    assert "Return total order price in cents" in first.compacted_content
    assert "discounted = int(round" not in first.compacted_content

    second = compact_artifact_content(
        content=SAMPLE_PYTHON,
        kind="auto",
        file_path="src/orders.py",
        store=store,
    )
    assert second.cache_hit is True
    assert second.compacted_content == first.compacted_content


def test_python_skeleton_keeps_definitions_inside_if_try_with_blocks() -> None:
    src = (
        "import sys\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from x import Y\n"
        "if sys.platform == 'win32':\n"
        "    def win_only(a):\n"
        "        return a\n"
        "else:\n"
        "    pass\n"
        "try:\n"
        "    import ujson as json\n"
        "except ImportError:\n"
        "    import json\n"
        "if __name__ == '__main__':\n"
        "    run()\n"
        "def top():\n"
        "    return 1\n"
    )
    out = compact_artifact_content(content=src, kind="code", file_path="m.py").compacted_content
    ast.parse(out)
    for kept in ("if TYPE_CHECKING:", "from x import Y", "def win_only(a):", "else:",
                 "import ujson as json", "except ImportError:", "import json", "def top():"):
        assert kept in out, kept
    assert "__main__" not in out and "return a" not in out


def test_skeleton_cache_key_is_versioned(tmp_path: Path) -> None:
    from claude_token_saver_memory.compaction.router import SKELETON_FORMAT
    from claude_token_saver_memory.files import compute_bytes_sha256

    store = MemoryStore(tmp_path / "v.db", embedder=NullEmbeddingProvider())
    sha = compute_bytes_sha256(SAMPLE_PYTHON.encode("utf-8"))
    # An outline cached under the old unversioned key must not be served.
    store.put_cached_artifact(file_hash=f"python:{sha}", file_path="o.py", language="python",
                              compacted_content="STALE", original_tokens=1, compacted_tokens=1)
    res = compact_artifact_content(content=SAMPLE_PYTHON, file_path="o.py", store=store)
    assert res.cache_hit is False and "STALE" not in res.compacted_content
    assert store.get_cached_artifact(f"python:v{SKELETON_FORMAT}:{sha}") is not None


def test_python_ast_docstring_truncation_preserves_valid_quotes() -> None:
    tricky_py = (
        '"""' + ("M" * 400) + '"""\n\n'
        "class Service:\n"
        "    '''First summary line.\n\n    " + ("D" * 350) + "'''\n"
        "    def run(self) -> None:\n"
        "        '" + ("S" * 350) + "'\n"
        "        return None\n"
    )
    res = compact_artifact_content(content=tricky_py, kind="code", file_path="svc.py", max_tokens=600)
    # Output must remain syntactically valid Python with matching delimiters and capped length
    ast.parse(res.compacted_content)
    assert "'''First summary line. ...'''" in res.compacted_content
    assert len(res.compacted_content) < 650


def test_log_folder_strips_ansi_folds_passes_and_deduplicates_errors() -> None:
    noisy_log = "\n".join(
        [
            "\x1b[32mtests/test_a.py::test_1 PASSED [ 10%]\x1b[0m",
            "\x1b[32mtests/test_a.py::test_2 PASSED [ 20%]\x1b[0m",
            "\x1b[32mtests/test_a.py::test_3 PASSED [ 30%]\x1b[0m",
            "Traceback (most recent call last):",
            '  File "/usr/lib/python3.12/site-packages/pytest/runner.py", line 99, in run',
            '  File "C:\\venv\\Lib\\site-packages\\pluggy\\_callers.py", line 42, in call',
            '  File "src/auth.py", line 18, in verify_token',
            "\x1b[31mValueError: invalid JWT signature at 0x7f9a12bc\x1b[0m",
            "\x1b[31mValueError: invalid JWT signature at 0x7f9a12ff\x1b[0m",
            "\x1b[31mValueError: invalid JWT signature at 0x7f9a1300\x1b[0m",
            "1 failed, 3 passed in 0.42s",
        ]
    )
    res = compact_artifact_content(content=noisy_log, kind="log", max_tokens=200)
    assert res.kind == "log"
    assert "\x1b[" not in res.compacted_content
    assert "[folded 3 passing test lines]" in res.compacted_content
    assert "[collapsed 2 internal/library stack frames]" in res.compacted_content
    assert 'File "src/auth.py", line 18' in res.compacted_content
    assert "(x3)" in res.compacted_content
    assert "1 failed, 3 passed" in res.compacted_content


def test_log_folder_preserves_python_offending_line_and_js_rust_frames() -> None:
    py_and_js_log = "\n".join(
        [
            *[f"INFO verbose setup step {i}" for i in range(12)],
            "Traceback (most recent call last):",
            '  File "src/app.py", line 10, in main',
            "    result = 1 / 0",
            "           ~~^~~",
            "ZeroDivisionError: division by zero",
            "TypeError: Cannot read properties of undefined",
            "    at verifySession (src/session.ts:42:13)",
            "    at Object.<anonymous> (/app/node_modules/vitest/runner.js:10:5)",
            "  --> src/lib.rs:27:9",
            *[f"INFO post-crash step {i}" for i in range(8)],
        ]
    )
    res = compact_artifact_content(content=py_and_js_log, kind="log", max_tokens=400)
    out = res.compacted_content
    assert '  File "src/app.py", line 10, in main\n    result = 1 / 0\n           ~~^~~\nZeroDivisionError' in out
    assert "at verifySession (src/session.ts:42:13)" in out
    assert "--> src/lib.rs:27:9" in out
    assert "node_modules" not in out


def test_log_folder_keeps_error_lines_that_name_library_paths() -> None:
    log = "\n".join(
        [
            "Traceback (most recent call last):",
            '  File "src/app.py", line 3, in <module>',
            '  File "/venv/lib/python3.12/site-packages/foo/core.py", line 9, in raiseError',
            "ImportError: cannot import name 'X' from 'foo' (/venv/lib/python3.12/site-packages/foo/__init__.py)",
            "Error: Cannot find module 'left-pad' (required from /app/node_modules/x/index.js)",
        ]
    )
    out = compact_artifact_content(content=log, kind="log", max_tokens=400).compacted_content
    assert "ImportError: cannot import name 'X'" in out
    assert "Cannot find module 'left-pad'" in out
    assert "[collapsed 1 internal/library stack frames]" in out
    assert "foo/core.py" not in out


def test_log_folder_keeps_final_summary_when_over_budget() -> None:
    log = "\n".join(
        [f"FAILED tests/test_{i}.py::test_x - AssertionError: value {i} wrong" for i in range(200)]
        + ["=== 200 failed, 3 passed in 9.1s ==="]
    )
    res = compact_artifact_content(content=log, kind="log", max_tokens=300)
    assert "200 failed, 3 passed" in res.compacted_content
    assert "FAILED tests/test_0.py" in res.compacted_content
    assert "[... log cut to fit token budget ...]" in res.compacted_content
    assert res.compacted_tokens <= 300


def test_diff_compactor_folds_lockfiles_and_keeps_code_hunks() -> None:
    sample_diff = """diff --git a/uv.lock b/uv.lock
index 1111111..2222222 100644
--- a/uv.lock
+++ b/uv.lock
@@ -1,5 +1,5 @@
-version = "1.0.0"
+version = "1.0.1"
-hash = "aaaa"
+hash = "bbbb"
diff --git a/src/auth.py b/src/auth.py
index 3333333..4444444 100644
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,6 +10,7 @@ class AuthService:
     def verify_token(self, token: str):
-        return None
+        if not token:
+            return None
"""
    res = compact_artifact_content(content=sample_diff, kind="auto", max_tokens=200)
    assert res.kind == "diff"
    assert "folded lockfile/generated" in res.compacted_content
    assert "### src/auth.py" in res.compacted_content
    assert "+        if not token:" in res.compacted_content


def test_diff_compactor_keeps_edits_that_look_like_file_headers() -> None:
    diff = (
        "diff --git a/q.sql b/q.sql\n"
        "--- a/q.sql\n"
        "+++ b/q.sql\n"
        "@@ -1,3 +1,2 @@\n"
        "--- old comment\n"
        "-SELECT 1;\n"
        "+SELECT 2;\n"
        "++++counter\n"
    )
    out = compact_artifact_content(content=diff, kind="diff", max_tokens=400).compacted_content
    assert "### q.sql (+2/-2)" in out
    assert "--- old comment" in out and "++++counter" in out
    assert "--- a/q.sql" not in out and "+++ b/q.sql" not in out


    spaced = "diff --git a/my file.py b/my file.py\n@@ -1 +1 @@\n-a\n+b\n"
    assert "### my file.py (+1/-1)" in compact_artifact_content(content=spaced, kind="diff").compacted_content


def test_artifact_cache_keys_by_language_and_txt_not_forced_to_log(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "cache_lang.db", embedder=NullEmbeddingProvider())
    constants_py = "MAX_RETRIES = {\n    'read': 3,\n    'write': 5,\n}\n"

    # Without file_path, constants-only snippet falls back to generic
    generic_res = compact_artifact_content(content=constants_py, kind="code", store=store)
    assert generic_res.language == "generic"

    # Subsequent call WITH .py file_path must NOT hit the generic cache entry
    py_res = compact_artifact_content(
        content=constants_py,
        kind="code",
        file_path="constants.py",
        store=store,
    )
    assert py_res.language == "python"
    assert py_res.cache_hit is False
    assert "MAX_RETRIES = ..." in py_res.compacted_content

    # Plain requirements.txt must not be misclassified as a log
    reqs = "mcp>=1.2.0\nnumpy>=1.26.0\nfastembed>=0.4.0\n"
    req_res = compact_artifact_content(content=reqs, kind="auto", file_path="requirements.txt")
    assert req_res.kind == "code"
    assert req_res.compacted_content == reqs


def test_huge_file_without_declarations_gets_a_note_and_a_capped_head() -> None:
    from claude_token_saver_memory.compaction.ast_python import (
        NO_DECLARATIONS_NOTE,
        skeletonize_generic,
    )
    from claude_token_saver_memory.config import GENERIC_FALLBACK_MAX_TOKENS
    from claude_token_saver_memory.tokens import estimate_tokens

    small = "a=1;b=2;\nc=3;\n"
    assert skeletonize_generic(small) == small  # small files are unchanged

    huge = "x" * 200 + ";" + ("a=1;b=2;c=3;" * 20000)
    out = skeletonize_generic(huge)
    assert out.startswith(NO_DECLARATIONS_NOTE + "\n" + "x" * 50)
    assert estimate_tokens(out) <= GENERIC_FALLBACK_MAX_TOKENS + 20


def test_compact_artifact_opens_at_most_two_connections(monkeypatch, tmp_path, embedder) -> None:
    """A cache miss is one read plus one write (outline and metric together); a hit is the same."""
    from claude_token_saver_memory.db import store as store_mod

    store = MemoryStore(db_path=tmp_path / "m.db", embedder=embedder)
    opened: list[int] = []
    real_open = store_mod.open_connection

    def counting_open(*args, **kwargs):
        opened.append(1)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(store_mod, "open_connection", counting_open)
    code = "def f(x):\n    return x + 1\n"
    for expected_hit in (False, True):
        opened.clear()
        res = compact_artifact_content(content=code, kind="code", file_path="a.py", store=store)
        assert res.cache_hit is expected_hit
        assert len(opened) == 2

    with store._connect() as (conn, _):  # noqa: SLF001
        events = [r["event_type"] for r in conn.execute("SELECT event_type FROM token_metrics")]
    assert sorted(events) == ["compact_artifact_cache_hit", "compact_artifact_code"]


@pytest.mark.parametrize(
    "line",
    [
        "2026-01-01 10:00:00 ERROR db connection refused",
        "main.c:4:5: error: 'x' undeclared",
        "a.cpp(3): error C2065: 'x': undeclared identifier",
        "fatal: not a git repository",
        "fatal error: foo.h: No such file or directory",
        "main.o: undefined reference to `foo'",
        "2026-01-01 CRITICAL disk full",
        "[error] worker exited",
        'time=10:00 level=error msg="boom"',
        '{"level":"error","msg":"boom"}',
        "npm error code ERESOLVE",
        "npm ERR! code ERESOLVE",
        "thread 'main' panicked at src/main.rs:2:5",
        "Segmentation fault (core dumped)",
        "Failed to compile",
    ],
)
def test_log_folder_keeps_error_lines_of_common_tools(line: str) -> None:
    from claude_token_saver_memory.compaction.log_folder import fold_log_output

    noise = "\n".join(f"info step {i} done" for i in range(20))
    out = fold_log_output(f"{noise}\n{line}\n{noise.replace('info', 'more')}\nexit code 1")
    assert line in out
    assert "verbose log lines]" in out


def test_log_folder_still_omits_lines_that_only_mention_errors() -> None:
    from claude_token_saver_memory.compaction.log_folder import fold_log_output

    noise = "\n".join(f"compiled src/error_handler_{i}.py without error" for i in range(20))
    out = fold_log_output(f"{noise}\nTypeError: boom\n" + "\n".join(f"step {i}" for i in range(9)))
    assert "error_handler_3.py" not in out and "TypeError: boom" in out


def test_diff_compactor_says_when_a_file_is_renamed_copied_added_or_deleted() -> None:
    diff = (
        "diff --git a/old name.py b/new.py\n"
        "similarity index 90%\nrename from old name.py\nrename to new.py\n"
        "--- a/old name.py\n+++ b/new.py\n@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/moved.py b/pkg/moved.py\n"
        "similarity index 100%\nrename from moved.py\nrename to pkg/moved.py\n"
        "diff --git a/base.py b/copy.py\n"
        "similarity index 100%\ncopy from base.py\ncopy to copy.py\n"
        "diff --git a/gone.py b/gone.py\n"
        "deleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        "diff --git a/added.py b/added.py\n"
        "new file mode 100644\n--- /dev/null\n+++ b/added.py\n@@ -0,0 +1 @@\n+x\n"
        "diff --git a/uv.lock b/uv.lock\n"
        "deleted file mode 100644\n--- a/uv.lock\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
        "diff --git a/logo.png b/logo.png\n"
        "deleted file mode 100644\nBinary files a/logo.png and /dev/null differ\n"
        "diff --git a/notes.txt b/notes.txt\n"
        "--- a/notes.txt\n+++ b/notes.txt\n@@ -1,2 +1,2 @@\n-a\n+b\n deleted file mode 100644\n"
    )
    lines = compact_artifact_content(content=diff, max_tokens=600).compacted_content.splitlines()
    assert "### new.py (+1/-1) [renamed from old name.py]" in lines
    assert "### pkg/moved.py (+0/-0) [renamed from moved.py]" in lines
    assert "### copy.py (+0/-0) [copied from base.py]" in lines
    assert "### gone.py (+0/-1) [deleted]" in lines
    assert "### added.py (+1/-0) [new file]" in lines
    assert "diff --git uv.lock [folded lockfile/generated: +0/-1 lines] [deleted]" in lines
    assert "diff --git logo.png [binary file changed] [deleted]" in lines
    assert "### notes.txt (+1/-1)" in lines


_STEPS = "\n".join(f"processing item {i}" for i in range(20))


@pytest.mark.parametrize(
    ("content", "file_path"),
    [
        (f"{_STEPS}\nERROR db connection refused\n{_STEPS}", None),
        ("INFO starting\nWARNING: slow disk\nINFO done", None),
        ("INFO:root:starting\nERROR:root:boom", None),
        ("[INFO] starting\n[ERROR] boom", None),
        ("ERROR: request failed timeout=30", None),
        ("time=10:00 level=INFO msg=up\ntime=10:01 level=ERROR msg=boom", None),
        ("2026-01-01 10:00:00,123 - app.db - ERROR - refused", None),
        ("[2026-01-01T10:00:00Z] INFO up", None),
        ('{"level":"info","msg":"up"}\n{"level":"error","msg":"boom"}', None),
        ("time=10:00 level=info msg=up\ntime=10:01 level=error msg=boom", None),
        ("2026-01-01 10:00:00 ERROR refused", "run/output.txt"),
        ("2026-01-01 10:00:00 ERROR refused", "run/server.log.1"),
    ],
)
def test_plain_logs_are_detected_as_logs(content: str, file_path: str | None) -> None:
    from claude_token_saver_memory.compaction.router import detect_artifact_kind

    assert detect_artifact_kind(content, file_path) == "log"


@pytest.mark.parametrize(
    ("content", "file_path"),
    [
        ("DEBUG = True\nERROR = 1\nINFO = 2", None),
        ("ERROR: int = 1\nINFO: int = 2", None),
        ("enum Level {\n  INFO,\n  ERROR,\n}", None),
        ('"""\nERROR: shown when the config is bad\n"""\nimport os\n\ndef f():\n    pass', None),
        ('function f() {\n  console.log(`\nERROR something broke`);\n  return 1;\n}', None),
        ("# Guide\n\nWARNING: back up first.\n\nThen run the tool.", None),
        ("# Guide\n\nERROR: bad config\nERROR: no disk", "docs/guide.md"),
        ("ERROR: Something went wrong\nINFO: Note", "i18n/en.yaml"),
        ("ERROR boom\nERROR bang", "src/app.py"),
    ],
)
def test_code_and_documents_that_mention_levels_are_not_logs(
    content: str, file_path: str | None
) -> None:
    from claude_token_saver_memory.compaction.router import detect_artifact_kind

    assert detect_artifact_kind(content, file_path) == "code"


_CUT_RE = r"# Cut to fit max_tokens=(\d+): (\d+) more definitions; max_tokens=(\d+) shows all\."


def _big_python(classes: int, methods: int) -> str:
    out = ['"""Billing module."""', "import os", ""]
    for c in range(classes):
        out += [f"class Billing{c}:", f'    """Handles billing step {c} for every account."""']
        for m in range(methods):
            out += [
                f"    def charge_{c}_{m}(self, account: str, cents: int) -> bool:",
                f'        """Charge {m} for step {c}."""',
                "        total = cents * 2",
                "        return total > 0",
                "",
            ]
    return "\n".join(out) + "\n"


def _defined(source: str) -> list[str]:
    import re

    return re.findall(r"^\s*(?:class|def|export function) (\w+)", source, re.M)


def _check_cut_outline(source: str, file_path: str, limit: int) -> None:
    import re

    from claude_token_saver_memory.tokens import estimate_tokens

    res = compact_artifact_content(content=source, file_path=file_path, max_tokens=limit)
    out = res.compacted_content
    assert estimate_tokens(out) <= limit
    head, _, footer = out.partition("\n# Cut to fit")
    cut = re.search(_CUT_RE, "# Cut to fit" + footer)
    assert cut, out[-300:]
    _, hidden, need = (int(g) for g in cut.groups())
    names = _defined(source)
    shown = [n for n in names if re.search(rf"\b{n}\(|\b{n}\b:|class {n}\b", head)]
    assert len(shown) + hidden == len(names)
    assert shown == names[: len(shown)]  # the outline keeps the start of the file
    lines = source.splitlines()
    listed = re.findall(r"(\w+):(\d+)", footer.split("\n", 1)[1])
    assert listed and [n for n, _ in listed] == names[len(shown) : len(shown) + len(listed)]
    for name, line in listed:  # each line number points at the definition
        assert re.search(rf"(class|def|function) {name}\b", lines[int(line) - 1])
    whole = compact_artifact_content(content=source, file_path=file_path, max_tokens=need)
    assert "# Cut to fit" not in whole.compacted_content
    assert all(n in whole.compacted_content for n in names)


def test_large_python_outline_lists_what_it_cut() -> None:
    _check_cut_outline(_big_python(120, 3), "billing.py", 600)


def test_large_typescript_outline_lists_what_it_cut() -> None:
    source = "\n".join(
        f"export function settle_{i}(id: number, note: string): boolean {{\n  return id > {i};\n}}"
        for i in range(400)
    )
    _check_cut_outline(source, "settle.ts", 600)


def test_outline_drops_docstrings_and_stubs_before_cutting_anything() -> None:
    from claude_token_saver_memory.tokens import estimate_tokens

    source = _big_python(4, 3)
    full = compact_artifact_content(content=source, file_path="billing.py", max_tokens=8000)
    assert estimate_tokens(full.compacted_content) > 300  # too long as it is
    res = compact_artifact_content(content=source, file_path="billing.py", max_tokens=300)
    out = res.compacted_content
    assert estimate_tokens(out) <= 300
    assert "# Cut to fit" not in out and '"""' not in out
    assert all(f"def {n}(" in out or f"class {n}" in out for n in _defined(source))


@pytest.mark.parametrize("limit", [7, 50, 120])
def test_cut_outline_stays_within_tiny_budgets(limit: int) -> None:
    from claude_token_saver_memory.tokens import estimate_tokens

    res = compact_artifact_content(content=_big_python(60, 3), file_path="b.py", max_tokens=limit)
    assert estimate_tokens(res.compacted_content) <= limit


def _diff(files: dict[str, int]) -> str:
    out = []
    for name, added in files.items():
        out += [f"diff --git a/{name} b/{name}", "index 111..222 100644", f"--- a/{name}", f"+++ b/{name}"]
        out += [f"@@ -1,1 +1,{added} @@", "-old = 0"]
        out += [f"+{Path(name).stem}_{i} = compute({i}, 'value')" for i in range(added)]
    return "\n".join(out) + "\n"


def test_large_diff_names_every_file_and_where_its_changes_are() -> None:
    import re

    from claude_token_saver_memory.tokens import estimate_tokens

    files = {"src/huge.py": 900, "src/tiny.py": 2, "web/big.ts": 400, "src/small.py": 3, "uv.lock": 50}
    diff = _diff(files)
    out = compact_artifact_content(content=diff, kind="diff", max_tokens=600).compacted_content
    assert estimate_tokens(out) <= 600
    assert all(name in out for name in files)
    for small in ("tiny_0", "tiny_1", "small_2"):  # files that fit are shown whole
        assert f"+{small} = " in out
    assert "+huge_0 = " in out  # the first file that does not fit gets the rest of the budget
    cut = re.search(r"# Cut to fit max_tokens=600: 2 of 5 files shortened; max_tokens=(\d+) shows all\.", out)
    assert cut, out[:200]

    lines = diff.split("\n")
    spans = re.findall(r"^### (\S+) \(\+\d+/-1\) \[cut: lines (\d+)-(\d+)\]$", out, re.M)
    assert [name for name, _, _ in spans] == ["src/huge.py", "web/big.ts"]
    for name, first, last in spans:
        part = lines[int(first) - 1 : int(last)]
        assert part[0] == f"diff --git a/{name} b/{name}"
        assert part[-1].startswith(f"+{Path(name).stem}_{files[name] - 1} = ")

    whole = compact_artifact_content(content=diff, kind="diff", max_tokens=int(cut[1])).compacted_content
    assert "Cut to fit" not in whole and "+big_399 = " in whole


def test_diff_with_too_many_files_to_name_says_how_many_are_left() -> None:
    import re

    from claude_token_saver_memory.tokens import estimate_tokens

    files = {"uv.lock": 5} | {f"src/package/module_{i}.py": 4 for i in range(300)}
    for limit in (5, 40, 200, 600):
        out = compact_artifact_content(content=_diff(files), kind="diff", max_tokens=limit).compacted_content
        assert estimate_tokens(out) <= limit
    named = len(re.findall(r"^### src/package/", out, re.M))
    more = re.search(r"^\[\+(\d+) more files\]$", out, re.M)
    assert named > 10 and more and named + int(more[1]) == 301
    assert "uv.lock" not in out  # source files are named before lockfiles


def test_line_numbers_count_only_newlines() -> None:
    import re

    source = "# page\x0cbreak   here\n" + _big_python(60, 3)
    out = compact_artifact_content(content=source, file_path="b.py", max_tokens=600).compacted_content
    name, line = re.findall(r"(\w+):(\d+)", out.split("# Not shown (name:line):")[1])[0]
    assert re.search(rf"(class|def) {name}\b", source.split("\n")[int(line) - 1])
    diff = _diff({"a.py": 1}).replace("+a_0 = ", "+page = '\x0c' + ")
    assert "+page = '\x0c' + compute" in compact_artifact_content(content=diff, kind="diff").compacted_content


def test_default_outline_of_a_large_file_names_every_definition() -> None:
    import re

    from claude_token_saver_memory.config import COMPACT_OUTLINE_MAX_TOKENS
    from claude_token_saver_memory.tokens import estimate_tokens

    source = _big_python(60, 3)
    out = compact_artifact_content(content=source, file_path="billing.py").compacted_content
    assert 600 < estimate_tokens(out) <= COMPACT_OUTLINE_MAX_TOKENS
    assert estimate_tokens(out) < estimate_tokens(source) / 3
    assert all(re.search(rf"\b{name}\b", out) for name in _defined(source))
    assert "def charge_0_0(self, account: str, cents: int) -> bool:" in out  # signatures first

    # An explicit size still holds, and so does the cap for a file with too many names.
    small = compact_artifact_content(content=source, file_path="billing.py", max_tokens=600)
    assert estimate_tokens(small.compacted_content) <= 600
    huge = compact_artifact_content(content=_big_python(500, 3), file_path="b.py").compacted_content
    assert estimate_tokens(huge) <= COMPACT_OUTLINE_MAX_TOKENS
    assert re.search(r", \+\d+ more$", huge)


def test_names_come_before_signatures_when_every_name_fits() -> None:
    import re

    from claude_token_saver_memory.tokens import estimate_tokens

    source = _big_python(14, 3)
    out = compact_artifact_content(content=source, file_path="b.py", max_tokens=600).compacted_content
    assert estimate_tokens(out) <= 600 and "# Cut to fit" in out
    assert all(re.search(rf"\b{name}\b", out) for name in _defined(source))


def test_default_size_of_logs_and_diffs_stays_600() -> None:
    from claude_token_saver_memory.tokens import estimate_tokens

    diff = _diff({f"src/mod_{i}.py": 200 for i in range(20)})
    log = "\n".join(f"2026-12-14 10:00:{i % 60:02d} ERROR job {i} failed with code {i}" for i in range(900))
    for content, kind in ((diff, "diff"), (log, "log")):
        out = compact_artifact_content(content=content, kind=kind).compacted_content
        assert 0 < estimate_tokens(out) <= 600


CSHARP = """using System;
using static System.Math;
using Alias = System.Text.StringBuilder;

namespace Demo.App
{
    internal static class Helpers
    {
        private const int Limit = 5;
        private readonly List<int> _items = new List<int>();
        public string Name { get; set; }
        public int Total => _items.Count;
        public override string ToString()
        {
            using (var form = new Form())
            using var file = File.Open(path);
            return Build(form);
        }
        public static async Task<Dictionary<string, int?>> LoadAsync<T>(T item)
        {
            await Run();
        }
    }
    public sealed partial class Card : Panel
    {
        public Card(int size)
        {
            throw new InvalidOperationException("x");
        }
        protected internal virtual byte[] Data(int n) => null;
        [DllImport("user32.dll")]
        private static extern IntPtr SendMessage(IntPtr window, int message);
    }
}
"""


def test_basic_outline_keeps_csharp_definitions_and_skips_statements() -> None:
    out = compact_artifact_content(content=CSHARP, file_path="Card.cs", kind="code").compacted_content
    for kept in (
        "using System;", "using static System.Math;", "using Alias =", "namespace Demo.App",
        "static class Helpers", "string Name {", "int Total =>", "ToString()", "LoadAsync<T>(",
        "partial class Card", "public Card(int size)", "byte[] Data(", "extern IntPtr SendMessage(",
    ):
        assert kept in out, kept
    for skipped in ("using (var", "using var file", "Limit", "_items = new", "throw new", "await", "return"):
        assert skipped not in out, skipped


def test_basic_outline_modifiers_in_other_languages() -> None:
    cases = {
        "a.rs": ["pub(crate) fn a() {", "pub const fn b() {", 'pub unsafe extern "C" fn c() {'],
        "a.gd": ["class_name Pack", "signal done(ok)", "static func make() -> Pack:"],
        "A.java": ["public final class A {", "protected static final List<String> names() {"],
        "a.ps1": ["function Open-Panel {"],
    }
    for name, lines in cases.items():
        source = "\n".join(f"{line}\n    x = 1" for line in lines)
        out = compact_artifact_content(content=source, file_path=name, kind="code").compacted_content
        for line in lines:
            assert line in out, (name, line)
        assert "x = 1" not in out


def test_cut_csharp_outline_lists_every_method_with_its_line() -> None:
    methods = "".join(
        f"        private static void Method{i}(string first, string second, string third)\n"
        "        {\n            Work(first, second, third);\n        }\n"
        for i in range(80)
    )
    source = f"namespace Demo\n{{\n    internal static class Big\n    {{\n{methods}    }}\n}}\n"
    out = compact_artifact_content(content=source, file_path="Big.cs", kind="code").compacted_content
    assert "more definitions" in out
    for i in range(80):
        assert re.search(rf"\bMethod{i}\b", out), i
    line = source[: source.index("Method79(")].count("\n") + 1
    assert f"Method79:{line}" in out


def test_basic_outline_is_fast_on_very_long_lines() -> None:
    source = "public static " + "a b, " * 40_000 + "\n" + "private " * 20_000
    start = time.perf_counter()
    compact_artifact_content(content=source, file_path="Long.cs", kind="code")
    assert time.perf_counter() - start < 5
