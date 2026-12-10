"""Cross-platform SQLite schema (FTS5 + optional sqlite-vec + WAL mode)."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from claude_token_saver_memory.config import EMBEDDING_DIM

logger = logging.getLogger(__name__)
_VEC_DIM_RE = re.compile(r"float\[(\d+)\]", re.IGNORECASE)

CORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    project_hash TEXT NOT NULL,
    branch TEXT NOT NULL,
    category TEXT NOT NULL CHECK(
        category IN ('decision', 'bugfix', 'architecture', 'task_state', 'file_summary')
    ),
    summary TEXT NOT NULL,
    raw_context TEXT,
    file_refs JSON,
    token_cost INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memories_project_branch
    ON memories(project_hash, branch, is_active, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_memories_category
    ON memories(project_hash, category, is_active);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    id UNINDEXED,
    summary,
    raw_context,
    content='memories',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, id, summary, raw_context)
    VALUES (new.rowid, new.id, new.summary, COALESCE(new.raw_context, ''));
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, id, summary, raw_context)
    VALUES ('delete', old.rowid, old.id, old.summary, COALESCE(old.raw_context, ''));
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, id, summary, raw_context)
    VALUES ('delete', old.rowid, old.id, old.summary, COALESCE(old.raw_context, ''));
    INSERT INTO memories_fts(rowid, id, summary, raw_context)
    VALUES (new.rowid, new.id, new.summary, COALESCE(new.raw_context, ''));
END;

CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    embedding BLOB NOT NULL,
    dim INTEGER NOT NULL,
    model TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS artifact_cache (
    file_hash TEXT PRIMARY KEY,
    file_path TEXT,
    language TEXT NOT NULL,
    compacted_content TEXT NOT NULL,
    original_tokens INTEGER NOT NULL,
    compacted_tokens INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS token_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    original_tokens INTEGER NOT NULL,
    returned_tokens INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


# --- Schema versioning --------------------------------------------------------------------------
#
# The version is stored in SQLite's built-in header field `PRAGMA user_version`.
#   0  = a database created before migrations existed (v0.2.0 and earlier); same layout as v1.
#   1  = CORE_SCHEMA_SQL (the baseline). Never edit CORE_SCHEMA_SQL to change existing tables:
#        add a migration below instead, so old databases get the same change.
#
# To change the schema: write `def _migrate_to_N(conn)`, add it to MIGRATIONS under N, and set
# SCHEMA_VERSION = N. Each step runs once, in order, inside the same transaction as the version
# bump, so a failing step changes nothing. Use add_column_if_missing() for new columns.

MigrationFn = Callable[[sqlite3.Connection], None]

SCHEMA_VERSION = 1
MIGRATIONS: dict[int, MigrationFn] = {
    1: lambda conn: None,  # baseline: CORE_SCHEMA_SQL already created every v1 object
}


class SchemaVersionError(RuntimeError):
    """The database was written by a newer claude-token-saver-memory than this one."""


def get_schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, decl: str) -> bool:
    """Idempotently add a column (for use inside migrations). Returns True if it was added."""
    if not (table.isidentifier() and column.isidentifier()):
        raise ValueError(f"Unsafe identifier: {table}.{column}")
    existing = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in existing:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


def migrate_schema(
    conn: sqlite3.Connection,
    target: int | None = None,
    migrations: dict[int, MigrationFn] | None = None,
) -> int:
    """Bring the database up to `target` (default SCHEMA_VERSION); return the resulting version.

    Safe when several processes open the same database at once: the version is re-read after
    taking the write lock, so each step runs exactly once.
    """
    target = SCHEMA_VERSION if target is None else target
    steps = MIGRATIONS if migrations is None else migrations
    current = get_schema_version(conn)
    if current > target:
        raise SchemaVersionError(
            f"Memory database schema is v{current}, but this claude-token-saver-memory supports "
            f"up to v{target}. Upgrade the package (uv tool upgrade claude-token-saver-memory)."
        )
    if current == target:
        return current

    conn.execute("BEGIN IMMEDIATE")
    try:
        current = get_schema_version(conn)
        if current > target:
            raise SchemaVersionError(
                f"Memory database schema is v{current}, newer than supported v{target}."
            )
        for version in range(current + 1, target + 1):
            step = steps.get(version)
            if step is None:
                raise RuntimeError(f"No migration registered for schema v{version}")
            step(conn)
            logger.info("Migrated memory database to schema v%d", version)
        conn.execute(f"PRAGMA user_version = {int(target)}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return target


def try_load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Attempt to load sqlite-vec extension cleanly; return False if unavailable."""
    if not hasattr(conn, "enable_load_extension"):
        return False
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        return True
    except Exception as exc:
        logger.debug("sqlite-vec extension unavailable (%s); using numpy fallback.", exc)
        return False


def ensure_schema(
    conn: sqlite3.Connection,
    vec_enabled: bool,
    embedding_dim: int = EMBEDDING_DIM,
) -> bool:
    """Create tables, FTS5 triggers, run pending migrations, and set up the optional vec0 table."""
    version = get_schema_version(conn)
    # Refuse a newer database before running any DDL on it.
    if version > SCHEMA_VERSION:
        migrate_schema(conn)  # raises SchemaVersionError
    # A DB stamped with the current version already ran the core script and every migration
    # (the stamp is written last), so the common case is just this one PRAGMA read.
    if version != SCHEMA_VERSION:
        conn.executescript(CORE_SCHEMA_SQL)
        migrate_schema(conn)
    if not vec_enabled:
        return False

    target_dim = int(embedding_dim)
    try:
        existing_dim = _vec_table_dim(conn)
        if target_dim <= 0:
            return existing_dim is not None
        if existing_dim == target_dim:
            return True
        _rebuild_vec_table(conn, target_dim)
        return True
    except sqlite3.Error as exc:
        logger.debug("Could not initialize memories_vec (%s); using numpy fallback.", exc)
        return False


def _vec_table_dim(conn: sqlite3.Connection) -> int | None:
    """Return the stored memories_vec dimension, 0 if unreadable, or None if there is no table."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memories_vec'"
    ).fetchone()
    if row is None:
        return None
    match = _VEC_DIM_RE.search(str(row[0] or ""))
    return int(match.group(1)) if match else 0


def _rebuild_vec_table(conn: sqlite3.Connection, target_dim: int) -> None:
    """(Re)create memories_vec at target_dim and fill it from memory_embeddings, all in one
    transaction, so a crash can't leave a half-filled table that is never refilled."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _vec_table_dim(conn) != target_dim:  # re-check under the write lock
            conn.execute("DROP TABLE IF EXISTS memories_vec")
            conn.execute(
                f"CREATE VIRTUAL TABLE memories_vec USING vec0("
                f"memory_id TEXT PRIMARY KEY, embedding float[{int(target_dim)}])"
            )
            rows = conn.execute(
                """
                SELECT e.memory_id, e.embedding
                FROM memory_embeddings e
                JOIN memories m ON m.id = e.memory_id
                WHERE m.is_active = 1 AND e.dim = ?
                """,
                (target_dim,),
            ).fetchall()
            conn.executemany(
                "INSERT INTO memories_vec (memory_id, embedding) VALUES (?, ?)",
                [(r[0], r[1]) for r in rows],
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _restrict_posix_mode(path: Path, mode: int) -> None:
    if os.name != "nt" and path.exists():
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def open_connection(
    db_path: Path,
    busy_timeout_ms: int = 5000,
    embedding_dim: int = EMBEDDING_DIM,
) -> tuple[sqlite3.Connection, bool]:
    """Open a WAL-mode SQLite connection configured for cross-platform safety."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _restrict_posix_mode(db_path.parent, 0o700)
    conn = sqlite3.connect(
        str(db_path),
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=None,  # explicit transactions for short locks on Windows
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        conn.execute("PRAGMA foreign_keys=ON;")

        vec_loaded = try_load_sqlite_vec(conn)
        vec_ready = ensure_schema(conn, vec_loaded, embedding_dim=embedding_dim)
        _restrict_posix_mode(db_path, 0o600)
        _restrict_posix_mode(Path(f"{db_path}-wal"), 0o600)
        _restrict_posix_mode(Path(f"{db_path}-shm"), 0o600)
        return conn, vec_ready
    except BaseException:
        conn.close()
        raise
