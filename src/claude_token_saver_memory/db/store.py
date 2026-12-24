"""Core SQLite working-memory store with hybrid FTS5 + vector search and deduplication."""

from __future__ import annotations

import html
import json
import logging
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from claude_token_saver_memory.config import (
    DEDUP_COSINE_THRESHOLD,
    DEFAULT_EXPAND_MAX_TOKENS,
    DEFAULT_RECALL_BUDGET,
    DEFAULT_SUMMARY_MAX_TOKENS,
    MAX_EXPAND_MAX_TOKENS,
    MAX_MERGED_RAW_CONTEXT_TOKENS,
    MAX_RECALL_BUDGET,
    MIN_RECALL_BUDGET,
    SESSION_BOOTSTRAP_MAX_TOKENS,
    TASK_STATE_MAX_TOKENS,
)
from claude_token_saver_memory.db.schema import get_schema_version, open_connection
from claude_token_saver_memory.embeddings.provider import (
    EmbeddingProvider,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from claude_token_saver_memory.files import (
    FileRefStatus,
    build_file_refs,
    check_file_refs_staleness,
    fit_staleness_flags,
    format_staleness_flags,
)
from claude_token_saver_memory.tokens import (
    estimate_result_tokens,
    estimate_tokens,
    keep_last_tokens,
    truncate_to_tokens,
)

if TYPE_CHECKING:  # numpy loads lazily so hooks (no embeddings) start fast
    import numpy as np

logger = logging.getLogger(__name__)

VALID_CATEGORIES = ("decision", "bugfix", "architecture", "task_state", "file_summary")

_FTS_TOKEN_RE = re.compile(r"\w+")
_BOOTSTRAP_TAG_RE = re.compile(r"</?session-bootstrap\b", re.IGNORECASE)
_RRF_K = 60.0
OPTIONAL_WRITE_WAIT_MS = 250
RAW_CONTEXT_SEPARATOR = "\n\n---\n"  # between notes merged into one raw_context


def _sanitize_bootstrap_text(text: str) -> str:
    """Neutralize embedded <session-bootstrap> tags so body text cannot close the XML envelope."""
    return _BOOTSTRAP_TAG_RE.sub(lambda m: f"&lt;{m.group(0)[1:]}", text)


def build_fts_query(query: str) -> str:
    """Convert arbitrary user/code query text into a safe FTS5 MATCH expression."""
    tokens = _FTS_TOKEN_RE.findall(unicodedata.normalize("NFC", query))
    if not tokens:
        return ""
    deduped: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if len(low) == 1 and low.isascii() and low not in {"c", "r"}:
            continue
        if low not in seen:
            seen.add(low)
            deduped.append(low)
    if not deduped:
        deduped = [tokens[0].lower()]
    # Quote every token so FTS5 operators (AND/OR/NOT/NEAR) never cause syntax errors.
    return " OR ".join(f'"{t}"' for t in deduped[:24])


@dataclass
class CheckpointResult:
    id: str
    status: str  # "created" | "deduplicated"
    category: str
    summary: str
    token_cost: int
    summary_truncated: bool = False
    similarity: float | None = None
    file_refs: list[dict[str, str | None]] = field(default_factory=list)


@dataclass
class MemoryItem:
    id: str
    category: str
    branch: str
    summary: str
    staleness_flags: list[str] = field(default_factory=list)
    has_raw_context: bool = False


@dataclass
class RecallResult:
    items: list[MemoryItem]
    tokens_used: int
    token_budget: int
    search_mode: str  # "hybrid" | "fts5" | "vector" | "recent"
    truncated_by_budget: bool = False
    branch: str = ""

    def to_payload(self) -> dict[str, Any]:
        """The memory_recall tool result. Empty or repeated fields are left out to save tokens."""
        return _recall_payload(
            self.branch,
            self.search_mode,
            self.tokens_used,
            self.token_budget,
            self.truncated_by_budget,
            self.items,
        )


def _recall_payload(
    branch: str,
    search_mode: str,
    tokens_used: int,
    token_budget: int,
    truncated: bool,
    items: list[MemoryItem],
) -> dict[str, Any]:
    memories = []
    for item in items:
        entry: dict[str, Any] = {"id": item.id, "category": item.category}
        if item.branch != branch:
            entry["branch"] = item.branch
        entry["summary"] = item.summary
        if item.staleness_flags:
            entry["stale"] = item.staleness_flags
        if item.has_raw_context:
            entry["expandable"] = True
        memories.append(entry)
    return {
        "branch": branch,
        "search_mode": search_mode,
        "tokens_used": tokens_used,
        "token_budget": token_budget,
        "truncated_by_budget": truncated,
        "memories": memories,
    }


@dataclass
class ExpandResult:
    id: str
    category: str
    branch: str
    summary: str
    raw_context: str
    raw_truncated: bool
    file_statuses: list[FileRefStatus]
    updated_at: str


@dataclass
class BootstrapResult:
    text: str
    has_content: bool


@dataclass
class CachedArtifact:
    language: str
    compacted_content: str


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            with suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
        raise


def _write_if_free(conn: sqlite3.Connection, write: Callable[[], object]) -> None:
    """Write counters, statistics or cache rows, unless the database is busy or read-only.

    The answer is ready by then: waiting long for these, or failing over them, would lose it.
    """
    try:
        conn.execute(f"PRAGMA busy_timeout = {OPTIONAL_WRITE_WAIT_MS}")
        with _write_tx(conn):
            write()
    except sqlite3.OperationalError as exc:
        logger.warning("Statistics not saved: %s", exc)


@dataclass
class MemoryStore:
    """Manages SQLite working memory for a single project database."""

    db_path: Path
    embedder: EmbeddingProvider
    busy_timeout_ms: int = 5000
    dedup_threshold: float = DEDUP_COSINE_THRESHOLD

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[tuple[sqlite3.Connection, bool]]:
        conn, vec_ready = open_connection(
            self.db_path,
            busy_timeout_ms=self.busy_timeout_ms,
            embedding_dim=self.embedder.dim,
        )
        try:
            if write:
                with _write_tx(conn):
                    yield conn, vec_ready
            else:
                yield conn, vec_ready
        finally:
            conn.close()

    def _upsert_embedding(
        self,
        conn: sqlite3.Connection,
        vec_ready: bool,
        memory_id: str,
        vec: np.ndarray,
    ) -> None:
        blob = pack_vector(vec)
        conn.execute(
            """
            INSERT INTO memory_embeddings (memory_id, embedding, dim, model, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(memory_id) DO UPDATE SET
                embedding = excluded.embedding,
                dim = excluded.dim,
                model = excluded.model,
                updated_at = CURRENT_TIMESTAMP
            """,
            (memory_id, blob, int(vec.size), self.embedder.model_name),
        )
        if vec_ready and int(vec.size) == self.embedder.dim:
            with suppress(sqlite3.Error):
                conn.execute("DELETE FROM memories_vec WHERE memory_id = ?", (memory_id,))
                conn.execute(
                    "INSERT INTO memories_vec (memory_id, embedding) VALUES (?, ?)",
                    (memory_id, blob),
                )

    def _find_near_duplicate(
        self,
        conn: sqlite3.Connection,
        project_hash: str,
        branch: str,
        category: str,
        summary: str,
        query_vec: np.ndarray | None,
    ) -> tuple[sqlite3.Row, float] | None:
        # Exact normalized summary duplicate check (works even without embeddings).
        normalized_summary = _normalized(summary)
        rows = conn.execute(
            """
            SELECT m.*, e.embedding, e.model AS emb_model, e.dim AS emb_dim
            FROM memories m
            LEFT JOIN memory_embeddings e ON e.memory_id = m.id
            WHERE m.project_hash = ?
              AND m.branch = ?
              AND m.category = ?
              AND m.is_active = 1
            """,
            (project_hash, branch, category),
        ).fetchall()

        best_row: sqlite3.Row | None = None
        best_sim = -1.0
        for row in rows:
            if _normalized(str(row["summary"])) == normalized_summary:
                return row, 1.0
            if (
                query_vec is not None
                and row["embedding"] is not None
                and row["emb_model"] == self.embedder.model_name
                and int(row["emb_dim"] or 0) == int(query_vec.size)
            ):
                cand_vec = unpack_vector(row["embedding"])
                sim = cosine_similarity(query_vec, cand_vec)
                if sim > best_sim:
                    best_sim = sim
                    best_row = row

        if best_row is not None and best_sim >= self.dedup_threshold:
            return best_row, best_sim
        return None

    def checkpoint(
        self,
        *,
        project_hash: str,
        branch: str,
        project_root: Path,
        category: str,
        summary: str,
        raw_context: str | None = None,
        file_refs: list[str] | None = None,
        max_summary_tokens: int = DEFAULT_SUMMARY_MAX_TOKENS,
    ) -> CheckpointResult:
        if category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category '{category}'. Expected one of: {', '.join(VALID_CATEGORIES)}"
            )
        clean_summary = summary.strip()
        if not clean_summary:
            raise ValueError("summary must be non-empty")

        clean_summary, was_truncated = truncate_to_tokens(clean_summary, max_summary_tokens)
        token_cost = estimate_tokens(clean_summary)
        hashed_refs = build_file_refs(file_refs, project_root)
        query_vec = self.embedder.embed(clean_summary)

        with self._connect(write=True) as (conn, vec_ready):
            # A similar task_state ("phase 2 done" -> "phase 3 done") is progress, not a repeat:
            # only identical text merges, anything else retires the old row below.
            dup = self._find_near_duplicate(
                conn, project_hash, branch, category, clean_summary,
                None if category == "task_state" else query_vec,
            )
            if dup is not None:
                existing_row, sim = dup
                merged_refs = _merge_file_refs(existing_row["file_refs"], hashed_refs)
                old_summary = str(existing_row["summary"])
                reworded = _normalized(old_summary) != _normalized(clean_summary)
                # Similar wording can carry a changed fact, so the newest summary wins. The old one
                # moves to raw_context in case the two notes were about different things.
                notes = [f"Earlier wording: {old_summary}"] if reworded else []
                if raw_context and raw_context.strip():
                    notes.append(raw_context.strip())
                merged_raw = existing_row["raw_context"]
                for note in notes:
                    if not merged_raw:
                        merged_raw = note
                    elif note not in merged_raw:
                        merged_raw = f"{merged_raw}{RAW_CONTEXT_SEPARATOR}{note}"
                        # Repeated merges must not grow one row forever; keep the newest notes.
                        merged_raw, _ = keep_last_tokens(
                            merged_raw, MAX_MERGED_RAW_CONTEXT_TOKENS, prefix="[older notes trimmed] ..."
                        )
                if not reworded:
                    clean_summary = old_summary
                    token_cost = int(existing_row["token_cost"])
                conn.execute(
                    """
                    UPDATE memories
                    SET summary = ?,
                        token_cost = ?,
                        raw_context = ?,
                        file_refs = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        clean_summary,
                        token_cost,
                        merged_raw,
                        json.dumps(merged_refs),
                        existing_row["id"],
                    ),
                )
                if query_vec is not None and (
                    reworded
                    or existing_row["embedding"] is None
                    or existing_row["emb_model"] != self.embedder.model_name
                    or int(existing_row["emb_dim"] or 0) != int(query_vec.size)
                ):
                    self._upsert_embedding(conn, vec_ready, str(existing_row["id"]), query_vec)
                return CheckpointResult(
                    id=str(existing_row["id"]),
                    status="deduplicated",
                    category=category,
                    summary=clean_summary,
                    token_cost=token_cost,
                    summary_truncated=was_truncated,
                    similarity=round(sim, 4),
                    file_refs=merged_refs,
                )

            # For delta-only task_state, retire previous active task_state on this branch.
            if category == "task_state":
                retired_rows = conn.execute(
                    """
                    SELECT id FROM memories
                    WHERE project_hash = ? AND branch = ?
                      AND category = 'task_state' AND is_active = 1
                    """,
                    (project_hash, branch),
                ).fetchall()
                if retired_rows:
                    retired_ids = [str(r["id"]) for r in retired_rows]
                    placeholders = ",".join("?" for _ in retired_ids)
                    conn.execute(
                        f"""
                        UPDATE memories
                        SET is_active = 0, updated_at = CURRENT_TIMESTAMP
                        WHERE id IN ({placeholders})
                        """,
                        retired_ids,
                    )
                    conn.execute(
                        f"DELETE FROM memory_embeddings WHERE memory_id IN ({placeholders})",
                        retired_ids,
                    )
                    if vec_ready:
                        with suppress(sqlite3.Error):
                            conn.execute(
                                f"DELETE FROM memories_vec WHERE memory_id IN ({placeholders})",
                                retired_ids,
                            )

            memory_id = f"mem_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO memories (
                    id, project_hash, branch, category, summary,
                    raw_context, file_refs, token_cost, access_count, is_active
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                """,
                (
                    memory_id,
                    project_hash,
                    branch,
                    category,
                    clean_summary,
                    raw_context.strip() if raw_context else None,
                    json.dumps(hashed_refs),
                    token_cost,
                ),
            )
            if query_vec is not None:
                self._upsert_embedding(conn, vec_ready, memory_id, query_vec)
            return CheckpointResult(
                id=memory_id,
                status="created",
                category=category,
                summary=clean_summary,
                token_cost=token_cost,
                summary_truncated=was_truncated,
                similarity=None,
                file_refs=hashed_refs,
            )

    def recall(
        self,
        *,
        project_hash: str,
        branch: str,
        project_root: Path,
        query: str,
        token_budget: int = DEFAULT_RECALL_BUDGET,
        category: str | None = None,
        include_other_branches: bool = True,
    ) -> RecallResult:
        if category is not None and category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category '{category}'. Expected one of: {', '.join(VALID_CATEGORIES)}"
            )
        budget = max(MIN_RECALL_BUDGET, min(int(token_budget), MAX_RECALL_BUDGET))
        fts_expr = build_fts_query(query)
        query_vec = self.embedder.embed(query) if query.strip() else None

        with self._connect() as (conn, vec_ready):
            where_clauses = ["m.project_hash = ?", "m.is_active = 1"]
            params: list[Any] = [project_hash]
            if not include_other_branches:
                where_clauses.append("m.branch = ?")
                params.append(branch)
            if category:
                where_clauses.append("m.category = ?")
                params.append(category)
            where_sql = " AND ".join(where_clauses)

            target_dim = int(query_vec.size) if query_vec is not None else int(self.embedder.dim)
            all_rows = conn.execute(
                f"""
                SELECT
                    m.id,
                    m.branch,
                    m.category,
                    m.summary,
                    m.file_refs,
                    m.token_cost,
                    (m.raw_context IS NOT NULL AND m.raw_context != '') AS has_raw,
                    (e.memory_id IS NOT NULL) AS has_model_emb
                FROM memories m
                LEFT JOIN memory_embeddings e
                    ON e.memory_id = m.id AND e.model = ? AND e.dim = ?
                WHERE {where_sql}
                ORDER BY m.updated_at DESC
                """,
                [self.embedder.model_name, target_dim, *params],
            ).fetchall()

            if not all_rows:
                mode = "fts5" if query_vec is None else "hybrid"
                return RecallResult(
                    items=[],
                    tokens_used=estimate_result_tokens(_recall_payload(branch, mode, 0, budget, False, [])),
                    token_budget=budget,
                    search_mode=mode,
                    branch=branch,
                )

            row_by_id = {str(r["id"]): r for r in all_rows}

            # 1) FTS5 ranking
            fts_ranks: dict[str, int] = {}
            if fts_expr:
                try:
                    fts_rows = conn.execute(
                        f"""
                        SELECT m.id, bm25(memories_fts) AS rank_score
                        FROM memories_fts
                        JOIN memories m ON m.rowid = memories_fts.rowid
                        WHERE memories_fts MATCH ? AND {where_sql}
                        ORDER BY rank_score ASC
                        LIMIT 50
                        """,
                        [fts_expr, *params],
                    ).fetchall()
                    for idx, r in enumerate(fts_rows, start=1):
                        fts_ranks[str(r["id"])] = idx
                except sqlite3.Error:
                    fts_ranks = {}

            # 2) Vector ranking (sqlite-vec when available, else NumPy cosine over BLOBs)
            vec_ranks: dict[str, int] = {}
            vec_sims: dict[str, float] = {}
            if query_vec is not None:
                vec_scored: list[tuple[str, float]] = []
                used_vec0 = False
                if (
                    vec_ready
                    and int(query_vec.size) == self.embedder.dim
                    and category is None
                    and include_other_branches
                ):
                    try:
                        vec_rows = conn.execute(
                            """
                            SELECT memory_id, distance
                            FROM memories_vec
                            WHERE embedding MATCH ? AND k = ?
                            ORDER BY distance ASC
                            """,
                            (pack_vector(query_vec), 50),
                        ).fetchall()
                        candidate_hits: list[tuple[str, float]] = []
                        for r in vec_rows:
                            mid = str(r["memory_id"])
                            if mid in row_by_id and bool(row_by_id[mid]["has_model_emb"]):
                                # sqlite-vec L2 distance on unit vectors -> cosine sim = 1 - d^2 / 2
                                dist = float(r["distance"])
                                sim = max(-1.0, 1.0 - (dist * dist) / 2.0)
                                candidate_hits.append((mid, sim))
                        if candidate_hits and (
                            len(candidate_hits) == len(vec_rows) or len(candidate_hits) >= 50
                        ):
                            vec_scored = candidate_hits
                            used_vec0 = True
                    except sqlite3.Error:
                        used_vec0 = False

                if not used_vec0:
                    emb_rows = conn.execute(
                        f"""
                        SELECT e.memory_id, e.embedding
                        FROM memory_embeddings e
                        JOIN memories m ON m.id = e.memory_id
                        WHERE e.model = ? AND e.dim = ? AND {where_sql}
                        """,
                        [self.embedder.model_name, target_dim, *params],
                    ).fetchall()
                    emb_by_id = {str(r["memory_id"]): r["embedding"] for r in emb_rows}
                    for mid in row_by_id:
                        blob = emb_by_id.get(mid)
                        if blob is None:
                            continue
                        sim = cosine_similarity(query_vec, unpack_vector(blob))
                        vec_scored.append((mid, sim))
                    vec_scored.sort(key=lambda pair: pair[1], reverse=True)

                for idx, (mid, sim) in enumerate(vec_scored[:50], start=1):
                    if sim > 0.15:
                        vec_ranks[mid] = idx
                        vec_sims[mid] = sim

            # 3) Reciprocal Rank Fusion + branch affinity
            if fts_ranks:
                search_mode = "hybrid" if vec_ranks else "fts5"
            else:
                search_mode = "vector"
            candidate_ids = set(fts_ranks) | set(vec_ranks)
            if not candidate_ids:
                # Fallback to recent active memories so broad queries still orient Claude.
                candidate_ids = set(list(row_by_id.keys())[:20])
                search_mode = "recent"

            scored: list[tuple[str, float]] = []
            for idx_recency, mid in enumerate(row_by_id.keys()):
                if mid not in candidate_ids:
                    continue
                score = 0.0
                if mid in fts_ranks:
                    score += 1.0 / (_RRF_K + fts_ranks[mid])
                if mid in vec_ranks:
                    score += 1.0 / (_RRF_K + vec_ranks[mid])
                    score += max(0.0, vec_sims.get(mid, 0.0)) * 0.01
                if not fts_ranks and not vec_ranks:
                    score += 1.0 / (_RRF_K + idx_recency + 1)
                if str(row_by_id[mid]["branch"]) == branch:
                    score *= 1.25
                scored.append((mid, score))

            scored.sort(key=lambda pair: pair[1], reverse=True)

            # 4) Greedy token-budget packing + live file hash staleness check. The cost is the
            # whole tool result as sent, with tokens_used at its largest value (the budget).
            def cost(packed: list[MemoryItem]) -> int:
                return estimate_result_tokens(
                    _recall_payload(branch, search_mode, budget, budget, False, packed)
                )

            items: list[MemoryItem] = []
            tokens_used = cost(items)
            raw_tokens_avoided = 0
            truncated_by_budget = False
            accessed_ids: list[str] = []

            for mid, _score in scored:
                row = row_by_id[mid]
                # A memory adds at least its summary and some JSON, so one that can't fit even
                # without flags is skipped before its files are hashed.
                if items and tokens_used + int(row["token_cost"]) + 12 > budget:
                    truncated_by_budget = True
                    continue
                file_refs = _parse_file_refs(row["file_refs"])
                statuses = check_file_refs_staleness(file_refs, project_root)
                item = MemoryItem(
                    id=mid,
                    category=str(row["category"]),
                    branch=str(row["branch"]),
                    summary=str(row["summary"]),
                    staleness_flags=format_staleness_flags(statuses),
                    has_raw_context=bool(row["has_raw"]),
                )
                packed_cost = cost([*items, item])
                if packed_cost > budget and items:
                    truncated_by_budget = True
                    continue
                if packed_cost > budget:
                    # Always fit the top result: flags get what the summary leaves over, but at
                    # least half; then the summary is cut to the rest.
                    bare = replace(item, summary="", staleness_flags=[])
                    room = budget - cost([bare])
                    limit = cost([bare]) + max(room // 2, room - int(row["token_cost"]))
                    item.staleness_flags = fit_staleness_flags(
                        item.staleness_flags,
                        lambda flags, bare=bare, limit=limit: (
                            cost([replace(bare, staleness_flags=flags)]) <= limit
                        ),
                    )
                    left = budget - cost([replace(item, summary="")])
                    item.summary, _ = truncate_to_tokens(item.summary, max(0, left))
                    while item.summary and cost([item]) > budget:
                        smaller = max(0, estimate_tokens(item.summary) - 1)
                        item.summary, _ = truncate_to_tokens(item.summary, smaller)
                    packed_cost = cost([item])
                    if packed_cost > budget:
                        truncated_by_budget = True
                        continue
                items.append(item)
                tokens_used = packed_cost
                accessed_ids.append(mid)

            if accessed_ids:
                placeholders = ",".join("?" for _ in accessed_ids)
                raw_rows = conn.execute(
                    f"""
                    SELECT raw_context
                    FROM memories
                    WHERE id IN ({placeholders}) AND raw_context IS NOT NULL AND raw_context != ''
                    """,
                    accessed_ids,
                ).fetchall()
                for rr in raw_rows:
                    raw_tokens_avoided += estimate_tokens(str(rr["raw_context"]))

                def count_use() -> None:
                    conn.execute(
                        f"UPDATE memories SET access_count = access_count + 1 WHERE id IN ({placeholders})",
                        accessed_ids,
                    )
                    if raw_tokens_avoided > 0:
                        self._insert_metric(
                            conn,
                            "recall_progressive_disclosure",
                            tokens_used + raw_tokens_avoided,
                            tokens_used,
                        )

                _write_if_free(conn, count_use)

            return RecallResult(
                items=items,
                tokens_used=tokens_used,
                token_budget=budget,
                search_mode=search_mode,
                truncated_by_budget=truncated_by_budget,
                branch=branch,
            )

    def expand(
        self,
        *,
        memory_id: str,
        project_root: Path,
        max_tokens: int = DEFAULT_EXPAND_MAX_TOKENS,
        project_hash: str | None = None,
    ) -> ExpandResult | None:
        with self._connect() as (conn, _):
            if project_hash is not None:
                row = conn.execute(
                    "SELECT * FROM memories WHERE id = ? AND project_hash = ? AND is_active = 1",
                    (memory_id, project_hash),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM memories WHERE id = ? AND is_active = 1",
                    (memory_id,),
                ).fetchone()
            if row is None:
                return None

            raw_full = str(row["raw_context"] or "")
            bounded_tokens = max(50, min(int(max_tokens), MAX_EXPAND_MAX_TOKENS))
            raw_text, raw_truncated = truncate_to_tokens(raw_full, bounded_tokens)
            file_refs = _parse_file_refs(row["file_refs"])
            statuses = check_file_refs_staleness(file_refs, project_root)

            _write_if_free(
                conn,
                lambda: conn.execute(
                    "UPDATE memories SET access_count = access_count + 1 WHERE id = ?",
                    (memory_id,),
                ),
            )

            return ExpandResult(
                id=str(row["id"]),
                category=str(row["category"]),
                branch=str(row["branch"]),
                summary=str(row["summary"]),
                raw_context=raw_text,
                raw_truncated=raw_truncated,
                file_statuses=statuses,
                updated_at=str(row["updated_at"]),
            )

    def get_active_task_state(
        self, *, project_hash: str, branch: str
    ) -> tuple[str, str] | None:
        """(summary, raw_context) of the branch's current task_state, if any."""
        with self._connect() as (conn, _):
            row = conn.execute(
                """
                SELECT summary, raw_context FROM memories
                WHERE project_hash = ? AND branch = ?
                  AND category = 'task_state' AND is_active = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (project_hash, branch),
            ).fetchone()
        if row is None:
            return None
        return str(row["summary"]), str(row["raw_context"] or "")

    def get_bootstrap_context(
        self,
        *,
        project_hash: str,
        branch: str,
        project_root: Path,
        max_tokens: int = SESSION_BOOTSTRAP_MAX_TOKENS,
    ) -> BootstrapResult:
        """Build compact <session-bootstrap> (<300 tokens) for SessionStart hook."""
        with self._connect() as (conn, _):
            task_row = conn.execute(
                """
                SELECT * FROM memories
                WHERE project_hash = ? AND branch = ?
                  AND category = 'task_state' AND is_active = 1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (project_hash, branch),
            ).fetchone()

            recent_rows = conn.execute(
                """
                SELECT * FROM memories
                WHERE project_hash = ? AND is_active = 1
                  AND category IN ('architecture', 'decision', 'bugfix')
                ORDER BY CASE WHEN branch = ? THEN 0 ELSE 1 END, updated_at DESC
                LIMIT 6
                """,
                (project_hash, branch),
            ).fetchall()

        if task_row is None and not recent_rows:
            return BootstrapResult(text="", has_content=False)

        safe_branch = html.escape(branch, quote=True)
        open_tag = f'<session-bootstrap branch="{safe_branch}">'
        close_tag = "</session-bootstrap>"
        lines: list[str] = [open_tag]
        stale_warnings: list[str] = []

        if task_row is not None:
            task_summary, _ = truncate_to_tokens(str(task_row["summary"]), TASK_STATE_MAX_TOKENS)
            lines.append(f"Active Task ({task_row['id']}): {_sanitize_bootstrap_text(task_summary)}")
            statuses = check_file_refs_staleness(_parse_file_refs(task_row["file_refs"]), project_root)
            stale_warnings.extend(format_staleness_flags(statuses))

        header_budget = estimate_tokens("\n".join(lines)) + 16
        remaining = max(0, max_tokens - header_budget)

        decision_lines: list[str] = []
        for row in recent_rows:
            statuses = check_file_refs_staleness(_parse_file_refs(row["file_refs"]), project_root)
            flags = [_sanitize_bootstrap_text(f) for f in format_staleness_flags(statuses)]
            tag = f" {' '.join(flags)}" if flags else ""
            safe_summary = _sanitize_bootstrap_text(str(row["summary"]))
            entry = f"- [{row['category']}|{row['id']}] {safe_summary}{tag}"
            cost = estimate_tokens(entry)
            if cost <= remaining:
                decision_lines.append(entry)
                remaining -= cost
            else:
                stale_warnings.extend(flags)  # the line that would have shown them is left out

        if decision_lines:
            lines.append("Recent Memory:")
            lines.extend(decision_lines)

        unique_stale = [_sanitize_bootstrap_text(w) for w in dict.fromkeys(stale_warnings)]
        if unique_stale and remaining > 12:
            warn_line = f"Stale Warnings: {' '.join(unique_stale[:4])}"
            if estimate_tokens(warn_line) <= remaining:
                lines.append(warn_line)

        lines.append(close_tag)
        block = "\n".join(lines)
        if estimate_tokens(block) > max_tokens:
            wrapper_tokens = estimate_tokens(f"{open_tag}\n{close_tag}")
            inner_budget = max(0, max_tokens - wrapper_tokens)
            inner_text = "\n".join(lines[1:-1])
            trimmed_inner, _ = truncate_to_tokens(inner_text, inner_budget)
            block = (
                f"{open_tag}\n{trimmed_inner}\n{close_tag}"
                if trimmed_inner
                else f"{open_tag}\n{close_tag}"
            )
        return BootstrapResult(text=block, has_content=True)

    def get_cached_artifact(self, file_hash: str) -> CachedArtifact | None:
        with self._connect() as (conn, _):
            row = conn.execute(
                "SELECT language, compacted_content FROM artifact_cache WHERE file_hash = ?",
                (file_hash,),
            ).fetchone()
            if row is None:
                return None
            return CachedArtifact(
                language=str(row["language"]),
                compacted_content=str(row["compacted_content"]),
            )

    def put_cached_artifact(
        self,
        *,
        file_hash: str,
        file_path: str | None,
        language: str,
        compacted_content: str,
        original_tokens: int,
        compacted_tokens: int,
        metric: tuple[str, int, int] | None = None,
    ) -> None:
        """Cache one outline. `metric` (event_type, original, returned) is recorded with it, in
        the same write transaction, which saves opening a second connection."""
        with self._connect() as (conn, _):
            row = (
                file_hash, file_path, language, compacted_content, original_tokens, compacted_tokens,
            )
            _write_if_free(conn, lambda: self._insert_artifact(conn, metric, row))

    def _insert_artifact(
        self, conn: sqlite3.Connection, metric: tuple[str, int, int] | None, row: tuple[Any, ...]
    ) -> None:
        conn.execute(
            """
            INSERT INTO artifact_cache (
                file_hash, file_path, language, compacted_content,
                original_tokens, compacted_tokens
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_hash) DO UPDATE SET
                file_path = excluded.file_path,
                compacted_content = excluded.compacted_content,
                original_tokens = excluded.original_tokens,
                compacted_tokens = excluded.compacted_tokens,
                created_at = CURRENT_TIMESTAMP
            """,
            row,
        )
        if metric is not None:
            self._insert_metric(conn, *metric)

    def record_metric(self, event_type: str, original_tokens: int, returned_tokens: int) -> None:
        with self._connect() as (conn, _):
            _write_if_free(
                conn,
                lambda: self._insert_metric(conn, event_type, original_tokens, returned_tokens),
            )

    @staticmethod
    def _insert_metric(
        conn: sqlite3.Connection, event_type: str, original_tokens: int, returned_tokens: int
    ) -> None:
        conn.execute(
            """
            INSERT INTO token_metrics (event_type, original_tokens, returned_tokens)
            VALUES (?, ?, ?)
            """,
            (event_type, int(original_tokens), int(returned_tokens)),
        )

    def prune(self, *, older_than_days: int = 30, dry_run: bool = False) -> dict[str, Any]:
        """Delete retired memories and stale cache rows; fold old metrics into per-event totals.

        Active memories are never touched. Metric totals (and so `estimated_tokens_saved`) are
        preserved: old rows are replaced by one summed row per event_type.
        """
        days = int(older_than_days)
        if days < 0:
            raise ValueError("older_than_days must be >= 0")
        cutoff = f"-{days} days"
        with self._connect(write=not dry_run) as (conn, vec_ready):
            retired_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM memories WHERE is_active = 0 AND updated_at < datetime('now', ?)",
                    (cutoff,),
                ).fetchall()
            ]
            cache_count = conn.execute(
                "SELECT COUNT(*) FROM artifact_cache WHERE created_at < datetime('now', ?)",
                (cutoff,),
            ).fetchone()[0]
            metric_groups = conn.execute(
                """
                SELECT event_type, COUNT(*) AS n,
                       SUM(original_tokens) AS orig, SUM(returned_tokens) AS ret
                FROM token_metrics WHERE created_at < datetime('now', ?)
                GROUP BY event_type
                """,
                (cutoff,),
            ).fetchall()
            folded = sum(int(g["n"]) - 1 for g in metric_groups)

            if not dry_run:
                if retired_ids:
                    placeholders = ",".join("?" for _ in retired_ids)
                    if vec_ready:
                        with suppress(sqlite3.Error):
                            conn.execute(
                                f"DELETE FROM memories_vec WHERE memory_id IN ({placeholders})",
                                retired_ids,
                            )
                    conn.execute(
                        f"DELETE FROM memory_embeddings WHERE memory_id IN ({placeholders})",
                        retired_ids,
                    )
                    conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", retired_ids)
                conn.execute(
                    "DELETE FROM artifact_cache WHERE created_at < datetime('now', ?)", (cutoff,)
                )
                if folded > 0:
                    conn.execute(
                        "DELETE FROM token_metrics WHERE created_at < datetime('now', ?)", (cutoff,)
                    )
                    conn.executemany(
                        """
                        INSERT INTO token_metrics
                            (event_type, original_tokens, returned_tokens, created_at)
                        VALUES (?, ?, ?, datetime('now', ?))
                        """,
                        [
                            (g["event_type"], int(g["orig"]), int(g["ret"]), cutoff)
                            for g in metric_groups
                        ],
                    )

        if not dry_run and (retired_ids or cache_count or folded > 0):
            with self._connect() as (conn, _), suppress(sqlite3.Error):
                conn.execute("VACUUM")  # shrink the file; must run outside a transaction

        return {
            "dry_run": dry_run,
            "older_than_days": days,
            "retired_memories_deleted": len(retired_ids),
            "cached_artifacts_deleted": int(cache_count),
            "metric_rows_folded": folded,
        }

    def get_stats(self, project_hash: str | None = None) -> dict[str, Any]:
        with self._connect() as (conn, vec_ready):
            where = "is_active = 1 AND project_hash = ?" if project_hash else "is_active = 1"
            params: tuple[Any, ...] = (project_hash,) if project_hash else ()
            by_cat = {
                str(r["category"]): int(r["cnt"])
                for r in conn.execute(
                    f"SELECT category, COUNT(*) AS cnt FROM memories WHERE {where} GROUP BY category",
                    params,
                ).fetchall()
            }
            emb_count = conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0]
            cache_count = conn.execute("SELECT COUNT(*) FROM artifact_cache").fetchone()[0]
            metric_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS events,
                    COALESCE(SUM(original_tokens), 0) AS orig,
                    COALESCE(SUM(returned_tokens), 0) AS ret
                FROM token_metrics
                """
            ).fetchone()

            orig = int(metric_row["orig"])
            ret = int(metric_row["ret"])
            return {
                "db_path": str(self.db_path),
                "sqlite_vec_enabled": vec_ready,
                "schema_version": get_schema_version(conn),
                "active_memories": sum(by_cat.values()),
                "by_category": by_cat,
                "embeddings_stored": int(emb_count),
                "cached_artifacts": int(cache_count),
                "metric_events": int(metric_row["events"]),
                "estimated_tokens_saved": max(0, orig - ret),
            }


def _normalized(summary: str) -> str:
    return " ".join(summary.split()).lower()


def _parse_file_refs(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _merge_file_refs(
    existing_raw: Any,
    new_refs: list[dict[str, str | None]],
) -> list[dict[str, str | None]]:
    merged: dict[str, str | None] = {}
    for ref in _parse_file_refs(existing_raw):
        p = str(ref.get("path", "")).strip()
        if p:
            merged[p] = ref.get("sha256")
    for ref in new_refs:
        p = str(ref.get("path", "")).strip()
        if p:
            merged[p] = ref.get("sha256")
    return [{"path": p, "sha256": sha} for p, sha in merged.items()]
