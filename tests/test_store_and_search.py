"""Tests for SQLite store, FTS5 + vector hybrid search, deduplication, and budgets."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from claude_token_saver_memory.db import schema as schema_mod
from claude_token_saver_memory.db.store import MemoryStore, build_fts_query
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.tokens import estimate_tokens, truncate_to_tokens


def test_fts_query_sanitizes_punctuation_and_operators() -> None:
    expr = build_fts_query("src/auth.py NOT (foo-bar) OR C#")
    assert '"src"' in expr
    assert '"auth"' in expr
    assert '"not"' in expr
    assert "(" not in expr


def test_checkpoint_deduplicates_near_identical_memories(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)

    first = store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Use JWT bearer tokens with 3600s TTL in AuthService",
        raw_context="Initial rationale.",
        file_refs=["src/auth.py"],
    )
    assert first.status == "created"

    # Near-identical wording should deduplicate via cosine similarity >= 0.92.
    second = store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Use JWT bearer tokens with 3600s TTL in AuthService.",
        raw_context="Follow-up note.",
        file_refs=["src/auth.py"],
    )
    assert second.status == "deduplicated"
    assert second.id == first.id

    expanded = store.expand(memory_id=first.id, project_root=sample_repo)
    assert expanded is not None
    assert "Initial rationale." in expanded.raw_context
    assert "Follow-up note." in expanded.raw_context


def test_checkpoint_enforces_summary_token_cap(tmp_path: Path, sample_repo: Path, embedder) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    long_summary = " ".join(f"decision_token_{i}" for i in range(250))

    res = store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="architecture",
        summary=long_summary,
    )
    assert res.summary_truncated is True
    assert res.token_cost <= 100


def test_task_state_supersedes_previous_active_delta(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    s1 = store.checkpoint(
        project_hash="proj1",
        branch="feat/auth",
        project_root=sample_repo,
        category="task_state",
        summary="Step 1 complete; next implement refresh endpoint",
    )
    s2 = store.checkpoint(
        project_hash="proj1",
        branch="feat/auth",
        project_root=sample_repo,
        category="task_state",
        summary="Refresh endpoint implemented; next add pytest integration tests",
    )
    assert s1.id != s2.id

    bootstrap = store.get_bootstrap_context(
        project_hash="proj1",
        branch="feat/auth",
        project_root=sample_repo,
    )
    assert "Refresh endpoint implemented" in bootstrap.text
    assert "Step 1 complete" not in bootstrap.text


def test_hybrid_recall_respects_budget_and_flags_stale_files(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="bugfix",
        summary="Fixed Bearer prefix parsing in AuthService.verify_token",
        raw_context="Full stack trace and fix details " * 80,
        file_refs=["src/auth.py"],
    )
    for i in range(8):
        store.checkpoint(
            project_hash="proj1",
            branch="main",
            project_root=sample_repo,
            category="decision",
            summary=f"Auth caching decision number {i} for token lookup performance tuning",
            raw_context="Extra verbose notes " * 60,
        )

    # Mutate file so staleness flag triggers on recall.
    auth_file = sample_repo / "src" / "auth.py"
    auth_file.write_text(auth_file.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")

    res = store.recall(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        query="AuthService verify_token Bearer",
        token_budget=120,
    )
    assert res.items
    assert res.tokens_used <= 120
    assert res.truncated_by_budget is True
    assert any("[STALE: src/auth.py modified]" in item.staleness_flags for item in res.items)

    stats = store.get_stats(project_hash="proj1")
    assert stats["estimated_tokens_saved"] > 0


def test_recall_works_cleanly_when_embeddings_disabled(tmp_path: Path, sample_repo: Path) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=NullEmbeddingProvider())
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="architecture",
        summary="SQLite WAL mode enabled with busy_timeout 5000ms for Windows safety",
    )
    res = store.recall(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        query="SQLite WAL Windows",
    )
    assert res.search_mode == "fts5"
    assert len(res.items) == 1
    assert "WAL mode" in res.items[0].summary


def test_numpy_vector_fallback_when_sqlite_vec_unavailable(
    monkeypatch, tmp_path: Path, sample_repo: Path, embedder
) -> None:
    monkeypatch.setattr(schema_mod, "try_load_sqlite_vec", lambda _conn: False)
    store = MemoryStore(tmp_path / "fallback.db", embedder=embedder)
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Use FastEmbed ONNX embeddings with numpy fallback when sqlite-vec cannot load",
    )
    res = store.recall(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        query="FastEmbed ONNX numpy fallback",
    )
    assert res.search_mode == "hybrid"
    assert len(res.items) == 1
    stats = store.get_stats(project_hash="proj1")
    assert stats["sqlite_vec_enabled"] is False
    assert stats["embeddings_stored"] == 1


def test_filtered_recall_not_starved_by_other_categories_or_retired_task_state(
    tmp_path: Path, sample_repo: Path
) -> None:
    class ControlledEmbedder:
        model_name = "controlled-v1"
        dim = 4

        def embed(self, text: str) -> np.ndarray | None:
            low = text.lower()
            if "query_target" in low or "bug_top" in low:
                v = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
            elif "dec_other" in low or "retired_state" in low:
                v = np.array([0.99, 0.14, 0.0, 0.0], dtype=np.float32)
            elif "bug_second" in low:
                v = np.array([0.95, 0.31, 0.0, 0.0], dtype=np.float32)
            else:
                v = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
            return v / np.linalg.norm(v)

    store = MemoryStore(tmp_path / "knn.db", embedder=ControlledEmbedder(), dedup_threshold=0.999)
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="bugfix",
        summary="bug_top first matching issue",
    )
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="bugfix",
        summary="bug_second second matching issue",
    )
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="bugfix",
        summary="unrelated bugfix item",
    )
    for idx in range(4):
        store.checkpoint(
            project_hash="proj1",
            branch="main",
            project_root=sample_repo,
            category="decision",
            summary=f"dec_other decision {idx}",
        )
    # Retire several task_state entries
    for idx in range(4):
        store.checkpoint(
            project_hash="proj1",
            branch="main",
            project_root=sample_repo,
            category="task_state",
            summary=f"retired_state delta {idx}",
        )

    res = store.recall(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        query="query_target",
        category="bugfix",
        token_budget=500,
    )
    summaries = [item.summary for item in res.items]
    assert "bug_top first matching issue" in summaries
    assert "bug_second second matching issue" in summaries


def test_null_provider_does_not_freeze_vec_dim_and_model_switch_is_isolated(
    tmp_path: Path, sample_repo: Path
) -> None:
    class CustomDimEmbedder:
        def __init__(self, model_name: str, dim: int, vec: list[float]) -> None:
            self.model_name = model_name
            self.dim = dim
            self._vec = np.asarray(vec, dtype=np.float32)
            self._vec = self._vec / np.linalg.norm(self._vec)

        def embed(self, _text: str) -> np.ndarray | None:
            return self._vec

    db_path = tmp_path / "model_switch.db"

    # 1) Touch DB with NullEmbeddingProvider first (like PreCompact / status)
    null_store = MemoryStore(db_path, embedder=NullEmbeddingProvider())
    null_store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="task_state",
        summary="Initial pre-compact state before any model runs",
    )

    # 2) Now use a 768-dim model -> memories_vec should initialize at 768 dims cleanly
    emb_768 = CustomDimEmbedder("custom-768", 768, [1.0] + [0.0] * 767)
    store_768 = MemoryStore(db_path, embedder=emb_768)
    cp_768 = store_768.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Use 768-dim embeddings for semantic search",
    )
    assert cp_768.status == "created"
    assert store_768.get_stats(project_hash="proj1")["sqlite_vec_enabled"] is True

    # 3) Switching to a different model with identical numerical vector must NOT deduplicate across models
    emb_other = CustomDimEmbedder("different-768-model", 768, [1.0] + [0.0] * 767)
    store_other = MemoryStore(db_path, embedder=emb_other)
    cp_other = store_other.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Completely distinct wording that would only match if vectors leaked across models",
    )
    assert cp_other.status == "created"


def test_open_connection_closes_handle_on_init_failure(monkeypatch, tmp_path: Path) -> None:
    closed = {"called": False}
    real_connect = sqlite3.connect

    class TrackingConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.row_factory = None

        def execute(self, sql: str, *args):
            if "journal_mode=WAL" in sql:
                raise sqlite3.OperationalError("simulated database lock")
            return self._inner.execute(sql, *args)

        def close(self) -> None:
            closed["called"] = True
            self._inner.close()

    monkeypatch.setattr(
        schema_mod.sqlite3,
        "connect",
        lambda *a, **kw: TrackingConn(real_connect(*a, **kw)),
    )
    with pytest.raises(sqlite3.OperationalError, match="simulated database lock"):
        schema_mod.open_connection(tmp_path / "locked.db")
    assert closed["called"] is True


def test_bootstrap_escapes_branch_and_tiny_truncate_respects_max_tokens(
    tmp_path: Path, sample_repo: Path
) -> None:
    short, was_trunc = truncate_to_tokens("hello world foo bar", max_tokens=1, suffix="...")
    assert was_trunc is True
    assert estimate_tokens(short) <= 1

    store = MemoryStore(tmp_path / "escape.db", embedder=NullEmbeddingProvider())
    store.checkpoint(
        project_hash="proj1",
        branch='feat/"quote"<tag>',
        project_root=sample_repo,
        category="task_state",
        summary="Verify XML attribute escaping on bootstrap block",
    )
    boot = store.get_bootstrap_context(
        project_hash="proj1",
        branch='feat/"quote"<tag>',
        project_root=sample_repo,
        max_tokens=30,
    )
    assert 'branch="feat/&quot;quote&quot;&lt;tag&gt;"' in boot.text
    assert boot.text.startswith('<session-bootstrap branch="')
    assert boot.text.endswith("</session-bootstrap>")


def test_deduplicated_checkpoint_backfills_missing_embedding(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    db_path = tmp_path / "backfill.db"
    offline_store = MemoryStore(db_path, embedder=NullEmbeddingProvider())
    c1 = offline_store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Cache AST skeletons by language and SHA-256",
    )
    assert c1.status == "created"
    assert offline_store.get_stats(project_hash="proj1")["embeddings_stored"] == 0

    online_store = MemoryStore(db_path, embedder=embedder)
    c2 = online_store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Cache AST skeletons by language and SHA-256",
    )
    assert c2.status == "deduplicated"
    assert c2.id == c1.id
    assert online_store.get_stats(project_hash="proj1")["embeddings_stored"] == 1


def test_repeated_dedup_merges_keep_raw_context_bounded_and_newest(
    tmp_path: Path, sample_repo: Path
) -> None:
    from claude_token_saver_memory.config import MAX_MERGED_RAW_CONTEXT_TOKENS
    from claude_token_saver_memory.tokens import keep_last_tokens

    store = MemoryStore(tmp_path / "grow.db", embedder=NullEmbeddingProvider())
    for i in range(60):
        res = store.checkpoint(
            project_hash="proj1", branch="main", project_root=sample_repo, category="decision",
            summary="same recurring summary", raw_context=f"note number {i} " + "detail " * 200,
        )
    assert res.status == "deduplicated"
    with sqlite3.connect(tmp_path / "grow.db") as conn:
        raw = conn.execute("SELECT raw_context FROM memories").fetchone()[0]
    assert estimate_tokens(raw) <= MAX_MERGED_RAW_CONTEXT_TOKENS
    assert raw.startswith("[older notes trimmed]") and "note number 59" in raw
    assert "note number 0 " not in raw

    text = " ".join(f"word{i}" for i in range(100))
    tail, cut = keep_last_tokens(text, 20)
    assert cut is True and tail.startswith("...") and tail.endswith("word99")
    assert estimate_tokens(tail) <= 20
    assert keep_last_tokens("short", 20) == ("short", False)


def test_failed_model_load_is_retried_after_the_backoff_window(monkeypatch) -> None:
    import sys
    import types

    from claude_token_saver_memory.embeddings import provider as prov

    calls = {"n": 0}

    class FlakyTextEmbedding:
        def __init__(self, model_name: str) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("offline")

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = FlakyTextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    clock = {"t": 1000.0}
    monkeypatch.setattr(prov.time, "monotonic", lambda: clock["t"])

    p = prov.FastEmbedProvider()
    assert p.warmup() is False and p.last_error == "offline"
    assert p.warmup() is False and calls["n"] == 1  # still inside the window: no new attempt
    clock["t"] += prov.MODEL_RETRY_AFTER_SECONDS + 1
    assert p.warmup() is True and calls["n"] == 2


def test_near_duplicate_checkpoint_keeps_the_newest_wording(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    words = "API request timeout for the billing export client is configured in config module as"

    def save(summary: str, category: str = "decision", raw: str | None = None):
        return store.checkpoint(
            project_hash="proj1", branch="main", project_root=sample_repo,
            category=category, summary=summary, raw_context=raw,
        )

    first = save(f"{words} 30", raw="Vendor default.")
    second = save(f"{words} 90")
    assert (second.status, second.id) == ("deduplicated", first.id)
    assert second.summary == f"{words} 90"

    res = store.recall(
        project_hash="proj1", branch="main", project_root=sample_repo, query="billing timeout 90"
    )
    assert [m.summary for m in res.items] == [f"{words} 90"]
    # The replaced wording is not lost: two similar notes can be about different things.
    raw = store.expand(memory_id=first.id, project_root=sample_repo).raw_context
    assert "Vendor default." in raw and f"{words} 30" in raw

    # The stored vector follows the new wording, so saving it again is an exact match.
    with sqlite3.connect(tmp_path / "proj.db") as conn:
        blob = conn.execute("SELECT embedding FROM memory_embeddings").fetchone()[0]
    assert np.allclose(np.frombuffer(blob, dtype=np.float32), embedder.embed(f"{words} 90"))


def test_near_duplicate_task_state_replaces_the_old_one(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    words = "login migration for the web client is moving along well and the current phase is"
    for phase in ("two", "three"):
        res = store.checkpoint(
            project_hash="proj1", branch="main", project_root=sample_repo,
            category="task_state", summary=f"{words} {phase}",
        )
        assert res.status == "created"
    boot = store.get_bootstrap_context(
        project_hash="proj1", branch="main", project_root=sample_repo
    )
    assert f"{words} three" in boot.text and f"{words} two" not in boot.text


def test_search_mode_tells_meaning_only_matches_from_the_recent_fallback(
    monkeypatch, tmp_path: Path, sample_repo: Path, embedder
) -> None:
    original = embedder.embed
    synonyms = {"automobile": "car"}
    monkeypatch.setattr(embedder, "embed", lambda text: original(synonyms.get(text, text)))
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    scope = {"project_hash": "proj1", "branch": "main", "project_root": sample_repo}
    store.checkpoint(**scope, category="decision", summary="car")

    assert store.recall(**scope, query="automobile").search_mode == "vector"
    assert store.recall(**scope, query="unrelated").search_mode == "recent"


def test_recall_stays_in_a_tiny_budget_when_many_files_changed(
    tmp_path: Path, sample_repo: Path, embedder
) -> None:
    store = MemoryStore(tmp_path / "proj.db", embedder=embedder)
    names = [f"src/services/module_number_{i}.py" for i in range(9)]
    (sample_repo / "src/services").mkdir(parents=True, exist_ok=True)
    for name in names:
        (sample_repo / name).write_text("x = 1\n", encoding="utf-8")
    store.checkpoint(
        project_hash="proj1",
        branch="main",
        project_root=sample_repo,
        category="decision",
        summary="Payment retries use exponential backoff because the gateway throttles bursts of calls",
        file_refs=names,
    )
    for name in names:
        (sample_repo / name).write_text("x = 2\n", encoding="utf-8")

    def recall(budget: int):
        return store.recall(
            project_hash="proj1",
            branch="main",
            project_root=sample_repo,
            query="payment retries backoff",
            token_budget=budget,
        )

    for budget in (50, 60, 80, 120):
        res = recall(budget)
        item = res.items[0]
        assert res.tokens_used <= budget
        assert item.summary.startswith("Payment retries")
        shown = [f for f in item.staleness_flags if f.startswith("[STALE: ")]
        # The files that don't fit are counted, so a shortened list never looks complete.
        hidden = int(re.search(r"\d+", item.staleness_flags[-1])[0])
        assert len(shown) + hidden == 9
        assert "STALE/MISSING" in item.staleness_flags[-1]
    full = recall(500)
    assert full.items[0].staleness_flags == [f"[STALE: {name} modified]" for name in names]
