"""Regression tests for the findings of audit report v1.1 (test names carry the finding's ID)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_token_saver_memory import project
from claude_token_saver_memory.compaction.ast_python import skeletonize_code, skeletonize_generic
from claude_token_saver_memory.compaction.diff_compactor import compact_git_diff
from claude_token_saver_memory.compaction.log_folder import fold_log_output, strip_ansi
from claude_token_saver_memory.compaction.outline_fit import _def_name, fit_outline
from claude_token_saver_memory.compaction.router import (
    compact_artifact_content,
    detect_artifact_kind,
)
from claude_token_saver_memory.config import Config
from claude_token_saver_memory.db.store import MemoryStore, build_fts_query
from claude_token_saver_memory.embeddings.provider import FastEmbedProvider, NullEmbeddingProvider
from claude_token_saver_memory.files import (
    build_file_refs,
    check_file_refs_staleness,
    format_staleness_flags,
)
from claude_token_saver_memory.hooks import installer
from claude_token_saver_memory.hooks.pre_compact import extract_transcript_delta
from claude_token_saver_memory.savings import build_savings_report, default_transcripts_dir
from claude_token_saver_memory.server import MemoryService
from claude_token_saver_memory.tokens import estimate_tokens


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", check=False,
    ).stdout


def _service(memory_dir: Path, *roots: Path, **options: object) -> MemoryService:
    config = Config(
        memory_dir=memory_dir, embed_model="x", disable_embeddings=True,
        allowed_roots=tuple(r.resolve() for r in roots) or None, **options,  # type: ignore[arg-type]
    )
    return MemoryService(config=config)


# --- What kind of text is it? ---


@pytest.mark.parametrize("name", ["run.ps1", "player.gd", "ci.yml", "a.swift", "README.md", "x.sh"])
def test_f001_known_file_types_are_never_logs(name: str) -> None:
    text = "function Invoke-Tests {\n  python -m pytest  # PASSED or FAILED\n}\n"
    assert detect_artifact_kind(text, name) == "code"


@pytest.mark.parametrize(
    "name", [None, "out", "run.txt", "app.log.1", "task.output", "job.stderr", "old.log.bak"]
)
def test_f001_logs_are_still_found_by_content(name: str | None) -> None:
    assert detect_artifact_kind("tests/a.py::test_x FAILED\n1 failed\n", name) == "log"


def test_f002_documents_are_cut_not_outlined() -> None:
    text = "# Guide\n" + "Some text about it.\n" * 900 + "from the menu choose Save\n"
    result = compact_artifact_content(content=text, file_path="guide.md").compacted_content
    note, first = result.split("\n")[:2]
    assert note.startswith("[not source code: lines 1-") and "of 902" in note
    assert first == "# Guide" and "omitted)" not in result
    assert estimate_tokens(result) <= 600
    short = "# Guide\nfrom the menu choose Save\n"
    assert compact_artifact_content(content=short, file_path="g.md").compacted_content == short


def test_f003_syntax_errors_do_not_hide_definitions() -> None:
    py = "def ok():\n    pass\ndef broken(:\n    x = (\ndef later():\n    pass\nclass C:\n    pass\n"
    out = skeletonize_code(py, file_path="a.py")[0]
    assert "syntax error" in out and "L5: def later():" in out and "L7: class C:" in out
    ts = "export function a() { return 1; }\nfunction broken( { \nexport function later() { }\n"
    assert "L3: export function later()" in skeletonize_code(ts, file_path="a.ts")[0]
    assert "syntax error" not in skeletonize_code("def ok():\n    pass\n", file_path="a.py")[0]


# --- CLAUDE.md and settings.json ---


def test_f004_lost_end_marker_does_not_cost_user_text(tmp_path: Path) -> None:
    md = tmp_path / "CLAUDE.md"
    original = f"top\n\n{installer.CLAUDE_MD_START}\nold\n\nMY OWN RULES\n"
    md.write_text(original, encoding="utf-8")
    settings = tmp_path / "settings.json"
    for _ in range(3):
        installer.install_hooks(settings_path=settings, update_claude_md=True, claude_md_path=md)
    text = md.read_text(encoding="utf-8")
    assert "MY OWN RULES" in text
    assert text.count("call `compact_artifact`") == 1
    # Runs that change nothing leave the backup alone.
    assert (tmp_path / "CLAUDE.md.bak").read_text(encoding="utf-8") == original
    installer.uninstall_hooks(settings, update_claude_md=True, claude_md_path=md)
    assert "MY OWN RULES" in md.read_text(encoding="utf-8")


def test_f012_install_honors_claude_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    result = installer.install_hooks(update_claude_md=True)
    assert Path(result["settings_path"]) == tmp_path / "cfg" / "settings.json"
    assert Path(result["claude_md_path"]) == tmp_path / "cfg" / "CLAUDE.md"
    assert default_transcripts_dir() == tmp_path / "cfg" / "projects"


def test_f023_settings_with_bom(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_bytes(b'\xef\xbb\xbf{"model": "x"}')
    installer.install_hooks(settings_path=settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "x" and "SessionStart" in data["hooks"]


def test_f023_linked_settings_stay_linked(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("links need extra rights here")
    installer.install_hooks(settings_path=link)
    assert link.is_symlink() and "hooks" in json.loads(real.read_text(encoding="utf-8"))


# --- Git and the database ---


def test_f005_slow_git_is_an_error_not_another_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def slow(args: list[str], **kwargs: object) -> None:
        calls.append(args)
        raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr(project.subprocess, "run", slow)
    with pytest.raises(TimeoutError, match="git"):
        project.detect_project_context(tmp_path)
    assert len(calls) == 2  # tried again once
    assert "git" in _service(tmp_path / "m").memory_recall("x", cwd=str(tmp_path))["error"]


def test_f005_missing_git_still_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(project.subprocess, "run", missing)
    assert project.detect_project_context(tmp_path).branch == "default"


def test_f006_branch_is_known_before_the_first_commit(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "trunk")
    assert project.detect_project_context(tmp_path).branch == "trunk"
    (tmp_path / "a").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "x")
    assert project.detect_project_context(tmp_path).branch == "trunk"
    _git(tmp_path, "checkout", "-q", "--detach")
    assert project.detect_project_context(tmp_path).branch.startswith("detached-")


def test_f007_busy_database_still_gives_answers(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "m.py").write_text("def f():\n    x = 1\n    return x\n" * 300, encoding="utf-8")
    service = _service(tmp_path / "m", repo, sqlite_busy_timeout_ms=50)
    cwd = str(repo)
    saved = service.memory_checkpoint("decision", "cache uses sqlite", raw_context="why", cwd=cwd)
    conn = sqlite3.connect(next((tmp_path / "m").glob("*.db")), isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert service.memory_recall("cache", cwd=cwd)["memories"]
        assert service.memory_expand(saved["id"], cwd=cwd)["raw_context"] == "why"
        assert service.compact_artifact(file_path="m.py", cwd=cwd)["kind"] == "code"
        assert "error" not in service.compact_artifact(content="ERROR: x\n" * 300, kind="log", cwd=cwd)
        assert "locked" in service.memory_checkpoint("decision", "a real save", cwd=cwd)["error"]
    finally:
        conn.execute("ROLLBACK")
        conn.close()


# --- Logs ---


def test_f008_terminal_links_do_not_swallow_text() -> None:
    text = "\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\\nERROR: boom\n\x1b]0;title\x07tail"
    assert strip_ansi(text) == "link\nERROR: boom\ntail"
    start = time.perf_counter()
    strip_ansi("\x1b]" * 80_000)
    assert time.perf_counter() - start < 2


def test_f009_long_log_without_errors_keeps_its_end() -> None:
    log = "\n".join(f"step {i} copying file number {i}" for i in range(900)) + "\nDeployed to final"
    out = fold_log_output(log)
    assert out.startswith("step 0") and out.endswith("Deployed to final")
    assert "log cut to fit" in out and estimate_tokens(out) <= 600


def test_f015_totals_are_not_passing_tests() -> None:
    out = fold_log_output("a PASSED\nTotal: 2 FAILED, 5 PASSED\nAssertionError: x\n")
    assert "2 FAILED, 5 PASSED" in out and "[folded 1 passing test lines]" in out


# --- Diffs ---

PLAIN = (
    "--- a/one.sql\t2026-01-01\n+++ b/one.sql\t2026-01-02\n@@ -1,2 +1,2 @@\n--- old note\n-x\n"
    "+++ new note\n+y\n--- /dev/null\n+++ b/two.py\n@@ -0,0 +1 @@\n+d\n"
)


def test_f010_plain_diff_names_every_file() -> None:
    out = compact_git_diff(PLAIN)
    assert "### one.sql (+2/-2)" in out and "### two.py (+1/-0)" in out
    assert "--- old note" in out and "+++ new note" in out  # edits, not headers


def test_f010_conflict_diff_keeps_both_sides() -> None:
    diff = (
        "diff --cc f.py\nindex 1,2..0\n--- a/f.py\n+++ b/f.py\n@@@ -1,1 -1,1 +1,5 @@@\n"
        "++<<<<<<< HEAD\n +mine\n++=======\n+ other\n++>>>>>>> o\n"
    )
    out = compact_git_diff(diff)
    assert "### f.py (+5/-0)" in out and " +mine" in out and "+ other" in out
    assert detect_artifact_kind(diff) == "diff"


def test_f016_small_diff_details() -> None:
    show = (
        "commit abc1234\nAuthor: x\n\n    Fix login\n\ndiff --git a/x.sh b/x.sh\n"
        "old mode 100644\nnew mode 100755\n"
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n--- "a/caf\\303\\251.py"\n'
        '+++ "b/caf\\303\\251.py"\n@@ -1 +1 @@\n-a\n+b\n\ncommit def5678\n\n    Second\n\n'
        "diff --git a/y b/y\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n"
    )
    out = compact_git_diff(show)
    assert "Fix login" in out and "Second" in out and "### diff" not in out
    assert "### x.sh (+0/-0) [mode 100644 -> 100755]" in out
    assert "### café.py (+1/-1)" in out and "### y (+1/-1)" in out
    assert detect_artifact_kind(PLAIN.split("--- /dev/null\n")[0].replace("1,2", "1")) == "diff"


# --- Reading files ---


def test_f011_byte_order_marks(tmp_path: Path) -> None:
    (tmp_path / "u16.log").write_bytes("ERROR: boom\r\n".encode("utf-16"))
    (tmp_path / "b.cs").write_bytes(b"\xef\xbb\xbfpublic class First\r\n{\r\n}\r\n" + b"// pad line\n" * 400)
    service = _service(tmp_path / "m", tmp_path)
    cwd = str(tmp_path)
    assert "ERROR: boom" in service.compact_artifact(file_path="u16.log", cwd=cwd)["content"]
    assert "L1: public class First" in service.compact_artifact(file_path="b.cs", cwd=cwd)["content"]


def test_f013_model_is_kept_beside_the_memories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []
    fake = SimpleNamespace(TextEmbedding=lambda **kwargs: seen.append(kwargs) or object())
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    config = Config(memory_dir=tmp_path, embed_model="x", disable_embeddings=False)
    assert MemoryService(config=config).embedder.warmup()  # type: ignore[attr-defined]
    assert seen[-1]["cache_dir"] == str(tmp_path / "models")
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "own"))
    assert FastEmbedProvider(cache_dir=tmp_path / "models").warmup()
    assert "cache_dir" not in seen[-1]


def test_f014_other_allowed_root_and_cwd_relative_paths(tmp_path: Path) -> None:
    first, second, outside = (tmp_path / n for n in ("one", "two", "out"))
    for folder in (first, second, outside, first / "sub"):
        folder.mkdir()
        (folder / "in.py").write_text(f"def in_{folder.name}(): pass\n", encoding="utf-8")
    service = _service(tmp_path / "m", first, second)

    def read(path: str, cwd: Path) -> str:
        return str(service.compact_artifact(file_path=path, cwd=str(cwd)))

    assert "in_two" in read(str(second / "in.py"), first)
    assert "error" in read(str(outside / "in.py"), first)
    assert "error" in read("../out/in.py", first)
    _git(first, "init", "-q")
    assert "in_sub" in read("in.py", first / "sub")
    assert "in_sub" in read("sub/in.py", first / "sub")  # from the repository root, as before
    assert "error" in read("../../out/in.py", first / "sub")


def test_f017_only_newlines_end_a_line(tmp_path: Path) -> None:
    assert "L4: class B {" in skeletonize_generic("class A {\n}\n// a\x0cb\u2028c\nclass B {\n}\n")
    blocks = [
        {"type": "text", "text": "x\u2028y\x85z"},
        {"type": "tool_use", "id": "1", "name": "Edit", "input": {"file_path": str(tmp_path / "a.py")}},
    ]
    record = {"type": "assistant", "message": {"role": "assistant", "content": blocks}}
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    assert extract_transcript_delta(transcript, tmp_path)["files"] == ["a.py"]


# --- Names in cut outlines ---


def test_f018_words_are_not_definitions() -> None:
    for line in ("from enum import auto", "x = type is None", "# a class for tests", "type is None"):
        assert _def_name(line) is None, line
    for line, name in {
        "async def go():": "go", "export default class App {": "App", "enum class Color {": "Color",
        "public readonly record struct P(int X);": "P", "pub(crate) async fn run() {": "run",
        "export const enum E {": "E", "[Test] public class T": "T", "@rpc func hit():": "hit",
        "L9: function Get-Item {": "Get-Item", "data class User(": "User",
    }.items():
        assert _def_name(line) == name, line


def test_f019_cut_outline_names_go_methods() -> None:
    assert _def_name("func (r *Repo) Save(x int) error {") == "Save"
    source = "// Save9 first\n" + "\n".join(f"func (r *Repo) Save{i}(x int) error {{\n}}" for i in range(400))
    out = fit_outline(skeletonize_generic(source), source, 600)
    assert "Save399:800" in out or "+" in out.splitlines()[-1]


# --- Memory ---


def test_f020_large_file_is_not_missing(tmp_path: Path) -> None:
    with (tmp_path / "big.bin").open("wb") as fh:
        fh.truncate(51 * 1024 * 1024)
    refs = [*build_file_refs(["big.bin"], tmp_path), {"path": "gone.py", "sha256": "x"}]
    assert format_staleness_flags(check_file_refs_staleness(refs, tmp_path)) == ["[MISSING: gone.py]"]


def test_f021_search_in_other_scripts(tmp_path: Path) -> None:
    assert build_fts_query("größe café 字") == '"größe" OR "café" OR "字"'
    store = MemoryStore(db_path=tmp_path / "a.db", embedder=NullEmbeddingProvider())
    where = {"project_hash": "p", "branch": "main", "project_root": tmp_path}
    store.checkpoint(category="decision", summary="Die Größe zählt", **where)
    store.checkpoint(category="decision", summary="Login timeout is ninety", **where)
    found = store.recall(query="Größe", **where)
    assert found.search_mode == "fts5" and [i.summary for i in found.items] == ["Die Größe zählt"]


def test_f022_damaged_input(tmp_path: Path) -> None:
    (tmp_path / "deep.jsonl").write_text('{"cwd": ' + "[" * 200_000 + "\n", encoding="utf-8")
    assert build_savings_report(tmp_path).transcripts_read == 1
    assert project._normalize_remote_url("https://[bad/x.git") == "https://[bad/x"


# --- Savings and session start ---


def test_f027_resumed_session_is_charged_for_later_reads(tmp_path: Path) -> None:
    def record(session: str, *blocks: dict) -> str:
        return json.dumps({"sessionId": session, "cwd": str(tmp_path), "message": {"content": blocks}})

    target = str(tmp_path / "a.rs")
    tool = "mcp__claude-token-saver-memory__compact_artifact"
    call = {"type": "tool_use", "id": "c1", "name": tool, "input": {"file_path": target}}
    answer = {"type": "tool_result", "tool_use_id": "c1",
              "content": json.dumps({"original_tokens": 5000, "content": "outline"})}
    read = {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": target}}
    text = {"type": "tool_result", "tool_use_id": "r1", "content": "word " * 300}
    first = [record("s1", call), record("s1", answer)]
    (tmp_path / "a.jsonl").write_text("\n".join(first), encoding="utf-8")
    before = build_savings_report(tmp_path).total
    resumed = [record("s2", call), record("s2", answer), record("s2", read), record("s2", text)]
    (tmp_path / "b.jsonl").write_text("\n".join(resumed), encoding="utf-8")
    after = build_savings_report(tmp_path).total
    assert before.follow_up_tokens == 0 and after.follow_up_tokens > 200
    assert after.original_tokens == before.original_tokens and after.calls == before.calls


def test_f028_stale_files_are_named_once(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "a.db", embedder=NullEmbeddingProvider())
    where = {"project_hash": "p", "branch": "main", "project_root": tmp_path}
    for name in ("s.py", "t.py"):
        (tmp_path / name).write_text("a = 1\n", encoding="utf-8")
    store.checkpoint(category="decision", summary="use s", file_refs=["s.py"], **where)
    store.checkpoint(category="task_state", summary="finish t", file_refs=["t.py"], **where)
    for name in ("s.py", "t.py"):
        (tmp_path / name).write_text("a = 2\n", encoding="utf-8")
    text = store.get_bootstrap_context(**where).text
    assert text.count("[STALE: s.py modified]") == 1
    assert "Stale Warnings: [STALE: t.py modified]" in text


