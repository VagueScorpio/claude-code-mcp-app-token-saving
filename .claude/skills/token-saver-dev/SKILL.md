---
name: token-saver-dev
description: Recipes for changing the claude-token-saver-memory codebase safely. Use when adding a language skeletonizer, changing or adding an MCP tool, adding a config setting or env var, changing the SQLite schema, editing the SessionStart/PreCompact hooks or installer, or cutting a release of this project.
---

# Working on claude-token-saver-memory

Read `CLAUDE.md` first for the rules. This file holds the step-by-step recipes.

Before and after every change:

```bash
uv run ruff check src tests
uv run pytest
```

Both must pass. Windows is the primary platform, so think about CRLF, `\` paths, drive letters,
and cp1252 consoles for every change, even when testing on Linux.

---

## Recipe 1 — Add a Tree-sitter skeletonizer for a new language

Analogy: the skeletonizer is a table of contents generator. It keeps chapter titles
(signatures, docstrings) and drops the pages (bodies).

Worked example: `compaction/ast_typescript.py` (TypeScript/TSX/JavaScript) — copy its structure.

1. Add the grammar wheel to `dependencies` in `pyproject.toml` (e.g. `tree-sitter-go`).
   It must ship prebuilt wheels for Windows AMD64 and Linux x86_64 — no C compiler on Windows.
2. In `compaction/ast_python.py` (or a new `compaction/ast_<lang>.py`):
   - lazy-load the `Language` object like `_get_python_language()` (import inside the function);
   - write `skeletonize_<lang>(content: str) -> str`; normalize `\r\n` to `\n` first;
   - respect `MAX_AST_DEPTH` on nesting; fall back to `skeletonize_generic` if nothing was kept.
3. Register it at module import: `register_skeletonizer("<lang>", [".ext", ...], skeletonize_<lang>)`.
4. Import the module in `compaction/router.py` so it registers, and check `_CODE_EXTS` includes the extensions.
5. The cache key is `"<language>:v<SKELETON_FORMAT>:<sha256>"` (`compaction/router.py`). A new
   language needs no change; bump `SKELETON_FORMAT` whenever an existing outline's output changes.
6. Add tests in `tests/test_compaction.py`: bodies removed, signatures kept, CRLF input gives
   the same output as LF, cache hit on second call.
7. Add the check to `_cmd_doctor` in `cli.py` and update README feature list + CHANGELOG.

## Recipe 2 — Change an MCP tool

1. Tool logic lives on `MemoryService` in `server.py`; heavy lifting in `db/store.py` or `compaction/`.
2. Parameters become the JSON schema Claude sees on every turn. Keep the count small,
   use `Literal[...]` for enums, give defaults, keep the description to one line.
3. Never add a fifth tool casually. `tests/test_mcp_tools.py` asserts exactly four.
4. Any new file read: `resolve_project_path` + `self._is_path_allowed(resolved, allowed_roots)`,
   plus a size cap (see `MAX_COMPACT_FILE_BYTES`). Add a traversal test in
   `tests/test_security_hardening.py`.
5. Return plain dicts. Decorate the tool with `@_errors_as_dict`: it turns `ValueError`, `OSError`,
   `sqlite3.Error` and `SchemaVersionError` into `{"error": "..."}`. Other exceptions still raise.

## Recipe 3 — Add a config setting or env var

1. Constant or field in `config.py` (`Config` is frozen; read env in `from_env`).
2. Env var name prefix: `CLAUDE_MEMORY_`. Booleans accept `1/true/yes/on`.
   Path lists split on `os.pathsep` (`;` Windows, `:` Linux).
3. Document it in README's env table and `docs/USER_MANUAL.md`.
4. Test with `monkeypatch.setenv`.

## Recipe 4 — Change the SQLite schema

Analogy: each database file carries a version sticker (`PRAGMA user_version`). Opening a file
with an old sticker runs the missing upgrade steps in order, then updates the sticker.

1. **Never edit `CORE_SCHEMA_SQL` to change existing tables.** It is the v1 baseline. Users already
   have `.db` files under `~/.claude/mcp-memory/`, and `CREATE ... IF NOT EXISTS` won't alter them.
2. In `db/schema.py`, write the step:
   ```python
   def _migrate_to_2(conn: sqlite3.Connection) -> None:
       add_column_if_missing(conn, "memories", "pinned", "INTEGER NOT NULL DEFAULT 0")
   ```
   Then add `2: _migrate_to_2` to `MIGRATIONS` and set `SCHEMA_VERSION = 2`.
3. Rules for a step: make it idempotent (`add_column_if_missing`, `CREATE ... IF NOT EXISTS`);
   no `COMMIT`/`BEGIN` inside it (the runner wraps all pending steps plus the version bump in one
   `BEGIN IMMEDIATE` transaction, so a failure rolls everything back); no `executescript`
   (it commits). `ALTER TABLE ... ADD COLUMN` needs a constant default for `NOT NULL` columns.
4. If you touch `memories.summary` or `raw_context`, keep the three FTS5 triggers in sync.
5. `memories_vec` is optional (sqlite-vec) and is rebuilt by `ensure_schema`; don't migrate it.
6. Test in `tests/test_schema_migrations.py`: build a DB with the previous layout (see
   `_make_legacy_db`), open it, check the new column/table, the rows, and `user_version`.
7. Bump the package version. Older package versions will refuse the upgraded file with
   `SchemaVersionError` ("Upgrade the package") instead of damaging it — mention that in CHANGELOG.

## Recipe 5 — Edit hooks or the installer

- Hooks read stdin with `read_hook_stdin_json()` (2 MiB cap) and must return 0 on any error.
- SessionStart output shape: `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "<session-bootstrap ...>...</session-bootstrap>"}}`; stay <= 300 tokens.
- PreCompact reads only the tail of the transcript JSONL (2000 lines / 8 MiB) and saves one `task_state`.
  It must keep a hand-written note, and count a tool call once even if the transcript logs it twice.
- Installer: keep it idempotent, back up first, write atomically, refuse args with newline/CR/NUL.
  Test with `settings_path=tmp_path / "settings.json"` — never the real `~/.claude`.

## Recipe 6 — Cut a release

Releases publish themselves: `.github/workflows/release.yml` runs after CI passes on `main` and
creates GitHub release `vX.Y.Z` (tag, notes, wheel + sdist) when that version has no release yet.
This session cannot create tags or releases directly — pushing the version bump is the trigger.

1. Bump the version in `pyproject.toml` **and** `src/claude_token_saver_memory/__init__.py`
   (the workflow fails if they differ). Suffix `a1`/`b1`/`rc1`/`dev1` makes a pre-release.
2. Add a dated section to `CHANGELOG.txt` (and its table of contents): what, why, how.
3. Optional richer notes: `docs/releases/vX.Y.Z.md`, first line `# vX.Y.Z — Title`, then Markdown
   (Overview, Upgrade notes, What's new, Install, Verification). Without it, the CHANGELOG
   sections for that version are used. Preview: `python .github/scripts/release_info.py notes out.md`.
4. `uv lock` if dependencies changed; run ruff, pytest, `doctor`.
5. Commit as `chore(release): bump version to X.Y.Z` and push to `main`.
6. Watch CI, then the Release workflow; check the release page lists the `.whl` and `.tar.gz`.
7. If the owner wants a download zip: `git archive --format=zip -o claude-token-saver-memory-vX.Y.Z.zip HEAD`.
8. Update the installed command's label: `uv tool install --force --reinstall-package claude-token-saver-memory --editable .`
   An editable install runs the new code by itself, but `uv tool list` keeps the old version until a reinstall.
   Check that `uv tool list` and `claude-token-saver-memory --version` both say X.Y.Z. Ask the owner before
   closing sessions or stopping servers (a running server can lock files on Windows and keeps the old code).
