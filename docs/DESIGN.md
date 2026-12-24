# Local Token-Saving MCP Server for Claude Code — Design

To reduce token usage across Claude Code sessions, a local Model Context Protocol (MCP) server should operate as a **structured, query-on-demand working memory** rather than dumping flat markdown files into the context window.

By combining local SQLite storage with AST/diff-based context compaction and Claude Code's native `PreCompact` / `SessionStart` hooks, you can offload large exploration histories, tool outputs, and architectural states out of the active prompt buffer while keeping them instantly retrievable.

---

### 1. System Architecture

The system uses a lightweight local `stdio` MCP server backed by **SQLite (with FTS5 full-text search and `sqlite-vec` for local embeddings)**, paired with Claude Code lifecycle hooks to automate state capture before native compaction occurs.

```
┌─────────────────────────────────────────────────────────────────┐
│                        Claude Code CLI                          │
│  ┌──────────────────────┐         ┌──────────────────────────┐  │
│  │  Active Prompt Buffer│◄──MCP──►│  Lifecycle Hooks         │  │
│  │  (Lean Context)      │  stdio  │  (SessionStart/PreCompact│  │
│  └──────────────────────┘         └────────────┬─────────────┘  │
└────────────────────────────────────────────────┼────────────────┘
                                                 │
┌────────────────────────────────────────────────▼────────────────┐
│                 Local MCP Server (Python / FastMCP)             │
│  ┌─────────────────────┐  ┌──────────────────────────────────┐  │
│  │ Compaction Engine   │  │ Memory Retrieval & Ranking       │  │
│  │ - Tree-sitter AST   │  │ - Hybrid Search (FTS5 + Vector)  │  │
│  │ - Log Deduplicator  │  │ - File Hash Invalidation       │  │
│  │ - State Diffing     │  │ - Token-Budgeted Slicing         │  │
│  └──────────┬──────────┘  └────────────────┬─────────────────┘  │
│             └──────────────┬───────────────┘                    │
│                            ▼                                    │
│           ┌─────────────────────────────────┐                   │
│           │  ~/.claude/mcp-memory/<repo>.db │                   │
│           │  (SQLite + FTS5 + sqlite-vec)   │                   │
│           └─────────────────────────────────┘                   │
└─────────────────────────────────────────────────────────────────┘
```

---

### 2. Core Data Schema (SQLite)

Partitioning memory by Git repository and branch ensures memories don't pollute unrelated projects. Storing SHA-256 hashes of referenced files prevents Claude from trusting stale architectural notes after code changes.

```sql
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    project_hash TEXT NOT NULL,
    branch TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('decision', 'bugfix', 'architecture', 'task_state', 'file_summary')),
    summary TEXT NOT NULL,          -- Ultra-compact representation (<= 100 tokens)
    raw_context TEXT,               -- Full details (fetched only on explicit drill-down)
    file_refs JSON,                 -- [{"path": "src/auth.py", "sha256": "a1b2..."}]
    token_cost INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Fast keyword lookup without loading embeddings into memory (kept in sync via triggers)
CREATE VIRTUAL TABLE memories_fts USING fts5(
    id UNINDEXED,
    summary,
    raw_context,
    content='memories',
    content_rowid='rowid'
);

-- Supporting tables: memory_embeddings (BLOB + dim + model + optional vec0 memories_vec),
-- artifact_cache (language:v<format>:sha256 AST skeletons), and token_metrics (savings telemetry).
```

---

### 3. MCP Tool Interface (Token-Minimized)

Keep tool schemas concise—every tool definition consumes system prompt tokens on every turn. Expose four focused tools designed around **progressive disclosure** (fetch summaries first, expand only when needed):

| Tool Name | Purpose | Token-Saving Mechanism |
| --- | --- | --- |
| `memory_checkpoint` | Saves decisions, bug root causes, or task progress. | Enforces a strict `max_tokens` (`<= 100`) cap on `summary`, deduplicates against existing entries via cosine similarity (`>= 0.92`), and hashes linked files. |
| `memory_recall` | Queries past decisions or summaries before exploring code. | Accepts a `token_budget` parameter (e.g., `500` tokens). Returns ranked `summary` fields only, automatically flagging entries whose `file_refs` SHA-256 hashes no longer match disk. |
| `memory_expand` | Fetches `raw_context` for a specific `memory_id`. | Prevents bulk-loading verbose stack traces or design docs unless Claude explicitly requests a single ID. |
| `compact_artifact` | Compresses large file reads, test logs, or diffs before retention. | Strips function bodies via Tree-sitter (keeping signatures/types) or collapses repetitive stack traces/build logs into error summaries + line numbers. |

---

### 4. Context-Compaction Strategies

To prevent repetitive re-reading of files and bloated conversation histories across sessions:

1. **AST Skeleton Caching (`compact_artifact`)**
   When Claude explores large files to understand interfaces, pass them through a Tree-sitter stripper that retains imports, class/interface definitions, function signatures, and docstrings while replacing implementation bodies with `...` / `{ /* ... */ }`. Cache the skeleton keyed by file SHA-256 so subsequent sessions retrieve the 200-token skeleton instead of re-reading a 3,000-token file.
2. **Delta-Only Task State**
   Instead of rewriting full session summaries, store task progress as state deltas (`completed_steps`, `active_blockers`, `next_target_file`). On startup, inject only the latest active delta (< 150 tokens) rather than historical session logs.
3. **Output Deduplication & Folding**
   For test runners and compiler errors, group identical error signatures and strip ANSI codes, repetitive stack frames (`site-packages`, `node_modules`, internal runtime frames), and passing test lines—reducing multi-kilobyte terminal dumps to a few lines.
4. **Prompt Cache Preservation**
   Never mutate existing memory entries mid-session in ways that alter early system/tool outputs, as modifying earlier context invalidates Anthropic's prompt prefix cache. Append new checkpoints at the end of the turn and reserve full memory re-injection for `SessionStart` or post-compaction recovery.

---

### 5. Claude Code Integration & Hooks

Register the local server at user scope so it works across all repositories without per-project token overhead:

```bash
claude mcp add -s user claude-token-saver-memory -- claude-token-saver-memory serve
```

Configure **Claude Code Hooks** (`~/.claude/settings.json`) to automate memory handoffs without manual prompting:

* **`SessionStart` Hook:** Runs a lightweight CLI query against the SQLite DB for the current Git repo/branch and outputs a compact `<session-bootstrap>` block (< 300 tokens) containing active task state, recent architectural decisions, and stale-file warnings.
* **`PreCompact` Hook:** Triggers right before Claude Code runs its native `/compact` routine. It extracts unsaved decisions, modified file hashes, and next steps from the transcript JSONL into SQLite so details aren't lost in the lossy compaction summary.

Add a brief directive to your global `~/.claude/CLAUDE.md`:

> *Before running broad codebase searches (`grep`/`find`) on an existing module, call `memory_recall` with a `400` token budget. Whenever you resolve a non-obvious bug or finalize an architectural choice, call `memory_checkpoint` with a concise summary and affected file paths.*

---

### 6. Target Platform & Stack Decisions

* **Target Platforms:** Cross-platform — **Windows (primary)** and **Linux Mint (secondary)**.
* **Runtime & Packaging:** Python 3.11+ with `mcp` (`FastMCP` over `stdio`) managed via `uv` (`uv tool install` / `uv run`) for zero C++ build-tool friction on Windows and identical CLI hook execution across PowerShell/CMD and Bash.
* **Storage & Hybrid Search:** Python stdlib `sqlite3` (FTS5 + WAL mode) + `sqlite-vec` + `fastembed` (`BAAI/bge-small-en-v1.5` quantized ONNX, 384-dim, 100% offline), with graceful fallback to pure-Python/NumPy vector cosine or FTS5-only if the vector extension or model isn't available.
* **AST Compaction:** `tree-sitter` + `tree-sitter-python` initially, structured with a pluggable language registry so additional grammars (TypeScript/JS, C#, Go, Rust) can be added cleanly later.
