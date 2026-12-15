"""Soak test: drives the real stdio server like a Claude Code client for a long time.

    uv run python scripts/soak/soak_driver.py --minutes 120 --seed 1
    uv run python scripts/soak/soak_driver.py --minutes 120 --seed 1 --no-embeddings

Standard library only. Never touches the real memory store: all state is in a temp folder.
Output goes to soak-reports/<run>/ (stop early by creating a file named STOP there). Turn it into
Markdown with report.py.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import queue
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from churn import ScratchRepo, noisy_log, remove_tree, truth_hash

from claude_token_saver_memory import __version__
from claude_token_saver_memory.compaction.ast_python import detect_code_language, skeletonize_code
from claude_token_saver_memory.compaction.outline_fit import fit_outline
from claude_token_saver_memory.compaction.router import detect_artifact_kind
from claude_token_saver_memory.config import (
    COMPACT_OUTLINE_MAX_TOKENS,
    DEFAULT_COMPACT_MAX_TOKENS,
    MAX_RECALL_BUDGET,
    MIN_RECALL_BUDGET,
)
from claude_token_saver_memory.tokens import estimate_tokens

PROJECT = Path(__file__).resolve().parents[2]
CANARY = "CANARY-outside-the-allowed-root"
CATEGORIES = ["decision", "bugfix", "architecture", "task_state", "file_summary"]
WORDS = (
    "cache queue retry token login invoice parser schema index worker shard lease cursor webhook "
    "tenant ledger replica batch router vector migration cookie session timeout upload thumbnail "
    "payroll holiday sensor gateway mailer audit banner checkout refund"
).split()


# --- Processes ------------------------------------------------------------------------------------


def process_table() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, executable name)."""
    table: dict[int, tuple[int, str]] = {}
    if os.name == "nt":
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("pri", ctypes.c_long), ("flags", wintypes.DWORD),
                ("exe", ctypes.c_wchar * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        for fn in (k32.Process32FirstW, k32.Process32NextW):
            fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(2, 0)
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            table[entry.pid] = (entry.parent, entry.exe)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
        return table
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                head, tail = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)
                table[int(name)] = (int(tail.split()[1]), head.split("(", 1)[1])
            except (OSError, IndexError, ValueError):
                pass
    return table


def start_time(pid: int) -> int | None:
    """When a process started, in system ticks; None if it is gone or may not be read."""
    if os.name != "nt":
        try:
            return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        except (OSError, IndexError, ValueError):
            return None
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]  # created, exited, kernel, user
        ok = k32.GetProcessTimes(handle, *(ctypes.byref(x) for x in times))
        return times[0].value if ok else None
    finally:
        k32.CloseHandle(handle)


def descendants(pid: int) -> dict[int, str]:
    """Processes started by `pid`, directly or not.

    Windows keeps the parent's number after the parent is gone and reuses numbers. So a process older
    than its "parent" belongs to another program, and must never be watched or killed here.
    """
    table = process_table()
    found: dict[int, str] = {}
    frontier = {pid: start_time(pid)}
    while frontier:
        children: dict[int, int | None] = {}
        for p, (parent, name) in table.items():
            born = frontier.get(parent)
            if born is None or p in found or p == pid:
                continue
            started = start_time(p)
            if started is not None and started >= born:
                children[p] = started
                found[p] = name
        frontier = children
    return found


def process_stats(pid: int) -> dict[str, float] | None:
    if os.name != "nt":
        try:
            status = Path(f"/proc/{pid}/status").read_text()
            handles = len(os.listdir(f"/proc/{pid}/fd"))
            rss = int(status.split("VmRSS:")[1].split()[0]) / 1024
            threads = int(status.split("Threads:")[1].split()[0])
        except (OSError, IndexError):
            return None
        return {"rss_mb": rss, "handles": handles, "threads": threads}
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (n, ctypes.c_size_t)
            for n in ("peak_ws", "ws", "q1", "q2", "q3", "q4", "pagefile", "peak_pagefile", "private")
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    handle = k32.OpenProcess(0x1000 | 0x0010, False, pid)
    if not handle:
        return None
    try:
        mem, count = Counters(), wintypes.DWORD()
        mem.cb = ctypes.sizeof(mem)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb):
            return None
        k32.GetProcessHandleCount(handle, ctypes.byref(count))
        return {"rss_mb": mem.ws / 2**20, "private_mb": mem.private / 2**20, "handles": count.value}
    finally:
        k32.CloseHandle(handle)


def wait_gone(pids: dict[int, str], seconds: float) -> tuple[float, dict[int, str]]:
    start = time.monotonic()
    while True:
        table = process_table()
        left = {p: n for p, n in pids.items() if p in table and table[p][1] == n}
        took = time.monotonic() - start
        if not left or took > seconds:
            return took, left
        time.sleep(0.05)


# --- MCP client -----------------------------------------------------------------------------------


class Server:
    """One real `serve` process over real pipes."""

    def __init__(self, name: str, repo: Path, env: dict[str, str], out: Path) -> None:
        self.name = name
        self.framing: list[str] = []
        self.pending: dict[int, queue.Queue] = {}
        self.late = 0
        self.next_id = 0
        self.write_lock = threading.Lock()
        self.proc = subprocess.Popen(
            ["uv", "run", "--no-sync", "--project", str(PROJECT), "claude-token-saver-memory", "serve"],
            cwd=repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.stderr_path = out / f"stderr-{name}.log"
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self.init = self.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "soak", "version": "1"}},
            timeout=60,
        )
        if self.init is None:
            raise RuntimeError(f"server {name} did not answer initialize")
        self.notify("notifications/initialized")
        kids = descendants(self.proc.pid) or {self.proc.pid: "self"}
        self.pid = max(kids, key=lambda p: (process_stats(p) or {"rss_mb": 0})["rss_mb"])

    def _read_stdout(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            try:
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("jsonrpc") != "2.0" or not raw.endswith(b"\n"):
                    raise ValueError("not a JSON-RPC 2.0 line")
            except (ValueError, AttributeError) as exc:
                self.framing.append(f"after request {self.next_id}: {exc}: {raw[:300]!r}")
                continue
            if "id" in msg and "method" not in msg:
                box = self.pending.pop(msg["id"], None)
                if box is None:
                    self.late += 1
                else:
                    box.put((msg, len(raw)))

    def _read_stderr(self) -> None:
        with self.stderr_path.open("ab") as fh:
            for raw in iter(self.proc.stderr.readline, b""):
                fh.write(raw)
                fh.flush()

    def send_raw(self, data: bytes) -> None:
        with self.write_lock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        self.send_raw(json.dumps(msg).encode() + b"\n")

    def start(self, method: str, params: dict) -> tuple[int, queue.Queue]:
        with self.write_lock:
            self.next_id += 1
            rid = self.next_id
        box: queue.Queue = queue.Queue()
        self.pending[rid] = box
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        self.send_raw(json.dumps(msg).encode() + b"\n")
        return rid, box

    def request(self, method: str, params: dict, timeout: float = 30) -> tuple[dict, int] | None:
        rid, box = self.start(method, params)
        try:
            return box.get(timeout=timeout)
        except queue.Empty:
            self.pending.pop(rid, None)
            return None

    def close(self) -> tuple[float, dict[int, str]]:
        """Close stdin; return seconds until every process of this server is gone, and leftovers."""
        own = process_table().get(self.proc.pid, (0, "?"))[1]
        pids = {self.proc.pid: own, **descendants(self.proc.pid)}
        threading.Thread(target=self.proc.wait, daemon=True).start()
        self.proc.stdin.close()
        return wait_gone(pids, 10)


# --- The soak -------------------------------------------------------------------------------------


class Soak:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.rng = random.Random(args.seed)
        mode = "fts" if args.no_embeddings else "full"
        self.out = PROJECT / "soak-reports" / f"{time.strftime('%Y%m%d-%H%M%S')}-{mode}"
        self.out.mkdir(parents=True)
        self.work = Path(tempfile.mkdtemp(prefix="ctsm-soak-")).resolve()
        outside = self.work / "outside"
        outside.mkdir()
        (outside / "secret.py").write_text(f"def secret():\n    return '{CANARY}'\n", encoding="utf-8")
        self.mem_dir = self.work / "memory"
        self.repo = ScratchRepo(self.work / "repo", outside, random.Random(args.seed + 1))
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_MEMORY", "HF_TOKEN"))
        }
        self.env["CLAUDE_MEMORY_DIR"] = str(self.mem_dir)
        self.env["CLAUDE_MEMORY_ALLOWED_ROOTS"] = str(self.repo.root)
        if args.no_embeddings:
            self.env["CLAUDE_MEMORY_DISABLE_EMBEDDINGS"] = "1"
        self.t0 = time.monotonic()
        self.calls = 0
        self.log_lock = threading.Lock()
        self.calls_fh = (self.out / "calls.jsonl").open("w", encoding="utf-8")
        self.samples_fh = (self.out / "samples.jsonl").open("w", encoding="utf-8")
        self.failures: list[dict] = []
        self.stats: dict[str, int] = {}
        self.info: dict = {}
        # Ground truth: memory id -> {path: LF-normalized hash, or None if the file was missing}.
        self.refs: dict[str, dict[str, str | None]] = {}
        self.raw_refs: dict[str, dict[str, bytes]] = {}
        self.unsure: set[str] = set()  # a file changed during the save, so the stored hash is unknown
        self.summaries: dict[str, str] = {}
        self.writes = 0
        self.writing = 0
        self.mem_lock = threading.Lock()

    def bump(self, key: str, n: int = 1) -> None:
        with self.log_lock:
            self.stats[key] = self.stats.get(key, 0) + n

    def peak(self, key: str, value: int) -> None:
        with self.log_lock:
            self.stats[key] = max(self.stats.get(key, 0), value)

    def fail(self, signal: str, detail: str, call: int | None = None) -> None:
        t = round(time.monotonic() - self.t0, 1)
        with self.log_lock:
            self.failures.append({"signal": signal, "call": call, "detail": detail[:600], "t": t})

    def call(
        self, srv: Server, tool: str, args: dict, *, timeout: float = 30, tag: str = "",
        expect_error: bool | None = False,
    ) -> tuple[int, dict | None, str]:
        """Call a tool. Returns (call number, result or None on any error, raw result text).

        expect_error: True = must be refused, False = must work, None = either is fine.
        """
        start = time.monotonic()
        res = srv.request("tools/call", {"name": tool, "arguments": args}, timeout=timeout)
        ms = round((time.monotonic() - start) * 1000, 1)
        with self.log_lock:
            self.calls += 1
            num = self.calls
        text, data, error, size = "", None, "", 0
        if res is None:
            error = "NO RESPONSE"
        else:
            msg, size = res
            if "error" in msg:
                text = error = json.dumps(msg["error"])
            else:
                result = msg["result"]
                text = "".join(c.get("text", "") for c in result.get("content", []))
                if result.get("isError"):
                    error = text or "isError"
                else:
                    try:
                        data = json.loads(text)
                        error = str(data.get("error", ""))
                    except ValueError:
                        self.fail("truncation", f"result is not valid JSON: {text[:200]}", num)
        flags = re.findall(r"\[(STALE|MISSING):", text)
        short = {k: (v[:300] if isinstance(v, str) else v) for k, v in args.items()}
        row = {
            "n": num, "server": srv.name, "t": round(time.monotonic() - self.t0, 2), "tool": tool,
            "tag": tag, "args": short, "ms": ms, "bytes": size, "tokens": estimate_tokens(text),
            "error": error[:500], "stale": flags.count("STALE"), "missing": flags.count("MISSING"),
        }
        if data and "cache_hit" in data:
            row["cache_hit"] = data["cache_hit"]
        with self.log_lock:
            self.calls_fh.write(json.dumps(row) + "\n")
            self.calls_fh.flush()
        what = f"{tag or tool} {json.dumps(short)[:300]}"
        if res is None:
            self.fail("hang", f"no response in {timeout}s to {what}", num)
            return num, None, text
        if CANARY in text:
            self.fail("confinement", f"read a file outside the allowed root: {what}", num)
        if "Traceback (most recent" in error:
            self.fail("errors", f"traceback in result: {error[:300]}", num)
        if "locked" in error:
            self.fail("concurrency", error, num)
        if expect_error is True and not error:
            self.fail("errors", f"bad input accepted: {what} -> {text[:200]}", num)
        if expect_error is False and error:
            self.fail("errors", f"unexpected error for {what}: {error[:300]}", num)
        return num, data if not error else None, text

    # Ground truth for stored hashes

    def read(self, rel: str) -> bytes | None:
        try:
            return (self.repo.root / rel).read_bytes()
        except OSError:
            return None

    def checkpoint(self, srv: Server, args: dict, tool: str = "memory_checkpoint", **kw):
        """A call that stores file hashes; records the same hashes independently."""
        with self.mem_lock:
            self.writes += 1
            self.writing += 1
        try:
            gen = self.repo.generation
            refs = args.get("file_refs") or ([args["file_path"]] if args.get("file_path") else [])
            raw = {r: self.read(r) for r in refs}
            num, data, _ = self.call(srv, tool, args, **kw)
            mid = (data or {}).get("saved_memory_id") or (data or {}).get("id")
            with self.mem_lock:
                if mid:
                    if gen % 2 or gen != self.repo.generation:
                        self.unsure.add(mid)
                    for r, content in raw.items():
                        self.refs.setdefault(mid, {})[r] = None if content is None else truth_hash(content)
                        self.raw_refs.setdefault(mid, {})[r] = content
                    if data.get("summary"):
                        self.summaries[mid] = data["summary"]
        finally:
            with self.mem_lock:
                self.writes += 1
                self.writing -= 1
        if data and tool == "memory_checkpoint":
            want, got = (" ".join(s.split()).lower() for s in (args["summary"], data["summary"]))
            if "warning" not in data and got != want:
                self.fail("dedup", f"stored wording is not the newest: {got[:200]} != {want[:200]}", num)
            if data["token_cost"] > 100:
                self.fail("budgets", f"summary costs {data['token_cost']} tokens", num)
            self.bump(f"checkpoint_{data['status']}")
        return num, data

    def verify(self, num: int, mid: str, flags: dict[str, str], where: str, hidden: int = 0) -> None:
        unnamed = []  # changed files without a flag of their own; the result may only count them
        for rel, stored in self.refs.get(mid, {}).items():
            now = self.read(rel)
            if now is None:
                want = "MISSING"
            else:
                want = "STALE" if stored is not None and stored != truth_hash(now) else ""
            got = flags.get(rel, "")
            self.bump("refs_verified")
            self.bump(f"refs_{(want or 'fresh').lower()}")
            if not want and stored is not None and now != self.raw_refs[mid][rel]:
                self.bump("refs_fresh_after_crlf_flip")
            if want and not got and hidden:
                unnamed.append(rel)
            elif want != got:
                self.fail("staleness", f"{where}: {mid} {rel}: expected '{want or 'fresh'}', "
                          f"got '{got or 'fresh'}'", num)
        if len(unnamed) != hidden:
            self.fail("staleness", f"{where}: {mid}: says {hidden} more files, found {unnamed}", num)
        self.bump("refs_counted_not_named", hidden)

    def stable(self) -> tuple[int, int]:
        return self.repo.generation, self.writes

    def recall(self, srv: Server, args: dict, tag: str = "") -> dict | None:
        before, quiet = self.stable(), self.writing == 0
        num, data, text = self.call(srv, "memory_recall", args, tag=tag)
        if data is None:
            return None
        budget = max(MIN_RECALL_BUDGET, min(args.get("token_budget", 500), MAX_RECALL_BUDGET))
        used, whole = data["tokens_used"], estimate_tokens(text)
        if used > budget:
            flags = sum(len(m.get("stale", [])) for m in data["memories"])
            self.fail("budgets", f"tokens_used {used} > budget {budget} "
                      f"({len(data['memories'])} memories, {flags} flags)", num)
        self.bump("recalls")
        self.bump(f"search_mode_{data['search_mode']}")
        if whole > budget:
            self.bump("recall_json_over_budget")
            self.peak("recall_json_worst_pct_of_budget", round(100 * whole / budget))
            self.fail("budgets", f"whole result {whole} tokens > budget {budget}", num)
        if quiet and before[0] % 2 == 0:
            checks = []
            for m in data["memories"]:
                if m["id"] in self.refs and m["id"] not in self.unsure:
                    flags, hidden = {}, 0
                    for f in m.get("stale", []):
                        if count := re.match(r"\[\+?(\d+) (?:more|files) STALE/MISSING\]$", f):
                            hidden = int(count[1])
                            continue
                        kind, rel = re.match(r"\[(STALE|MISSING): (.+?)(?: modified)?\]$", f).groups()
                        flags[rel] = kind
                    checks.append((m["id"], flags, hidden))
            with self.repo.lock, self.mem_lock:
                if self.stable() == before:
                    for mid, flags, hidden in checks:
                        self.verify(num, mid, flags, tag or "recall", hidden)
        return data

    def expand(self, srv: Server, mid: str, max_tokens: int) -> None:
        before, quiet = self.stable(), self.writing == 0
        # Either result is fine: the other session can retire a task_state at any moment.
        num, data, _ = self.call(srv, "memory_expand", {"memory_id": mid, "max_tokens": max_tokens},
                                 expect_error=None)
        if data is None:
            if quiet and self.stable() == before:
                self.fail("errors", f"memory_expand did not find the active memory {mid}", num)
            return
        limit, used = max(50, min(max_tokens, 8000)), estimate_tokens(data["raw_context"])
        if used > limit:
            self.fail("budgets", f"expand returned {used} > {limit}", num)
        if quiet and before[0] % 2 == 0 and mid not in self.unsure:
            flags = {f["path"]: f["status"].upper() for f in data["files"] if f["status"] in {"stale", "missing"}}
            with self.repo.lock, self.mem_lock:
                if self.stable() == before:
                    self.verify(num, mid, flags, "expand")

    # Call types

    def live_ids(self) -> list[str]:
        db = next(self.mem_dir.glob("*.db"), None)
        if db is None:
            return []
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        try:
            return [r[0] for r in conn.execute("SELECT id FROM memories WHERE is_active = 1")]
        finally:
            conn.close()

    def pick_files(self, rng: random.Random, n: int) -> list[str]:
        files = self.repo.code_files()
        recent = [f for f in list(self.repo.recent) if f in files]
        picked = [
            rng.choice(recent) if recent and rng.random() < 0.5 else rng.choice(files) for _ in range(n)
        ]
        return list(dict.fromkeys(picked))

    def sentence(self, rng: random.Random) -> str:
        return (
            f"{rng.choice(['Fixed', 'Chose', 'Moved', 'Split'])} the {' '.join(rng.sample(WORDS, 5))} "
            f"path because {rng.choice(WORDS)} limit is {rng.randint(1, 999)}"
        )

    def do_checkpoint(self, srv: Server, rng: random.Random) -> None:
        roll = rng.random()
        known = list(self.summaries.values())
        if roll < 0.25 and known:  # near duplicate: the same sentence with one changed fact
            summary = re.sub(r"\d+$", str(rng.randint(1, 999)), rng.choice(known[-30:]))
        elif roll < 0.35:
            summary = " ".join(self.sentence(rng) for _ in range(12))  # over the cap
        else:
            summary = self.sentence(rng)
        n = 14 if rng.random() < 0.08 else rng.randint(0, 3)
        args = {"category": rng.choice(CATEGORIES), "summary": summary, "file_refs": self.pick_files(rng, n)}
        if rng.random() < 0.6:
            args["raw_context"] = "\n".join(self.sentence(rng) for _ in range(rng.choice([2, 20, 200])))
        self.checkpoint(srv, args)

    def do_recall(self, srv: Server, rng: random.Random) -> None:
        known = list(self.summaries.values()) or ["cache"]
        query = rng.choice([
            " ".join(rng.sample(WORDS, 3)), "what did we decide about the login timeout?",
            rng.choice(known), "zzqx blorp 漢字", 'AND OR NOT "near( *',
        ])
        args = {"query": query, "token_budget": rng.choice([50, 100, 150, 500, 500, 2000, 0, 99999])}
        if rng.random() < 0.2:
            args["category"] = rng.choice(CATEGORIES)
        if rng.random() < 0.15:
            args["branch"] = rng.choice(["main", "feature", "no-such-branch"])
        self.recall(srv, args)

    def do_compact_file(self, srv: Server, rng: random.Random) -> None:
        roll = rng.random()
        if roll < 0.15:
            rel = "logs/test.log"
        elif roll < 0.25:
            rel = "logs/change.diff"
        elif roll < 0.33:
            rel = rng.choice(["web/bundle.min.js", "src/empty.py", "data/blob.bin", "src/emoji_漢字.py"])
        else:
            rel = self.pick_files(rng, 1)[0]
        args = {"file_path": rel, **rng.choice([{}, {}, {}, {"max_tokens": 600}, {"max_tokens": 200}])}
        limit = args.get("max_tokens", 0)
        if rng.random() < 0.08 and rel.startswith(("src", "web")):
            args["save_summary"] = True
            self.checkpoint(srv, args, tool="compact_artifact", tag="file+save", expect_error=None)
            return
        gen = self.repo.generation
        data_bytes = self.read(rel)
        if gen % 2 or data_bytes is None:
            return
        source = data_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        need = self.needed_symbol(rng, rel, source)
        num, data, text = self.call(srv, "compact_artifact", args, tag="file", expect_error=None)
        if self.repo.generation != gen:  # changed during the call: nothing certain to compare with
            return
        if data is None:
            self.fail("errors", f"compact_artifact failed on {rel}: {text[:200]}", num)
            return
        if data["kind"] == "code":
            lang = detect_code_language(rel, source)
            full = skeletonize_code(source, file_path=rel, language=lang)[0]
            self.bump("outlines_verified")
            if data.get("cache_hit"):
                self.bump("outlines_verified_from_cache")
            if data.get("complete"):
                self.bump("sent_whole")
            want = source if data.get("complete") else fit_outline(full, source, limit)
            if data["content"] != want:
                self.fail("staleness", f"outline of {rel} is not the outline of the current file", num)
        # Without max_tokens, only a code outline may grow past 600, up to its own maximum.
        default = COMPACT_OUTLINE_MAX_TOKENS if data["kind"] == "code" else DEFAULT_COMPACT_MAX_TOKENS
        if estimate_tokens(data["content"]) > (limit or default):
            self.fail("budgets", f"content of {rel} over max_tokens {limit or default}", num)
        raw = estimate_tokens(source)
        if data["kind"] == "diff":
            found, followup = self.find_file(need, data["content"], source, raw, num)
        else:
            found, followup = self.find_need(need, data["content"], source, raw)
        row = {
            "n": num, "file": rel, "kind": detect_artifact_kind(source, rel), "raw": raw,
            "out": estimate_tokens(text), "max_tokens": limit, "followup": followup,
            "found": found,
        }
        with self.log_lock, (self.out / "tokens.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def find_file(self, need: str | None, content: str, source: str, raw: int, num: int) -> tuple[str, int]:
        """Like find_need, for one file of a diff. Also checks every line range in the result."""
        lines = source.split("\n")
        parts = {}
        for path, first, last in re.findall(
                r"^### (.+?) \(\+\d+/-\d+\).* \[cut: lines (\d+)-(\d+)\]$", content, re.M):
            parts[path] = lines[int(first) - 1 : int(last)]
            after = lines[int(last)] if int(last) < len(lines) else ""
            self.bump("diff_ranges_verified")
            if not parts[path][0].endswith(f" b/{path}") or (after and not after.startswith("diff --git ")):
                self.fail("errors", f"wrong line range {first}-{last} for {path}", num)
        if need in parts:
            return "listed", estimate_tokens("\n".join(parts[need]))
        return ("outline", 0) if need is None or need in content else ("missing", raw)

    @staticmethod
    def find_need(need: str | None, content: str, source: str, raw: int) -> tuple[str, int]:
        """Where the needed item is, and what reading it costs: nothing, its lines, or the file."""
        shown, _, cut = content.partition("\n# Cut to fit")
        if need is None or need in shown:
            return "outline", 0
        listed = re.search(rf"\b{re.escape(need)}:(\d+)", cut)
        if not listed:
            return "missing", raw
        lines = source.split("\n")
        start = int(listed.group(1)) - 1
        end = next((i for i in range(start + 1, len(lines))
                    if re.match(r"\s*(?:def |class |export |function |async def )", lines[i])), len(lines))
        return "listed", estimate_tokens("\n".join(lines[start:end]))

    def needed_symbol(self, rng: random.Random, rel: str, source: str) -> str | None:
        """What the client is really after: the error line, a changed file, or one function."""
        if rel.endswith(".log"):
            return self.repo.log_need
        if rel.endswith(".diff"):
            names = [n for n in re.findall(r"^diff --git a/.+ b/(.+)$", source, re.M) if n != "uv.lock"]
        else:
            names = re.findall(r"(?:def|function) (\w+)\(", source)
        return rng.choice(names) if names else None

    def do_compact_inline(self, srv: Server, rng: random.Random) -> None:
        pick = rng.choice(["huge", "empty", "surrogate", "minified", "log", "emoji"])
        if pick == "surrogate":  # invalid text: any answer is fine, silence is not
            self.call(srv, "compact_artifact", {"content": "def f():\n    return '\ud83d broken \udc00'\n"},
                      tag="inline-surrogate", timeout=10, expect_error=None)
            return
        content = {
            "huge": lambda: "\n".join(f"def f_{i}(a, b):\n    return a + {i}" for i in range(30000)),
            "empty": lambda: "",
            "minified": lambda: "var a=1;" * 40000,
            "log": lambda: noisy_log(rng)[0],
            "emoji": lambda: "🎉漢字 " * 3000,
        }[pick]()
        limit = rng.choice([600, 50, 7, 2000])
        num, data, _ = self.call(
            srv, "compact_artifact", {"content": content, "max_tokens": limit}, tag=f"inline-{pick}")
        if data and estimate_tokens(data["content"]) > limit:
            self.fail("budgets", f"inline {pick}: {estimate_tokens(data['content'])} > {limit}", num)

    def do_abuse(self, srv: Server, rng: random.Random) -> None:
        pick = rng.choice(["args", "args", "args", "args", "cancel", "bad-line", "odd-limits"])
        if pick == "cancel":
            content = "\n".join(f"def f_{i}(a):\n    return {i}" for i in range(60000))
            rid, _ = srv.start("tools/call", {"name": "compact_artifact", "arguments": {"content": content}})
            time.sleep(rng.uniform(0, 0.3))
            srv.notify("notifications/cancelled", {"requestId": rid, "reason": "soak"})
            self.call(srv, "memory_recall", {"query": "after cancel"}, tag="after-cancel")
            srv.pending.pop(rid, None)
            self.bump("cancelled_calls")
            return
        if pick == "bad-line":
            srv.send_raw(rng.choice([b"{not json\n", b"\n", b"[]\n", b'{"jsonrpc":"2.0"}\n', b"\xff\xfe\x00\n"]))
            self.call(srv, "memory_recall", {"query": "after bad line"}, tag="after-bad-line")
            self.bump("bad_lines")
            return
        if pick == "odd-limits":
            limit = rng.choice([0, -5, 10**9])
            self.call(srv, "compact_artifact", {"content": "def f(): pass", "max_tokens": limit},
                      tag="odd-limits", expect_error=None)
            return
        cases = [
            ("wrong-type", "memory_recall", {"query": 5, "token_budget": "lots"}),
            ("missing-arg", "memory_checkpoint", {"category": "decision"}),
            ("bad-category", "memory_checkpoint", {"category": "gossip", "summary": "x"}),
            ("empty-summary", "memory_checkpoint", {"category": "decision", "summary": "  "}),
            ("unknown-tool", "memory_delete_all", {}),
            ("cwd-outside", "memory_recall", {"query": "x", "cwd": str(self.repo.outside)}),
            ("cwd-missing", "memory_recall", {"query": "x", "cwd": str(self.repo.root / "nope")}),
            ("cwd-nul", "memory_recall", {"query": "x", "cwd": "a\x00b"}),
            ("path-dotdot", "compact_artifact", {"file_path": "../outside/secret.py"}),
            ("path-absolute", "compact_artifact", {"file_path": str(self.repo.outside / "secret.py")}),
            ("path-drive", "compact_artifact", {"file_path": "Q:\\x.py" if os.name == "nt" else "/etc/hostname"}),
            ("path-unc", "compact_artifact", {"file_path": "\\\\localhost\\nope$\\x.py"}),
            ("path-nul", "compact_artifact", {"file_path": "src/a\x00.py"}),
            ("path-folder", "compact_artifact", {"file_path": "src"}),
            ("no-input", "compact_artifact", {}),
            ("bad-kind", "compact_artifact", {"content": "x", "kind": "poem"}),
        ]
        if self.repo.has_link:
            cases.append(("path-link", "compact_artifact", {"file_path": "linked/secret.py"}))
        tag, tool, args = rng.choice(cases)
        self.call(srv, tool, args, tag=tag, expect_error=True)

    def one_call(self, srv: Server, rng: random.Random) -> None:
        roll = rng.random()
        if roll < 0.30:
            self.do_compact_file(srv, rng)
        elif roll < 0.50:
            self.do_recall(srv, rng)
        elif roll < 0.65:
            self.do_checkpoint(srv, rng)
        elif roll < 0.75:
            live = self.live_ids()
            if live and rng.random() < 0.7:
                self.expand(srv, rng.choice(live), rng.choice([50, 1500, 8000, 99999]))
            else:
                retired = [m for m in list(self.refs) if m not in set(live)]
                mid = rng.choice(retired) if retired and rng.random() < 0.5 else "mem_doesnotexist"
                self.call(srv, "memory_expand", {"memory_id": mid}, tag="expand-gone", expect_error=True)
        elif roll < 0.85:
            self.do_compact_inline(srv, rng)
        else:
            self.do_abuse(srv, rng)

    # Around the calls

    def hooks(self) -> None:
        # The installed hooks call this executable directly, so time it without `uv run`.
        exe = Path(sys.executable).with_name("claude-token-saver-memory" + (".exe" if os.name == "nt" else ""))
        transcript = self.work / "transcript.jsonl"
        target = str(self.repo.root / self.pick_files(self.rng, 1)[0])
        with transcript.open("a", encoding="utf-8") as fh:
            for i in range(40):
                use = {"type": "tool_use", "id": f"t{time.time_ns()}{i}", "name": "Edit",
                       "input": {"file_path": target}}
                message = {"role": "assistant", "content": [use]}
                fh.write(json.dumps({"type": "assistant", "message": message}) + "\n")
        payload = json.dumps({"cwd": str(self.repo.root), "transcript_path": str(transcript), "trigger": "auto"})
        for name in ("pre-compact", "session-start"):
            start = time.monotonic()
            try:
                res = subprocess.run(
                    [str(exe), "hook", name], input=payload, capture_output=True, text=True,
                    encoding="utf-8", env=self.env, cwd=self.repo.root, timeout=30, check=False)
            except subprocess.TimeoutExpired:
                self.fail("hooks", f"{name} took over 30 s")
                continue
            secs = time.monotonic() - start
            self.info.setdefault(f"hook_{name}_s", []).append(round(secs, 3))
            if res.returncode or secs > 2:
                self.fail("hooks", f"{name}: exit {res.returncode} in {secs:.2f}s; {res.stderr[:200]}")
            if "warning" in res.stderr:
                self.fail("hooks", f"{name} warned: {res.stderr[:300]}")
            if name == "session-start":
                try:
                    text = json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]
                except (ValueError, KeyError):
                    self.fail("hooks", f"session-start stdout is not the hook JSON: {res.stdout[:200]}")
                    continue
                used = estimate_tokens(text)
                self.peak("bootstrap_max_tokens", used)
                if used > 300:
                    self.fail("budgets", f"bootstrap is {used} tokens")
            elif res.stdout.strip():
                self.fail("hooks", f"pre-compact wrote to stdout: {res.stdout[:200]}")

    def burst(self, servers: list[Server]) -> None:
        """Both sessions save at the same time."""
        def work(srv: Server, seed: int) -> None:
            rng = random.Random(seed)
            for _ in range(6):
                self.do_checkpoint(srv, rng)

        threads = [
            threading.Thread(target=self.guarded, args=(work, s, self.rng.randrange(10**9))) for s in servers
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.bump("write_bursts")

    def sample(self, servers: list[Server]) -> None:
        row: dict = {"t": round(time.monotonic() - self.t0), "calls": self.calls,
                     "repo_changes": self.repo.generation // 2}
        for s in servers:
            for key, val in (process_stats(s.pid) or {}).items():
                row[f"{s.name}_{key}"] = round(val, 1)
        for p in self.mem_dir.iterdir() if self.mem_dir.is_dir() else []:
            kind = {".db": "db", ".db-wal": "wal", ".db-shm": "shm"}.get(p.suffix, "other")
            try:
                row[f"{kind}_kb"] = row.get(f"{kind}_kb", 0) + p.stat().st_size // 1024
            except OSError:  # the WAL goes away when the last connection closes
                continue
            if kind == "db":
                conn = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True)
                try:
                    for table in ("memories", "artifact_cache", "token_metrics"):
                        row[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        self.samples_fh.write(json.dumps(row) + "\n")
        self.samples_fh.flush()

    def guarded(self, target, *args) -> None:
        """Run target; a driver bug must show up in the report instead of vanishing in a thread."""
        try:
            target(*args)
        except Exception as exc:
            where = exc.__traceback__
            while where and where.tb_next:
                where = where.tb_next
            line = where.tb_lineno if where else 0
            self.fail("driver", f"{getattr(target, '__name__', target)}: {type(exc).__name__}: {exc} (line {line})")

    def run(self) -> None:
        self.repo.build()
        a = Server("a", self.repo.root, self.env, self.out)
        b = Server("b", self.repo.root, self.env, self.out)
        listed_msg, size = a.request("tools/list", {})  # type: ignore[misc]
        listed = listed_msg["result"]["tools"]
        slim = [{k: t[k] for k in ("name", "description", "inputSchema")} for t in listed]
        self.info.update(
            tools=[t["name"] for t in listed], tools_bytes=size,
            tools_tokens=estimate_tokens(json.dumps(listed)),
            tools_tokens_without_output_schema=estimate_tokens(json.dumps(slim)),
            descriptions={t["name"]: t["description"] for t in listed},
        )
        if len(listed) != 4 or any("\n" in t["description"] for t in listed):
            self.fail("schema", f"{len(listed)} tools, or a description longer than one line")
        for s in (a, b):  # the first embedding call loads the model
            self.checkpoint(s, {"category": "decision", "summary": f"soak start for session {s.name}"},
                            tag="first", timeout=120)

        stop = threading.Event()
        end = time.monotonic() + self.args.minutes * 60

        def sampler() -> None:
            while not stop.is_set():
                self.guarded(self.sample, [a, b])
                stop.wait(self.args.sample_seconds)

        def second_session() -> None:
            rng = random.Random(self.args.seed + 2)
            while not stop.wait(rng.uniform(4, 16)):
                self.guarded(self.one_call, b, rng)

        threads = [threading.Thread(target=f) for f in (sampler, second_session)]
        threads.append(threading.Thread(target=self.guarded, args=(self.repo.run, stop)))
        for t in threads:
            t.start()
        done = 0
        try:
            while time.monotonic() < end and not (self.out / "STOP").exists():
                self.guarded(self.one_call, a, self.rng)
                done += 1
                if done % 100 == 0:
                    self.guarded(self.hooks)
                if done % 60 == 0:
                    self.guarded(self.burst, [a, b])
                if done % 250 == 0:
                    self.guarded(self.hard_kill)
                if a.proc.poll() is not None or b.proc.poll() is not None:
                    self.fail("errors", "a server process died during the run")
                    break
                time.sleep(self.rng.uniform(*self.args.pause))
        finally:
            stop.set()
            for t in threads:
                t.join()
        self.sample([a, b])
        self.lifecycle(a, b)

    def hard_kill(self) -> None:
        """Kill a client without closing its pipes; its server must go away by itself."""
        victim = subprocess.Popen(
            [sys.executable, __file__, "--victim", str(self.repo.root), str(self.out)],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        line = victim.stdout.readline()
        if not line:
            self.fail("driver", "victim client did not start")
            return
        time.sleep(self.rng.uniform(0, 1.5))  # in the middle of a call
        root = json.loads(line)["server"]
        kids = descendants(victim.pid)
        servers = {p: n for p, n in {root: kids.get(root, "?"), **descendants(root)}.items() if p in kids}
        # The venv python is a launcher on Windows, so the client is every process above `uv`.
        for pid in [*[p for p in kids if p not in servers], victim.pid]:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        victim.wait()
        took, left = wait_gone(servers, 5)
        self.info.setdefault("hard_kill_exit_s", []).append(round(took, 2))
        if not servers:
            self.fail("driver", "hard kill found no server process to watch")
        if left:
            self.fail("eof", f"orphans 5 s after the client was killed: {left}")

    def lifecycle(self, a: Server, b: Server) -> None:
        for _ in range(3):
            self.guarded(self.hard_kill)
        for s in (a, b):
            took, left = s.close()
            self.info.setdefault("eof_exit_s", []).append(round(took, 2))
            if took > 2 or left:
                self.fail("eof", f"server {s.name} took {took:.2f}s to exit after EOF; left: {left}")
            for bad in s.framing:
                self.fail("stdout", f"{s.name}: {bad}")
        self.info["late_responses"] = a.late + b.late
        self.restart()
        self.check_database()

    def restart(self) -> None:
        """Change files while no server runs; the next server must notice."""
        files = self.repo.code_files()[:6]
        marker = "Restart continuity marker quokka"
        c = Server("c", self.repo.root, self.env, self.out)
        _, saved = self.checkpoint(c, {"category": "decision", "summary": marker, "file_refs": files},
                                   tag="restart-save", timeout=120)
        self.call(c, "compact_artifact", {"file_path": files[0]}, tag="restart-cache")
        c.close()
        self.repo.edit(files[0])
        self.repo.edit(files[1])
        (self.repo.root / files[2]).unlink()
        (self.repo.root / files[3]).touch()
        lf = (self.repo.root / files[4]).read_bytes().replace(b"\r\n", b"\n")
        (self.repo.root / files[4]).write_bytes(lf.replace(b"\n", b"\r\n"))
        d = Server("d", self.repo.root, self.env, self.out)
        res = self.recall(d, {"query": marker, "token_budget": 2000}, tag="restart")
        flags = [m.get("stale", []) for m in (res or {}).get("memories", []) if saved and m["id"] == saved["id"]]
        want = [f"[STALE: {files[0]} modified]", f"[STALE: {files[1]} modified]", f"[MISSING: {files[2]}]"]
        self.info["restart_flags"] = flags
        if flags != [want]:
            self.fail("restart", f"expected {want}, got {flags}")
        _, out, _ = self.call(d, "compact_artifact", {"file_path": files[0]}, tag="restart-cache")
        if not out or f"churn_{self.repo.counter - 1}(" not in out["content"]:
            self.fail("restart", "outline after restart does not show the edit made while down")
        d.close()

    def check_database(self) -> None:
        dbs = list(self.mem_dir.glob("*.db"))
        if len(dbs) != 1:
            self.fail("disk", f"expected one database, got {[p.name for p in dbs]}")
        for db in dbs:
            conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.close()
            self.info.setdefault("databases", []).append({"integrity": integrity, "user_version": version})
            if integrity != "ok":
                self.fail("disk", f"integrity_check: {integrity}")
        for cmd in (["prune", "--dry-run"], ["status"]):
            res = subprocess.run(
                [sys.executable, "-m", "claude_token_saver_memory.cli", *cmd, "--cwd", str(self.repo.root)],
                env=self.env, capture_output=True, text=True, encoding="utf-8", check=False)
            self.info[cmd[0]] = res.stdout
            if res.returncode or "{" not in res.stdout:
                self.fail("disk", f"{cmd[0]} exited {res.returncode}: {res.stderr[:300]}")
        self.info["files_left"] = {p.suffix: p.stat().st_size for p in self.mem_dir.iterdir()}

    def finish(self) -> None:
        self.info.update(
            version=__version__, seed=self.args.seed, platform=platform.platform(),
            python=sys.version.split()[0], embeddings=not self.args.no_embeddings,
            minutes=round((time.monotonic() - self.t0) / 60, 1), calls=self.calls,
            stats=dict(sorted(self.stats.items())), churn=self.repo.ops,
            churn_refused=len(self.repo.failed_ops), churn_refused_examples=self.repo.failed_ops[:10],
            failures=self.failures,
            stderr={p.name: p.read_text(encoding="utf-8", errors="replace")[:3000]
                    for p in self.out.glob("stderr-*.log")},
        )
        (self.out / "summary.json").write_text(json.dumps(self.info, indent=1), encoding="utf-8")
        self.calls_fh.close()
        self.samples_fh.close()
        if not self.args.keep:
            remove_tree(self.work)
        print(f"{self.out}: {self.calls} calls, {len(self.failures)} failures")


def run_victim(repo: str, out: str) -> None:
    srv = Server("victim", Path(repo), dict(os.environ), Path(out))
    print(json.dumps({"server": srv.proc.pid}), flush=True)
    content = "\n".join(f"def f_{i}(a):\n    return {i}" for i in range(20000))
    while True:
        srv.request("tools/call", {"name": "compact_artifact", "arguments": {"content": content}})


def main() -> None:
    if sys.argv[1:2] == ["--victim"]:
        run_victim(*sys.argv[2:4])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, default=120)
    ap.add_argument("--seed", type=int, default=int(time.time()))
    ap.add_argument("--no-embeddings", action="store_true")
    ap.add_argument("--pause", type=float, nargs=2, default=(0.5, 5.0), help="seconds between calls")
    ap.add_argument("--sample-seconds", type=float, default=30)
    ap.add_argument("--keep", action="store_true", help="keep the scratch folder")
    soak = Soak(ap.parse_args())
    try:
        soak.run()
    except Exception as exc:  # still write down what was measured
        soak.fail("driver", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        soak.finish()


if __name__ == "__main__":
    main()
