# 1. Title Page

- **Software Name:** `claude-token-saver-memory`
- **Document Type:** User Manual
- **Software Version:** `0.2.16`
- **Documentation Date:** 2026-12-06
- **Applicable Software Version:** `0.2.16` (Python 3.11+ cross-platform release for Windows and Linux)

---

# 2. Document Purpose

This manual is the complete user guide for `claude-token-saver-memory`. It teaches new, intermediate, and advanced users how to install, configure, operate, inspect, and troubleshoot the software without needing to read source code.

### Who Should Use This Manual
- Developers using **Claude Code CLI** on **Windows** or **Linux** who want to reduce token consumption across long or multi-session coding tasks.
- Power users who want to configure automated `SessionStart` and `PreCompact` memory handoffs, workspace boundaries, or offline search modes.

### What You Will Learn
- What `claude-token-saver-memory` does and how its local memory and compaction pipeline works.
- How to install, verify, and connect it to Claude Code on Windows and Linux.
- How to use every command-line command and every Model Context Protocol (MCP) tool.
- How settings, environment variables, local SQLite databases, backups, and security boundaries behave.
- How to solve common errors and run end-to-end workflows from start to finish.

### Scope Limitations
- This manual documents only verified behavior present in `claude-token-saver-memory` `0.2.16`.
- `claude-token-saver-memory` is a **command-line application and local stdio MCP server**; it does **not** have a graphical user interface (GUI), web dashboard, cloud sync service, or user account system.
- Behavior inside Anthropic's Claude Code CLI itself (outside the hook JSON contract and `claude mcp add` command) is external to this software and is noted where verification was not possible in this environment.

---

# 3. Software Overview

### What the Software Does
`claude-token-saver-memory` gives Claude Code a **local, structured, query-on-demand working memory** stored in per-repository SQLite databases on your computer, paired with a **code, log, and diff compaction engine**.

### The Problem It Solves
During long coding sessions, Claude Code repeatedly re-reads large files, re-runs searches, and accumulates verbose test logs and diffs in its active prompt buffer. When Claude Code runs `/compact` or starts a new session, important decisions, root causes, and next steps can be lost or require expensive re-exploration.

### Primary Purpose and Major Capabilities
1. **Progressive-Disclosure Working Memory:** Stores concise summaries (capped at `100` tokens) separately from verbose `raw_context`. Claude searches compact summaries first (`memory_recall`) and loads full details only for a specific entry (`memory_expand`).
2. **Automatic Deduplication & Stale-File Detection:** Near-identical checkpoints are merged instead of duplicated. Referenced source files are hashed with line-ending-normalized SHA-256 so Claude is automatically warned (`[STALE: ...]` or `[MISSING: ...]`) when a file changes on disk.
3. **AST, Log, and Diff Compaction (`compact_artifact`):**
   - Strips Python implementation bodies using `tree-sitter-python` (and, since v0.2.0, TypeScript/JavaScript bodies using `tree-sitter-typescript`) while keeping imports, class/function signatures, type aliases, constants, and truncated docstrings, caching skeletons by SHA-256.
   - Folds noisy test/build logs (stripping ANSI escape codes, folding passing tests, collapsing internal library stack frames, and deduplicating repeated error lines).
   - Compacts unified git diffs by folding lockfiles and minified/map files while keeping code hunks.
4. **Automated Claude Code Lifecycle Hooks:**
   - `SessionStart` injects a compact `<session-bootstrap>` summary (`<= 300` tokens) at startup with zero ONNX startup delay.
   - `PreCompact` extracts recently edited files, todo items, error blockers, and decision notes from the tail of Claude Code's transcript JSONL right before `/compact`.
5. **Cross-Platform Local Operation:** Runs identically on Windows and Linux with prebuilt wheels, UTF-8 stdio handling, and optional 100% offline semantic search.

### Typical Use Cases
- Resuming a multi-day feature branch without re-explaining architecture or re-reading core modules.
- Preserving bug root causes and next steps automatically before Claude Code compacts a long conversation.
- Compressing 2,000-line Python files, noisy `pytest` outputs, or lockfile-heavy `git diff` outputs before keeping them in context.

---

# 4. System Requirements and Prerequisites

### Verified Requirements
| Requirement | Verified Value / Detail |
| --- | --- |
| **Python Runtime** | Python `>= 3.11` (`3.11`, `3.12`, `3.13` supported; verified on Python `3.12.3` Linux and CI matrix `3.11`/`3.12`/`3.13` on Windows and Ubuntu). |
| **Operating Systems** | Microsoft Windows (primary target) and POSIX / Linux (tested on Linux x86_64; macOS supported by dependency markers). |
| **Core Python Dependencies** | `mcp>=1.2.0,<2.0.0`, `fastembed>=0.4.0`, `numpy>=1.26.0`, `tree-sitter>=0.23.0`, `tree-sitter-python>=0.23.0`, `tree-sitter-typescript>=0.23.0`, and `sqlite-vec>=0.1.6` (on Windows AMD64, Linux x86_64/aarch64, macOS). |
| **SQLite FTS5** | Python's built-in `sqlite3` module compiled with FTS5 full-text search support (verified via `doctor`). |
| **File System Permissions** | Read/write access to your memory directory (default `~/.claude/mcp-memory`) and `~/.claude/settings.json` (when running `install`). |
| **Network Access** | **Optional / First-Run Only:** Needed once if downloading the ~33 MB quantized ONNX embedding model (`BAAI/bge-small-en-v1.5`) via `doctor --warmup` or first semantic search. Zero network access is required afterward or when `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1` is set. |
| **Accounts / API Keys** | **None required** by `claude-token-saver-memory` itself. |

### Optional External Tools
- **`uv` package manager:** Recommended for installing and running the CLI cleanly without manual virtual environments.
- **`git`:** Recommended. Used to detect repository roots, branch names, and remote URLs. If `git` is unavailable or you are outside a Git repo, the software falls back cleanly to the directory path and branch `"default"`.
- **`claude` CLI (Claude Code):** Required to use the MCP server and hooks inside Claude Code, and required if using `install --register-mcp`.

### Unverified Requirements
- **Minimum RAM / Disk Space:** Exact minimum hardware specifications were not benchmarked on low-memory machines. Local ONNX model caching requires ~33 MB of disk space for `BAAI/bge-small-en-v1.5` plus Python wheel storage for `onnxruntime`/`fastembed`.
- **Windows Native Execution in This Audit Environment:** Live execution was verified on Linux x86_64; Windows behavior was verified via source code inspection and GitHub Actions CI configuration (`windows-latest`).

---

# 5. Installation and Initial Setup

### Step 1: Install `uv` (Recommended)
- **Windows (PowerShell):**
  ```powershell
  winget install --id=astral-sh.uv -e
  ```
- **Linux Mint / Ubuntu (Bash):**
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

### Step 2: Install `claude-token-saver-memory`
From the repository root (works identically on Windows PowerShell and Linux Bash):
```bash
uv tool install .
```
For local development from source:
```bash
uv sync --group dev
uv run claude-token-saver-memory --version
```
**Expected result:** `claude-token-saver-memory 0.2.16`.

### Step 3: Verify Your Environment and Pre-Warm Offline Embeddings
Run the built-in diagnostic command:
```bash
claude-token-saver-memory doctor --warmup
```
**What happens:**
1. Checks Python version, `git`, and `claude` CLI availability on `PATH`.
2. Creates an in-memory SQLite DB to verify FTS5 and `sqlite-vec`.
3. Parses a sample Python function with `tree-sitter-python` and a sample TypeScript function with `tree-sitter-typescript`.
4. Downloads and caches the `BAAI/bge-small-en-v1.5` ONNX model locally (skipped if `--warmup` is omitted or `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1` is set).

### Step 4: Register Hooks, `CLAUDE.md` Guidance, and the MCP Server
```bash
claude-token-saver-memory install --claude-md --register-mcp
```
**What happens:**
1. Backs up `~/.claude/settings.json` to `~/.claude/settings.json.bak` (if it already exists and is valid JSON).
2. Idempotently merges `SessionStart` and `PreCompact` hook entries into `~/.claude/settings.json` without removing your existing hooks.
3. Appends (or updates) a bounded guidance block (`<!-- claude-token-saver-memory:start -->` ... `<!-- claude-token-saver-memory:end -->`) in `~/.claude/CLAUDE.md`.
4. Invokes `claude mcp add -s user claude-token-saver-memory -- <executable> serve` (15-second timeout). If `claude` is not found on `PATH`, the command still succeeds for hooks and prints the exact manual registration command in JSON output.

### First-Time User Considerations
- No accounts, login screens, or initial data files are required.
- Your first per-repository SQLite database is created automatically the first time a memory is checkpointed or an artifact is cached in that repository.

---

# 6. Getting Started

This walkthrough gets a first-time user from installation to their first saved and recalled memory in under 2 minutes.

1. **Open your terminal** inside any Git repository (or project folder).
2. **Check current memory status:**
   ```bash
   claude-token-saver-memory status
   ```
   On a brand-new repository, you will see `"db_exists": false` along with the detected `project_root`, `project_hash`, `branch`, and `db_path`.
3. **Launch Claude Code** in that repository. Because the MCP server is registered at user scope, Claude Code automatically launches `claude-token-saver-memory serve` over `stdio` in the background.
4. **Save your first memory (via Claude Code):** Ask Claude:
   > *"Save an architecture checkpoint summarizing our authentication flow and link `src/auth.py`."*
   Claude calls `memory_checkpoint`, creating `~/.claude/mcp-memory/<project_hash>.db` and hashing `src/auth.py`.
5. **Verify saved stats in your terminal:**
   ```bash
   claude-token-saver-memory status
   ```
   You will now see `"db_exists": true`, `"active_memories": 1`, `"by_category": {"architecture": 1}`, and `"estimated_tokens_saved"`.
6. **Close and reopen Claude Code:** When you start a new Claude Code session in the same repository, the `SessionStart` hook automatically injects `<session-bootstrap>` with your recent memory and any `[STALE]` warnings if `src/auth.py` changed while you were away.

---

# 7. Interface Overview

`claude-token-saver-memory` exposes **two user-facing interfaces**: a **Command-Line Interface (CLI)** operated directly by you (and by Claude Code hooks), and a **4-Tool MCP Server Interface** invoked by Claude Code over `stdio`. There are no graphical screens, windows, buttons, or mouse controls.

### A. Command-Line Interface (`claude-token-saver-memory`)
Invoked as `claude-token-saver-memory <command> [options]` or `python -m claude_token_saver_memory <command> [options]`.

| Command | Purpose | Output Format |
| --- | --- | --- |
| `--version` | Prints `claude-token-saver-memory 0.2.16` and exits. | Plain text (`stdout`) |
| `--help` / `-h` | Displays top-level or subcommand usage help. | Plain text (`stdout`) |
| `serve` | Runs the blocking `stdio` MCP server (used by Claude Code). | MCP JSON-RPC (`stdio`), warnings on `stderr` |
| `hook session-start` | Reads hook JSON from `stdin` and outputs `<session-bootstrap>` JSON. | JSON (`stdout`), warnings on `stderr` |
| `hook pre-compact` | Reads hook JSON from `stdin` and flushes transcript state to SQLite. | Status line (`stderr`) |
| `install` | Installs/updates hooks, optional `CLAUDE.md` block, and optional MCP registration (or removes hooks with `--uninstall`). | Formatted JSON (`stdout`) |
| `status` | Reports active memories, cache counts, and estimated tokens saved for a repo. | Formatted JSON (`stdout`) |
| `doctor` | Checks FTS5, `sqlite-vec`, `tree-sitter-python`, `tree-sitter-typescript`, `fastembed`, `git`, and `claude`. | Formatted JSON (`stdout`) |
| `prune` | Deletes retired memories and old cache rows, folds old savings records into totals, then shrinks the DB (`--days`, `--dry-run`, `--cwd`, or `--all` for every project). | Formatted JSON (`stdout`) |

### B. MCP Tool Interface (Used by Claude Code)
When `serve` runs, `FastMCP` registers exactly four concise tools:

| MCP Tool | Purpose | Primary Output |
| --- | --- | --- |
| `memory_checkpoint` | Saves a concise (`<= 100` token) memory with optional `raw_context` and `file_refs`. | JSON status (`created` / `deduplicated`), `id`, `token_cost`, `file_refs_count` |
| `memory_recall` | Hybrid FTS5 + vector search packed strictly within `token_budget`. | JSON list of compact summaries with `stale` flags and `expandable` indicator |
| `memory_expand` | Fetches `raw_context` and live file statuses for a single `memory_id`. | JSON entry with `raw_context`, `raw_truncated`, `files`, `updated_at` |
| `compact_artifact` | Compresses code (AST skeleton + cache), logs, or git diffs within `max_tokens`. | JSON with `kind`, `language`, token counts, `savings_pct`, `cache_hit`, `content` |

---

# 8. Navigation

Because `claude-token-saver-memory` is a CLI and MCP server rather than a windowed app, navigation follows a **subcommand tree** (CLI) and a **progressive-disclosure tool flow** (MCP):

- **CLI Navigation:** Use `claude-token-saver-memory -h` to see all top-level commands, and `claude-token-saver-memory <command> -h` (e.g., `install -h`, `hook -h`, `status -h`, `doctor -h`) to inspect options for any subcommand.
- **MCP Progressive-Disclosure Flow:**
  **`SessionStart` (automatic bootstrap)** → **`memory_recall` (compact search)** → **`memory_expand` (drill into one ID if needed)** → **`compact_artifact` (compress large files/logs/diffs)** → **`memory_checkpoint` (save decisions/fixes)** → **`PreCompact` (automatic flush before `/compact`)**.

---

# 9. Core Features and Functions

## 9.1 `memory_checkpoint` (MCP Tool)

### Purpose
Saves a durable, concise working-memory entry for the current repository and Git branch while preventing bloat and duplicate entries.

### Where to Find It
Exposed as the MCP tool `memory_checkpoint` when `claude-token-saver-memory serve` is connected to Claude Code.

### What It Does
1. Validates `category` and ensures `summary` is non-empty.
2. Enforces a `100`-token cap on `summary` (truncating cleanly at whitespace boundaries if exceeded).
3. Normalizes `file_refs` to POSIX relative paths confined inside the repository root and computes LF-normalized SHA-256 hashes via 64 KiB streaming.
4. Generates an embedding vector (unless embeddings are disabled or unavailable) and checks active memories in the same `(project_hash, branch, category)` for exact text matches or cosine similarity `>= 0.92`.
5. If a near-duplicate exists, keeps the newest wording as the summary (the old one moves to `raw_context`), merges `file_refs`, appends distinct `raw_context`, backfills missing embeddings, and returns `status: "deduplicated"`.
6. If `category == "task_state"`, retires previous active `task_state` entries on that branch (`is_active = 0`) so only the latest delta remains active.

### Inputs & Requirements
| Parameter | Required | Type | Default | Constraints |
| --- | --- | --- | --- | --- |
| `category` | Yes | string | — | One of: `"decision"`, `"bugfix"`, `"architecture"`, `"task_state"`, `"file_summary"`. |
| `summary` | Yes | string | — | Must be non-empty; capped at `100` tokens. |
| `raw_context` | No | string \| null | `null` | Detailed notes/stack traces fetched only via `memory_expand`. |
| `file_refs` | No | list[string] \| null | `null` | Paths inside the repo root; external/traversal paths are silently skipped. |
| `cwd` | No | string \| null | `null` | Existing directory inside the allowed workspace root(s); defaults to server launch directory. |

### Step-by-Step Procedure
1. Complete a decision, bugfix, architectural analysis, or task milestone in Claude Code.
2. Ask Claude to checkpoint it (or rely on `CLAUDE.md` guidance), providing a concise summary, optional detailed notes, and affected file paths.
3. Inspect the returned `id` and `status` (`"created"` or `"deduplicated"`).

### Expected Result & Output
Returns JSON containing `id` (e.g., `"mem_a1b2c3d4e5f6"`), `status`, `category`, `branch`, `summary`, `token_cost`, `file_refs_count`, plus optional `warning` (if truncated) and `similarity` (if deduplicated). Writes to `<memory_dir>/<project_hash>.db`.

### Dependencies
Writable memory directory and valid SQLite environment.

### Errors, Warnings, and Common Mistakes
- **Empty `summary` or invalid `category`:** Raises a validation error.
- **Summary over 100 tokens:** Automatically truncated with `"warning": "summary exceeded 100-token cap and was truncated"`. Put lengthy details in `raw_context` instead of `summary`.
- **External `file_refs`:** Paths outside the project root are skipped (`file_refs_count` will exclude them).

### Related Features
`memory_recall`, `memory_expand`, `PreCompact` hook, `status`.

---

## 9.2 `memory_recall` (MCP Tool)

### Purpose
Searches saved memories before running broad codebase searches, returning only compact summaries packed strictly within a token budget and flagging stale files.

### Where to Find It
Exposed as the MCP tool `memory_recall`.

### What It Does
1. Clamps `token_budget` to `[100, 2000]`. The budget covers the whole result, JSON included.
2. Runs FTS5 BM25 keyword search (safely quoting all tokens so `AND`/`OR`/`NOT`/punctuation never cause syntax errors) and vector similarity search (`sqlite-vec` `vec0` when available, otherwise NumPy cosine over stored BLOBs).
3. Merges rankings via Reciprocal Rank Fusion (`k = 60`), applies a `1.25x` boost to entries matching the active branch, and falls back to the 20 most recent active memories (`search_mode: "recent"`) if neither FTS5 nor vector search matches.
4. Greedily packs summaries within `token_budget`, re-hashing referenced files on disk to attach `[STALE: <path> modified]` or `[MISSING: <path>]` tags. If a small budget can't hold every tag, the rest are counted, for example `[+6 more STALE/MISSING]`; `memory_expand` lists them all.
5. Increments `access_count` and logs `recall_progressive_disclosure` token savings whenever `raw_context` was kept out of the prompt.

### Inputs & Requirements
| Parameter | Required | Type | Default | Constraints |
| --- | --- | --- | --- | --- |
| `query` | Yes | string | — | Search text (keywords or natural language). |
| `token_budget` | No | integer | `500` | Clamped to `100..2000`. Covers the whole result. |
| `category` | No | string \| null | `null` | Optional filter: `"decision"`, `"bugfix"`, `"architecture"`, `"task_state"`, or `"file_summary"`. |
| `branch` | No | string \| null | `null` | When specified, restricts results strictly to that branch; when omitted, searches all branches with a `1.25x` boost for the current branch. |
| `cwd` | No | string \| null | `null` | Existing directory path. |

### Expected Result & Output
Returns JSON with `branch`, `search_mode` (`"hybrid"` = keywords and meaning, `"fts5"` = keywords only, `"vector"` = meaning only, `"recent"` = nothing matched, newest shown), `tokens_used` (the size of the whole result), `token_budget`, `truncated_by_budget`, and `memories`. Each memory has `id`, `category` and `summary`. To save tokens, `branch` appears only when it differs from the result's branch, `stale` only when a file changed, and `expandable: true` only when details are stored.

### Common Mistakes & Tips
- Setting `token_budget` too high defeats token savings; `300`–`500` is typical for orientation.
- If `expandable` is missing, there is no `raw_context` stored, so calling `memory_expand` is unnecessary.

### Related Features
`memory_checkpoint`, `memory_expand`, `SessionStart` hook.

---

## 9.3 `memory_expand` (MCP Tool)

### Purpose
Loads the detailed `raw_context` and per-file staleness statuses for a single memory entry previously discovered via `memory_recall`.

### Where to Find It
Exposed as the MCP tool `memory_expand`.

### What It Does
Looks up the single active memory matching `(memory_id, project_hash, is_active = 1)`, truncates `raw_context` to `max_tokens` (clamped to `[50, 8000]`), checks live file hashes on disk, increments `access_count`, and returns the record.

### Inputs & Requirements
| Parameter | Required | Type | Default | Constraints |
| --- | --- | --- | --- | --- |
| `memory_id` | Yes | string | — | Memory ID returned by `memory_recall` or `memory_checkpoint`. |
| `max_tokens` | No | integer | `1500` | Clamped to `50..8000`. |
| `cwd` | No | string \| null | `null` | Existing directory path. |

### Expected Result & Output
Returns JSON with `id`, `category`, `branch`, `summary`, `raw_context`, `raw_truncated`, `files` (`[{"path": ..., "status": "fresh"|"stale"|"missing"|"unhashed"}]`), and `updated_at`. If the ID does not exist, belongs to another project, or was retired (`is_active = 0`), returns `{"error": "Memory '<id>' not found in current project store."}`.

### Related Features
`memory_recall`, `memory_checkpoint`.

---

## 9.4 `compact_artifact` (MCP Tool)

### Purpose
Compresses large source files, noisy terminal/test logs, or unified git diffs before retaining them in Claude's active context window.

### Where to Find It
Exposed as the MCP tool `compact_artifact`.

### What It Does
- **Source Code (`kind="code"`):** For Python (`.py`, `.pyi`, `.pyw`, or detected Python syntax), parses with `tree-sitter-python` (depth-capped at 32 nested classes), retaining imports, class/function signatures, decorators, assignments, and truncated docstrings while replacing bodies with `...`. Caches the full skeleton in SQLite `artifact_cache` keyed by `<language>:v3:<sha256>` (the `v3` changes whenever the outline format changes, so old outlines are not reused). Module- and class-level `if`/`try`/`with` blocks keep their header lines and the definitions inside them. TypeScript and JavaScript (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, ...) use `tree-sitter-typescript` in the same way, including `if`/`else` and `try`/`catch` blocks. Other languages (Rust, C#, Java, Go, GDScript, PowerShell, ...) use a structural declaration outline fallback (`skeletonize_generic`) that lists types, functions, methods and properties with their line numbers; a file with no declarations at all (for example a minified bundle) is returned as-is, or, above 8000 tokens, as its start behind a `[no declarations found; showing the start of the file]` note.
- **Logs (`kind="log"`):** Strips ANSI escape codes and `\r` progress overwrites, folds passing test lines, collapses internal library stack frames (`site-packages`, `node_modules`, `_pytest/`, etc.), keeps Python error lines + caret indicators and JS/TS/Rust/Go/C# frames, and deduplicates repeated errors with `(xN)` counters.
- **Large diffs:** When a diff is longer than `max_tokens`, every changed file is still named with its `+`/`-` counts. Small changes are shown whole, and a shortened file says where its changes are in the diff: `### src/app.py (+94/-12) [cut: lines 412-930]`. Read just those lines, or run `git diff -- src/app.py`. If there are too many files to name, the list ends with `[+N more files]`.
- **Large outlines:** When the outline is longer than `max_tokens`, docstrings, JSDoc and `...` stubs go first. If it is still too long, the start of the outline is kept and the rest is listed by name and line: `# Cut to fit max_tokens=600: 280 more definitions; max_tokens=6375 shows all.` followed by `# Not shown (name:line): run_a_5_1:188, ...`. Read just those lines, or call again with the larger `max_tokens`. If you don't set `max_tokens`, the outline of a large file may grow past 600 tokens, up to 2500, so that every class and function is named.
- **Git Diffs (`kind="diff"`):** Folds lockfiles (`uv.lock`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `poetry.lock`, `Cargo.lock`, `Gemfile.lock`, `composer.lock`, `go.sum`) and `.min.js`/`.min.css`/`.map` files to single-line summaries while preserving code hunks within `max_tokens`. Files are marked `[renamed from ...]`, `[copied from ...]`, `[new file]`, or `[deleted]`.

### Inputs & Requirements
| Parameter | Required | Type | Default | Constraints |
| --- | --- | --- | --- | --- |
| `content` | Either `content` or `file_path` | string \| null | `null` | Raw text to compact. |
| `file_path` | Either `content` or `file_path` | string \| null | `null` | Relative or absolute path confined inside the allowed workspace root; max file size `5 MiB`. |
| `kind` | No | string | `"auto"` | `"auto"`, `"code"`, `"log"`, or `"diff"`. |
| `max_tokens` | No | integer | `0` | Maximum token budget for compacted output. `0` is automatic: 600 for logs and diffs, 600 to 2500 for code. A code outline or diff that doesn't fit lists what it cut, with line numbers. |
| `save_summary` | No | boolean | `false` | When `true`, also saves a `file_summary` checkpoint (linking `file_path` if inside repo). |
| `cwd` | No | string \| null | `null` | Must be inside the allowed workspace root(s); `file_path` must be too. |

### Expected Result & Output
Returns JSON with `kind`, `language`, `original_tokens`, `compacted_tokens`, `savings_pct`, `cache_hit`, `content`, and optional `saved_memory_id`. Inputs under 300 tokens get only `kind` and `content`, because the statistics would cost more than they tell. If compacting would save less than 20% (or 25 tokens), `content` is the whole input and `complete: true` says so. Logs savings to `token_metrics`.

### Errors and Restrictions
- Providing neither `content` nor `file_path` returns `{"error": "Provide either 'content' or 'file_path'."}`.
- Reading a `file_path` outside the project root or allowed workspace root(s) returns `{"error": "..."}`.
- Files larger than `5 MiB` return `{"error": "File exceeds 5 MiB compaction limit (...)"}`.

---

## 9.5 CLI Commands (`serve`, `install`, `hook`, `status`, `savings`, `prune`, `doctor`)

### `claude-token-saver-memory serve`
- **Purpose:** Starts the local `stdio` MCP server, forcing UTF-8 on `stdin`/`stdout`/`stderr` and pinning `allowed_roots` to the launch workspace root (unless `CLAUDE_MEMORY_ALLOWED_ROOTS` is set).
- **Usage:** Configured automatically in Claude Code via `claude mcp add`. Running it interactively in a terminal waits for MCP JSON-RPC input on `stdin` until terminated (`Ctrl+C`).

### `claude-token-saver-memory install`
- **Purpose:** Configures Claude Code hooks in `~/.claude/settings.json`, optionally updates `~/.claude/CLAUDE.md`, optionally registers the MCP server, or removes hooks with `--uninstall`.
- **Options:**
  - `--settings-path <PATH>`: Custom `settings.json` path (default `~/.claude/settings.json`).
  - `--claude-md`: Appends or updates the managed guidance block in `~/.claude/CLAUDE.md`. With `--uninstall`, removes that block instead (since v0.2.3).
  - `--claude-md-path <PATH>`: Custom `CLAUDE.md` path.
  - `--register-mcp`: Runs `claude mcp add -s user claude-token-saver-memory -- <cli> serve`.
  - `--uninstall`: Removes only `claude-token-saver-memory` hook commands from `SessionStart` and `PreCompact`. Other hooks are kept, even ones that share an entry with ours (since v0.2.3). Creates a `.json.bak` backup.
- **Safety:** Validates JSON before writing, creates an atomic `.json.bak` backup only after valid JSON is parsed (the very first backup is also kept as `settings.json.bak.orig` and never overwritten), writes atomically via temp file + `fsync` + `os.replace`, and quotes hook commands safely with `shlex.quote` (POSIX) or, on Windows, writes the path with forward slashes so Git Bash (Claude Code's default hook shell there), cmd.exe and PowerShell can all run it (since v0.2.4). **Upgrading on Windows from v0.2.3 or older: run `install` again** to replace the old command, which Git Bash could not run. **Limit:** if the install path contains a space and Git for Windows is not installed, Claude Code uses PowerShell, which cannot run the quoted path; install Git for Windows in that case.

### `claude-token-saver-memory hook session-start` & `hook pre-compact`
- **Purpose:** Invoked automatically by Claude Code on session start and before `/compact`.
- **`session-start`:** Reads up to `2 MiB` of JSON from `stdin` (`{"cwd": "..."}`), skips ONNX loading (`NullEmbeddingProvider`) for fast startup, and emits `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "<session-bootstrap ...>...</session-bootstrap>"}}` (capped at `300` tokens) if memories exist. Always exits `0` so it never blocks Claude Code startup.
- **`pre-compact`:** Reads `{"cwd": "...", "transcript_path": "...", "trigger": "..."}` from `stdin`, seeks backward up to `8 MiB` / `2000` lines from EOF of the transcript JSONL, extracts edited files (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`, plus uncommitted files changed during the session when shell commands were used), the latest task list (`TodoWrite`, `TaskCreate`/`TaskUpdate`, or the desktop app's plan), `tool_result` errors that the same tool has not recovered from, and assistant decision cue sentences (`20`–`200` chars), and saves a `task_state` checkpoint. A task note saved with `memory_checkpoint` is kept, followed by `Since then: ...`. Skips cleanly if no extractable state exists or errors are all there is; always exits `0`.

### `claude-token-saver-memory status [--cwd <DIR>]`
- **Purpose:** Prints JSON statistics for the repository at `--cwd` (or current directory): `project_root`, `project_hash`, `branch`, `db_exists`, `db_path`, and (when the DB exists) `sqlite_vec_enabled`, `active_memories`, `by_category`, `embeddings_stored`, `cached_artifacts`, `metric_events`, `estimated_tokens_saved`, and `schema_version`.

### `claude-token-saver-memory savings [--json] [--transcripts-dir <DIR>]`
- **Purpose:** Estimates how many tokens the tools saved, minus what they cost, for all your projects (since v0.2.15). Think of it as a receipt that shows the membership fee next to the discounts. It only reads; nothing is changed or sent anywhere.
- **Where the numbers come from:** Claude Code's own transcripts in `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`). Claude Code deletes old transcripts, so the report covers only the sessions it still has.
- **Counted as saved:** the full size of each file, log or diff given to `compact_artifact`. A file counts once per session.
- **Counted as cost:** the tools' arguments and results, later reads of a file that had been outlined, with the Read tool or a shell command such as `cat` or `sed` (up to the file's size; files viewed by one command share its output equally), the notes loaded at session start, and the tool descriptions (once per session that used a tool).
- **Not counted:** work a saved memory spared Claude, which can't be measured, so a net cost doesn't prove the tools were no use. Also not counted: the short block in `~/.claude/CLAUDE.md`, tool descriptions in sessions that never used a tool, and re-sending the same text on later turns.
- **Output:** a short table, or JSON with `--json` (`total` and `projects`, each with `sessions`, `calls`, `original_tokens`, `cost_tokens` and `net_tokens_saved`).

### `claude-token-saver-memory doctor [--warmup]`
- **Purpose:** Prints a JSON diagnostic report verifying `version`, `platform`, `python`, `memory_dir`, `embed_model`, `git_available`, `claude_cli_available`, `sqlite_fts5`, `sqlite_vec`, `tree_sitter_python`, `tree_sitter_typescript`, `fastembed_installed`, and (with `--warmup`) `fastembed_warmup`.

### `claude-token-saver-memory prune [--days N] [--dry-run] [--cwd <DIR> | --all]`
- **Purpose:** Housekeeping for one repository's memory database (since v0.2.0). Think of it as emptying the recycle bin: it only removes things already thrown away.
- **What it removes** (rows older than `--days`, default `30`): retired memories (`is_active = 0`, for example task states replaced by newer ones) with their embeddings, and outline-cache entries (they are rebuilt on demand).
- **What it keeps:** every active memory. Old savings records are folded into one summed row per event type, so `status` still shows the same `estimated_tokens_saved`.
- **After deleting**, it runs SQLite `VACUUM` so the file really shrinks.
- **Output:** JSON with `dry_run`, `older_than_days`, `retired_memories_deleted`, `cached_artifacts_deleted`, `metric_rows_folded`, `db_bytes_before`, `db_bytes_after` (or `db_exists: false`).
- **Tip:** run with `--dry-run` first; it only counts and changes nothing.
- **`--all` (since v0.2.2):** cleans every project's database in the memory folder (`CLAUDE_MEMORY_DIR`, default `~/.claude/mcp-memory`) in one go, instead of only the current repository. It only opens files named like the tool's own databases (16 hex characters + `.db`); anything else in the folder is left alone. If one database cannot be cleaned (for example it was upgraded by a newer release, or is damaged), it is listed with an `error` and the others are still cleaned; the command then exits with code `1`. Output adds `memory_dir`, `databases_found`, `databases_failed`, `totals` (including `bytes_freed`), and a `databases` list with each file's result. `--all` cannot be combined with `--cwd`.
- **Note:** opening an older database applies any pending automatic upgrade (see Database Tables), even with `--dry-run`. Your memories are never changed by this.

---

# 10. Settings and Configuration

`claude-token-saver-memory` is configured through **environment variables** and `~/.claude/settings.json` (for Claude Code hook registration). There is no separate application settings file.

| Environment Variable | Default | Valid Values | Effect | Restart Required? | Affects Existing Data? |
| --- | --- | --- | --- | --- | --- |
| `CLAUDE_MEMORY_DIR` | `~/.claude/mcp-memory` | Any writable directory path (`~` expanded) | Sets where per-repository `<project_hash>.db` files are stored, and the embedding model (`models/`, unless `FASTEMBED_CACHE_PATH` is set). | Yes (MCP server); immediate for CLI/hooks | No; points to a different directory if changed. |
| `CLAUDE_MEMORY_EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | Any `fastembed` model identifier | Selects the local ONNX embedding model. Changing dimensions automatically recreates `memories_vec` for matching embeddings. | Yes (MCP server) | Existing embeddings from the old model remain isolated by `(model, dim)`. |
| `CLAUDE_MEMORY_DISABLE_EMBEDDINGS` | `false` (unset) | Truthy: `1`, `true`, `yes`, `on` (case-insensitive) | Disables ONNX loading completely and runs in pure SQLite FTS5 keyword mode. | Yes (MCP server) | Existing memories stay searchable via FTS5. |
| `CLAUDE_MEMORY_ALLOWED_ROOTS` | Server startup workspace root (in `serve`) | One or more directory paths separated by `:` (Linux) or `;` (Windows) | Explicitly defines which workspace directories the MCP tools may use: `compact_artifact(file_path=...)` reads, and the `cwd` argument of all four tools. | Yes (MCP server) | No; enforces confinement on future tool calls. |
| `CLAUDE_MEMORY_SHARE_BY_REMOTE` | `false` (unset) | Truthy: `1`, `true`, `yes`, `on` | When enabled, hashes Git repositories by normalized `remote.origin.url` alone instead of `remote + canonical path`, allowing multiple local checkouts of the same remote to share one DB. | Yes (MCP server); immediate for CLI/hooks | Changes the computed `project_hash`, which selects a different `.db` filename. |

### Built-In Defaults (Non-Configurable via Environment)
- `DEFAULT_SUMMARY_MAX_TOKENS = 100`
- `DEFAULT_RECALL_BUDGET = 500` (`MAX_RECALL_BUDGET = 2000`)
- `DEFAULT_EXPAND_MAX_TOKENS = 1500` (`MAX_EXPAND_MAX_TOKENS = 8000`)
- `DEFAULT_COMPACT_MAX_TOKENS = 600` (`COMPACT_OUTLINE_MAX_TOKENS = 2500` for code outlines)
- `SESSION_BOOTSTRAP_MAX_TOKENS = 300` (`TASK_STATE_MAX_TOKENS = 150`)
- `DEDUP_COSINE_THRESHOLD = 0.92`
- `sqlite_busy_timeout_ms = 5000`
- `MAX_HASH_FILE_BYTES = 50 MiB`, `MAX_COMPACT_FILE_BYTES = 5 MiB`, `MAX_HOOK_STDIN_BYTES = 2 MiB`, `MAX_AST_DEPTH = 32`

---

# 11. Data, Files, and Storage

### Where Data Is Stored
- **Memory Databases:** `<CLAUDE_MEMORY_DIR>/<project_hash>.db` (default `~/.claude/mcp-memory/<16-hex-char-hash>.db`), plus SQLite WAL sidecar files (`<hash>.db-wal` and `<hash>.db-shm`) while open.
- **Claude Code Settings:** `~/.claude/settings.json` (and backup `~/.claude/settings.json.bak` created by `install` / `install --uninstall`).
- **Claude Code Instructions:** `~/.claude/CLAUDE.md` (only when `install --claude-md` is used).
- **ONNX Model Cache:** Managed locally by `fastembed` when semantic search is enabled.

### File Permissions (Security)
- On Linux/POSIX, `claude-token-saver-memory` automatically sets `~/.claude/mcp-memory/` to `0o700` (owner-only) and `.db`, `-wal`, and `-shm` files to `0o600` (owner read/write only).
- On Windows, files inherit your Windows user profile NTFS ACLs.

### How Project Partitioning Works
- Inside a Git repository with `remote.origin.url`, the default `project_hash` is the first 16 hex characters of `SHA-256("remote:<normalized_url>|path:<canonical_root>")`. The path is lowercased on Windows and macOS. On Linux, letter case counts (since v0.2.4), so `~/Work/app` and `~/work/app` have separate databases. A Linux project with a database from an older version keeps using it, unless the all-lowercase path is also a real folder; then that folder keeps the old database and the mixed-case one starts a new one.
- Inside a Git repository without a remote, it hashes `"path:<canonical_root_lower>"`.
- Outside a Git repository, it hashes `"dir:<canonical_dir_lower>"` with branch `"default"`.
- Remote URLs are normalized across HTTPS, embedded credentials, SSH (`git@host:org/repo.git`), ports, `.git` suffixes, and letter case.

### Database Tables, Saving, and Concurrency
- SQLite runs in **WAL mode** (`PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=5000`, `PRAGMA foreign_keys=ON`) with short `BEGIN IMMEDIATE` write transactions so Windows file locking and concurrent hooks/MCP calls do not collide.
- Tables stored in each `.db` file: `memories`, `memories_fts` (FTS5 synced via SQLite triggers), `memory_embeddings`, optional `memories_vec` (`vec0` virtual table), `artifact_cache`, and `token_metrics`.
- **Duplicate Handling:** Checkpoints in the same `(project_hash, branch, category)` with identical normalized text or cosine similarity `>= 0.92` are merged rather than duplicated; the newest wording is kept. `task_state` merges only on identical text.
- **Superseding `task_state`:** Saving a new `task_state` on a branch marks previous active `task_state` rows on that branch as `is_active = 0` and deletes their embeddings.
- **Deletion / Reset:** There is no built-in CLI "delete memory" or "clear DB" command. To reset memory for a single repository, run `claude-token-saver-memory status` to locate `db_path`, close Claude Code, and delete that `.db` (and any `-wal`/`-shm`) file. **Warning:** Deleting a `.db` file permanently erases all saved memories, cached AST skeletons, and token metrics for that repository.
- **Automatic Upgrades (since v0.2.1):** Each `.db` file records its layout version (`schema_version` in `status`). When a newer release changes the layout, your existing databases are upgraded in place the first time they are opened, keeping every memory. The upgrade is all-or-nothing. If you later run an **older** release against an upgraded file, it stops with a message asking you to upgrade the package, rather than risk damaging the file.
- **Import / Export:** The software does not provide built-in import/export commands; because storage is standard SQLite, standard SQLite tools (`sqlite3`) can inspect or back up `.db` files directly.

---

# 12. Advanced Features

These capabilities are intended for power users, multi-repo workflows, air-gapped environments, and custom setups.

1. **Multi-Workspace Confinement (`CLAUDE_MEMORY_ALLOWED_ROOTS`):**
   By default, `claude-token-saver-memory serve` confines `compact_artifact(file_path=...)` and the `cwd` argument of every tool to the launch workspace root (since v0.2.0). If you work across a monorepo plus sibling shared libraries, set `CLAUDE_MEMORY_ALLOWED_ROOTS` to a `:`-separated (Linux) or `;`-separated (Windows) list of allowed root paths before launching Claude Code. `compact_artifact` takes files in the other folders by absolute path; a relative path is looked up from `cwd`, then from the repository root.
2. **100% Offline / FTS5-Only Mode (`CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1`):**
   Skips ONNX runtime loading entirely. `memory_recall` runs in pure SQLite FTS5 BM25 mode with zero model download and minimal RAM overhead.
3. **Custom Embedding Models (`CLAUDE_MEMORY_EMBED_MODEL`):**
   Switch to any `fastembed`-supported model. If the new model has a different vector dimension, `ensure_schema` automatically drops and rebuilds `memories_vec` from matching `memory_embeddings` rows without losing stored memories, and embeddings remain isolated by `(model, dim)` so different models never cross-contaminate deduplication.
4. **Opt-In Cross-Checkout Memory Sharing (`CLAUDE_MEMORY_SHARE_BY_REMOTE=1`):**
   If you intentionally sync `~/.claude/mcp-memory/` across Windows and Linux machines (or multiple local worktrees of the same trusted repo), set `CLAUDE_MEMORY_SHARE_BY_REMOTE=1` so `project_hash` is derived solely from the normalized `remote.origin.url`. **Caution:** Only enable this when you trust all local checkouts sharing that remote URL.
5. **Custom Claude Config Paths:**
   Use `install --settings-path <path> --claude-md --claude-md-path <path>` to target non-default Claude Code profiles or test configurations without touching `~/.claude/settings.json`.
6. **Pluggable AST Skeletonizer Registry (Python Library Level):**
   `compaction/ast_python.py` exposes `register_skeletonizer(language, extensions, fn)` for developers extending the package with additional Tree-sitter grammars beyond Python.

---

# 13. Keyboard Shortcuts and Efficiency Features

`claude-token-saver-memory` is a CLI/MCP tool and defines no GUI hotkeys, mouse gestures, or context menus. Its built-in efficiency features are:

- **Automatic `SessionStart` Bootstrap:** Zero manual prompting needed on session start; takes about 0.4 s on Windows (longer on a busy PC), because the hook loads no MCP server, numpy, embedding model, or tree-sitter grammar.
- **Automatic `PreCompact` State Flush:** Automatically captures touched files, todos, error blockers, and decision notes before Claude Code's `/compact` runs.
- **SHA-256 AST Skeleton Cache:** Re-compacting an unchanged Python file hits `artifact_cache` immediately (`cache_hit: true`) without re-parsing.
- **Progressive Disclosure (`memory_recall` → `memory_expand`):** Keeps `raw_context` out of the prompt buffer until you explicitly drill into one `memory_id`.
- **Standard Terminal Controls:** `Ctrl+C` cleanly stops a manually started `serve` process; `-h` / `--help` prints usage on any command.

---

# 14. Errors, Warnings, and Troubleshooting

### Problem 1: `claude` CLI Not Found During `install --register-mcp`
- **What you experience:** JSON output shows `"mcp_registered": false` and `"mcp_command": "Could not find 'claude' CLI on PATH. Run manually: claude mcp add -s user claude-token-saver-memory -- ..."`.
- **Likely Cause:** Claude Code CLI is not installed or its directory is not on your shell `PATH`.
- **Solution:**
  1. Ensure Claude Code CLI is installed and available (`claude --version`).
  2. Copy and run the exact `claude mcp add -s user ...` command printed in `mcp_command`.
- **Prevention:** Install Claude Code before running `install --register-mcp`.

### Problem 2: `install` Fails with `json.JSONDecodeError` or `ValueError: ... must contain a JSON object`
- **What you experience:** `claude-token-saver-memory install` exits with a JSON error instead of updating `settings.json`.
- **Likely Cause:** `~/.claude/settings.json` contains malformed JSON (e.g., trailing comma) or is not a JSON object (`{...}`).
- **Solution:**
  1. Inspect `~/.claude/settings.json` and fix the JSON syntax (your previous `~/.claude/settings.json.bak` was **not** overwritten).
  2. Re-run `claude-token-saver-memory install`.
- **Prevention:** Always validate manual edits to `settings.json`.

### Problem 3: A Tool Returns `"... resolves outside allowed workspace root(s)."` or `"outside project root"`
- **What you experience:** `compact_artifact` refuses to read a file via `file_path`, or any memory tool refuses a `cwd` argument.
- **Likely Cause:** The file or `cwd` folder is outside the repository root or outside the workspace directory where `serve` was started.
- **Solution:**
  1. Pass a relative path inside the active repository, or pass the text directly via `content`.
  2. If you legitimately work across multiple directories in one session, set `CLAUDE_MEMORY_ALLOWED_ROOTS` and restart Claude Code.
- **Prevention:** Launch Claude Code from the top-level workspace directory containing the files you want to compact.

### Problem 4: `compact_artifact` Returns `"File exceeds 5 MiB compaction limit"`
- **What you experience:** `compact_artifact(file_path=...)` declines to read a very large file.
- **Likely Cause:** The target file exceeds `MAX_COMPACT_FILE_BYTES` (`5 MiB`), enforced to prevent memory spikes.
- **Solution:** Pass only the relevant section of the file or log via `content`, or split/filter the log before compacting.
- **Prevention:** Avoid pointing `compact_artifact` at multi-megabyte generated logs or binary dumps.

### Problem 5: `doctor --warmup` Reports `fastembed_warmup: "failed: ..."`
- **What you experience:** Semantic embedding model warmup fails (often on offline machines or behind restrictive corporate proxies).
- **Likely Cause:** `fastembed` could not download `BAAI/bge-small-en-v1.5` from Hugging Face on first run.
- **Solution:**
  1. Run `doctor --warmup` once with internet access to cache the ~33 MB model, **or**
  2. Set `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1` to run in pure FTS5 keyword mode with zero model downloads.
- **Prevention:** Pre-warm once during setup (`doctor --warmup`).

### Problem 6: `memory_recall` Shows `[STALE: <path> modified]` or `[MISSING: <path>]`
- **What you experience:** Recalled memories include stale or missing file warnings.
- **Likely Cause:** A source file referenced in `file_refs` was edited or deleted on disk after the memory was saved.
- **Solution:** Re-read or compact the updated file, verify whether the old decision still holds, and save an updated `memory_checkpoint`.
- **Prevention:** This is expected protective behavior—always re-verify stale memories before relying on them.

### Problem 7: `error: cwd does not exist: ...`
- **What you experience:** `status --cwd <path>` or `prune --cwd <path>` prints `error: cwd does not exist: ...` and exits with code 1 (no traceback since v0.2.3). An MCP tool with a bad `cwd` returns `{"error": "..."}`. A `cwd` outside the allowed workspace root(s) gets the "outside allowed workspace root(s)" message whether or not the folder exists.
- **Likely Cause:** The specified directory path has a typo, was deleted, or contains invalid characters (`\x00`).
- **Solution:** Pass an existing directory path or omit `cwd` to use the current working directory.

---

# 15. Best Practices

1. **Keep `summary` Short and Put Details in `raw_context`:** Aim for 1–2 crisp sentences (`<= 100` tokens) in `summary` and put stack traces, benchmarks, or design rationale in `raw_context`.
2. **Always Attach `file_refs`:** Linking affected source files enables automatic `[STALE]` / `[MISSING]` detection when code evolves.
3. **Recall Before Broad Searching:** Start tasks with `memory_recall(query=..., token_budget=400)` before running wide `grep`/`find` sweeps.
4. **Use `task_state` for Active Progress Only:** Save architecture/decisions/bugfixes under their respective categories; reserve `task_state` for current step deltas since each new `task_state` retires the previous one on that branch.
5. **Run `doctor --warmup` Once After Install:** Pre-caches the ONNX model so your first live MCP session does not pause to download it.
6. **Back Up `~/.claude/mcp-memory/` Periodically:** Each repository is a single self-contained `.db` file that can be backed up by copying when Claude Code is closed.

---

# 16. Frequently Asked Questions

**Q1: Does `claude-token-saver-memory` send my code or memories to any cloud server?**
No. All SQLite storage, FTS5 indexing, `sqlite-vec` vector search, Tree-sitter AST parsing, and ONNX embeddings run 100% locally. Network access is only used once if `fastembed` downloads the open-weight `BAAI/bge-small-en-v1.5` model.

**Q2: Will this work on both Windows and Linux Mint without installing Visual Studio Build Tools?**
Yes. All dependencies ship prebuilt wheels for Windows AMD64 and Linux x86_64/aarch64, hooks are pure Python CLI subcommands (no `.sh`/`.ps1` scripts), and file hashing normalizes CRLF and LF identically.

**Q3: Does installing hooks overwrite my existing `~/.claude/settings.json` hooks?**
No. `install` backs up `settings.json` to `settings.json.bak` and merges only `claude-token-saver-memory` entries while preserving all other hooks and settings. Running `install --uninstall` removes only `claude-token-saver-memory` entries.

**Q4: What happens if `sqlite-vec` or `fastembed` is unavailable on my machine?**
The software degrades gracefully: if `sqlite-vec` cannot load, vector search falls back to NumPy cosine similarity over stored BLOBs; if `fastembed` cannot load (or is disabled), search falls back to SQLite FTS5 BM25 keyword search.

**Q5: How do I check how many tokens I have saved?**
Run `claude-token-saver-memory savings`. It covers every project and subtracts what the tools themselves cost. `estimated_tokens_saved` in `status` is the saving for one repository, before those costs.

**Q6: Why did `memory_checkpoint` return `"status": "deduplicated"` instead of `"created"`?**
An active memory in the same `(project_hash, branch, category)` already had identical normalized text or cosine similarity `>= 0.92`. Rather than creating clutter, the server updated the existing entry with your new wording and merged your `file_refs` and `raw_context` into it. The old wording stays in `raw_context`.

---

# 17. Practical Examples and Tutorials

### Example 1 — Basic Workflow (Install, Verify, Check Status)
- **Scenario:** You just cloned `claude-token-saver-memory` on a Windows or Linux workstation and want to set it up for Claude Code.
- **Goal:** Install the CLI, verify all engines, register hooks + MCP server, and check status in a project.
- **Starting Conditions:** Python 3.11+ and `uv` installed.
- **Steps:**
  1. Run `uv tool install .` from the repo root.
  2. Run `claude-token-saver-memory doctor --warmup`.
  3. Run `claude-token-saver-memory install --claude-md --register-mcp`.
  4. Change into your target project directory and run `claude-token-saver-memory status`.
- **Expected Result & Observation:** `doctor` reports `true` for `sqlite_fts5`, `sqlite_vec`, `tree_sitter_python`, `tree_sitter_typescript`, `fastembed_installed`, and `fastembed_warmup`; `install` prints JSON with `backup_path`, `session_start_command`, `pre_compact_command`, `claude_md_updated: true`, and `mcp_registered: true`; `status` prints your project hash and `"db_exists": false`.
- **Common Mistake:** Forgetting `--warmup` before going offline.
- **Why Useful:** Confirms every native extension and hook is ready before your first Claude Code session.

### Example 2 — Intermediate Workflow (Checkpoint → Recall → Expand)
- **Scenario:** You and Claude just fixed a subtle JWT Bearer token bug in `src/auth.py`.
- **Goal:** Save the root cause compactly, recall it later within a tight budget, and drill into full details only when needed.
- **Starting Conditions:** Claude Code running inside your repo with `claude-token-saver-memory` registered.
- **Steps:**
  1. Ask Claude to call `memory_checkpoint(category="bugfix", summary="Fixed Bearer prefix parsing in AuthService.verify_token", raw_context="<full stack trace and token format notes>", file_refs=["src/auth.py"])`.
  2. In a later turn (or next session), ask Claude to run `memory_recall(query="AuthService Bearer token", token_budget=400)`.
  3. Observe the compact summary returned with `"expandable": true`. A `stale` field appears only if a referenced file changed.
  4. Ask Claude to call `memory_expand(memory_id="<returned_id>", max_tokens=1500)` to inspect the stored stack trace.
- **Expected Result:** `memory_recall` spends only ~25–40 tokens instead of loading the entire stack trace, and `status` shows `estimated_tokens_saved > 0`.
- **Common Mistake:** Stuffing the entire stack trace into `summary` (which triggers 100-token truncation).

### Example 3 — Advanced Workflow (AST Skeletonizing, Caching, and Log/Diff Compaction)
- **Scenario:** You need Claude to understand a 1,500-line Python module (`src/orders.py`) and diagnose a 400-line `pytest` failure log plus a diff touching `uv.lock`.
- **Goal:** Reduce token consumption using `compact_artifact` across all three artifact types.
- **Steps:**
  1. Call `compact_artifact(file_path="src/orders.py", kind="auto", max_tokens=600, save_summary=true)` → returns a Python AST skeleton (`cache_hit: false`) and saves a `file_summary` checkpoint.
  2. Call `compact_artifact(file_path="src/orders.py", kind="auto", max_tokens=600)` again in a future session → returns instantly from SQLite with `cache_hit: true`.
  3. Pass noisy test output via `compact_artifact(content="<pytest output>", kind="log", max_tokens=300)` → strips ANSI codes, folds passing tests (`[folded N passing test lines]`), collapses `site-packages` frames, and deduplicates repeated errors `(xN)`.
  4. Pass `git diff` output via `compact_artifact(content="<git diff>", kind="diff", max_tokens=400)` → folds `uv.lock` to a single summary line while keeping `src/orders.py` hunks.
- **Expected Result:** Significant `savings_pct` across all three calls, logged in `token_metrics`.

### Example 4 — Real-World Multi-Session Feature Branch Scenario
- **Scenario:** You are building OAuth refresh rotation on branch `feat/oauth-refresh` across two days and hit `/compact` mid-session.
- **Goal:** Keep continuity across `/compact` and across closing/reopening Claude Code with zero manual note-taking.
- **Steps:**
  1. During work, Claude checkpoints key architectural decisions (`category="architecture"`) and edits `src/auth.py` and `tests/test_auth.py`.
  2. Before Claude Code compacts the conversation, the `PreCompact` hook automatically reads the tail of the transcript JSONL and saves a `task_state` delta with completed/pending todos, edited files, and error blockers.
  3. The next morning, you edit `src/auth.py` manually and reopen Claude Code.
  4. The `SessionStart` hook automatically injects `<session-bootstrap branch="feat/oauth-refresh">` (`<= 300` tokens) showing your active task, recent decisions, and `[STALE: src/auth.py modified]`.
- **Why Useful:** Claude immediately knows where you left off AND knows `src/auth.py` changed since yesterday, without re-reading the codebase.

### Example 5 — Problem / Recovery Scenario (Corrupt `settings.json` or Stale Memory)
- **Scenario:** You hand-edited `~/.claude/settings.json` and accidentally left a trailing comma, then ran `claude-token-saver-memory install`.
- **Goal:** Recover cleanly without losing your previous working settings backup.
- **Steps:**
  1. `install` parses `settings.json` **before** backing it up and fails with `json.JSONDecodeError`, leaving your existing `~/.claude/settings.json.bak` untouched and leaving zero `.tmp` files behind.
  2. Compare `settings.json` against `settings.json.bak` (or fix the trailing comma in `settings.json`).
  3. Re-run `claude-token-saver-memory install`.
  4. Verify hooks are active and clean by inspecting the JSON output.

---

# 18. End-to-End Workflows

### Workflow A: Daily Coding Session with Automated Hooks
**Start** (open terminal in Git repo) → **Prepare** (run `claude-token-saver-memory status` if desired; launch Claude Code; `SessionStart` auto-injects `<session-bootstrap>`) → **Perform** (use `memory_recall` before broad searches, `compact_artifact` on large files/logs/diffs, `memory_checkpoint` after decisions/bugfixes) → **Verify** (watch for `[STALE]` warnings and `memory_expand` only when full details are needed) → **Save** (`PreCompact` auto-flushes `task_state` before `/compact`) → **Finish** (close Claude Code; check `claude-token-saver-memory status` for cumulative `estimated_tokens_saved`).

### Workflow B: Clean Uninstall / Offboarding
**Start** → **Prepare** (close Claude Code) → **Perform** (run `claude-token-saver-memory install --uninstall` to remove hooks safely with backup; add `--claude-md` to also remove the guidance block from `~/.claude/CLAUDE.md`, and run `claude mcp remove claude-token-saver-memory`) → **Verify** (confirm `"removed": 2` in JSON output and check `settings.json`) → **Finish** (optionally archive or delete `~/.claude/mcp-memory/`).

---

# 19. Quick Reference

### Essential CLI Commands
| Task | Command |
| --- | --- |
| Check version | `claude-token-saver-memory --version` |
| Verify environment + cache ONNX model | `claude-token-saver-memory doctor --warmup` |
| Install hooks + `CLAUDE.md` + MCP | `claude-token-saver-memory install --claude-md --register-mcp` |
| Uninstall hooks | `claude-token-saver-memory install --uninstall` |
| Check repo memory stats & savings | `claude-token-saver-memory status [--cwd <DIR>]` |
| Tokens saved minus the tools' own cost, all projects | `claude-token-saver-memory savings` |
| Clean up old retired memories (preview first) | `claude-token-saver-memory prune --dry-run` then `prune` |
| Clean up every project at once | `claude-token-saver-memory prune --all --dry-run` then `prune --all` |
| Run MCP server (used by Claude Code) | `claude-token-saver-memory serve` |

### Essential MCP Tools
| Tool | Key Parameters | Budget / Cap |
| --- | --- | --- |
| `memory_checkpoint` | `category`, `summary`, `raw_context`, `file_refs` | `summary <= 100` tokens |
| `memory_recall` | `query`, `token_budget`, `category`, `branch` | `100..2000` tokens (default `500`) |
| `memory_expand` | `memory_id`, `max_tokens` | `50..8000` tokens (default `1500`) |
| `compact_artifact` | `content` or `file_path`, `kind`, `max_tokens`, `save_summary` | default `600` tokens (code up to `2500`), file `<= 5 MiB` |

### Environment Variables
- `CLAUDE_MEMORY_DIR` (default `~/.claude/mcp-memory`)
- `CLAUDE_MEMORY_EMBED_MODEL` (default `BAAI/bge-small-en-v1.5`)
- `CLAUDE_MEMORY_DISABLE_EMBEDDINGS` (`1`/`true` for FTS5-only)
- `CLAUDE_MEMORY_ALLOWED_ROOTS` (`:` or `;`-separated workspace roots)
- `CLAUDE_MEMORY_SHARE_BY_REMOTE` (`1`/`true` for remote-only DB sharing)

---

# 20. Glossary

- **AST (Abstract Syntax Tree) Skeleton:** A compressed view of a source code file produced by `tree-sitter` (Python, TypeScript and JavaScript) that keeps imports, class/function signatures, and truncated docstrings while replacing implementation bodies with `...`.
- **Bootstrap (`<session-bootstrap>`):** The compact (`<= 300` token) XML-wrapped memory summary injected automatically by the `SessionStart` hook when Claude Code starts.
- **FTS5 (Full-Text Search 5):** SQLite's built-in keyword search engine using BM25 ranking.
- **Hybrid Search (RRF):** Combining FTS5 keyword search rankings and vector semantic similarity rankings via Reciprocal Rank Fusion (`k = 60`).
- **MCP (Model Context Protocol):** The local `stdio` JSON-RPC protocol Claude Code uses to call `memory_checkpoint`, `memory_recall`, `memory_expand`, and `compact_artifact`.
- **ONNX (`fastembed`):** Local, offline neural-network runtime used to generate 384-dimensional text embeddings (`BAAI/bge-small-en-v1.5`) without external API calls.
- **Progressive Disclosure:** Returning short summaries first (`memory_recall`) and loading verbose `raw_context` only when a single `memory_id` is explicitly expanded (`memory_expand`).
- **Staleness Flag (`[STALE]` / `[MISSING]`):** A warning attached when a file's current LF-normalized SHA-256 hash on disk differs from (or is missing compared to) the hash recorded when the memory was saved.
- **WAL Mode (Write-Ahead Logging):** A SQLite journaling mode that allows safe concurrent readers and short non-blocking writes across Windows and Linux.

---

# Documentation Audit

## Documentation Coverage
This manual documents the entire user-facing surface of `claude-token-saver-memory` `0.2.16`: all 7 CLI subcommands (`serve`, `hook`, `install`, `status`, `savings`, `prune`, `doctor`) and their options, all 4 MCP tools (`memory_checkpoint`, `memory_recall`, `memory_expand`, `compact_artifact`) and their schemas, all 5 environment variables, SQLite storage/permissions/backups, security boundaries, troubleshooting procedures, 5 practical tutorials, 2 end-to-end workflows, quick reference, and glossary.

## Verified Functionality
- Originally verified against `0.1.2` by running the CLI (`--version`, `--help`, subcommand `--help`, `doctor`, `status`) and inspecting live `FastMCP._tool_manager._tools` schemas. Later additions (v0.2.0–v0.2.6: `cwd` confinement, TypeScript/JavaScript outlines, `prune` and `prune --all`, schema migrations, the v0.2.3 audit fixes) are verified by the automated test suite (223 tests) plus `ruff check src tests` (clean).
  - All CLI commands, arguments, and JSON output fields.
  - All 4 MCP tools, parameter types, defaults, validation rules, token caps, deduplication, staleness flags, and AST/log/diff compaction.
  - Workspace confinement (`allowed_roots` / `_bound_root`), hook command quoting, 64 KiB streaming SHA-256 hashing, 5 MiB compaction cap, `MAX_AST_DEPTH = 32`, `0o700`/`0o600` POSIX permissions, `<session-bootstrap>` tag sanitization, and atomic `settings.json` / `CLAUDE.md` installation and uninstallation.

## Partially Verified Functionality
- **Windows-Specific Execution Paths:** Hook commands were run in Git Bash and cmd.exe on a live Windows 11 PC for v0.2.4. `CLAUDE_MEMORY_ALLOWED_ROOTS` `;` splitting, CRLF/LF hashing parity, and `claude.cmd` resolution are covered by unit tests, which run on Windows 11 and in CI (`windows-latest`).
- **`doctor --warmup` Model Download:** Code path and fallback behavior were verified, while live network download of `BAAI/bge-small-en-v1.5` from Hugging Face was not executed inside the offline sandbox.

## Unverified Functionality
- **`claude mcp add -s user` through `install --register-mcp`:** covered by tests with a stand-in for the `claude` command, not by a live run. The server and hooks themselves are in daily use with Claude Code on Windows 11.

## Known Limitations
- No graphical user interface (GUI), web dashboard, or built-in memory deletion/export CLI commands.
- Tree-sitter AST skeletonization ships native grammars for Python (`.py`, `.pyi`, `.pyw`) and TypeScript/JavaScript (`.ts`, `.mts`, `.cts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`); other languages use the regex-based structural outline fallback (`skeletonize_generic`).
- `compact_artifact(file_path=...)` caps file reads at `5 MiB`, and `compute_file_sha256` skips files larger than `50 MiB`.
- `raw_context` stored via `memory_checkpoint` is truncated on retrieval (`memory_expand`, max `8000` tokens). A first save is not capped; notes merged into an existing memory are, at `8000` tokens.

## Potential Documentation Gaps
- Exact minimum RAM and disk footprint for `fastembed` / `onnxruntime` on constrained Windows/Linux hardware has not been formally benchmarked.
- Live Claude Code CLI screenshots or terminal transcripts showing `<session-bootstrap>` rendering inside Claude Code's UI were not available in this environment.

## Recommended Follow-Up
1. Run `claude-token-saver-memory doctor --warmup` and `install --claude-md --register-mcp` on your primary Windows machine with Claude Code CLI installed to confirm live MCP registration and `SessionStart`/`PreCompact` hook execution.
