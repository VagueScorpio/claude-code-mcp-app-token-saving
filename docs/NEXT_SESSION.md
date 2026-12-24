# Next session: after v0.2.16

Paste this file (or point Claude Code at it) at the start of a new session.

> **Prompt to start the new session with:**
> "Read `CLAUDE.md`, then `docs/NEXT_SESSION.md`. Ask me before changing code."

---

## 1. Where things stand (2026-12-23)

| Item | State |
| --- | --- |
| Version | **0.2.16** (see `git log` / the release page for whether it is pushed) |
| Audit v1.1 | 29 findings: 27 fixed in v0.2.16, 2 deferred (see `docs/HANDOFF.md`). |
| Audit v1.0 | All 28 findings closed: 27 fixed, 1 kept as is (F-025). See `docs/audit/AUDIT_REPORT_v1.0.md`. |
| Workflow | Everything is committed straight to `main`. Pushing a version bump publishes a release once CI passes. |

---

## 2. Set up the folder on the new PC

Think of this as unpacking a toolbox: the zip has the code and its full git history, and `uv`
builds the workbench (the Python environment) from the lockfile.

### 2.1 What the PC needs first
- **Git** (on Windows, Git for Windows also gives you Git Bash, which Claude Code uses to run hooks)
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

Expect 223 tests with no failures (a few are skipped depending on the system) and every `doctor` check `true`. `git pull` fetches anything pushed after the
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

## 3. What is left to do

Around 2026-12-30, run `claude-token-saver-memory savings` and check that `compact_artifact` is used more than before v0.2.16 (1 of 92 calls).

Nothing else is required. The live hook check passed on Windows on 2026-12-13.

The other known limits are also listed in `docs/HANDOFF.md`.

New language outlines are on hold by the owner's choice.

To cut a release, follow Recipe 6 in `.claude/skills/token-saver-dev/SKILL.md`.

---

## 4. Rules and preferences to keep

- Rules that must hold: `CLAUDE.md` (exactly four MCP tools, token caps in `config.py`, hooks
  always exit 0, cross-platform paths and UTF-8, path confinement, parameterized SQL, migrations
  for schema changes, error dicts from tools).
- Tests stay offline and never touch the real `~/.claude`.
- No `.sh` or `.ps1` scripts. Helpers are Python (no extra installs).
- Owner preferences: ask clarifying questions before large changes; plain, direct sentences;
  analogies help; end-user documents in Word (.docx) unless Markdown is agreed; keep the rolling
  `CHANGELOG.txt`.
