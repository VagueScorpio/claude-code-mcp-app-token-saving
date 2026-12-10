"""Tests for schema versioning (PRAGMA user_version) and the migration runner."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from claude_token_saver_memory.config import Config
from claude_token_saver_memory.db import schema as schema_mod
from claude_token_saver_memory.db.schema import (
    CORE_SCHEMA_SQL,
    SCHEMA_VERSION,
    SchemaVersionError,
    add_column_if_missing,
    get_schema_version,
    migrate_schema,
    open_connection,
)
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.hooks.session_start import handle_session_start
from claude_token_saver_memory.project import detect_project_context


def _columns(db: Path, table: str) -> set[str]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _version(db: Path) -> int:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _make_legacy_db(db: Path) -> None:
    """A database as v0.2.0 wrote it: baseline tables, user_version 0, real rows."""
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript(CORE_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO memories (id, project_hash, branch, category, summary, token_cost) "
            "VALUES ('mem_legacy00001', 'p1', 'main', 'decision', 'legacy auth decision', 4)"
        )
        conn.commit()
    assert _version(db) == 0


def test_fresh_database_is_stamped_with_current_version(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "m.db", embedder=NullEmbeddingProvider())
    assert store.get_stats()["schema_version"] == SCHEMA_VERSION
    assert _version(tmp_path / "m.db") == SCHEMA_VERSION


def test_legacy_v0_database_upgrades_in_place_and_keeps_data(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    _make_legacy_db(db)
    store = MemoryStore(db_path=db, embedder=NullEmbeddingProvider())
    res = store.recall(project_hash="p1", branch="main", project_root=tmp_path, query="auth")
    assert [i.id for i in res.items] == ["mem_legacy00001"]
    assert _version(db) == SCHEMA_VERSION


def test_future_style_migration_adds_column_once_and_preserves_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "legacy.db"
    _make_legacy_db(db)

    calls: list[int] = []

    def to_v2(conn: sqlite3.Connection) -> None:
        calls.append(2)
        add_column_if_missing(conn, "memories", "pinned", "INTEGER NOT NULL DEFAULT 0")

    monkeypatch.setattr(schema_mod, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(schema_mod, "MIGRATIONS", {**schema_mod.MIGRATIONS, 2: to_v2})

    for _ in range(2):  # second open must be a no-op
        conn, _vec = open_connection(db)
        conn.close()
    assert calls == [2]
    assert _version(db) == 2
    assert "pinned" in _columns(db, "memories")
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT summary, pinned FROM memories").fetchall() == [
            ("legacy auth decision", 0)
        ]


def test_failing_migration_rolls_back_everything(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    _make_legacy_db(db)

    def to_v2(conn: sqlite3.Connection) -> None:
        add_column_if_missing(conn, "memories", "pinned", "INTEGER DEFAULT 0")

    def to_v3(conn: sqlite3.Connection) -> None:
        raise RuntimeError("boom in v3")

    steps = {1: lambda c: None, 2: to_v2, 3: to_v3}
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        with pytest.raises(RuntimeError, match="boom in v3"):
            migrate_schema(conn, target=3, migrations=steps)
        assert not conn.in_transaction
    assert _version(db) == 0
    assert "pinned" not in _columns(db, "memories")


def test_missing_migration_step_is_an_error(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    _make_legacy_db(db)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        with pytest.raises(RuntimeError, match="No migration registered for schema v2"):
            migrate_schema(conn, target=2, migrations={1: lambda c: None})
        assert get_schema_version(conn) == 0


def test_newer_database_is_refused_and_hooks_still_exit_quietly(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    MemoryStore(db_path=db, embedder=NullEmbeddingProvider()).get_stats()
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
        conn.commit()

    with pytest.raises(SchemaVersionError, match="Upgrade the package"):
        open_connection(db)
    assert _version(db) == SCHEMA_VERSION + 5  # never downgraded

    # SessionStart catches the error inside its CLI wrapper; the handler itself surfaces it.
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = Config(memory_dir=tmp_path, embed_model="disabled", disable_embeddings=True)
    target = cfg.db_path_for(detect_project_context(repo).project_hash)
    db.replace(target)
    with pytest.raises(SchemaVersionError):
        handle_session_start({"cwd": str(repo)}, config=cfg)


def test_add_column_if_missing_rejects_unsafe_identifiers(tmp_path: Path) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "m.db")) as conn:
        conn.executescript(CORE_SCHEMA_SQL)
        with pytest.raises(ValueError, match="Unsafe identifier"):
            add_column_if_missing(conn, "memories; DROP TABLE memories", "x", "TEXT")
        assert add_column_if_missing(conn, "memories", "note", "TEXT") is True
        assert add_column_if_missing(conn, "memories", "note", "TEXT") is False


def test_newer_database_gets_no_ddl_before_refusal(tmp_path: Path) -> None:
    db = tmp_path / "newer.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE renamed_in_future (x)")
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    with pytest.raises(SchemaVersionError):
        open_connection(db)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert names == {"renamed_in_future"}  # old tables were not recreated


@pytest.mark.skipif(
    not schema_mod.try_load_sqlite_vec(sqlite3.connect(":memory:")), reason="sqlite-vec unavailable"
)
def test_vec_table_is_backfilled_and_rebuilt_on_dim_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    class Fixed:
        def __init__(self, dim: int) -> None:
            self.dim, self.model_name = dim, f"fixed-{dim}"

        def embed(self, text: str):
            v = np.zeros(self.dim, dtype=np.float32)
            v[len(text) % self.dim] = 1.0
            return v

    db = tmp_path / "vec.db"
    common = {"project_hash": "p", "branch": "main", "project_root": tmp_path, "category": "decision"}

    # Embeddings saved while sqlite-vec could not load...
    monkeypatch.setattr(schema_mod, "try_load_sqlite_vec", lambda _c: False)
    MemoryStore(db_path=db, embedder=Fixed(4)).checkpoint(summary="first memory", **common)
    monkeypatch.undo()
    # ...are copied into the new vec table once it can load.
    MemoryStore(db_path=db, embedder=Fixed(4)).checkpoint(summary="second memory note", **common)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        schema_mod.try_load_sqlite_vec(conn)
        assert conn.execute("SELECT COUNT(*) FROM memories_vec").fetchone()[0] == 2

    # A model with another dimension rebuilds the table with only matching vectors.
    MemoryStore(db_path=db, embedder=Fixed(8)).checkpoint(summary="third memory entry", **common)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        schema_mod.try_load_sqlite_vec(conn)
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'memories_vec'").fetchone()[0]
        assert "float[8]" in sql
        assert conn.execute("SELECT COUNT(*) FROM memories_vec").fetchone()[0] == 1


def test_current_database_skips_the_core_schema_script(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        schema_mod.ensure_schema(conn, vec_enabled=False)
        assert schema_mod.get_schema_version(conn) == SCHEMA_VERSION
        scripts: list[str] = []
        conn.set_trace_callback(scripts.append)
        schema_mod.ensure_schema(conn, vec_enabled=False)
        conn.set_trace_callback(None)
    assert not any("CREATE" in s.upper() for s in scripts)
