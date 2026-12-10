# Handoff — Gemini Antigravity → Claude Code

Takeover notes, first written 2026-12-10 after a full read of the v0.1.2 code, updated the same
day for v0.2.0. Think of this as the note a mechanic leaves on the clipboard: what state the car
is in, what was just fixed, and what still rattles.

## Current state (v0.2.0)

| Check | Result (Linux, Python 3.13, 2026-12-10) |
| --- | --- |
| `uv sync --group dev` | OK |
| `uv run ruff check src tests` | All checks passed |
| `uv run pytest` | 57 passed in ~1 s, offline |
| `claude-token-saver-memory doctor` | FTS5, sqlite-vec, tree-sitter Python + TypeScript, fastembed all true |

- No Gemini/Antigravity-specific files are in the repo (no `GEMINI.md`, `.agent/`, `AGENTS.md`).
  `audit/` and `redteam/` are git-ignored; earlier audit/red-team reports, if any, exist only on
  the original machine.
- Real embeddings (fastembed model download) are never exercised by the tests. They use a
  deterministic fake embedder. `doctor --warmup` is the only real-model check.
- CI now runs Python 3.13 too, but the first CI run on GitHub after these changes has not been
  checked from this session.

## Done in v0.2.0

| Former issue / step | What was done |
| --- | --- |
| `cwd` on tool calls not confined | All four tools refuse a `cwd` outside the allowed roots (error dict). |
| Only Python had a real outline | TypeScript, TSX and JavaScript now use Tree-sitter (`compaction/ast_typescript.py`). |
| README env-var table incomplete | All five env vars listed. |
| CI vs. classifiers (3.13) | Python 3.13 added to CI. |
| No old-memory cleanup | New `prune` command. |

## Open issues and gaps

1. **No schema migrations.** `CREATE TABLE IF NOT EXISTS` will not add new columns to existing
   user databases. The first schema change needs a migration step (SKILL.md Recipe 4).
2. **macOS is claimed but untested.** `pyproject.toml` installs sqlite-vec on macOS, but CI covers
   only Windows and Ubuntu (by the owner's choice: targets are Windows and Linux).
3. **The token estimator is a heuristic.** It claims to be within ~5–8% of real BPE counts. Budgets
   are approximate, not exact.
4. **Minified bundles are not outlined.** A one-line minified `.js` file has no declarations to
   keep, so it falls back to the generic outline and is simply cut at the token budget.
5. **Other languages** (Go, Rust, C#, Java, ...) still use the regex outline.
6. **`prune` works on one repository at a time** (the one at `--cwd`). There is no "all
   databases" option yet.

## Suggested next steps (ask the owner before starting any)

1. Check the first GitHub Actions run on `main` for the new Python 3.13 jobs.
2. Add a small schema-version table and migration hook before the first schema change.
3. Add the next language outline the owner uses most (C# or Go are likely candidates).
4. Optional: `prune --all` to clean every database under `CLAUDE_MEMORY_DIR`.

## Where to look

- Rules and commands: `CLAUDE.md`
- Recipes: `.claude/skills/token-saver-dev/SKILL.md`
- Full spec: `docs/BLUEPRINT.md`
- Original design rationale: `docs/DESIGN.md`
- End-user docs: `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`
- History: `CHANGELOG.txt`
