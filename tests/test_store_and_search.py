"""Tests for SQLite store, FTS5 + vector hybrid search, deduplication, and budgets."""

from __future__ import annotations

from pathlib import Path

from claude_token_saver_memory.db.store import MemoryStore, build_fts_query
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider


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
    from claude_token_saver_memory.db import schema as schema_mod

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
