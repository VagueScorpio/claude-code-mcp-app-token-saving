# Next session: pick up after the v0.2.3 audit

Paste this file (or point Claude Code at it) at the start of a new session on the test PC.
It holds the state at the end of the last session, how to set up the folder, the audit that was
run, what was deferred, and what is left to do.

> **Prompt to start the new session with:**
> "Read `CLAUDE.md`, then `docs/NEXT_SESSION.md`. We are continuing the v0.2.3 audit follow-up.
> Start with section 5 (deferred items). Ask me before changing code."

---

## 1. Where things stand (2026-12-10)

| Item | State |
| --- | --- |
| Version | **0.2.3** on `main` (commit `4300c2f` for the fixes, plus docs commits after it) |
| CI | Passed on Windows + Ubuntu, Python 3.11 / 3.12 / 3.13 |
| Release | [v0.2.3](https://github.com/VagueScorpio/claude-code-mcp-app-token-saving/releases/tag/v0.2.3) published automatically (wheel + sdist) |
| Tests | 86 pass in ~2 s, offline. `ruff` clean. `doctor` all true. |
| Hook speed | SessionStart ~63 ms when run directly (was ~470 ms before v0.2.3) |
| Audit report | `docs/audit/AUDIT_REPORT_v1.0.md` (28 findings, statuses, Fix Log in section 9) |
| Workflow | Everything is committed straight to `main`. Pushing a version bump to `main` publishes a release once CI passes (`.github/workflows/release.yml`). |
| Owner to-do | Delete the old remote branch `claude/sleepy-albattani-wn0ytx` on GitHub. |

---

## 2. Set up the folder on the new PC

Think of this as unpacking a toolbox: the zip has the code and its full git history, and `uv`
builds the workbench (the Python environment) from the lockfile.

### 2.1 What the PC needs first
- **Git** (on Windows, Git for Windows also gives you Git Bash, which test F-008 needs)
- **uv** ([install guide](https://docs.astral.sh/uv/getting-started/installation/))
- **Claude Code** (the CLI or the desktop app), signed in

uv downloads a matching Python by itself if the PC has none, so Python does not need to be
installed separately.

### 2.2 Unzip and build
Unzip into an empty folder, for example `C:\dev\claude-code-mcp-app-token-saving` (Windows)
or `~/dev/claude-code-mcp-app-token-saving` (Linux). Then, in that folder:

```bash
git pull
```

```bash
uv sync --locked --group dev
```

```bash
uv run pytest
```

```bash
uv run claude-token-saver-memory doctor
```

Expect `86 passed` and every `doctor` check `true`. `git pull` fetches anything pushed after the
zip was made. The zip already points `origin` at the GitHub repo. If the PC isn't logged in to
GitHub, the first push asks you to log in (Git Credential Manager on Windows, or `gh auth login`).

### 2.3 Connect Claude Code to the local copy
Install the command from this folder in **editable** mode, so code changes take effect without
reinstalling:

```bash
uv tool install --force --editable .
```

Then register the MCP server and the two hooks. Run this one yourself in a terminal. The
project's `.claude/settings.json` blocks Claude from running `uv run ... install`, on purpose,
because it edits your personal `~/.claude` files:

```bash
claude-token-saver-memory install --claude-md --register-mcp
```

This does three things:
- adds SessionStart and PreCompact hooks to `~/.claude/settings.json` (backup in `settings.json.bak`, the first ever backup kept as `settings.json.bak.orig`)
- adds a short guidance block to `~/.claude/CLAUDE.md`
- runs `claude mcp add -s user claude-token-saver-memory -- <command> serve`

Check it:

```bash
claude mcp list
```

Optional: download the embedding model once (~33 MB) so semantic search works offline:

```bash
claude-token-saver-memory doctor --warmup
```

To undo everything later:

```bash
claude-token-saver-memory install --uninstall --claude-md
```

```bash
claude mcp remove -s user claude-token-saver-memory
```

---

## 3. The audit that was run (method)

The Independent Inspector audit (`/kramer-independent-inspector-audit`) was run on v0.2.2:

1. **Orient:** a manifest of all 49 tracked files (9,953 lines) and a coverage ledger.
2. **Line-by-line pass:** every file read in full against the checklist (crashes, logic,
   conflicts, dead code, error handling, resources, concurrency, paths, security, performance,
   UI, build, portability, docs, Python specifics).
3. **Cross-file pass:** traced entry points, compared constants, settings and docs.
4. **Ran checks:** ruff, pytest, doctor, actionlint, lockfile check, hook timing, plus small
   offline experiments that reproduced each confirmed finding.
5. **Report:** 28 findings: 0 Critical, 2 High, 6 Medium, 14 Low, 4 Info, 2 Optimization.
6. **Fix:** the owner chose "auto-fix everything". Fixes went in severity order, one at a time,
   each with a regression test, with ruff and pytest after each. Items that needed an owner
   decision or a real Windows machine were deferred, not guessed.
7. **Re-inspect:** every changed region was re-read and all checks re-run. Fix Log added to the report.

Result: **25 fixed** (F-019 and F-028 only in part), **3 deferred**, 0 skipped, 0 reverted.
Details for every finding are in `docs/audit/AUDIT_REPORT_v1.0.md`. The what/why/how of each fix
is in `CHANGELOG.txt` under v0.2.3.

---

## 4. What was fixed in v0.2.3 (short list)

- **High:** the installer no longer deletes the user's own hooks that share an entry with ours
  (F-001). The log shrinker keeps error lines that mention library paths (F-002).
- **Medium:** long logs keep their final summary (F-003). The hook path no longer loads
  mcp/numpy/tree-sitter (F-004). Outlines keep definitions inside `if`/`try`/`with` blocks, with a
  versioned cache key `<language>:v2:<sha256>` (F-005). Diff `++`/`--` content lines are kept
  (F-006). Merged raw_context is capped at 8000 tokens (F-007).
- **Low / Info / Optimization:**
  - F-009 to F-016: error dicts from every tool; `cwd` confined before use; newer database
    refused before any DDL; atomic vec-table rebuild; CLI `error:` lines; uninstall `--claude-md`;
    `.bak.orig`.
  - F-017: docs updated. F-018 and F-019: workflow guards. F-020: MIT LICENSE.
  - F-022 to F-024: diff paths with spaces; the TASK_STATE note; the no-declaration fallback cap.
  - F-026 to F-028: embedding retry after 10 minutes; recall hashing skip; schema script skipped
    on databases that are already current.

---

## 5. Deferred: what needs to be done

Work through these in order. Each one has a test that tells you whether a code change is
needed, and the decision the owner makes.

### 5.1 F-008: Windows hook command under Git Bash (Medium, Suspected)
**Question:** does Claude Code on Windows run hook commands through `cmd.exe` (works today) or
through Git Bash (might break)? `installer.py` builds the command with `list2cmdline`, which
leaves `C:\Users\...\claude-token-saver-memory.exe` unquoted unless it has spaces. Bash would
read `\U`, `\c`, and so on as escapes.

**Test on Windows:**
1. Do section 2.3 (install the hooks).
2. Open `%USERPROFILE%\.claude\settings.json` and copy the SessionStart `command` string.
3. Run it by hand in **both** shells, feeding `{}` on stdin, and note whether you get exit code 0
   or a "command not found" error:
   - cmd.exe: `echo {} | <command>` then `echo %ERRORLEVEL%`
   - Git Bash: `echo '{}' | <command>` then `echo $?`
4. Real check: in this repo, have Claude call `memory_checkpoint` once (any short decision). Then
   start a **new** Claude Code session in the repo. If the hook works, the session starts with a
   `<session-bootstrap ...>` block. Starting with `claude --debug` shows hook runs and errors.
5. Repeat step 3 with the tool installed under a folder whose path contains a space, if that's
   easy to arrange.

**If it fails in Git Bash:** apply the report's fix. In `hooks/installer.py`, write the
executable path with forward slashes (`Path(exe).as_posix()`) and wrap it in double quotes,
which both cmd.exe and bash accept. Add a test in `tests/test_hooks.py`, then re-run step 3 in
both shells. **If both shells work:** mark F-008 "Ignored (verified working on Windows)" in the
report and note it in `CHANGELOG.txt`.

### 5.2 F-021: folder names that differ only by capital letters (Low, Confirmed)
**What:** `project.py` lowercases the project path before hashing, on every OS. On Linux,
`~/Work/app` and `~/work/app` are different folders but share one memory database.

**Test on Linux or WSL:**

```bash
mkdir -p /tmp/t21/App /tmp/t21/app
```

```bash
claude-token-saver-memory status --cwd /tmp/t21/App
```

```bash
claude-token-saver-memory status --cwd /tmp/t21/app
```

The same `project_hash` in both outputs confirms the problem (expected today).

**Owner decision (pick one):**
- **A. Leave it.** Document it as known behavior. No data moves.
- **B. Fix for new data only.** Lowercase only on Windows and macOS. On Linux, if the new-hash
  file doesn't exist but the old-hash file does, keep using the old file. Nobody loses memories.
  (Recommended if fixing.)
- **C. Fix outright.** Linux users start with a fresh database for mixed-case paths. Old files
  stay on disk until `prune --all` or manual deletion.

### 5.3 F-025: embedding libraries are always installed (Info)
**What:** `fastembed` (and onnxruntime) are required dependencies, so the install is large even
with `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1`. The code already works without them.

**Owner decision:**
- **A. Keep as is** (simplest for users).
- **B. Move to an optional extra**, `pip install claude-token-saver-memory[embeddings]`. Then
  update the README and install docs, and add a CI job that runs the tests without the extra.

No test machine needed; this is a packaging choice.

### 5.4 F-019 remainder: CI action versions
`ci.yml` and `release.yml` use `actions/checkout@v4` and `astral-sh/setup-uv@v4`. On a machine
with internet access, check the latest major versions, bump them, and optionally pin each action
to a full commit SHA (with the version in a comment). Lint with `actionlint` if available. The
push to `main` runs CI, which is the real test.

### 5.5 F-028 remainder: fewer database opens per `compact_artifact`
One `compact_artifact` call still opens three short connections (cache read, cache write,
metric). Let `compaction/router.py` `compact_artifact_content` do the cache write and the metric
in one write connection, through a new `MemoryStore` method. Keep rule 6 in `CLAUDE.md` (short
connections, `BEGIN IMMEDIATE` writes). Behavior must stay the same: the existing tests must
pass unchanged, plus a test that counts connections. Low priority; it is a speed-up only.

### 5.6 Housekeeping
- Delete the remote branch `claude/sleepy-albattani-wn0ytx` on GitHub.
- Update each finding's Status in `docs/audit/AUDIT_REPORT_v1.0.md` as it is resolved, and add a
  row to the Fix Log.

---

## 6. When the work is done: cut a release

1. Bump the version in **both** `pyproject.toml` and `src/claude_token_saver_memory/__init__.py`
   (for example 0.2.4), then run `uv lock`.
2. Add a `CHANGELOG.txt` section: a table-of-contents line plus What / Why / How. Optionally
   add `docs/releases/v0.2.4.md`.
3. `uv run ruff check src tests` and `uv run pytest` must pass.
4. Commit to `main` and push. CI runs, then the Release workflow publishes `v0.2.4`.

The full recipe is Recipe 6 in `.claude/skills/token-saver-dev/SKILL.md`.

---

## 7. Rules and preferences to keep

- Rules that must hold: `CLAUDE.md` (exactly four MCP tools, token caps in `config.py`, hooks
  always exit 0, cross-platform paths and UTF-8, path confinement, parameterized SQL, migrations
  for schema changes, error dicts from tools).
- Tests stay offline and never touch the real `~/.claude`.
- No `.sh` or `.ps1` scripts. Helpers are Python (no extra installs).
- Owner preferences: ask clarifying questions before large changes; plain, direct sentences;
  analogies help; end-user documents in Word (.docx) unless Markdown is agreed; keep the rolling
  `CHANGELOG.txt`.
