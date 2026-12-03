"""End-to-end tests for the 4 FastMCP tools."""

from __future__ import annotations

from pathlib import Path

from claude_token_saver_memory.server import create_server


def test_mcp_server_registers_exactly_four_concise_tools(temp_config, embedder) -> None:
    mcp, _service = create_server(config=temp_config, embedder=embedder)
    tool_names = set(mcp._tool_manager._tools.keys())  # noqa: SLF001
    assert tool_names == {
        "memory_checkpoint",
        "memory_recall",
        "memory_expand",
        "compact_artifact",
    }


def test_four_tool_progressive_disclosure_workflow(temp_config, embedder, sample_repo: Path) -> None:
    _mcp, service = create_server(config=temp_config, embedder=embedder)

    cp = service.memory_checkpoint(
        category="architecture",
        summary="AuthService validates Bearer tokens and returns user_id",
        raw_context="Detailed design notes: tokens expire after 3600s and use RS256.",
        file_refs=["src/auth.py"],
        cwd=str(sample_repo),
    )
    assert cp["status"] == "created"
    mem_id = cp["id"]

    recalled = service.memory_recall(
        query="AuthService Bearer token",
        token_budget=400,
        cwd=str(sample_repo),
    )
    assert len(recalled["memories"]) == 1
    assert recalled["memories"][0]["id"] == mem_id
    assert recalled["memories"][0]["expandable"] is True
    assert recalled["memories"][0]["stale"] == []

    expanded = service.memory_expand(memory_id=mem_id, cwd=str(sample_repo))
    assert "RS256" in expanded["raw_context"]
    assert expanded["files"][0]["status"] == "fresh"

    compacted = service.compact_artifact(
        file_path="src/auth.py",
        save_summary=True,
        cwd=str(sample_repo),
    )
    assert compacted["kind"] == "code"
    assert compacted["language"] == "python"
    assert "def verify_token(" in compacted["content"]
    assert "saved_memory_id" in compacted
