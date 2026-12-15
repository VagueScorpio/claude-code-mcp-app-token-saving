"""PreCompact: hand-written task notes survive, and newer task lists / shell edits are read."""

from __future__ import annotations

import json
import os
import subprocess as sp
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.hooks.pre_compact import extract_transcript_delta, handle_pre_compact
from claude_token_saver_memory.hooks.session_start import handle_session_start
from claude_token_saver_memory.project import detect_project_context

NOTE = "Auth refactor half done; next: rotate refresh tokens in the login flow"


def _use(name: str, inp: dict[str, Any], uid: str = "") -> dict[str, Any]:
    return {"type": "tool_use", "id": uid or name, "name": name, "input": inp}


def _write(path: Path, *blocks: dict[str, Any], ts: datetime | None = None) -> Path:
    stamp = (ts or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    lines = []
    for block in blocks:
        role = "user" if block["type"] == "tool_result" else "assistant"
        lines.append(
            json.dumps({"timestamp": stamp, "message": {"role": role, "content": [block]}})
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _save_note(cfg, repo: Path, summary: str = NOTE, raw: str | None = "Plan: step A, step B.") -> None:
    ctx = detect_project_context(repo, memory_dir=cfg.memory_dir)
    MemoryStore(cfg.db_path_for(ctx.project_hash), embedder=NullEmbeddingProvider()).checkpoint(
        project_hash=ctx.project_hash, branch=ctx.branch, project_root=ctx.root,
        category="task_state", summary=summary, raw_context=raw,
    )


def _run(cfg, repo: Path, transcript: Path) -> tuple[dict[str, Any], str]:
    res = handle_pre_compact({"cwd": str(repo), "transcript_path": str(transcript)}, config=cfg)
    boot = handle_session_start({"cwd": str(repo)}, config=cfg)
    return res, boot["hookSpecificOutput"]["additionalContext"] if boot else ""


def _expand(cfg, repo: Path, memory_id: str) -> str:
    ctx = detect_project_context(repo, memory_dir=cfg.memory_dir)
    store = MemoryStore(cfg.db_path_for(ctx.project_hash), embedder=NullEmbeddingProvider())
    return store.expand(memory_id=memory_id, project_root=ctx.root).raw_context


def test_hand_written_note_survives_repeated_compactions(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    _save_note(temp_config, sample_repo)
    edit = _use("Edit", {"file_path": str(sample_repo / "src" / "auth.py")})
    transcript = _write(tmp_path / "t.jsonl", edit)
    for _ in range(3):  # identical runs merge, which must not hide the note either
        res, boot = _run(temp_config, sample_repo, transcript)
    assert NOTE in boot and "Edited: src/auth.py" in boot
    assert boot.count("Auth refactor") == 1
    assert "Plan: step A, step B." in _expand(temp_config, sample_repo, res["memory_id"])

    other = _use("Write", {"file_path": str(sample_repo / "new.py")})
    _, boot = _run(temp_config, sample_repo, _write(tmp_path / "t.jsonl", other))
    assert NOTE in boot and "new.py" in boot and "src/auth.py" not in boot

    # A new hand-written note takes over completely.
    _save_note(temp_config, sample_repo, "Billing export is next")
    _, boot = _run(temp_config, sample_repo, transcript)
    assert "Billing export is next" in boot and NOTE not in boot


def test_long_note_leaves_room_for_open_todos(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    long_note = "Migration note " + " ".join(f"detail{i}" for i in range(34))
    _save_note(temp_config, sample_repo, long_note, raw=None)
    todos = _use("TodoWrite", {"todos": [{"content": "Ship the parser", "status": "pending"}]})
    res, boot = _run(temp_config, sample_repo, _write(tmp_path / "t.jsonl", todos))
    assert "Migration note" in boot and "Next: Ship the parser" in boot
    assert "detail33" in _expand(temp_config, sample_repo, res["memory_id"])


def test_hook_written_state_is_replaced_not_kept(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    for name in ("one.py", "two.py"):
        edit = _use("Write", {"file_path": str(sample_repo / name)})
        _, boot = _run(temp_config, sample_repo, _write(tmp_path / "t.jsonl", edit))
    assert "two.py" in boot and "one.py" not in boot


def test_task_tools_are_read_as_todos(sample_repo: Path, tmp_path: Path) -> None:
    def result(uid: str, text: str) -> dict[str, Any]:
        return {"type": "tool_result", "tool_use_id": uid, "content": text}

    transcript = _write(
        tmp_path / "t.jsonl",
        _use("TaskCreate", {"subject": "Write parser"}, "a"),
        _use("TaskCreate", {"subject": "Add tests"}, "b"),
        _use("TaskCreate", {"subject": "Dropped idea"}, "c"),
        result("a", "Task #7 created successfully: Write parser"),
        result("b", "Task #8 created successfully: Add tests"),
        result("c", "Task #9 created successfully: Dropped idea"),
        _use("TaskUpdate", {"taskId": "7", "status": "completed"}, "d"),
        _use("TaskUpdate", {"taskId": "8", "status": "in_progress"}, "e"),
        _use("TaskUpdate", {"taskId": "9", "status": "deleted"}, "f"),
        _use("TaskUpdate", {"taskId": "99", "status": "completed"}, "g"),
    )
    assert extract_transcript_delta(transcript, sample_repo)["todos"] == [
        {"content": "Write parser", "status": "completed"},
        {"content": "Add tests", "status": "in_progress"},
    ]


def test_desktop_plan_is_read_as_todos(sample_repo: Path, tmp_path: Path) -> None:
    plan = "mcp__ccd_turn__update_plan"
    items = [{"content": c, "status": "pending"} for c in ("Read", "Fix", "Test", "Ship")]
    items[0]["status"] = "in_progress"

    def statuses(*updates: dict[str, Any]) -> list[str]:
        calls = [_use(plan, u, f"id{n}") for n, u in enumerate([{"items": items}, *updates])]
        # Claude Code can log the same call twice; it must count once.
        path = _write(tmp_path / "t.jsonl", *(c for call in calls for c in (call, call)))
        return [t["status"] for t in extract_transcript_delta(path, sample_repo)["todos"]]

    assert statuses({"advance": True}) == ["completed", "in_progress", "pending", "pending"]
    assert statuses({"done": [1, 2], "start": 4}) == [
        "completed", "completed", "pending", "in_progress",
    ]
    path = _write(
        tmp_path / "t.jsonl", _use(plan, {"items": items}), _use("mcp__ccd_turn__wrap_up", {})
    )
    assert extract_transcript_delta(path, sample_repo)["todos"][0]["status"] == "completed"
    # Malformed updates are ignored.
    assert statuses({"done": [0, 99, "x"], "start": -1})[0] == "in_progress"


def test_files_changed_through_the_shell_are_found(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    def git(*args: str) -> None:
        sp.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=sample_repo, check=True, capture_output=True,
        )

    git("init")
    (sample_repo / "old.py").write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "init")
    now = datetime.now(UTC)
    (sample_repo / "old.py").write_text("x = 2\n", encoding="utf-8")  # changed before the session
    before = (now - timedelta(days=1)).timestamp()
    os.utime(sample_repo / "old.py", (before, before))
    (sample_repo / "src" / "auth.py").write_text("y = 1\n", encoding="utf-8")
    (sample_repo / "src" / "né w.py").write_text("z = 1\n", encoding="utf-8")

    started = now - timedelta(minutes=5)
    shell = _write(tmp_path / "t.jsonl", _use("Bash", {"command": "sed -i ..."}), ts=started)
    _, boot = _run(temp_config, sample_repo, shell)
    assert "src/auth.py" in boot and "src/né w.py" in boot and "old.py" not in boot

    # No shell tool used: the working tree is not this session's work.
    talk = _write(tmp_path / "t2.jsonl", _use("Read", {"file_path": "a"}), ts=started)
    res, _ = _run(temp_config, sample_repo, talk)
    assert res["status"] == "skipped"


def test_broken_unicode_in_the_transcript_does_not_lose_the_save(
    temp_config, sample_repo: Path, tmp_path: Path
) -> None:
    todo = {"todos": [{"content": "Finish the \ud83d banner", "status": "in_progress"}]}
    transcript = _write(tmp_path / "t.jsonl", _use("TodoWrite", todo))
    _, boot = _run(temp_config, sample_repo, transcript)
    assert "Finish the \ufffd banner" in boot
