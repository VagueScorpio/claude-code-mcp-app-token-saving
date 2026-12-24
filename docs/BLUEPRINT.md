# Blueprint — claude-token-saver-memory

A build prompt for Claude Code. It describes the project well enough to rebuild it from scratch,
or to extend it without breaking its design. It was reverse-engineered from the v0.1.2 code, updated for v0.2.16
(originally written with Gemini Antigravity). Every rule that affects the build is written here,
because the person running this prompt may not have any other context.

---

## Table of contents

1. Build rules (read first)
2. GitHub repo setup
3. Purpose — the problem and the idea
4. Platforms, language, and dependencies
5. Architecture
6. Data model (SQLite)
7. The four MCP tools
8. Search and ranking (memory_recall)
9. Compaction engine (compact_artifact)
10. Claude Code hooks
11. CLI
12. Configuration
13. Security requirements
14. Tests
15. Docs, versions, and releases
16. Build order (step by step)
17. Acceptance checklist

---

## 1. Build rules (read first)

- Ask clarifying questions before you start, and before any large change.
- Target **Windows first**, Linux second. Every feature must work on both. No `.sh` or `.ps1` scripts:
  everything runs through one Python CLI.
- Language is Python (>= 3.11), managed with `uv`. End users install with `uv tool install .` —
  no Visual Studio C++ Build Tools, so every dependency must ship prebuilt wheels.
- "No install" refers to end users. The developer machine can have SDKs and build tools.
- Write plain, direct sentences in all docs and messages. Use analogies to explain.
- Never commit passwords, API keys, tokens, `.env` files, `*.db` files, or real work or employee data.
- Keep one rolling `CHANGELOG.txt`: what changed, why, and how, with headings and a table of contents.
- End-user documents default to Word (.docx). Ask first if Markdown seems better.
  (The existing repo docs are Markdown by the owner's choice.)

## 2. GitHub repo setup

When starting a **new** copy of this project, Claude Code must:

1. Ask for the repo name and wait for the answer.
2. Create a GitHub repo under that name automatically.
3. Make it **public** (private was not specified for this project).
4. Never commit secrets or real data (see rule above).

When **taking over the existing repo** (`claude-code-mcp-app-token-saving`), skip steps 1–3.

## 3. Purpose — the problem and the idea

**Problem.** Claude Code re-reads the same files, re-runs the same searches, and loses details every
time the conversation is compacted or a new session starts. All of that costs tokens.

**Idea.** A local MCP server acts as a filing cabinet beside the desk. Claude keeps only short index
cards on the desk (summaries of <= 100 tokens). It pulls a full folder only when needed. Big inputs
(source files, test logs, diffs) get shrunk before they land on the desk. Two hooks file things away
automatically: one before `/compact`, and one that puts a short "where we left off" note on the desk
at session start.

Key ideas:
- **Progressive disclosure**: recall returns summaries; expand returns details for one ID only.
- **Token budgets everywhere**: every output is packed to a fixed token cap.
- **Staleness detection**: each memory stores SHA-256 hashes of the files it is about; when a file
  changes, the memory is flagged `[STALE: path modified]` or `[MISSING: path]`. When a small recall
  budget can't hold every flag, the rest are counted: `[+6 more STALE/MISSING]`.
- **Per-repo, per-branch partitioning** so memories never leak across projects.
- **Fully offline** after a one-time ~33 MB embedding model download, and it still works without it.

## 4. Platforms, language, and dependencies

| Item | Choice |
| --- | --- |
| Python | >= 3.11 (CI: 3.11 to 3.14 on windows-latest and ubuntu-latest) |
| Packaging | Hatchling; `uv` for sync/lock/run; console script `claude-token-saver-memory` |
| MCP | `mcp>=1.2,<2` using `FastMCP` over stdio |
| Storage | stdlib `sqlite3` with FTS5 + WAL; `sqlite-vec>=0.1.6` (platform-gated marker) |
| Embeddings | `fastembed>=0.4` (ONNX), model `BAAI/bge-small-en-v1.5`, 384-dim, L2-normalized |
| Math | `numpy>=1.26` |
| AST | `tree-sitter>=0.23`, `tree-sitter-python>=0.23`, `tree-sitter-typescript>=0.23` |
| Dev | `pytest>=8.3`, `ruff>=0.8` (rules E,F,I,UP,B; line length 100; ignore E501) |

The sdist uses an explicit `only-include` allowlist: `src`, `tests`, `docs`, `README.md`, `pyproject.toml`,
`LICENSE` (MIT), `CHANGELOG.txt`. CI installs with `uv sync --locked`, so a stale `uv.lock` fails the build.

## 5. Architecture

```
Claude Code ──MCP stdio──► server.py (FastMCP, MemoryService: 4 tools)
     │                         │
     │ hooks (CLI)             ├── db/store.py   MemoryStore (checkpoint/recall/expand/bootstrap/cache/metrics)
     ├─ SessionStart ──────────┤      └─ db/schema.py  SQLite + FTS5 + optional vec0, WAL
     └─ PreCompact ────────────┤── compaction/  router → ast_python | ast_typescript | log_folder | diff_compactor
                               ├── embeddings/  FastEmbedProvider (lazy) | NullEmbeddingProvider
                               ├── files.py     confinement, LF-normalized hashing, staleness
                               ├── project.py   git root, branch, project_hash
                               ├── tokens.py    offline token estimate + truncate
                               └── config.py    env + limits + UTF-8 stdio
Storage: ~/.claude/mcp-memory/<project_hash>.db   (dir 0700, files 0600 on POSIX)
```

Module files:

```
src/claude_token_saver_memory/
  __init__.py  __main__.py  cli.py  server.py  config.py  savings.py  project.py  files.py  tokens.py
  db/schema.py  db/store.py
  embeddings/provider.py
  compaction/router.py  compaction/ast_python.py  compaction/ast_typescript.py
  compaction/log_folder.py  compaction/diff_compactor.py  compaction/outline_fit.py
  hooks/session_start.py  hooks/pre_compact.py  hooks/installer.py
```

## 6. Data model (SQLite)

One database file per project: `<memory_dir>/<project_hash>.db`.

- **memories** — `id` (`mem_` + 12 hex), `project_hash`, `branch`, `category`
  (CHECK in decision | bugfix | architecture | task_state | file_summary), `summary` (<= 100 tokens),
  `raw_context` (full detail, optional), `file_refs` JSON `[{"path": "src/a.py", "sha256": "..."}]`,
  `token_cost`, `access_count`, `is_active`, `created_at`, `updated_at`.
  Indexes: `(project_hash, branch, is_active, updated_at DESC)`, `(project_hash, category, is_active)`.
- **memories_fts** — FTS5 external-content table over `summary`, `raw_context`; kept in sync by
  AFTER INSERT / DELETE / UPDATE triggers.
- **memory_embeddings** — `memory_id` (FK, cascade), `embedding` BLOB (little-endian float32),
  `dim`, `model`, `updated_at`.
- **memories_vec** — optional sqlite-vec `vec0` table `(memory_id TEXT PRIMARY KEY, embedding float[dim])`.
  If the stored dim differs from the current model's dim, drop, recreate, and refill from `memory_embeddings`.
- **artifact_cache** — `file_hash` key `"<language>:v<SKELETON_FORMAT>:<sha256>"`, `file_path`, `language`,
  `compacted_content`, token counts.
- **token_metrics** — event log (`event_type`, `original_tokens`, `returned_tokens`) used by `status`
  to estimate tokens saved.

Connection setup: `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `foreign_keys=ON`,
`isolation_level=None` with explicit `BEGIN IMMEDIATE` for writes. Open one short connection per operation.

**Schema versioning.** The version lives in `PRAGMA user_version` (0 = created before versioning,
same layout as 1). `CORE_SCHEMA_SQL` is the frozen v1 baseline. Each later change is a numbered
step in `MIGRATIONS` plus a higher `SCHEMA_VERSION`. On open, `migrate_schema` takes the write
lock (`BEGIN IMMEDIATE`), re-reads the version, runs each missing step in order, sets the new version,
and commits — all or nothing, and safe with several processes opening at once. A database with a
higher version than the code supports raises `SchemaVersionError` and is never downgraded.
`add_column_if_missing` helps write idempotent steps. `status` reports `schema_version`.

## 7. The four MCP tools

Keep exactly four tools with one-line descriptions (tool schemas cost tokens every turn).
All accept an optional `cwd` that selects the project; it must be inside the allowed roots (checked
before anything else, with the same error whether or not the path exists). Every tool returns
`{"error": ...}` for ordinary failures (bad input, file or database errors, a newer schema) instead of
raising.

| Tool | Inputs | Behavior |
| --- | --- | --- |
| `memory_checkpoint` | `category`, `summary`, `raw_context?`, `file_refs?` | Truncate summary to 100 tokens (warn if cut). Hash file_refs (confined to project root, POSIX paths, deduped). Dedup within same project/branch/category: exact normalized-text match, or cosine >= 0.92 with same model and dim → keep the newest summary (a replaced one goes to raw_context as `Earlier wording: ...`), merge raw_context (append with `---`, then keep only the newest 8000 tokens) and file_refs, return `status: "deduplicated"` + similarity. `task_state` dedups on exact text only; a new one retires the previous active one on the branch. Returns id, status, token_cost, file_refs_count. |
| `memory_recall` | `query`, `token_budget=500` (clamped 100..2000), `category?`, `branch?` | Hybrid search (section 8). Greedy-pack results so the whole JSON result (indented by 2, as the SDK sends it) fits the budget; a result that cannot fit even without flags is skipped before its files are hashed. Always return at least one result: flags shortened to a count, then the summary cut. Returns `branch`, `search_mode` (hybrid / fts5 / vector / recent), `tokens_used` (size of the whole result), `token_budget`, `truncated_by_budget`, and per memory: id, category, summary, plus `branch` if it differs, `stale` flags if any, `expandable: true` if raw_context exists. Bumps access_count and logs a progressive-disclosure metric. |
| `memory_expand` | `memory_id`, `max_tokens=1500` (clamped 50..8000) | Return raw_context truncated to budget plus live per-file status (fresh / stale / missing / unhashed). Scoped to the current project_hash and active rows. |
| `compact_artifact` | `content?` or `file_path?`, `kind=auto|code|log|diff`, `max_tokens=0` (automatic), `save_summary=false` | Compact via section 9. File reads are confined to allowed roots and capped at 5 MiB. Returns kind, language, original/compacted tokens, savings_pct, cache_hit, content. Inputs under 300 tokens get only kind and content. If compacting saves less than 20% or 25 tokens, the whole input is returned with `complete: true`. With `save_summary`, also store a `file_summary` memory and return its id. Errors come back as `{"error": ...}`. |

## 8. Search and ranking (memory_recall)

1. **FTS5**: turn the query into `"tok1" OR "tok2" ...` (alphanumerics only, lowercase, dedupe,
   drop 1-char tokens except c/r, max 24, every token quoted so AND/OR/NEAR cannot inject syntax).
   Rank by `bm25`, top 50.
2. **Vector**: embed the query. Prefer sqlite-vec KNN (k=50) when no category/branch filter applies;
   convert L2 distance on unit vectors to cosine with `1 - d²/2`. Otherwise compute NumPy cosine over
   stored BLOBs with matching model and dim. Keep matches with similarity > 0.15.
3. **Fuse** with Reciprocal Rank Fusion, k = 60: `1/(60+rank_fts) + 1/(60+rank_vec) + 0.01*sim`.
   Multiply by 1.25 when the memory is on the current branch. If nothing matches, fall back to the
   20 most recent memories ranked by recency (`search_mode: "recent"`). Only vector matches → `"vector"`.
4. Search all branches unless `branch` is given explicitly.

## 9. Compaction engine (compact_artifact)

**Kind detection** (`auto`): by extension first (`.diff/.patch` → diff, `.log/.out` → log, code
extensions → code), then by content (`diff --git` or `@@` hunk → diff; Traceback, FAILURES, PASSED,
ANSI codes, `npm ERR!`, `pytest` → log). Text without a file name, or named `.txt` or `.log.1`, is also
a log when lines with severity words or timestamps (`ERROR ...`, `level=error`) outnumber code lines.
Everything else is code.

**Code** — Tree-sitter skeleton, cached by `"<language>:v<SKELETON_FORMAT>:<LF-normalized sha256>"` (currently `v4`) in `artifact_cache`:
keep module docstring (truncated ~260 chars), imports, class headers, decorators, function signatures
(multi-line signatures re-indented), `if`/`try`/`with` blocks at module or class level (headers kept,
only the definitions and imports inside), docstrings (truncated ~220 chars, quotes kept valid), and
top-level / class-level assignments compacted to `name = ...` when long. Replace bodies with `...`.
Recursion depth cap 32. Languages without a grammar use a regex outline (`L<n>: <decl line>` plus
`# ... (N lines omitted)`); a file with no declarations at all is returned as-is, or, above 8000
tokens, as its start behind a `[no declarations found; ...]` note. Language registry: `register_skeletonizer(lang, exts, fn)`.

**Fitting to `max_tokens`** (`compaction/outline_fit.py`, applied after the cache, so the cache keeps the whole outline): When the outline is longer than `max_tokens`, docstrings, JSDoc and `...` stubs go first. If it is still too long, the rest is listed by name and line, and the start of the outline gets the room that leaves (up to half the budget if not every name fits): `# Cut to fit max_tokens=600: 280 more definitions; max_tokens=6375 shows all.` followed by `# Not shown (name:line): run_a_5_1:188, ...`. Read just those lines, or call again with the larger `max_tokens`. With `max_tokens=0`, the limit is 600, or the size of the full name list plus 300 tokens for signatures, at most 2500.

TypeScript/JavaScript (`compaction/ast_typescript.py`, one `tree-sitter-typescript` package): `.ts/.mts/.cts`
use the TypeScript grammar; `.tsx` and `.js/.jsx/.mjs/.cjs` use the TSX grammar (parses JSX and plain JS).
Keep imports/exports, function and method signatures as `header { ... }`, arrow functions assigned to
`const` or class fields the same way, class headers and members, abstract/method signatures, decorators,
namespaces (recursed), and interfaces/type aliases/enums/`declare` blocks verbatim up to 30 lines.
Long values become `const x = ...`. A JSDoc `/** ... */` directly above a kept declaration is reduced to
its first line. `if`/`else` and `try`/`catch`/`finally` blocks keep their headers and the declarations
inside. Same depth cap of 32. Bump `SKELETON_FORMAT` in `router.py` whenever outline output changes,
so old cached outlines are not reused.

**Logs** — strip ANSI and carriage-return progress lines; fold passing-test lines into a count;
collapse library/internal stack frames (site-packages, node_modules, `<frozen`, `_pytest/`, etc.);
dedupe lines by a signature that masks hex addresses, timestamps, and UUIDs (shown as `(xN)`);
keep error (including `ERROR`/`FATAL`/`CRITICAL` levels, compiler `error:`, `fatal:`, npm, linker and
Rust panic lines), summary, and stack-frame lines (plus Python frame follow-up lines); keep only the last 6
ordinary lines when errors exist. A line that names a library path but is an error (not a frame) is
kept. Over budget: keep the head of the log plus its last summary lines, with a
`[... log cut to fit token budget ...]` marker between them.

**Diffs** — split by file; fold lockfiles and generated files (package-lock, yarn.lock, uv.lock,
Cargo.lock, go.sum, *.min.js, *.map, ...) to `[folded ...: +A/-D lines]`; mark binary files; keep
`@@` hunk headers and +/- lines (a changed line that starts with `++`/`--` is content, not a header)
with a `### path (+A/-D)` header. If over budget, name every file
first, then add whole changes from the smallest file up, then the start of the first file that does
not fit. A shortened file gets `[cut: lines A-B]`, its lines in the input. If the names alone do not
fit, source files come before folded ones and the list ends with `[+N more files]`.

Every compaction records a `token_metrics` event.

## 10. Claude Code hooks

Installed into `~/.claude/settings.json` by `claude-token-saver-memory install`. Both hooks read
hook JSON from stdin (2 MiB cap, non-TTY only), use `NullEmbeddingProvider` (no ONNX load), and
**always exit 0** — errors go to stderr only, including a missing or closed stdin. The hook path imports
no MCP server, numpy, fastembed, or tree-sitter, so a run stays short (about 0.4 s measured on Windows).

- **SessionStart** → `hook session-start`. If the project DB exists and has content, print
  `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "<session-bootstrap branch=\"...\">...</session-bootstrap>"}}`.
  Contents, <= 300 tokens total: the active task_state (<= 150 tokens), up to 6 recent
  architecture/decision/bugfix memories (current branch first), and up to 4 stale-file warnings.
  Escape the branch attribute and neutralize any `<session-bootstrap` tags inside memory text.
- **PreCompact** → `hook pre-compact`. Read the tail of `transcript_path` (last 2000 lines, max 8 MiB,
  by seeking back from end of file). Extract: files edited by Edit/Write/MultiEdit/NotebookEdit
  (confined to project root); if Bash/PowerShell was used, also uncommitted files git lists that changed
  since the first entry read; the task list updated last (TodoWrite, TaskCreate/TaskUpdate, or the
  desktop app's update_plan; a call logged twice counts once); first lines of error tool results (dropped once the
  same tool succeeds again), and assistant
  sentences with decision cues ("decided to", "root cause", "fixed by", "workaround", "switched to",
  "next step", ...). Save one `task_state` memory: summary like
  `Done: ... | Next: ... | Edited: ... | Blocker: ...` (<= 95 tokens) and a JSON raw_context with
  completed_steps, pending_steps, active_blockers, next_target_file, touched_files, notes,
  saved_note, saved_note_context. If the active task_state was written by `memory_checkpoint`, the new
  summary is `<that note> | Since then: <delta>`; the note is cut only to leave 35 tokens for open
  todos, and its full text and context (<= 4000 tokens) stay in raw_context, also across later runs.
  Skip the save when errors are all there is: it would retire the last real task_state.

**Installer** requirements: validate existing JSON is an object; back up to `settings.json.bak` (and keep the very first backup as `settings.json.bak.orig`, never
overwritten);
atomic write (temp file in the same folder, fsync, copy mode, `os.replace`); idempotent (remove its own
old commands, matched by the command containing the package name, and drop an entry only when nothing
else is left in it); `--uninstall` removes only its own commands, keeps other hooks that share an entry,
and with `--claude-md` also removes the guidance block. Command string: the console script if on PATH, else `python -m claude_token_saver_memory`,
written with forward slashes and double-quoted only when needed (Windows, so Git Bash, cmd.exe and
PowerShell can run them) or quoted with `shlex.quote` (POSIX); refuse arguments with newline, CR, or NUL.
`--claude-md` adds or replaces a guidance block between
`<!-- claude-token-saver-memory:start -->` / `<!-- claude-token-saver-memory:end -->` in `~/.claude/CLAUDE.md`.
`--register-mcp` runs `claude mcp add -s user claude-token-saver-memory -- <cmd> serve` (15 s timeout),
or returns the command to run manually.

## 11. CLI

`claude-token-saver-memory` (also `python -m claude_token_saver_memory`), all output JSON:

| Command | Purpose |
| --- | --- |
| `serve` | Run the stdio MCP server; pin allowed roots to the launch repo unless the env var sets them. Every tool's `cwd` and every `compact_artifact` path must be inside them. |
| `hook session-start` / `hook pre-compact` | Hook entry points (section 10). |
| `install [--claude-md] [--register-mcp] [--uninstall] [--settings-path P] [--claude-md-path P]` | Set up Claude Code. |
| `status [--cwd DIR]` | Project root, hash, branch, DB path, counts by category, embeddings, cache entries, estimated tokens saved. |
| `savings [--json] [--transcripts-dir DIR]` | Read-only. Scan `~/.claude/projects/**/*.jsonl` (or `$CLAUDE_CONFIG_DIR/projects`): original size of compacted inputs (a file counts once per transcript) minus tool arguments and results, later `Read`s and shell views of an outlined file (capped at its size), SessionStart notes, and tool descriptions (`TOOL_DESCRIPTIONS_TOKENS` per session that used a tool). Records copied into forked sessions count once. |
| `prune [--days 30] [--dry-run] [--cwd DIR \| --all]` | Delete retired memories (and their embeddings/vectors) and cache rows older than N days; replace old metric rows with one summed row per event_type (totals preserved); VACUUM. Never touches active memories. `--all` runs this on every `<16 hex>.db` in the memory dir (other files untouched), reports per-DB results and totals, continues past a failing DB, and exits 1 if any failed. |
| `doctor [--warmup]` | Check FTS5, sqlite-vec, tree-sitter Python and TypeScript grammars, fastembed; `--warmup` downloads/loads the model. |

Ordinary mistakes (missing `--cwd`, unreadable folder, a database from a newer release) print one
`error: ...` line to stderr and exit 1, with no traceback. Every entry point forces UTF-8 on stdin/stdout/stderr (Windows consoles default to cp1252).

## 12. Configuration

| Env var | Default | Effect |
| --- | --- | --- |
| `CLAUDE_MEMORY_DIR` | `~/.claude/mcp-memory` | Where `.db` files live. |
| `CLAUDE_MEMORY_EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | fastembed model name. |
| `CLAUDE_MEMORY_DISABLE_EMBEDDINGS` | off | `1/true/yes/on` → FTS5-only, no model load. |
| `CLAUDE_MEMORY_ALLOWED_ROOTS` | launch repo root | `os.pathsep`-separated roots that every tool's `cwd` and `compact_artifact` paths must be inside. |
| `CLAUDE_MEMORY_SHARE_BY_REMOTE` | off | Hash project by normalized remote URL only, so several checkouts share one DB. |

Project identity: inside git → `remote:<normalized url>|path:<posix root>` (or remote only
when sharing by remote; path only when there is no remote); outside git → `dir:<path>`.
`project_hash = sha256(identity)[:16]`. The path is lowercased on Windows, macOS and any
case-insensitive filesystem. On Linux its case is kept (since v0.2.4), except that a project whose
older lowercase-hash database exists keeps using it, unless the lowercase path is another real folder. Remote URLs normalize https/ssh/scp forms, user info, port,
`.git`, and case. Branch: `rev-parse --abbrev-ref HEAD`, or `detached-<sha>`, or `default`.
Git calls have a 3 s timeout.

Built-in limits (in `config.py`): summary 100, recall default 500 / max 2000, expand default 1500 /
max 8000, compact default 600 (code outlines up to 2500), bootstrap 300, task_state 150 (a safety net for old rows; new summaries are
already capped at 100), merged raw_context 8000 (newest notes kept), no-declaration fallback 8000,
dedup 0.92, PreCompact summary 95 / todo reserve 35 / note context 4000 / 2000 lines, hook stdin 2 MiB,
hash file cap 50 MiB, compact file cap 5 MiB.

## 13. Security requirements

- Path confinement: resolve symlinks, reject paths outside the root, other Windows drives, UNC paths,
  and NUL bytes. Store refs as POSIX relative paths.
- Server file reads and every tool's `cwd` limited to `allowed_roots`; file reads capped at 5 MiB.
- SQL: parameters only; FTS tokens quoted.
- Hook stdin size-capped; transcript read from the tail with a byte cap.
- Bootstrap envelope cannot be closed by memory text; branch attribute HTML-escaped.
- DB dir 0700, DB/WAL/SHM files 0600 on POSIX.
- Installer: backup + atomic write; control characters refused in commands.
- Hash files by streaming in 64 KiB chunks; CRLF and lone CR normalize to LF for UTF-8 text
  (binary or non-UTF-8 hashed raw), so Windows and Linux checkouts get the same hash.

## 14. Tests

pytest, fully offline. Fixtures in `tests/conftest.py`: `DeterministicEmbedder` (384-dim
feature hashing via blake2b), `temp_config` (memory dir in tmp_path), `sample_repo` (a small
`src/auth.py`). Current suite: 183 tests across compaction, file hashing, hooks, MCP tools,
security hardening, store/search, schema migrations, prune, and TypeScript outlines. Cover every rule in section 13 with a test.

## 15. Docs, versions, and releases

- Docs: `README.md` (quickstart), `docs/DESIGN.md`, `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`,
  this blueprint, `docs/HANDOFF.md`, and the root `CLAUDE.md`.
- Version lives in `pyproject.toml` and `__init__.py` (currently 0.2.16; the owner chose not to reset to 1.0).
  Raise it with each change and log it in `CHANGELOG.txt`.
- Releases are automatic: `.github/workflows/release.yml` runs when CI succeeds on `main`, reads the
  version (`.github/scripts/release_info.py` fails if `pyproject.toml` and `__init__.py` differ), and if
  `v<version>` has no GitHub release yet, builds wheel + sdist with `uv build` and runs
  `gh release create` (notes from `docs/releases/v<version>.md`, else that version's CHANGELOG sections).
- For a downloadable release, produce `claude-token-saver-memory-vX.Y.Z.zip` of every project file.

## 16. Build order (step by step)

1. `pyproject.toml`, package skeleton, `config.py`, `tokens.py` + tests.
2. `project.py`, `files.py` (confinement + hashing) + tests.
3. `db/schema.py`, `embeddings/provider.py`, `db/store.py` (checkpoint, recall, expand) + tests.
4. `compaction/*` + tests.
5. `server.py` (4 tools) + tests.
6. `hooks/session_start.py`, `hooks/pre_compact.py`, `hooks/installer.py` + tests.
7. `cli.py`, `__main__.py`, CI workflow.
8. Security hardening tests; docs; changelog.

## 17. Acceptance checklist

- [ ] `uv run ruff check src tests` passes.
- [ ] `uv run pytest` passes on Windows and Linux, offline.
- [ ] `claude-token-saver-memory doctor` reports FTS5, sqlite-vec, tree-sitter true.
- [ ] Exactly four MCP tools are registered.
- [ ] Hooks exit 0 even with garbage stdin; SessionStart output <= 300 tokens.
- [ ] CRLF and LF copies of one file hash the same.
- [ ] `compact_artifact(file_path="../outside")` returns an error.
- [ ] `install` twice leaves one copy of each hook; `install --uninstall` removes only ours.
