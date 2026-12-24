"""Token-minimized FastMCP stdio server exposing the 4 working-memory tools."""

from __future__ import annotations

import contextlib
import functools
import logging
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, TypeVar

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.stdio import stdio_server

from claude_token_saver_memory.compaction.router import compact_artifact_content
from claude_token_saver_memory.config import (
    AUTO_COMPACT_TOKENS,
    COMPACT_MIN_SAVING,
    COMPACT_MIN_SAVING_TOKENS,
    COMPACT_STATS_MIN_TOKENS,
    DEFAULT_COMPACT_MAX_TOKENS,
    DEFAULT_EXPAND_MAX_TOKENS,
    DEFAULT_RECALL_BUDGET,
    Config,
    configure_utf8_stdio,
    prepare_stdin_for_serve,
)
from claude_token_saver_memory.db.schema import SchemaVersionError
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import (
    EmbeddingProvider,
    FastEmbedProvider,
    NullEmbeddingProvider,
)
from claude_token_saver_memory.files import normalize_rel_path, read_text_file, resolve_project_path
from claude_token_saver_memory.project import ProjectContext, detect_project_context
from claude_token_saver_memory.tokens import estimate_result_tokens

CategoryLiteral = Literal["decision", "bugfix", "architecture", "task_state", "file_summary"]
ArtifactKindLiteral = Literal["auto", "code", "log", "diff"]
MAX_COMPACT_FILE_BYTES = 5 * 1024 * 1024

# Expected failures (bad input, unreadable file, locked/newer database) come back as
# {"error": ...} so Claude gets a readable message instead of a raw exception.
_TOOL_ERRORS = (ValueError, OSError, sqlite3.Error, SchemaVersionError)
_F = TypeVar("_F", bound=Callable[..., dict[str, Any]])


def _errors_as_dict(fn: _F) -> _F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except _TOOL_ERRORS as exc:
            return {"error": str(exc)}

    return wrapper  # type: ignore[return-value]


class MemoryService:
    """Testable service facade backing the 4 MCP tools."""

    def __init__(
        self,
        config: Config | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self.config = config or Config.from_env()
        self._bound_root: Path | None = None
        if embedder is not None:
            self.embedder = embedder
        elif self.config.disable_embeddings:
            self.embedder = NullEmbeddingProvider()
        else:
            self.embedder = FastEmbedProvider(
                model_name=self.config.embed_model, cache_dir=self.config.models_dir
            )

    def _allowed_roots_for(self, ctx_root: Path) -> tuple[Path, ...]:
        if self.config.allowed_roots is not None:
            return self.config.allowed_roots
        if self._bound_root is None:
            self._bound_root = ctx_root.resolve()
        return (self._bound_root,)

    def _is_path_allowed(self, target: Path, allowed_roots: tuple[Path, ...]) -> bool:
        resolved = target.resolve()
        return any(resolved.is_relative_to(root) for root in allowed_roots)

    def _locate(
        self, file_path: str, cwd: str | None, root: Path, allowed_roots: tuple[Path, ...]
    ) -> Path:
        """Find the file: relative to cwd, then to the project root; an absolute path may also be
        in another allowed root. Raises ValueError for anything outside."""
        if not Path(file_path).anchor:
            if cwd:
                start = Path(cwd).expanduser().resolve()
                nearby = (start.parent if start.is_file() else start) / file_path.replace("\\", "/")
                with contextlib.suppress(ValueError):
                    found = resolve_project_path(str(nearby), root)
                    if found.is_file():
                        return found
        else:
            for other in allowed_roots:
                with contextlib.suppress(ValueError):
                    return resolve_project_path(file_path, other)
        return resolve_project_path(file_path, root)

    def _context_and_store(self, cwd: str | None) -> tuple[ProjectContext, MemoryStore]:
        """Resolve the project for cwd; raise ValueError if cwd is invalid or outside allowed roots.

        The allowed-root check runs before git is invoked in `cwd`, and an outside path gets the
        same error whether or not it exists.
        """
        outside = ValueError(f"cwd '{cwd}' resolves outside allowed workspace root(s).")
        start: Path | None = None
        if cwd:
            if "\x00" in cwd:
                raise ValueError("cwd must not contain null bytes.")
            start = Path(cwd).expanduser().resolve()
            known_roots = self.config.allowed_roots or (
                (self._bound_root,) if self._bound_root is not None else None
            )
            if known_roots is not None and not self._is_path_allowed(start, known_roots):
                raise outside
        ctx = detect_project_context(cwd, memory_dir=self.config.memory_dir)
        if not self._is_path_allowed(start or ctx.root, self._allowed_roots_for(ctx.root)):
            raise outside
        store = MemoryStore(
            db_path=self.config.db_path_for(ctx.project_hash),
            embedder=self.embedder,
            busy_timeout_ms=self.config.sqlite_busy_timeout_ms,
            dedup_threshold=self.config.dedup_threshold,
        )
        return ctx, store

    @_errors_as_dict
    def memory_checkpoint(
        self,
        category: CategoryLiteral,
        summary: str,
        raw_context: str | None = None,
        file_refs: list[str] | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        ctx, store = self._context_and_store(cwd)
        res = store.checkpoint(
            project_hash=ctx.project_hash,
            branch=ctx.branch,
            project_root=ctx.root,
            category=category,
            summary=summary,
            raw_context=raw_context,
            file_refs=file_refs,
        )
        out: dict[str, Any] = {
            "id": res.id,
            "status": res.status,
            "category": res.category,
            "branch": ctx.branch,
            "summary": res.summary,
            "token_cost": res.token_cost,
            "file_refs_count": len(res.file_refs),
        }
        if res.summary_truncated:
            out["warning"] = "summary exceeded 100-token cap and was truncated"
        if res.similarity is not None:
            out["similarity"] = res.similarity
        return out

    @_errors_as_dict
    def memory_recall(
        self,
        query: str,
        token_budget: int = DEFAULT_RECALL_BUDGET,
        category: CategoryLiteral | None = None,
        branch: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        ctx, store = self._context_and_store(cwd)
        explicit_branch = bool(branch and branch.strip())
        target_branch = branch.strip() if explicit_branch and branch else ctx.branch
        res = store.recall(
            project_hash=ctx.project_hash,
            branch=target_branch,
            project_root=ctx.root,
            query=query,
            token_budget=token_budget,
            category=category,
            include_other_branches=not explicit_branch,
        )
        return res.to_payload()

    @_errors_as_dict
    def memory_expand(
        self,
        memory_id: str,
        max_tokens: int = DEFAULT_EXPAND_MAX_TOKENS,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        ctx, store = self._context_and_store(cwd)
        res = store.expand(
            memory_id=memory_id,
            project_root=ctx.root,
            max_tokens=max_tokens,
            project_hash=ctx.project_hash,
        )
        if res is None:
            return {"error": f"Memory '{memory_id}' not found in current project store."}
        return {
            "id": res.id,
            "category": res.category,
            "branch": res.branch,
            "summary": res.summary,
            "raw_context": res.raw_context,
            "raw_truncated": res.raw_truncated,
            "files": [
                {"path": s.path, "status": s.status}
                for s in res.file_statuses
            ],
            "updated_at": res.updated_at,
        }

    @_errors_as_dict
    def compact_artifact(
        self,
        content: str | None = None,
        file_path: str | None = None,
        kind: ArtifactKindLiteral = "auto",
        max_tokens: int = AUTO_COMPACT_TOKENS,
        save_summary: bool = False,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        ctx, store = self._context_and_store(cwd)
        rel_path: str | None = None
        source_text = content

        if source_text is None:
            if not file_path:
                return {"error": "Provide either 'content' or 'file_path'."}
            allowed_roots = self._allowed_roots_for(ctx.root)
            resolved = self._locate(file_path, cwd, ctx.root, allowed_roots)
            if resolved.is_relative_to(ctx.root.resolve()):
                rel_path = normalize_rel_path(str(resolved), ctx.root)
            if not self._is_path_allowed(resolved, allowed_roots):
                return {
                    "error": f"Path '{file_path}' resolves outside allowed workspace root(s)."
                }
            if not resolved.is_file():
                return {"error": f"File not found: {resolved}"}
            file_size = resolved.stat().st_size
            if file_size > MAX_COMPACT_FILE_BYTES:
                return {
                    "error": (
                        f"File exceeds {MAX_COMPACT_FILE_BYTES // (1024 * 1024)} MiB "
                        f"compaction limit ({file_size} bytes)."
                    )
                }
            source_text = read_text_file(resolved)
        elif file_path:
            try:
                rel_path = normalize_rel_path(file_path, ctx.root)
            except ValueError:
                rel_path = None

        hint_path = rel_path or (Path(file_path).name if file_path else None)
        res = compact_artifact_content(
            content=source_text,
            kind=kind,
            file_path=hint_path,
            max_tokens=max_tokens,
            store=store,
        )

        payload: dict[str, Any] = {"kind": res.kind}
        if res.original_tokens >= COMPACT_STATS_MIN_TOKENS:
            payload |= {
                "language": res.language,
                "original_tokens": res.original_tokens,
                "compacted_tokens": res.compacted_tokens,
                "savings_pct": res.savings_pct,
                "cache_hit": res.cache_hit,
            }
        payload["content"] = res.compacted_content
        if res.original_tokens <= (max_tokens if max_tokens > 0 else DEFAULT_COMPACT_MAX_TOKENS):
            # When compacting saves little, send the input itself: nobody has to read it again.
            whole = {"kind": res.kind, "complete": True, "content": source_text}
            cost = estimate_result_tokens(whole)
            needed = max(COMPACT_MIN_SAVING * cost, COMPACT_MIN_SAVING_TOKENS)
            if cost - estimate_result_tokens(payload) < needed:
                payload = whole

        if save_summary and res.compacted_content:
            label = hint_path or res.kind
            first_line = res.compacted_content.splitlines()[0][:120]
            cp = store.checkpoint(
                project_hash=ctx.project_hash,
                branch=ctx.branch,
                project_root=ctx.root,
                category="file_summary",
                summary=f"Compacted {label} ({res.kind}): {first_line}",
                raw_context=res.compacted_content,
                file_refs=[rel_path] if rel_path else None,
            )
            payload["saved_memory_id"] = cp.id

        return payload


def create_server(
    config: Config | None = None,
    embedder: EmbeddingProvider | None = None,
) -> tuple[FastMCP, MemoryService]:
    """Create the FastMCP instance with 4 concise, token-minimized tool definitions."""
    service = MemoryService(config=config, embedder=embedder)
    mcp = FastMCP("claude-token-saver-memory")
    for fn, desc in (
        (
            service.memory_checkpoint,
            "Save a concise (<=100 tok) decision, bugfix, architecture note, task_state delta, or file_summary; hashes file_refs and deduplicates.",
        ),
        (
            service.memory_recall,
            "Search saved project memories within token_budget; returns compact summaries only and flags stale file_refs.",
        ),
        (
            service.memory_expand,
            "Fetch full raw_context and live file staleness for a single memory_id returned by memory_recall.",
        ),
        (
            service.compact_artifact,
            "Compress code (AST skeleton + SHA-256 cache), logs (dedup/fold), or git diffs to save context tokens. max_tokens 0 = auto.",
        ),
    ):
        mcp.tool(description=desc)(fn)
    return mcp, service


class _UninterruptedSend:
    """The server's outgoing stream, with sends that a cancelled call can't break off.

    When a client cancels a call whose answer is waiting to be written, MCP SDK 1.x lets the cancel
    escape (RequestResponder.__exit__ drops its cancel scope's result), and that ends the server.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._waiting: set[Any] = set()

    async def send(self, item: Any) -> None:
        message = item.message.root
        # Only answers have an id but no method. Cancelling adds a second answer ("Request
        # cancelled") to a call whose real one is already on its way: send just one.
        answers = None if hasattr(message, "method") else getattr(message, "id", None)
        if answers is not None and answers in self._waiting:
            return
        self._waiting.add(answers)
        try:
            with anyio.CancelScope(shield=True):
                await self._stream.send(item)
        finally:
            self._waiting.discard(answers)

    async def __aenter__(self) -> _UninterruptedSend:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._stream.__aexit__(*exc)


async def _serve_stdio(mcp: FastMCP) -> None:
    """FastMCP.run_stdio_async, with _UninterruptedSend around the outgoing stream."""
    server = mcp._mcp_server
    async with stdio_server() as (read, write):
        await server.run(read, _UninterruptedSend(write), server.create_initialization_options())


def run_stdio_server(config: Config | None = None) -> None:
    """Start the local MCP server over stdio with Windows-safe UTF-8 streams."""
    configure_utf8_stdio()
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = config or Config.from_env()
    if cfg.allowed_roots is None:
        try:
            root = detect_project_context(None).root
        except TimeoutError as exc:
            logging.getLogger(__name__).warning("%s Using the current folder as the root.", exc)
            root = Path.cwd()
        cfg = replace(cfg, allowed_roots=(root.resolve(),))
    mcp, _ = create_server(config=cfg)
    prepare_stdin_for_serve()
    anyio.run(_serve_stdio, mcp)
