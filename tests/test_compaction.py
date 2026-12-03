"""Tests for Tree-sitter Python AST skeletonization, caching, log folding, and diff compaction."""

from __future__ import annotations

from pathlib import Path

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
