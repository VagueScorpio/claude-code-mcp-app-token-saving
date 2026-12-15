# CLAUDE.md — claude-token-saver-memory

Project memory for Claude Code. Read this first, then `docs/NEXT_SESSION.md` (current to-do list)
and `docs/HANDOFF.md` (open issues).

## What this is

A local MCP server (Python, stdio) that gives Claude Code a small, searchable working memory
and shrinks big inputs (Python files, test logs, git diffs) before they enter the context window.
Think of it as a filing cabinet next to the desk: Claude keeps only index cards on the desk
(short summaries) and pulls a full folder (`memory_expand`) only when it needs one.

- Package: `claude-token-saver-memory`, import name `claude_token_saver_memory`, version **0.2.15**
- Python >= 3.11, managed with `uv`, built with Hatchling
- Targets: **Windows (primary)** and **Linux**. Every change must work on both.
- Originally built with Gemini Antigravity; now maintained in Claude Code.

## Commands (verified working)

```bash
uv sync --group dev                       # install deps + dev tools
uv run ruff check src tests               # lint (must pass)
uv run pytest                             # 177 tests, a few seconds, fully offline
uv run pytest tests/test_hooks.py -v      # one file
uv run claude-token-saver-memory doctor   # environment self-check (CI runs this)
uv run claude-token-saver-memory status   # DB stats for the current repo
uv run claude-token-saver-memory savings  # tokens saved minus the tools' own cost, all projects
uv run claude-token-saver-memory prune --dry-run   # what cleanup would remove (add --all for every project)
```

CI (`.github/workflows/ci.yml`): Windows + Ubuntu, Python 3.11, 3.12 and 3.13 — ruff, pytest, doctor.
Release (`.github/workflows/release.yml`): after CI passes on `main`, publishes GitHub release
`v<version>` if it doesn't exist yet (notes from `docs/releases/v<version>.md` or `CHANGELOG.txt`).
This session can't create tags/releases itself; bumping the version and pushing is the trigger (Recipe 6).

## Layout

```
src/claude_token_saver_memory/
  cli.py            argparse entry: serve | hook session-start|pre-compact | install | status | savings | prune | doctor
  server.py         FastMCP app; MemoryService holds the 4 tools; path confinement for compact_artifact
  config.py         Config.from_env(), all numeric limits (token caps, budgets), UTF-8 stdio, hook stdin reader
  savings.py        `savings` report: reads Claude Code transcripts, saved tokens minus own cost
  project.py        git root / branch / project_hash (sha256 of remote+path, first 16 hex)
  files.py          path confinement, CRLF->LF normalized SHA-256, stale/missing file checks
  tokens.py         offline token estimator + truncate_to_tokens (binary search)
  db/schema.py      SQLite schema + versioned migrations, FTS5 triggers, optional sqlite-vec, WAL, perms
  db/store.py       MemoryStore: checkpoint (dedup), recall (FTS5+vector RRF), expand, bootstrap, cache, metrics
  embeddings/       FastEmbedProvider (lazy ONNX, bge-small-en-v1.5, 384-dim) and NullEmbeddingProvider
  compaction/       router.py (kind detection + cache), outline_fit.py (fit to max_tokens),
                    ast_python.py (+ language registry),
                    ast_typescript.py (TS/TSX/JS), log_folder.py, diff_compactor.py
  hooks/            session_start.py, pre_compact.py, installer.py (settings.json + ~/.claude/CLAUDE.md)
tests/              pytest; conftest.py has DeterministicEmbedder (no model download needed)
scripts/soak/       soak_driver.py, churn.py, report.py: hours-long test of the real server (stdlib only;
                    output in soak-reports/, git-ignored)
docs/               DESIGN.md, USER_MANUAL.md, TUTORIAL_ELI5.md, BLUEPRINT.md, HANDOFF.md,
                    releases/v<version>.md (optional hand-written release notes)
.github/            workflows/ci.yml, workflows/release.yml, scripts/release_info.py
```

## Rules that must hold (tests guard most of them)

1. **Exactly four MCP tools**: `memory_checkpoint`, `memory_recall`, `memory_expand`, `compact_artifact`.
   Tool schemas cost tokens every turn. Do not add a tool without a strong reason; keep descriptions one line.
2. **Token caps live in `config.py`**: summary <= 100, recall budget 100..2000 (default 500,
   counted over the whole JSON result),
   expand 50..8000 (default 1500), compact default 600 (code outlines grow up to 2500 to name every definition), SessionStart bootstrap <= 300, task_state <= 150,
   dedup cosine >= 0.92. Change them there only.
3. **Hooks never block Claude Code.** `hook session-start` and `hook pre-compact` always exit 0 and
   write warnings to stderr. SessionStart prints JSON to stdout only when there is content.
   Hooks use `NullEmbeddingProvider`, and the hook path must not import `mcp`, `numpy`, `fastembed`
   or tree-sitter (`cli.py` imports those lazily; `test_hooks.py` checks it). A run takes
   ~0.4 s on the owner's Windows PC (measured 2026-12-14).
4. **Cross-platform**: hash files with `files.compute_file_sha256` (CRLF/LF give the same hash);
   store paths as POSIX relative paths via `normalize_rel_path`; open text with `encoding="utf-8"`;
   call `configure_utf8_stdio()` at every entry point; build hook commands with `resolve_cli_command`
   (forward slashes on Windows, because Claude Code runs hooks in Git Bash there; `shlex.quote` on
   POSIX). Pass `memory_dir` to `detect_project_context` when the hash opens a database.
   No `.sh` / `.ps1` scripts.
5. **Path confinement**: any file read must go through `resolve_project_path` and, in the server,
   `_is_path_allowed` against `allowed_roots`. Reject `..` escapes, other drives, UNC paths, NUL bytes.
   A tool's `cwd` is checked against the roots before it is used (`_context_and_store`).
6. **SQL safety**: parameters only. FTS queries go through `build_fts_query` (quotes every token).
   Writes use `_write_tx` (`BEGIN IMMEDIATE`). One short-lived connection per operation.
7. **Graceful fallback chain** for search: sqlite-vec -> NumPy cosine over BLOBs -> FTS5 only -> recent.
   Missing sqlite-vec, fastembed, or network must never raise to the user.
8. **`task_state` is delta-only**: a new task_state retires (is_active=0) the previous one on that branch.
   PreCompact carries a hand-written note along (`saved_note` in its JSON), so it is never lost.
9. **Bootstrap text is untrusted**: run summaries through `_sanitize_bootstrap_text`, escape the branch attr.
10. **Installer edits user files safely**: back up to `.json.bak` (first backup kept as `.json.bak.orig`),
    atomic write (temp + `os.replace`), idempotent (removes only its own commands, never another
    tool's hook that shares an entry), CLAUDE.md block between the
    `<!-- claude-token-saver-memory:start/end -->` markers.
11. **Schema changes go through migrations** (`db/schema.py`): never edit `CORE_SCHEMA_SQL` for an
    existing table; add a numbered step to `MIGRATIONS` and raise `SCHEMA_VERSION`
    (stored in `PRAGMA user_version`). A newer DB is refused with `SchemaVersionError`. Recipe 4.
12. **Tools return error dicts**: decorate each tool with `_errors_as_dict` (server.py); the CLI turns
    the same error types into one `error: ...` line and exit 1. Changing outline output means
    bumping `SKELETON_FORMAT` in `compaction/router.py` (cache key `<language>:v<N>:<sha256>`).

## Conventions

- `from __future__ import annotations`, full type hints, dataclasses for results.
- Ruff rules E, F, I, UP, B; line length 100 (E501 ignored).
- Commit style seen in history: `optimize(F-NNN): ...`, `security: ...`, `docs: ...`, `chore(release): ...`.
- Bump version in **both** `pyproject.toml` and `src/claude_token_saver_memory/__init__.py`,
  and add an entry to `CHANGELOG.txt` for every change.
- Tests must stay offline: use the `embedder` (DeterministicEmbedder), `temp_config`, and `sample_repo`
  fixtures. Never point tests at `~/.claude`.
- Never commit secrets, `.env`, `*.db` files, or real work data. `audit/` and `redteam/` are git-ignored.

## Owner preferences

- Ask clarifying questions before large changes.
- Plain, direct sentences; analogies help.
- End-user documents: Word (.docx) by default — ask first if Markdown seems better.
- Keep the rolling `CHANGELOG.txt` (what changed, why, how; table of contents at top).

## Skill

`.claude/skills/token-saver-dev/SKILL.md` has step-by-step recipes (add a language skeletonizer,
change a tool, add a config knob, cut a release).
