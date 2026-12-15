# `claude-token-saver-memory`

Cross-platform (**Windows & Linux**) local Model Context Protocol (MCP) server that gives Claude Code a **structured, query-on-demand working memory** backed by SQLite FTS5 + `sqlite-vec`, local ONNX embeddings (`BAAI/bge-small-en-v1.5` via `fastembed`), Tree-sitter code outlines for Python, TypeScript and JavaScript, log/diff compaction, and automated `SessionStart` / `PreCompact` hooks.

See [docs/TUTORIAL_ELI5.md](docs/TUTORIAL_ELI5.md) for a beginner step-by-step tutorial, [docs/USER_MANUAL.md](docs/USER_MANUAL.md) for the complete user manual, and [docs/DESIGN.md](docs/DESIGN.md) for the architecture and data model.

---

## Features

- **4 Token-Minimized MCP Tools** (progressive disclosure):
  - `memory_checkpoint` — saves concise (`<= 100` token) decisions, bug root causes, architecture notes, `task_state` deltas, or `file_summary` entries; hashes `file_refs` and deduplicates near-identical entries (`cosine >= 0.92`).
  - `memory_recall` — hybrid FTS5 BM25 + vector search (Reciprocal Rank Fusion) packed strictly within `token_budget`, automatically flagging `[STALE]` / `[MISSING]` files.
  - `memory_expand` — fetches `raw_context` on demand for a single `memory_id`.
  - `compact_artifact` — strips function bodies from Python (`tree-sitter-python`) and TypeScript/JavaScript (`tree-sitter-typescript`, incl. TSX/JSX) files, keeping signatures, types and docstrings/JSDoc (cached by SHA-256), folds noisy test/build logs (ANSI strip, passing test fold, stack-frame collapse, error dedup), and compacts git diffs (lockfile folding).
- **Cross-Platform by Design (Windows + Linux Mint):**
  - Pure Python + prebuilt wheels (`sqlite-vec`, `fastembed`/`onnxruntime`, `tree-sitter-python`, `tree-sitter-typescript`) — **no Visual Studio C++ Build Tools** needed on Windows.
  - LF-normalized SHA-256 hashing and POSIX-normalized `file_refs` so Windows CRLF and Linux LF checkouts never cause false stale warnings.
  - SQLite WAL mode + `busy_timeout=5000` + forced UTF-8 `stdio` streams.
  - Unified Python CLI hooks (`SessionStart` & `PreCompact`) — zero `.sh` / `.ps1` scripts required.
  - Graceful fallback: lazy-loads ONNX embeddings for fast cold starts and falls back cleanly to NumPy cosine or FTS5-only if offline.

---

## Quickstart (Windows & Linux)

### 1. Install `uv` (if not already installed)

**Windows (PowerShell):**
```powershell
winget install --id=astral-sh.uv -e
```

**Linux Mint / Ubuntu (Bash):**
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Install `claude-token-saver-memory`

From the repository root (works identically in PowerShell and Bash):

```bash
uv tool install .
```

*(For local development: `uv sync --group dev` and run via `uv run claude-token-saver-memory ...`.)*

### 3. Verify Environment & Pre-warm ONNX Model

```bash
claude-token-saver-memory doctor --warmup
```

This checks SQLite FTS5, `sqlite-vec`, the Python and TypeScript tree-sitter grammars, and caches the ~33 MB quantized `BAAI/bge-small-en-v1.5` ONNX model locally for 100% offline semantic search.

### 4. Register with Claude Code (MCP + Hooks + `CLAUDE.md`)

```bash
claude-token-saver-memory install --claude-md --register-mcp
```

Or register the MCP server manually at user scope:

```bash
claude mcp add -s user claude-token-saver-memory -- claude-token-saver-memory serve
```

---

## CLI Commands

| Command | Description |
| --- | --- |
| `claude-token-saver-memory serve` | Runs the local `stdio` MCP server. |
| `claude-token-saver-memory hook session-start` | Emits `<session-bootstrap>` (`<= 300` tokens) for Claude Code's `SessionStart` hook. |
| `claude-token-saver-memory hook pre-compact` | Extracts unsaved state deltas and file hashes from the transcript JSONL before `/compact`. |
| `claude-token-saver-memory install` | Safely backs up and updates `~/.claude/settings.json` with hooks (add `--claude-md`, `--register-mcp`, or `--uninstall`; `--uninstall --claude-md` also removes the CLAUDE.md block). |
| `claude-token-saver-memory status` | Shows active memories, cache counts, and estimated tokens saved for the current repo. |
| `claude-token-saver-memory savings [--json]` | Estimates tokens saved minus the tools' own cost, for all projects, from Claude Code's transcripts. |
| `claude-token-saver-memory prune [--days 30] [--dry-run] [--all]` | Deletes retired memories and old cache rows, folds old savings records into totals, and shrinks the DB. Active memories are never touched. `--all` cleans every project's database in `CLAUDE_MEMORY_DIR`. |
| `claude-token-saver-memory doctor [--warmup]` | Verifies FTS5, `sqlite-vec`, `tree-sitter-python`, `tree-sitter-typescript`, and ONNX embeddings. |

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLAUDE_MEMORY_DIR` | `~/.claude/mcp-memory` | Directory storing per-repository SQLite `.db` files. |
| `CLAUDE_MEMORY_EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | `fastembed` ONNX embedding model name. |
| `CLAUDE_MEMORY_DISABLE_EMBEDDINGS` | `false` | Set to `1` / `true` to run in pure FTS5 mode with zero embedding model load. |
| `CLAUDE_MEMORY_ALLOWED_ROOTS` | launch repo root | Folders the MCP tools may use (`compact_artifact` file reads and every tool's `cwd`). Separate with `;` on Windows, `:` on Linux. |
| `CLAUDE_MEMORY_SHARE_BY_REMOTE` | `false` | Set to `1` / `true` to key the memory DB by the git remote URL only, so several checkouts of one repo share memories. Only for checkouts you trust. |

---

## Development & Testing

```bash
uv sync --group dev
uv run ruff check src tests
uv run pytest -v
```

## License

MIT. See [LICENSE](LICENSE).
