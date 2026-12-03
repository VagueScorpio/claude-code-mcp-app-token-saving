"""Command-line interface for claude-token-saver-memory."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

from claude_token_saver_memory import __version__
from claude_token_saver_memory.config import Config, configure_utf8_stdio
from claude_token_saver_memory.db.schema import try_load_sqlite_vec
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import FastEmbedProvider, NullEmbeddingProvider
from claude_token_saver_memory.hooks.installer import install_hooks, uninstall_hooks
from claude_token_saver_memory.hooks.pre_compact import run_pre_compact_cli
from claude_token_saver_memory.hooks.session_start import run_session_start_cli
from claude_token_saver_memory.project import detect_project_context
from claude_token_saver_memory.server import run_stdio_server


def _cmd_status(cwd: str | None) -> int:
    cfg = Config.from_env()
    ctx = detect_project_context(cwd)
    db_path = cfg.memory_dir / f"{ctx.project_hash}.db"
    if not db_path.exists():
        print(
            json.dumps(
                {
                    "project_root": str(ctx.root),
                    "project_hash": ctx.project_hash,
                    "branch": ctx.branch,
                    "db_exists": False,
                    "db_path": str(db_path),
                },
                indent=2,
            )
        )
        return 0

    store = MemoryStore(db_path=db_path, embedder=NullEmbeddingProvider())
    stats = store.get_stats(project_hash=ctx.project_hash)
    stats.update(
        {
            "project_root": str(ctx.root),
            "project_hash": ctx.project_hash,
            "branch": ctx.branch,
            "db_exists": True,
        }
    )
    print(json.dumps(stats, indent=2))
    return 0


def _cmd_doctor(warmup: bool) -> int:
    cfg = Config.from_env()
    report: dict[str, Any] = {
        "version": __version__,
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "memory_dir": str(cfg.memory_dir),
        "embed_model": cfg.embed_model,
        "git_available": shutil.which("git") is not None,
        "claude_cli_available": shutil.which("claude") is not None,
    }

    # Check SQLite FTS5 & sqlite-vec
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE _fts_check USING fts5(x)")
        report["sqlite_fts5"] = True
    except sqlite3.Error as exc:
        report["sqlite_fts5"] = f"error: {exc}"
    report["sqlite_vec"] = try_load_sqlite_vec(conn)
    conn.close()

    # Check tree-sitter-python
    try:
        import tree_sitter_python as tspython
        from tree_sitter import Language, Parser

        Parser(Language(tspython.language())).parse(b"def ok(): pass\n")
        report["tree_sitter_python"] = True
    except Exception as exc:
        report["tree_sitter_python"] = f"error: {exc}"

    # Check fastembed import (and optional warmup)
    try:
        import fastembed  # noqa: F401

        report["fastembed_installed"] = True
        if warmup and not cfg.disable_embeddings:
            provider = FastEmbedProvider(model_name=cfg.embed_model)
            ok = provider.warmup()
            report["fastembed_warmup"] = ok if ok else f"failed: {provider.last_error}"
    except Exception as exc:
        report["fastembed_installed"] = f"error: {exc}"

    print(json.dumps(report, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-token-saver-memory",
        description="Cross-platform local MCP server for token-saving Claude Code working memory.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run the local stdio MCP server.")

    hook_p = sub.add_parser("hook", help="Run a Claude Code lifecycle hook.")
    hook_sub = hook_p.add_subparsers(dest="hook_name", required=True)
    hook_sub.add_parser("session-start", help="Emit <session-bootstrap> JSON on SessionStart.")
    hook_sub.add_parser("pre-compact", help="Flush transcript delta to SQLite on PreCompact.")

    inst_p = sub.add_parser(
        "install",
        help="Install SessionStart & PreCompact hooks into ~/.claude/settings.json.",
    )
    inst_p.add_argument("--settings-path", type=Path, default=None)
    inst_p.add_argument("--claude-md", action="store_true", help="Append guidance to ~/.claude/CLAUDE.md.")
    inst_p.add_argument("--claude-md-path", type=Path, default=None)
    inst_p.add_argument("--register-mcp", action="store_true", help="Run `claude mcp add -s user`.")
    inst_p.add_argument("--uninstall", action="store_true", help="Remove hooks from settings.json.")

    stat_p = sub.add_parser("status", help="Show memory DB stats & estimated token savings.")
    stat_p.add_argument("--cwd", type=str, default=None)

    doc_p = sub.add_parser("doctor", help="Verify SQLite FTS5, sqlite-vec, tree-sitter, and ONNX.")
    doc_p.add_argument("--warmup", action="store_true", help="Pre-download and warm up the ONNX model.")

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        run_stdio_server()
        return 0
    if args.command == "hook":
        if args.hook_name == "session-start":
            return run_session_start_cli()
        if args.hook_name == "pre-compact":
            return run_pre_compact_cli()
    if args.command == "install":
        if args.uninstall:
            print(json.dumps(uninstall_hooks(settings_path=args.settings_path), indent=2))
        else:
            print(
                json.dumps(
                    install_hooks(
                        settings_path=args.settings_path,
                        update_claude_md=args.claude_md,
                        claude_md_path=args.claude_md_path,
                        register_mcp=args.register_mcp,
                    ),
                    indent=2,
                )
            )
        return 0
    if args.command == "status":
        return _cmd_status(args.cwd)
    if args.command == "doctor":
        return _cmd_doctor(args.warmup)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
