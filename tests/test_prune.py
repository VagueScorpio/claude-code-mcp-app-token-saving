"""Tests for MemoryStore.prune and the `prune` CLI command."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
from pathlib import Path

import pytest

from claude_token_saver_memory.cli import main
from claude_token_saver_memory.config import Config
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.project import detect_project_context


def _seed(store: MemoryStore, root: Path) -> tuple[str, str]:
    common = {"project_hash": "p1", "branch": "main", "project_root": root}
    old_task = store.checkpoint(category="task_state", summary="old task state", **common)
    new_task = store.checkpoint(category="task_state", summary="new task state", **common)
    store.checkpoint(category="decision", summary="keep this decision", **common)
    for _ in range(3):
        store.record_metric("compact_artifact_code", 1000, 100)
    store.record_metric("recall_progressive_disclosure", 500, 50)
    store.put_cached_artifact(
        file_hash="python:abc", file_path="a.py", language="python",
        compacted_content="def a(): ...", original_tokens=10, compacted_tokens=3,
    )
    # Backdate everything except the new active task by 60 days.
    with contextlib.closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("UPDATE memories SET updated_at = datetime('now', '-60 days') WHERE id != ?",
                     (new_task.id,))
        conn.execute("UPDATE token_metrics SET created_at = datetime('now', '-60 days')")
        conn.execute("UPDATE artifact_cache SET created_at = datetime('now', '-60 days')")
        conn.commit()
    return old_task.id, new_task.id


def test_prune_dry_run_changes_nothing_and_real_run_keeps_active_and_totals(
    tmp_path: Path, embedder
) -> None:
    store = MemoryStore(db_path=tmp_path / "m.db", embedder=embedder)
    old_id, new_id = _seed(store, tmp_path)
    before = store.get_stats("p1")

    dry = store.prune(older_than_days=30, dry_run=True)
    assert dry == {
        "dry_run": True,
        "older_than_days": 30,
        "retired_memories_deleted": 1,
        "cached_artifacts_deleted": 1,
        "metric_rows_folded": 2,
    }
    assert store.get_stats("p1") == before

    real = store.prune(older_than_days=30)
    assert real["retired_memories_deleted"] == 1
    after = store.get_stats("p1")
    assert after["active_memories"] == before["active_memories"] == 2
    assert after["estimated_tokens_saved"] == before["estimated_tokens_saved"]
    assert after["metric_events"] == 2
    assert after["cached_artifacts"] == 0
    assert after["embeddings_stored"] == 2

    with contextlib.closing(sqlite3.connect(store.db_path)) as conn:
        ids = {r[0] for r in conn.execute("SELECT id FROM memories")}
        fts_hits = conn.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH '\"old\"'"
        ).fetchone()[0]
    assert old_id not in ids and new_id in ids
    assert fts_hits == 0

    # Pruning again is a no-op and keeps totals.
    again = store.prune(older_than_days=30)
    assert again["retired_memories_deleted"] == 0
    assert again["metric_rows_folded"] == 0
    assert store.get_stats("p1")["estimated_tokens_saved"] == before["estimated_tokens_saved"]


def test_prune_respects_age_and_rejects_negative_days(tmp_path: Path, embedder) -> None:
    store = MemoryStore(db_path=tmp_path / "m.db", embedder=embedder)
    _seed(store, tmp_path)
    assert store.prune(older_than_days=90, dry_run=True)["retired_memories_deleted"] == 0
    with pytest.raises(ValueError, match=">= 0"):
        store.prune(older_than_days=-1)


def test_prune_cli_reports_json(
    tmp_path: Path, sample_repo: Path, embedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_dir = tmp_path / "mem"
    monkeypatch.setenv("CLAUDE_MEMORY_DIR", str(mem_dir))

    def run(*args: str) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert main(["prune", "--cwd", str(sample_repo), *args]) == 0
        return json.loads(buf.getvalue())

    assert run()["db_exists"] is False

    ctx = detect_project_context(sample_repo)
    cfg = Config.from_env()
    store = MemoryStore(db_path=cfg.db_path_for(ctx.project_hash), embedder=embedder)
    store.checkpoint(project_hash=ctx.project_hash, branch=ctx.branch, project_root=ctx.root,
                     category="task_state", summary="a")
    store.checkpoint(project_hash=ctx.project_hash, branch=ctx.branch, project_root=ctx.root,
                     category="task_state", summary="b")

    out = run("--days", "0", "--dry-run")
    assert out["dry_run"] is True
    assert "db_bytes_after" in out
