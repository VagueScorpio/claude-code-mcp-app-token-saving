# Handoff — Gemini Antigravity → Claude Code

Takeover notes, first written 2026-12-10 after a full read of the v0.1.2 code, updated for v0.2.0
through v0.2.13. Think of this as the note a mechanic leaves on the clipboard: what state the car
is in, what was just fixed, and what still rattles.

## Current state (v0.2.13)

| Check | Result (Windows 11, 2026-12-14) |
| --- | --- |
| `uv sync --locked --group dev` | OK |
| `uv run ruff check src tests` | All checks passed |
| `uv run pytest` | 164 passed, 3 skipped (POSIX-only), offline |
| `claude-token-saver-memory doctor` | FTS5, sqlite-vec, tree-sitter Python + TypeScript, fastembed all true |

- No Gemini/Antigravity-specific files are in the repo (no `GEMINI.md`, `.agent/`, `AGENTS.md`).
  `audit/` and `redteam/` are git-ignored; earlier audit/red-team reports, if any, exist only on
  the original machine.
- Real embeddings (fastembed model download) are never exercised by the tests. They use a
  deterministic fake embedder. `doctor --warmup` is the only real-model check.
- GitHub Actions passed on Windows and Ubuntu for Python 3.11, 3.12 and 3.13 (run for commit
  3c76019, which holds all v0.2.0 code; the release commit only changed version numbers and docs).

## Done since the takeover (v0.2.0 – v0.2.13)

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
| Deferred audit items (v0.2.4) | F-008, F-019, F-021, F-028 fixed; F-025 closed as "keep as is". |
| Live check on Windows (v0.2.5) | Server hang and PreCompact stale errors fixed; saving in one session and loading in the next confirmed in real sessions. |
| Lost updates, dropped error lines, PreCompact gaps (v0.2.6) | Newest wording wins on a near-duplicate; more error formats kept in logs; PreCompact keeps hand-written notes and reads newer task lists and shell edits. |
| Small compaction gaps (v0.2.7) | Shrunk diffs say renamed/copied/new/deleted; plain logs are detected by content; meaning-only searches report `vector`. |
| Large code files (v0.2.13) | The default outline grows (at most 2500 tokens) until it names every definition. |
| Small files (v0.2.12) | No statistics under 300 tokens; the whole file (`complete: true`) when an outline would save little. |
| Large diffs (v0.2.11) | A diff over `max_tokens` names every file, shows small changes whole, and gives the line range of the rest. |
| Large outlines (v0.2.10) | An outline over `max_tokens` drops docstrings and stubs first, then lists the cut definitions with their line numbers. |
| Recall size (v0.2.9) | `memory_recall` counts its whole JSON result against `token_budget`; empty fields are left out; the smallest budget is 100. |
| Broken Unicode (v0.2.8) | A call holding half an emoji is answered instead of hanging; PreCompact saves such text too. Recall stays within very small budgets when many files changed. Both found with the new soak test in `scripts/soak/`. |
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
5. **Windows hooks without Git Bash:** if the install path contains a space and Git for Windows is
   missing, Claude Code uses PowerShell, which cannot run the quoted hook path.
6. **PreCompact can still miss work.** Shell edits that were already committed, or made outside a git
   repository, leave it no file names. An explicit `memory_checkpoint` with category `task_state`
   covers this.
7. **Log detection is a guess.** Without a `.log`/`.out` name, a log is recognized by severity words,
   timestamps or test output. A log with none of these is treated as code unless `kind="log"` is passed.
8. **Large outlines and diffs still need a second step.** When the result is cut, the client gets the
   names and lines of what was cut, not the code itself. It reads those lines or calls again with a larger
   `max_tokens`.
9. **A cancel at the wrong moment ends the server.** If the client cancels a call whose finished answer
   is still waiting to be written, MCP SDK 1.30.0 lets the cancel signal escape
   (`RequestResponder.__exit__` ignores the result of its cancel scope) and the server exits. Rare; found
   by the soak test on 2026-12-14, also in v0.2.12 and probably older versions.

## Suggested next steps (ask the owner before starting any)

- Fix known issue 9, for example by shielding the sending of an answer from cancellation, with a test
  that forces the timing: a client that doesn't read, three large answers, then a cancel of the last.

New language outlines are on hold by the owner's choice (2026-12-13). Don't suggest them.

## Where to look

- Current to-do list and setup on a new PC: `docs/NEXT_SESSION.md`
- Audit report (v0.2.2, fixed in v0.2.3 and v0.2.4): `docs/audit/AUDIT_REPORT_v1.0.md`
- Rules and commands: `CLAUDE.md`
- Recipes: `.claude/skills/token-saver-dev/SKILL.md`
- Full spec: `docs/BLUEPRINT.md`
- Original design rationale: `docs/DESIGN.md`
- End-user docs: `docs/USER_MANUAL.md`, `docs/TUTORIAL_ELI5.md`
- History: `CHANGELOG.txt`
