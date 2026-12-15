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
    assert "stale" not in recalled["memories"][0]  # left out when no file changed
    assert "branch" not in recalled["memories"][0]  # same branch as the result

    expanded = service.memory_expand(memory_id=mem_id, cwd=str(sample_repo))
    assert "RS256" in expanded["raw_context"]
    assert expanded["files"][0]["status"] == "fresh"

    compacted = service.compact_artifact(
        file_path="src/auth.py",
        save_summary=True,
        cwd=str(sample_repo),
    )
    assert compacted["kind"] == "code"
    assert "language" not in compacted  # statistics are left out for small files
    assert "def verify_token(" in compacted["content"]
    assert "saved_memory_id" in compacted


def test_compact_artifact_blocks_path_traversal(temp_config, embedder, sample_repo: Path) -> None:
    _mcp, service = create_server(config=temp_config, embedder=embedder)
    outside = sample_repo.parent / "outside_secret.py"
    outside.write_text("SECRET = 'nope'\n", encoding="utf-8")

    blocked_rel = service.compact_artifact(file_path="../outside_secret.py", cwd=str(sample_repo))
    assert "error" in blocked_rel
    assert "outside project root" in blocked_rel["error"]

    blocked_abs = service.compact_artifact(file_path=str(outside), cwd=str(sample_repo))
    assert "error" in blocked_abs
    assert "outside project root" in blocked_abs["error"]


def test_memory_recall_honors_explicit_branch_filter(
    temp_config, embedder, sample_repo: Path
) -> None:
    _mcp, service = create_server(config=temp_config, embedder=embedder)
    ctx, store = service._context_and_store(str(sample_repo))  # noqa: SLF001

    store.checkpoint(
        project_hash=ctx.project_hash,
        branch="main",
        project_root=ctx.root,
        category="decision",
        summary="Main branch database pooling config",
    )
    store.checkpoint(
        project_hash=ctx.project_hash,
        branch="feat/isolated",
        project_root=ctx.root,
        category="decision",
        summary="Feature branch database pooling experiment",
    )

    filtered = service.memory_recall(
        query="database pooling",
        branch="feat/isolated",
        cwd=str(sample_repo),
    )
    assert filtered["branch"] == "feat/isolated"
    assert [m.get("branch", filtered["branch"]) for m in filtered["memories"]] == ["feat/isolated"]


def test_whole_recall_result_stays_within_token_budget(
    temp_config, embedder, sample_repo: Path
) -> None:
    import pydantic_core

    from claude_token_saver_memory.config import MIN_RECALL_BUDGET
    from claude_token_saver_memory.tokens import estimate_tokens

    _mcp, service = create_server(config=temp_config, embedder=embedder)
    names = [f"src/pay/part_{i}.py" for i in range(6)]
    (sample_repo / "src/pay").mkdir(parents=True, exist_ok=True)
    for name in names:
        (sample_repo / name).write_text("x = 1\n", encoding="utf-8")
    for i in range(12):
        service.memory_checkpoint(
            category="decision",
            summary=f"Payment retry rule {i}: back off {i * 7} seconds when the gateway throttles calls",
            raw_context="notes " * 40 if i % 2 else None,
            file_refs=names[: i % 7],
            cwd=str(sample_repo),
        )
    for name in names:
        (sample_repo / name).write_text("x = 2\n", encoding="utf-8")

    counts = []
    for budget in (0, MIN_RECALL_BUDGET, 150, 300, 500, 2000):
        res = service.memory_recall(
            query="payment retry gateway", token_budget=budget, cwd=str(sample_repo)
        )
        # The same text the MCP SDK sends for a dict result.
        whole = estimate_tokens(pydantic_core.to_json(res, fallback=str, indent=2).decode())
        limit = max(budget, MIN_RECALL_BUDGET)
        assert whole <= res["tokens_used"] <= limit, (budget, whole, res["tokens_used"])
        assert res["memories"], budget
        counts.append(len(res["memories"]))
    assert counts == sorted(counts) and counts[0] == 1
    assert res["truncated_by_budget"] is False and counts[-1] > 5  # 2000 holds every match


def test_small_files_cost_little_more_than_reading_them(
    temp_config, embedder, sample_repo: Path
) -> None:
    import pydantic_core

    from claude_token_saver_memory.tokens import estimate_tokens

    def sent(res: dict) -> int:
        return estimate_tokens(pydantic_core.to_json(res, fallback=str, indent=2).decode())

    _mcp, service = create_server(config=temp_config, embedder=embedder)

    def compact(name: str, text: str, **kwargs) -> dict:
        (sample_repo / name).write_text(text, encoding="utf-8")
        return service.compact_artifact(file_path=name, cwd=str(sample_repo), **kwargs)

    # An outline would not be cheaper: the whole file comes back, and says so.
    tiny = 'LIMIT = 5\n\n\ndef limit() -> int:\n    """The limit."""\n    return LIMIT\n'
    res = compact("tiny.py", tiny)
    assert res == {"kind": "code", "complete": True, "content": tiny}
    assert sent(res) <= estimate_tokens(tiny) + 45
    assert compact("empty.py", "") == {"kind": "code", "complete": True, "content": ""}

    # A small file with long bodies is still outlined, without the statistics.
    body = "".join(f"    total = total * {i} + len(name)\n" for i in range(18))
    small = f"def mix(total: int, name: str) -> int:\n{body}    return total\n"
    assert 150 < estimate_tokens(small) < 300
    res = compact("small.py", small)
    assert set(res) == {"kind", "content"}
    assert "def mix(total: int, name: str) -> int:" in res["content"] and "* 7" not in res["content"]
    assert sent(res) < estimate_tokens(small) / 2

    # Larger files keep the statistics, and max_tokens still holds for a file that is all outline.
    big = compact("big.py", small * 4)
    assert big["language"] == "python" and big["original_tokens"] > 300 and "complete" not in big
    names = "".join(f"NAME_{i} = {i}\n" for i in range(40))
    assert "complete" not in compact("names.py", names, max_tokens=50)
