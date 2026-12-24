"""The `savings` report: reads transcripts, offline, and never the real ~/.claude."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from claude_token_saver_memory.cli import main
from claude_token_saver_memory.config import TOOL_DESCRIPTIONS_TOKENS
from claude_token_saver_memory.savings import build_savings_report, default_transcripts_dir
from claude_token_saver_memory.server import create_server
from claude_token_saver_memory.tokens import estimate_tokens

PREFIX = "mcp__claude-token-saver-memory__"


def _record(session: str, cwd: str, **extra: Any) -> dict[str, Any]:
    return {"sessionId": session, "cwd": cwd, "timestamp": "2026-12-15T10:00:00.000Z", **extra}


def _call(
    call_id: str, name: str, args: dict[str, Any], result: str,
    session: str = "s1", cwd: str = "/work/app",
) -> list[dict[str, Any]]:
    use = {"type": "tool_use", "id": call_id, "name": name, "input": args}
    res = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    return [
        _record(session, cwd, type="assistant", message={"content": [use]}),
        _record(session, cwd, type="user", message={"content": [res]}),
    ]


def _outline(original: int) -> str:
    return json.dumps({"kind": "code", "original_tokens": original, "content": "def f():"})


def _write(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _tokens(args: dict[str, Any], result: str) -> int:
    return estimate_tokens(json.dumps(args)) + estimate_tokens(result)


def test_net_is_original_size_minus_every_cost(tmp_path: Path) -> None:
    compact_args, recall_args = {"file_path": "src/a.py"}, {"query": "auth"}
    note = '<session-bootstrap branch="main">\nRecent Memory:\n- x\n</session-bootstrap>'
    hook = {"type": "hook_additional_context", "content": [note]}
    _write(tmp_path / "p" / "s1.jsonl", [
        _record("s1", "/work/app", type="attachment", uuid="u1", attachment=hook),
        # The raw hook output repeats the note but is not what Claude is sent.
        _record("s1", "/work/app", type="attachment", uuid="u2",
                attachment={"type": "hook_success", "stdout": note}),
        *_call("t1", PREFIX + "compact_artifact", compact_args, _outline(9000)),
        *_call("t2", PREFIX + "memory_recall", recall_args, '{"memories": []}'),
        *_call("t3", "Bash", {"command": "ls"}, "unrelated " * 500),
    ])
    total = build_savings_report(tmp_path).total
    assert total.calls == {"compact_artifact": 1, "memory_recall": 1}
    assert total.sessions == 1
    assert total.original_tokens == 9000
    assert total.compact_tokens == _tokens(compact_args, _outline(9000))
    assert total.memory_tokens == _tokens(recall_args, '{"memories": []}')
    assert total.startup_tokens == estimate_tokens(note)
    assert total.description_tokens == TOOL_DESCRIPTIONS_TOKENS
    assert total.net_tokens == 9000 - total.cost_tokens


def test_later_reads_of_an_outlined_file_are_charged_up_to_its_size(tmp_path: Path) -> None:
    body = "value = compute(1)\n" * 40
    _write(tmp_path / "s1.jsonl", [
        *_call("r0", "Read", {"file_path": "/work/app/src/a.py"}, body),  # before: not charged
        *_call("t1", PREFIX + "compact_artifact", {"file_path": "src/a.py"}, _outline(1000)),
        *_call("r1", "Read", {"file_path": "/work/app/src/a.py"}, body),
        *_call("r2", "Read", {"file_path": "/work/app/src/other.py"}, body),
    ])
    assert build_savings_report(tmp_path).total.follow_up_tokens == estimate_tokens(body)

    more = [c for i in range(9) for c in _call(f"x{i}", "Read", {"file_path": "src/a.py"}, body)]
    _write(tmp_path / "s2.jsonl", [
        *_call("t9", PREFIX + "compact_artifact", {"file_path": "src/a.py"}, _outline(1000)), *more
    ])
    (tmp_path / "s1.jsonl").unlink()
    assert build_savings_report(tmp_path).total.follow_up_tokens == 1000


def test_shell_views_of_an_outlined_file_are_charged(tmp_path: Path) -> None:
    body = "value = compute(1)\n" * 40
    size = estimate_tokens(body)
    outline = _call("t1", PREFIX + "compact_artifact", {"file_path": "src/a.rs"}, _outline(9000))

    def charged(command: str, tool: str = "Bash") -> int:
        _write(tmp_path / "s1.jsonl", [*outline, *_call("b1", tool, {"command": command}, body)])
        return build_savings_report(tmp_path).total.follow_up_tokens

    assert charged("sed -n 1,40p src/a.rs") == size
    assert charged("cd /work/app/src && cat a.rs") == size
    assert charged('cat "/work/app/src/a.rs" | head -40') == size
    assert charged("Get-Content src/a.rs", "PowerShell") == size
    assert charged("cat src/a.rs src/b.rs") == size // 2  # files share a command's output
    assert charged("cat src/data.rs") == 0  # only the end of the name is the same
    assert charged("cargo test") == 0
    assert charged("rm src/a.rs") == 0


def test_a_file_outlined_twice_is_credited_once(tmp_path: Path) -> None:
    args = {"file_path": "src/a.py"}
    _write(tmp_path / "s1.jsonl", [
        *_call("t1", PREFIX + "compact_artifact", args, _outline(5000)),
        *_call("t2", PREFIX + "compact_artifact", {**args, "max_tokens": 2000}, _outline(5000)),
    ])
    total = build_savings_report(tmp_path).total
    assert total.original_tokens == 5000
    assert total.calls == {"compact_artifact": 2}


def test_errors_and_small_inputs(tmp_path: Path) -> None:
    small = json.dumps({"kind": "log", "content": "one short line"})
    _write(tmp_path / "s1.jsonl", [
        *_call("t1", PREFIX + "compact_artifact", {"file_path": "../x"}, '{"error": "outside"}'),
        *_call("t2", PREFIX + "compact_artifact", {"file_path": "a.log"}, small),
    ])
    assert build_savings_report(tmp_path).total.original_tokens == estimate_tokens("one short line")


def test_copied_records_of_a_forked_session_count_once(tmp_path: Path) -> None:
    call = _call("t1", PREFIX + "memory_recall", {"query": "q"}, "{}")
    _write(tmp_path / "s1.jsonl", call)
    _write(tmp_path / "s2.jsonl", [{**r, "sessionId": "s2"} for r in call])
    total = build_savings_report(tmp_path).total
    assert (total.sessions, total.calls) == (1, {"memory_recall": 1})


def test_damaged_lines_and_missing_fields_are_skipped(tmp_path: Path) -> None:
    good = _call("t1", PREFIX + "memory_expand", {"memory_id": "m"}, "{}")
    bad = [
        f'{{"message": "{PREFIX}cut off',
        f'["{PREFIX}"]',
        json.dumps({"message": {"content": [{"type": "tool_use", "name": PREFIX + "memory_recall"}]}}),
        json.dumps({"message": None, "attachment": {"content": "<session-bootstrap"}}),
    ]
    text = "\n".join([*bad, *(json.dumps(r) for r in good)])
    (tmp_path / "s1.jsonl").write_bytes(text.encode("utf-8") + b"\n\xff\xfe\n")
    assert build_savings_report(tmp_path).total.calls == {"memory_expand": 1}


def test_cli_text_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    big = _call("t1", PREFIX + "compact_artifact", {"file_path": "a.py"}, _outline(50000))
    _write(tmp_path / "a" / "s1.jsonl", big)
    _write(tmp_path / "b" / "s2.jsonl", _call(
        "t2", PREFIX + "memory_recall", {"query": "q"}, "{}", session="s2", cwd="/work/météo"))
    assert main(["savings", "--transcripts-dir", str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert "NET SAVING" in text and "/work/météo" in text and "2 sessions" in text

    assert main(["savings", "--json", "--transcripts-dir", str(tmp_path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [p["project"] for p in data["projects"]] == ["/work/app", "/work/météo"]
    assert data["total"]["net_tokens_saved"] == sum(p["net_tokens_saved"] for p in data["projects"])


def test_cli_without_transcripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["savings", "--transcripts-dir", str(tmp_path)]) == 0
    assert "No use of the tools" in capsys.readouterr().out
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "none"))
    assert default_transcripts_dir() == tmp_path / "none" / "projects"
    assert main(["savings"]) == 1
    assert capsys.readouterr().err.startswith("error: ")


def test_tool_description_size_is_current(temp_config, embedder) -> None:
    mcp, _service = create_server(config=temp_config, embedder=embedder)
    tools = anyio.run(mcp.list_tools)
    size = sum(
        estimate_tokens(json.dumps(
            {"name": t.name, "description": t.description, "parameters": t.inputSchema}
        ))
        for t in tools
    )
    assert abs(size - TOOL_DESCRIPTIONS_TOKENS) <= 0.1 * TOOL_DESCRIPTIONS_TOKENS
