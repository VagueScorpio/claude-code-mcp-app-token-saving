# Handoff — Gemini Antigravity → Claude Code

Takeover notes, first written 2026-12-10 after a full read of the v0.1.2 code, updated for v0.2.0
through v0.2.2. Think of this as the note a mechanic leaves on the clipboard: what state the car
is in, what was just fixed, and what still rattles.

## Current state (v0.2.0)

| Check | Result (Linux, Python 3.13, 2026-12-10) |
| --- | --- |
| `uv sync --group dev` | OK |
| `uv run ruff check src tests` | All checks passed |
| `uv run pytest` | 67 passed in ~1 s, offline |
| `claude-token-saver-memory doctor` | FTS5, sqlite-vec, tree-sitter Python + TypeScript, fastembed all true |

- No Gemini/Antigravity-specific files are in the repo (no `GEMINI.md`, `.agent/`, `AGENTS.md`).
  `audit/` and `redteam/` are git-ignored; earlier audit/red-team reports, if any, exist only on
  the original machine.
- Real embeddings (fastembed model download) are never exercised by the tests. They use a
  deterministic fake embedder. `doctor --warmup` is the only real-model check.
- GitHub Actions passed on Windows and Ubuntu for Python 3.11, 3.12 and 3.13 (run for commit
  3c76019, which holds all v0.2.0 code; the release commit only changed version numbers and docs).

## Done since the takeover (v0.2.0 – v0.2.2)

| Former issue / step | What was done |
| --- | --- |
| `cwd` on tool calls not confined | All four tools refuse a `cwd` outside the allowed roots (error dict). |
| Only Python had a real outline | TypeScript, TSX and JavaScript now use Tree-sitter (`compaction/ast_typescript.py`). |
| README env-var table incomplete | All five env vars listed. |
| CI vs. classifiers (3.13) | Python 3.13 added to CI. |
| No old-memory cleanup | New `prune` command. |
| `prune` only one repo at a time (v0.2.2) | `prune --all` cleans every project DB in the memory dir. |
| Session can't create releases (v0.2.2) | `.github/workflows/release.yml` publishes after green CI when the version is new. |
| No schema migrations (v0.2.1) | `PRAGMA user_version` + numbered steps in `db/schema.py` `MIGRATIONS`; newer DBs refused. |

## Open issues and gaps

1. **macOS is claimed but untested.** `pyproject.toml` installs sqlite-vec on macOS, but CI covers
   only Windows and Ubuntu (by the owner's choice: targets are Windows and Linux).
2. **The token estimator is a heuristic.** It claims to be within ~5–8% of real BPE counts. Budgets
   are approximate, not exact.
3. **Minified bundles are not outlined.** A one-line minified `.js` file has no declarations to
   keep, so it falls back to the generic outline and is simply cut at the token budget.
4. **Other languages** (Go, Rust, C#, Java, ...) still use the regex outline.

## Suggested next steps (ask the owner before starting any)

1. Add the next language outline the owner uses most (C# or Go are likely candidates).

## Where to look

- Rules and commands: `CLAUDE.md`
- Recipes: `.claude/skills/token-saver-dev/SKILL.md`
- Full spec: `docs/BLUEPRINT.md`
- Original design rationale: `docs/DESIGN.md`
- End-user docs: `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`
- History: `CHANGELOG.txt`
