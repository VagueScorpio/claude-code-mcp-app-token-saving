"""Run the real server process over stdio, the way Claude Code does.

The other tests call the tools in-process, so they can't see problems with the stdin pipe. On
Windows, v0.2.3 and v0.2.4 hung on the first tool call that loaded numpy. Replies are read on a
daemon thread with a timeout, so a hung server fails the test instead of freezing the run.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

REPLY_TIMEOUT_SECONDS = 30
BACKSLASH = chr(92)


class _StdioClient:
    """Minimal JSON-RPC client. Stdin stays open, as it does in a live session."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self._proc = proc
        self._lines: queue.Queue[str] = queue.Queue()
        self._next_id = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self._proc.stdout:
            self._lines.put(line)

    def send(self, method: str, params: dict[str, Any] | None = None, **extra: Any) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, **extra}
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        self.send(method, params, id=self._next_id)
        while True:
            try:
                reply = json.loads(self._lines.get(timeout=REPLY_TIMEOUT_SECONDS))
            except queue.Empty:
                raise AssertionError(f"server did not answer {method} {params}") from None
            if reply.get("id") == self._next_id:
                return reply["result"]

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": args})
        return json.loads(result["content"][0]["text"])


def test_tools_answer_over_real_stdio(sample_repo: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "stdio-test"], cwd=sample_repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
         "--allow-empty", "-m", "x"],
        cwd=sample_repo,
        check=True,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "claude_token_saver_memory", "serve"],
        cwd=sample_repo,
        env={
            **os.environ,
            "CLAUDE_MEMORY_DIR": str(tmp_path / "mem"),
            "CLAUDE_MEMORY_DISABLE_EMBEDDINGS": "1",
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    try:
        client = _StdioClient(proc)
        client.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        client.send("notifications/initialized")
        saved = client.call_tool(
            "memory_checkpoint", {"category": "decision", "summary": "Tokens use RS256 → ok"}
        )
        found = client.call_tool("memory_recall", {"query": "RS256"})
        outline = client.call_tool("compact_artifact", {"file_path": "src/auth.py"})
        # Half an emoji (text cut in the middle): the SDK rejects the line and never answers.
        broken = client.call_tool("compact_artifact", {"content": "cut \ud83d here, whole 🎉"})
        typed = client.call_tool("compact_artifact", {"content": f"regex {BACKSLASH}ud83d stays"})
    finally:
        proc.kill()
        proc.wait(timeout=10)

    assert saved["status"] == "created"
    assert saved["branch"] == "stdio-test"  # git ran, and did not time out on the stdin pipe
    assert found["memories"][0]["id"] == saved["id"]
    assert "→" in found["memories"][0]["summary"]  # the pipe is still read as UTF-8
    assert outline["language"] == "python"
    assert broken["content"] == "cut \ufffd here, whole 🎉"
    assert typed["content"] == f"regex {BACKSLASH}ud83d stays"


def test_only_lone_surrogate_escapes_are_replaced() -> None:
    from claude_token_saver_memory.config import replace_lone_surrogates

    cases = {
        rb'"\ud83d"': "\ufffd",
        rb'"\udc00 x"': "\ufffd x",
        rb'"\uD83D\uDE00"': "😀",
        rb'"\ud83d\ud83d\ude00"': "\ufffd😀",
        rb'"\\ud83d"': BACKSLASH + "ud83d",
        rb'"\\\ud83d"': BACKSLASH + "\ufffd",
        rb'"\u00e9 \n \ud7ff"': "é \n \ud7ff",
    }
    for raw, want in cases.items():
        assert json.loads(replace_lone_surrogates(raw)) == want


def test_safe_stdin_keeps_lines_whole_and_returns_them_as_they_arrive() -> None:
    import io

    from claude_token_saver_memory.config import open_json_lines

    long_line = "é🎉" * 50_000
    data = f'"{long_line}"\n"{BACKSLASH}ud83d"\nlast'.encode()
    assert open_json_lines(io.BytesIO(data)).read() == f'"{long_line}"\n"{BACKSLASH}ufffd"\nlast'

    read_fd, write_fd = os.pipe()
    stream = open_json_lines(os.fdopen(read_fd, "rb"))
    os.write(write_fd, b"one\n")
    assert stream.readline() == "one\n"  # the pipe is still open: must not wait for more data
    os.close(write_fd)
    assert stream.readline() == ""
