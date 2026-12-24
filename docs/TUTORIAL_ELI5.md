# `claude-token-saver-memory` — The "Explain Like I'm 5" Step-by-Step Tutorial

Welcome! If you have ever used **Claude Code** and felt frustrated when it forgets what you did yesterday, re-reads huge files over and over, or burns through your tokens, this guide is for you.

No fancy tech jargon required. We will start at Step 0 and go all the way to the finish line on **Windows** and **Linux Mint**.

---

## First: What Is This Thing? (The Toy Box Story)

Imagine you are building a giant LEGO castle with a super-smart helper named **Claude**.

Every time Claude comes over to help, Claude has a **small backpack** (called the **context window**).
- If you dump *every single LEGO instruction book* and *every scrap of paper* into Claude's backpack, the backpack gets full super fast!
- A full backpack costs more **tokens** (think of tokens like coins you spend every time Claude reads or writes).
- Worse: when the backpack gets too full, Claude has to empty it out (`/compact`), and sometimes forgets important stuff like *"Hey, we already fixed the drawbridge yesterday!"*

**`claude-token-saver-memory` gives Claude a neat little Filing Cabinet right on your computer.**
1. Instead of carrying 1,000 pages in its backpack, Claude writes **tiny sticky notes** (summaries) and puts them in the Filing Cabinet (`~/.claude/mcp-memory/`).
2. When you start a new session, a helper automatically hands Claude **just the top sticky note** so Claude remembers where you left off.
3. If you change a file on your computer, the Filing Cabinet checks the file's "fingerprint" and puts a little **`[STALE]`** sticker on old notes so Claude doesn't trust outdated info.
4. If a code file or error log is huge, Claude runs it through a **shrinking machine** (`compact_artifact`) that keeps the important parts and throws away the boring fluff.

Everything stays **100% on your own computer**. Nothing gets uploaded to a mystery cloud.

---

## Before You Start: What You Need

You only need three free things on your computer:
1. **Claude Code** installed (the `claude` command).
2. **Git** installed (so you can download the project and track code folders).
3. **A terminal window** (a place where you type commands):
   - **On Windows:** Click the Start Menu, type **PowerShell**, and open **Windows PowerShell** (or **Windows Terminal**).
   - **On Linux Mint:** Press `Ctrl + Alt + T` on your keyboard to open the **Terminal**.

*(You do **not** need Visual Studio or C++ Build Tools on Windows!)*

---

## Step 1: Install `uv` (The Helper That Installs Python Stuff Easily)

`uv` is a tiny, fast tool that installs Python and packages cleanly so you never have to fight with broken Python setups.

- **On Windows (PowerShell):** Copy, paste, and press **Enter**:
  ```powershell
  winget install --id=astral-sh.uv -e
  ```
- **On Linux Mint (Terminal):** Copy, paste, and press **Enter**:
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

### Important!
**Close your terminal window and open a brand-new one.** That lets your computer notice the new `uv` command.

Test that `uv` works by typing:
```bash
uv --version
```
You should see something like `uv 0.x.x`. If you do—high five! Move to Step 2.

---

## Step 2: Download and Install `claude-token-saver-memory`

Now let's download the tool from GitHub and install it onto your computer so you can run it from **any** folder.

1. Pick a folder where you keep projects (for example, your home folder) and download the code:
   ```bash
   git clone https://github.com/VagueScorpio/claude-code-mcp-app-token-saving.git
   ```
2. Walk inside that new folder:
   ```bash
   cd claude-code-mcp-app-token-saving
   ```
3. Install the tool globally using `uv`:
   ```bash
   uv tool install .
   ```
   *(This downloads the needed pieces and installs the `claude-token-saver-memory` command. It may take 30–60 seconds the first time.)*

4. Check that the command is ready:
   ```bash
   claude-token-saver-memory --version
   ```
   **What you should see:**
   ```text
   claude-token-saver-memory 0.2.16
   ```
   *(Tip: If your terminal says "command not found", close and reopen your terminal, or run `uv tool update-shell` and reopen it.)*

---

## Step 3: Run the "Doctor Checkup" & Download the Offline Brain

Next, let's make sure every gear inside the machine works and download the tiny (~33 MB) offline search brain so it works even without Wi-Fi later.

Run:
```bash
claude-token-saver-memory doctor --warmup
```

**What happens:**
- It checks SQLite search (`sqlite_fts5`), vector search (`sqlite_vec`), the code shrinkers for Python (`tree_sitter_python`) and TypeScript/JavaScript (`tree_sitter_typescript`), and downloads the ~33 MB offline embedding model (`BAAI/bge-small-en-v1.5`).

**What you should see (JSON output):**
```json
{
  "version": "0.2.16",
  "sqlite_fts5": true,
  "sqlite_vec": true,
  "tree_sitter_python": true,
  "tree_sitter_typescript": true,
  "fastembed_installed": true,
  "fastembed_warmup": true
}
```
If those say `true`, everything is healthy!
*(No internet right now? Don't worry—you can still use it in keyword-only mode by setting `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1`.)*

---

## Step 4: Plug It Into Claude Code (One Command!)

Now let's connect the Filing Cabinet to Claude Code so it works **automatically**.

Run this one command:
```bash
claude-token-saver-memory install --claude-md --register-mcp
```

**What this single command does for you:**
1. **Makes a safety backup** of your Claude Code settings (`~/.claude/settings.json.bak`) before touching anything.
2. **Turns on two automatic helpers (Hooks):**
   - **`SessionStart`:** Hands Claude your top sticky notes automatically whenever you start Claude Code.
   - **`PreCompact`:** Saves your progress automatically right before Claude Code clears its backpack (`/compact`).
3. **Adds a short reminder note** to `~/.claude/CLAUDE.md` telling Claude *"Hey! Check your memory cabinet before searching the whole codebase, and save short notes when you fix bugs."*
4. **Registers the 4 MCP tools** with Claude Code (`claude mcp add -s user ...`) so Claude can use them in **every** project you open.

**Check the output:**
- Look for `"claude_md_updated": true` and `"mcp_registered": true`.
- **What if it says `"mcp_registered": false` because `claude` wasn't found?**
  No problem! Look at the `"mcp_command"` line in the output, copy that command, and run it yourself once Claude Code is installed:
  ```bash
  claude mcp add -s user claude-token-saver-memory -- claude-token-saver-memory serve
  ```

---

## Step 5: Use It! (Your First Day With Claude Code)

You don't need to start any background server manually! Claude Code starts and stops `claude-token-saver-memory serve` for you automatically.

### 5.1 Go to One of Your Coding Projects
Open your terminal and `cd` into any project folder:
```bash
cd path/to/your-project
```
Before starting Claude, check your memory cabinet for this project:
```bash
claude-token-saver-memory status
```
Because this is your first time in this project, you will see:
```json
{
  "db_exists": false,
  ...
}
```
That just means *"The drawer for this project is empty so far."*

### 5.2 Start Claude Code
Start Claude Code like you normally do:
```bash
claude
```

### 5.3 Watch the 4 Superpowers in Action
Claude now has 4 tiny tools it can call whenever helpful (and you can also ask Claude to use them directly in plain English!):

1. **Save a sticky note (`memory_checkpoint`):**
   - *You say:* `"Save a bugfix checkpoint: we fixed login crashes by stripping the Bearer prefix in src/auth.py."`
   - *What happens:* Claude saves a short sticky note (`<= 100` tokens), stores extra details in a hidden drawer (`raw_context`), and fingerprints `src/auth.py` so it knows if the file ever changes.
   - *Bonus:* If you try to save almost the same note twice, it smartly merges them instead of making clutter!

2. **Search your sticky notes (`memory_recall`):**
   - *You say:* `"Check memory for how auth tokens work before searching the codebase."`
   - *What happens:* Claude searches your local Filing Cabinet and gets back ONLY short sticky notes (staying under a strict token budget like 400–500 tokens).
   - *Stale warning:* If you edited `src/auth.py` since saving the note, Claude automatically sees **`[STALE: src/auth.py modified]`** and knows to double-check the file!

3. **Open the full details for ONE note (`memory_expand`):**
   - *You say:* `"Expand memory mem_a1b2c3d4e5f6 so we can see the full stack trace."`
   - *What happens:* Claude pulls out the full detailed notes for **just that one item**, instead of dumping every old note into the prompt.

4. **Shrink huge files, error logs, or diffs (`compact_artifact`):**
   - *You say:* `"Compact src/orders.py so you can see its structure without reading every line."`
   - *What happens:*
     - For **Python files:** Strips out function bodies and leaves imports, class names, function signatures, and short docstrings—and caches the result so next time it's instant!
     - For **noisy test logs:** Strips color codes, folds `"PASSED"` lines into `[folded 42 passing test lines]`, hides noisy library stack frames, and combines repeated errors into `(x5)`.
     - For **`git diff`:** Folds giant lockfiles (`uv.lock`, `package-lock.json`, etc.) into one line while keeping your real code changes.

---

## Step 6: What Happens Automatically Behind the Scenes?

You don't even have to remember to save everything yourself:

- **Right before `/compact` (`PreCompact` hook):**
  The tool quietly peeks at the end of your recent chat transcript, grabs which files you edited, your todo list items, recent error messages, and key decision sentences, and saves a fresh `task_state` sticky note to your project's drawer. If you (or Claude) already wrote a task note by hand, it keeps that note and adds what happened since.
- **When you open Claude Code tomorrow (`SessionStart` hook):**
  The tool instantly hands Claude a tiny `<session-bootstrap>` card (under 300 tokens) showing:
  - What task you were working on
  - Your most recent architecture/decision/bugfix notes
  - Any `[STALE]` warnings if files changed overnight

---

## Step 7: Check How Many Tokens You Saved!

Anytime you want to see your stats, open a terminal inside your project folder and run:
```bash
claude-token-saver-memory status
```
Now you'll see something like:
```json
{
  "db_exists": true,
  "active_memories": 6,
  "by_category": {
    "architecture": 2,
    "bugfix": 2,
    "decision": 1,
    "task_state": 1
  },
  "cached_artifacts": 3,
  "estimated_tokens_saved": 14820
}
```
Each project gets its own separate database file inside `~/.claude/mcp-memory/`, so your projects never mix together!

That number is the saving before costs. To see every project, with the tool's own cost taken off, run:
```bash
claude-token-saver-memory savings
```

---

## Step 8: Optional Tweaks (Only If You Want Them)

You can customize behavior using environment variables:

| Want to... | Set this |
| --- | --- |
| Run with **zero** AI embedding model (pure fast keyword search, 100% offline) | `CLAUDE_MEMORY_DISABLE_EMBEDDINGS=1` |
| Store your memory `.db` files in a custom folder | `CLAUDE_MEMORY_DIR=/path/to/folder` |
| Allow the memory tools (`cwd`) and `compact_artifact` to work across multiple sibling folders | `CLAUDE_MEMORY_ALLOWED_ROOTS=/dir1:/dir2` *(use `;` on Windows)* |
| Share one memory DB across two different checkouts of the same trusted Git remote | `CLAUDE_MEMORY_SHARE_BY_REMOTE=1` |

*(If you change an environment variable, restart Claude Code so the MCP server picks it up.)*

---

## Step 9: Quick Troubleshooting (If Something Goes Bump)

- **"I edited `settings.json` by hand and `install` gave a JSON error!"**
  Fix the typo in `~/.claude/settings.json` (your old `~/.claude/settings.json.bak` is still safe!) and re-run `claude-token-saver-memory install`.
- **"I want to wipe memory for just ONE project and start fresh."**
  1. Close Claude Code.
  2. Run `claude-token-saver-memory status` inside that project and look at `"db_path"`.
  3. Delete that `.db` file (and any matching `.db-wal` / `.db-shm` files).
- **"I want to uninstall the hooks cleanly."**
  Run:
  ```bash
  claude-token-saver-memory install --uninstall
  ```
  This removes only `claude-token-saver-memory`'s hooks (keeping all your other Claude settings safe!). If you also want to remove the MCP server, run `claude mcp remove claude-token-saver-memory`.

---

## Cheat Sheet (Tape This Next to Your Monitor!)

```bash
# 1. One-time install (from the cloned repo folder)
uv tool install .

# 2. One-time health check + download offline search brain
claude-token-saver-memory doctor --warmup

# 3. One-time connect to Claude Code
claude-token-saver-memory install --claude-md --register-mcp

# 4. Anytime: check how many tokens you saved in your current project
claude-token-saver-memory status
```

That's it—you're ready to roll! For every technical detail, see [USER_MANUAL.md](USER_MANUAL.md).
