"""Scratch repository for the soak test, and the churn that changes it underneath the server."""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import subprocess
import threading
import time
from pathlib import Path


def truth_hash(data: bytes) -> str:
    """Independent copy of the documented rule: LF-normalize UTF-8 text, hash other bytes as is."""
    if b"\x00" not in data[:8192]:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def py_source(rng: random.Random, lines: int, tag: str) -> str:
    out = [f'"""Module {tag}: generated for the soak test."""', "import os", f"LIMIT_{tag} = 5"]
    n = 0
    while len(out) < lines:
        n += 1
        out.append(f'\n\nclass Service{tag}_{n}:\n    """Handles step {n}."""\n')
        for m in range(rng.randint(1, 5)):
            out.append(f"    def run_{tag}_{n}_{m}(self, value: int, name: str = 'x') -> int:")
            for k in range(rng.randint(3, 14)):
                out.append(f"        value = value * {rng.randint(2, 99)} + len(name) - {k}")
            out.append("        return value\n")
    return "\n".join("\n".join(out).split("\n")[: max(lines, 8)]) + "\n"


def ts_source(rng: random.Random, lines: int, tag: str, tsx: bool) -> str:
    out = ['import { useState } from "react";', f"export interface Props{tag} {{ id: number; }}"]
    n = 0
    while len(out) < lines:
        n += 1
        out.append(f"export function make_{tag}_{n}(a: number, b: string): number {{")
        for k in range(rng.randint(4, 16)):
            out.append(f"  a = a * {rng.randint(2, 99)} + b.length - {k};")
        out += ["  return a;", "}", ""]
        if tsx and n % 4 == 0:
            out += [
                f"export function View_{tag}_{n}(p: Props{tag}) {{",
                '  return <div className="v">{p.id}</div>;', "}", "",
            ]
    return "\n".join(out) + "\n"


def noisy_log(rng: random.Random) -> tuple[str, str]:
    """A noisy pytest-like log and the one error line a reader needs from it."""
    need = f"AssertionError: expected {rng.randint(1000, 9999)} rows, got {rng.randint(10, 99)}"
    out = ["\x1b[1m============ test session starts ============\x1b[0m"]
    out += [f"tests/test_mod_{i}.py::test_case_{i} \x1b[32mPASSED\x1b[0m [{i // 3}%]" for i in range(300)]
    trace = [
        "Traceback (most recent call last):",
        '  File "/app/.venv/lib/site-packages/lib/core.py", line 88, in call',
        "    return fn(*args)",
        '  File "/app/src/orders.py", line 42, in total',
        "    assert rows == want",
    ]
    for _ in range(12):
        out += [*trace, "AssertionError: timeout waiting for worker"]
    out += [
        *trace, need, "================= FAILURES =================",
        "FAILED tests/test_orders.py::test_total", "1 failed, 300 passed in 12.30s",
    ]
    return "\n".join(out) + "\n", need


class ScratchRepo:
    """`generation` is odd while a change is in progress, so a check can tell whether files moved."""

    def __init__(self, root: Path, outside: Path, rng: random.Random) -> None:
        self.root, self.outside, self.rng = root, outside, rng
        self.generation = 0
        self.lock = threading.Lock()
        self.counter = 0
        self.ops: dict[str, int] = {}
        self.log_need = ""
        self.recent: list[str] = []
        self.failed_ops: list[str] = []
        self.has_link = False

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", *args],
            cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
        )

    def write(self, rel: str, data: bytes) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _write_lockfile(self) -> None:
        self.write("uv.lock", "\n".join(f'hash = "{self.rng.randbytes(16).hex()}"' for _ in range(300)).encode())

    def build(self) -> None:
        rng = self.rng
        self.root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "soak")
        self.git("config", "user.email", "soak@example.invalid")
        sizes = [10, 40, 120, 300, 800, 1500, 3000]
        for i in range(36):
            text = py_source(rng, sizes[i % len(sizes)], f"p{i}")
            self.write(f"src/mod_{i}.py", (text.replace("\n", "\r\n") if i % 9 == 0 else text).encode())
        for i in range(24):
            tsx = i % 3 == 0
            text = ts_source(rng, sizes[i % len(sizes)], f"t{i}", tsx)
            self.write(f"web/view_{i}.{'tsx' if tsx else 'ts'}", text.encode())
        bundle = ";".join(f"a{i}=function(b){{return b*{i}}}" for i in range(9000))
        self.write("web/bundle.min.js", bundle.encode())
        self.write("src/emoji_漢字.py", "def grüße():\n    return '🎉 漢字 ✅'\n".encode())
        self.write("src/empty.py", b"")
        self.write("data/blob.bin", rng.randbytes(2 * 1024 * 1024))
        self.write("node_modules/junk/index.js", b"module.exports = 1;\n" * 200)
        self.write("git-backup/HEAD", b"ref: refs/heads/main\n")
        self._write_lockfile()
        self.write(".gitignore", b"node_modules/\nlinked\nlogs/\n")
        self.refresh_logs()
        self.make_link()
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "main files")
        self.git("checkout", "-q", "-b", "feature")
        for i in range(0, 36, 3):
            self.write(f"src/mod_{i}.py", py_source(rng, 90 + i * 5, f"f{i}").encode())
        self._write_lockfile()
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feature files")
        self.git("checkout", "-q", "main")
        self.write("logs/change.diff", self.git("diff", "main", "feature").stdout.encode("utf-8"))

    def make_link(self) -> None:
        """A link inside the repo that points outside it (a junction on Windows needs no admin)."""
        link = self.root / "linked"
        try:
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(self.outside), str(link))
            else:
                link.symlink_to(self.outside, target_is_directory=True)
            self.has_link = True
        except OSError:
            pass

    def refresh_logs(self) -> None:
        text, need = noisy_log(self.rng)
        self.write("logs/test.log", text.encode("utf-8"))
        self.log_need = need

    def code_files(self) -> list[str]:
        found = []
        for folder in ("src", "web"):
            for p in (self.root / folder).rglob("*"):
                if p.is_file() and p.suffix in {".py", ".ts", ".tsx"}:
                    found.append(p.relative_to(self.root).as_posix())
        return sorted(found)

    def edit(self, rel: str) -> None:
        path = self.root / rel
        data = path.read_bytes()
        nl = b"\r\n" if b"\r\n" in data else b"\n"
        self.counter += 1
        if rel.endswith(".py"):
            new = f"def churn_{self.counter}(x: int) -> int:\n    return x + {self.counter}\n"
        else:
            new = f"export function churn_{self.counter}(x: number): number {{\n  return x;\n}}\n"
        # The new function changes the outline; the replace changes function bodies.
        path.write_bytes(new.encode().replace(b"\n", nl) + data.replace(b"* 7 +", b"* 8 +"))

    def step(self) -> str:
        """Do one random change."""
        rng = self.rng
        op = rng.choice(
            ["edit"] * 5
            + ["rename", "delete", "recreate", "flip", "flip", "touch", "odd", "checkout", "logs"]
        )
        with self.lock:
            self.generation += 1
            try:
                files = self.code_files()
                rel = rng.choice(files)
                path = self.root / rel
                if op == "edit":
                    self.edit(rel)
                elif op == "rename":
                    self.counter += 1
                    path.rename(path.with_name(f"renamed_{self.counter}{path.suffix}"))
                elif op == "delete" and len(files) > 35:
                    path.unlink()
                elif op in {"recreate", "delete"}:
                    op = "recreate"
                    path.unlink()
                    self.counter += 1
                    tag, n = f"r{self.counter}", rng.choice([20, 200, 900])
                    text = py_source(rng, n, tag) if rel.endswith(".py") else ts_source(rng, n, tag, False)
                    path.write_bytes(text.encode())
                elif op == "flip":
                    data = path.read_bytes()
                    lf = data.replace(b"\r\n", b"\n")
                    path.write_bytes(lf if lf != data else data.replace(b"\n", b"\r\n"))
                elif op == "touch":
                    path.touch()
                elif op == "odd":
                    self.counter += 1
                    self.write(f"data/odd_{self.counter % 6}.bin", rng.choice([b"", rng.randbytes(5000)]))
                elif op == "checkout":
                    now = self.git("branch", "--show-current").stdout.strip()
                    res = self.git("checkout", "-q", "-f", "feature" if now == "main" else "main")
                    if res.returncode:
                        self.failed_ops.append(f"checkout: {res.stderr.strip()[:200]}")
                elif op == "logs":
                    self.refresh_logs()
                self.ops[op] = self.ops.get(op, 0) + 1
                self.recent = [rel, *self.recent][:12]
            except OSError as exc:  # e.g. Windows refuses because the server has the file open
                self.failed_ops.append(f"{op}: {exc}")
            finally:
                self.generation += 1
        return op

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(self.rng.uniform(2, 10)):
            self.step()


def remove_tree(path: Path) -> None:
    def on_error(func, target, _exc):  # git marks objects read-only
        os.chmod(target, 0o700)
        func(target)

    for _ in range(5):
        try:
            shutil.rmtree(path, onerror=on_error)
            return
        except OSError:
            time.sleep(1)
