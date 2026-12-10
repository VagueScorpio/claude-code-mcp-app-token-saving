# Handoff — Gemini Antigravity → Claude Code

Takeover notes, first written 2026-12-10 after a full read of the v0.1.2 code, updated for v0.2.0
through v0.2.3. Think of this as the note a mechanic leaves on the clipboard: what state the car
is in, what was just fixed, and what still rattles.

## Current state (v0.2.3)

| Check | Result (Linux, Python 3.13, 2026-12-10) |
| --- | --- |
| `uv sync --locked --group dev` | OK |
| `uv run ruff check src tests` | All checks passed |
| `uv run pytest` | 86 passed in ~2 s, offline |
| `claude-token-saver-memory doctor` | FTS5, sqlite-vec, tree-sitter Python + TypeScript, fastembed all true |

- No Gemini/Antigravity-specific files are in the repo (no `GEMINI.md`, `.agent/`, `AGENTS.md`).
  `audit/` and `redteam/` are git-ignored; earlier audit/red-team reports, if any, exist only on
  the original machine.
- Real embeddings (fastembed model download) are never exercised by the tests. They use a
  deterministic fake embedder. `doctor --warmup` is the only real-model check.
- GitHub Actions passed on Windows and Ubuntu for Python 3.11, 3.12 and 3.13 (run for commit
  3c76019, which holds all v0.2.0 code; the release commit only changed version numbers and docs).

## Done since the takeover (v0.2.0 – v0.2.3)

| Former issue / step | What was done |
| --- | --- |
| `cwd` on tool calls not confined | All four tools refuse a `cwd` outside the allowed roots (error dict). |
| Only Python had a real outline | TypeScript, TSX and JavaScript now use Tree-sitter (`compaction/ast_typescript.py`). |
| README env-var table incomplete | All five env vars listed. |
| CI vs. classifiers (3.13) | Python 3.13 added to CI. |
| No old-memory cleanup | New `prune` command. |
| `prune` only one repo at a time (v0.2.2) | `prune --all` cleans every project DB in the memory dir. |
| Session can't create releases (v0.2.2) | `.github/workflows/release.yml` publishes after green CI when the version is new. |
| Independent audit, 28 findings (v0.2.3) | 25 fixed (2 of them in part), 3 deferred; see `CHANGELOG.txt` v0.2.3 and `docs/audit/AUDIT_REPORT_v1.0.md`. |
| No schema migrations (v0.2.1) | `PRAGMA user_version` + numbered steps in `db/schema.py` `MIGRATIONS`; newer DBs refused. |

## Open issues and gaps

1. **macOS is claimed but untested.** `pyproject.toml` installs sqlite-vec on macOS, but CI covers
   only Windows and Ubuntu (by the owner's choice: targets are Windows and Linux).
2. **The token estimator is a heuristic.** It claims to be within ~5–8% of real BPE counts. Budgets
   are approximate, not exact.
3. **Minified bundles are not outlined.** A one-line minified `.js` file has no declarations to
   keep. It is returned as-is, or above 8000 tokens as its start behind a "no declarations found"
   note, then cut to the token budget.
4. **Other languages** (Go, Rust, C#, Java, ...) still use the regex outline.
5. **Deferred audit items (v0.2.3), each needs an owner decision:**
   - F-008: on Windows, if Claude Code runs hook commands through Git Bash, `list2cmdline` quoting
     of a path with spaces/backslashes may break. Needs a test on a real Windows machine.
   - F-021: on Linux, folders that differ only by letter case share one database (the path is
     lower-cased before hashing). Fixing it moves existing users' databases.
   - F-025: `fastembed`/`onnxruntime` are always installed; could become an optional extra.
   - F-019 (part): `astral-sh/setup-uv` is pinned by tag, not SHA, and may not be the newest major.
   - F-028 (part): `compact_artifact` still opens three short connections per call.

## Suggested next steps (ask the owner before starting any)

1. Add the next language outline the owner uses most (C# or Go are likely candidates).

## Where to look

- Current to-do list and setup on a new PC: `docs/NEXT_SESSION.md`
- Audit report (v0.2.2, fixed in v0.2.3): `docs/audit/AUDIT_REPORT_v1.0.md`
- Rules and commands: `CLAUDE.md`
- Recipes: `.claude/skills/token-saver-dev/SKILL.md`
- Full spec: `docs/BLUEPRINT.md`
- Original design rationale: `docs/DESIGN.md`
- End-user docs: `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`
- History: `CHANGELOG.txt`
