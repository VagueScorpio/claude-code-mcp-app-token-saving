# Handoff — Gemini Antigravity → Claude Code

Takeover notes written 2026-12-10 after a full read of the v0.1.2 code. Think of this as the
note a departing mechanic leaves on the clipboard: what state the car is in, what was just fixed,
and what still rattles.

## Current state

| Check | Result (Linux, Python 3.13, 2026-12-10) |
| --- | --- |
| `uv sync --group dev` | OK |
| `uv run ruff check src tests` | All checks passed |
| `uv run pytest` | 46 passed in ~2 s, offline |
| `claude-token-saver-memory doctor` | FTS5, sqlite-vec, tree-sitter-python, fastembed all true |

- Version 0.1.2. 27 commits, one author. Last code change: security hardening (0c5d177).
- No Gemini/Antigravity-specific files are in the repo (no `GEMINI.md`, `.agent/`, `AGENTS.md`).
  `audit/` and `redteam/` are git-ignored; earlier audit/red-team reports, if any, exist only on
  the original machine.
- Real embeddings (fastembed model download) are never exercised by the tests. They use a
  deterministic fake embedder. `doctor --warmup` is the only real-model check.

## Open issues and gaps (found by reading the code; none are failing tests)

1. **Only Python gets a real AST skeleton.** `router.py` treats `.ts`, `.js`, `.go`, `.rs`, `.cs`, and
   others as "code", but they fall back to a regex outline (`skeletonize_generic`). The registry
   (`register_skeletonizer`) is ready for more grammars. See SKILL.md Recipe 1.
2. **`cwd` on the tool calls is not confined.** `compact_artifact` file reads are checked against
   `allowed_roots`. But `memory_checkpoint`, `memory_recall`, and `memory_expand` accept any `cwd`
   and will open (or create) that other project's DB. `memory_checkpoint(file_refs=...)` will also
   hash files under that `cwd`. Only hashes are stored, never content, so the risk is low. Worth deciding
   whether `cwd` should also be limited to `allowed_roots`.
3. **No schema migrations.** `CREATE TABLE IF NOT EXISTS` will not add new columns to existing
   user databases. The first schema change needs a migration step (SKILL.md Recipe 4).
4. **README env-var table is incomplete.** It lists 3 variables. `CLAUDE_MEMORY_ALLOWED_ROOTS` and
   `CLAUDE_MEMORY_SHARE_BY_REMOTE` are documented only in `docs/USER_MANUAL.md`.
5. **CI vs. classifiers.** `pyproject.toml` claims Python 3.13 and installs sqlite-vec on macOS, but
   CI runs only 3.11/3.12 on Windows/Ubuntu. Tests do pass on 3.13 (checked here). macOS is untested.
6. **No old-memory cleanup.** Retired `task_state` rows (`is_active = 0`) and `token_metrics` rows are
   kept forever. The DBs are small, but they never shrink.
7. **The token estimator is a heuristic.** It claims to be within ~5–8% of real BPE counts. Budgets
   are approximate, not exact.

## Suggested next steps (ask the owner before starting any)

1. Decide on issue 2 (confine `cwd`), then add a test in `tests/test_security_hardening.py`.
2. Add Python 3.13 to the CI matrix; optionally add macOS or drop the darwin marker.
3. Sync the README env-var table with the manual.
4. Add a TypeScript/JavaScript skeletonizer (most common need after Python).
5. Add a `prune` CLI command for inactive rows and old metrics.

## Where to look

- Rules and commands: `CLAUDE.md`
- Recipes: `.claude/skills/token-saver-dev/SKILL.md`
- Full spec: `docs/BLUEPRINT.md`
- Original design rationale: `docs/DESIGN.md`
- End-user docs: `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`
- History: `CHANGELOG.txt`
