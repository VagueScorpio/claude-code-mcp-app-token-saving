"""Command-line interface for claude-token-saver-memory."""

from __future__ import annotations

import argparse
import contextlib
import json
import platform
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

from claude_token_saver_memory import __version__
from claude_token_saver_memory.config import Config, configure_utf8_stdio
from claude_token_saver_memory.db.schema import SchemaVersionError
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider
from claude_token_saver_memory.project import detect_project_context

# Heavier modules (the MCP server, tree-sitter grammars, fastembed, the installer) are imported
# inside the commands that use them, so `hook session-start` / `hook pre-compact` start fast.


def _print_json(data: dict[str, Any]) -> int:
    print(json.dumps(data, indent=2))
    return 0


def _cmd_status(cwd: str | None) -> int:
    cfg = Config.from_env()
    ctx = detect_project_context(cwd, memory_dir=cfg.memory_dir)
    db_path = cfg.db_path_for(ctx.project_hash, create_dir=False)
    base: dict[str, Any] = {
        "project_root": str(ctx.root),
        "project_hash": ctx.project_hash,
        "branch": ctx.branch,
        "db_exists": db_path.exists(),
        "db_path": str(db_path),
    }
    if not base["db_exists"]:
        return _print_json(base)
    stats = MemoryStore(db_path=db_path, embedder=NullEmbeddingProvider()).get_stats(
        project_hash=ctx.project_hash
    )
    return _print_json({**stats, **base})


def _cmd_savings(transcripts_dir: Path | None, as_json: bool) -> int:
    from claude_token_saver_memory.savings import (
        build_savings_report,
        default_transcripts_dir,
        format_savings_report,
    )

    folder = (transcripts_dir or default_transcripts_dir()).expanduser()
    if not folder.is_dir():
        raise ValueError(f"No transcripts folder at {folder}")
    report = build_savings_report(folder)
    if as_json:
        return _print_json(report.as_dict())
    print(format_savings_report(report))
    return 0


_PROJECT_DB_RE = re.compile(r"^[0-9a-f]{16}\.db$")
_PRUNE_COUNT_KEYS = ("retired_memories_deleted", "cached_artifacts_deleted", "metric_rows_folded")


def _prune_db(db_path: Path, days: int, dry_run: bool) -> dict[str, Any]:
    store = MemoryStore(db_path=db_path, embedder=NullEmbeddingProvider())
    before = db_path.stat().st_size
    result = store.prune(older_than_days=days, dry_run=dry_run)
    return {**result, "db_bytes_before": before, "db_bytes_after": db_path.stat().st_size}


def _cmd_prune(cwd: str | None, days: int, dry_run: bool, all_dbs: bool) -> int:
    if days < 0:
        print("error: --days must be 0 or more", file=sys.stderr)
        return 2
    cfg = Config.from_env()
    if all_dbs:
        return _cmd_prune_all(cfg, days, dry_run)
    ctx = detect_project_context(cwd, memory_dir=cfg.memory_dir)
    db_path = cfg.db_path_for(ctx.project_hash, create_dir=False)
    base: dict[str, Any] = {"project_root": str(ctx.root), "db_path": str(db_path)}
    if not db_path.exists():
        return _print_json({**base, "db_exists": False})
    return _print_json({**base, **_prune_db(db_path, days, dry_run)})


def _cmd_prune_all(cfg: Config, days: int, dry_run: bool) -> int:
    """Prune every project database in the memory directory; one failure doesn't stop the rest."""
    db_paths = (
        sorted(p for p in cfg.memory_dir.iterdir() if p.is_file() and _PROJECT_DB_RE.match(p.name))
        if cfg.memory_dir.is_dir()
        else []
    )
    results: list[dict[str, Any]] = []
    totals: dict[str, int] = dict.fromkeys((*_PRUNE_COUNT_KEYS, "bytes_freed"), 0)
    errors = 0
    for db_path in db_paths:
        try:
            res = _prune_db(db_path, days, dry_run)
        except Exception as exc:  # report and keep going (corrupt file, newer schema, locked)
            errors += 1
            results.append({"db_path": str(db_path), "error": f"{type(exc).__name__}: {exc}"})
            continue
        for key in _PRUNE_COUNT_KEYS:
            totals[key] += int(res[key])
        totals["bytes_freed"] += max(0, res["db_bytes_before"] - res["db_bytes_after"])
        results.append({"db_path": str(db_path), **res})
    _print_json(
        {
            "memory_dir": str(cfg.memory_dir),
            "dry_run": dry_run,
            "older_than_days": days,
            "databases_found": len(db_paths),
            "databases_failed": errors,
            "totals": totals,
            "databases": results,
        }
    )
    return 1 if errors else 0


def _cmd_doctor(warmup: bool) -> int:
    from claude_token_saver_memory.compaction.ast_python import skeletonize_python
    from claude_token_saver_memory.compaction.ast_typescript import skeletonize_tsx
    from claude_token_saver_memory.db.schema import try_load_sqlite_vec
    from claude_token_saver_memory.embeddings.provider import FastEmbedProvider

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

    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute("CREATE VIRTUAL TABLE _fts_check USING fts5(x)")
            report["sqlite_fts5"] = True
        except sqlite3.Error as exc:
            report["sqlite_fts5"] = f"error: {exc}"
        report["sqlite_vec"] = try_load_sqlite_vec(conn)

    try:
        skeletonize_python("def ok(): pass\n")
        report["tree_sitter_python"] = True
    except Exception as exc:
        report["tree_sitter_python"] = f"error: {exc}"

    try:
        skeletonize_tsx("export function ok(): void { return; }\n")
        report["tree_sitter_typescript"] = True
    except Exception as exc:
        report["tree_sitter_typescript"] = f"error: {exc}"

    try:
        import fastembed  # noqa: F401

        report["fastembed_installed"] = True
        if warmup and not cfg.disable_embeddings:
            provider = FastEmbedProvider(model_name=cfg.embed_model, cache_dir=cfg.models_dir)
            ok = provider.warmup()
            report["fastembed_warmup"] = ok if ok else f"failed: {provider.last_error}"
    except Exception as exc:
        report["fastembed_installed"] = f"error: {exc}"

    return _print_json(report)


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
    inst_p.add_argument(
        "--claude-md", action="store_true",
        help="Add guidance to ~/.claude/CLAUDE.md (with --uninstall: remove it).",
    )
    inst_p.add_argument("--claude-md-path", type=Path, default=None)
    inst_p.add_argument("--register-mcp", action="store_true", help="Run `claude mcp add -s user`.")
    inst_p.add_argument("--uninstall", action="store_true", help="Remove hooks from settings.json.")

    stat_p = sub.add_parser("status", help="Show memory DB stats & estimated token savings.")
    stat_p.add_argument("--cwd", type=str, default=None)

    save_p = sub.add_parser(
        "savings",
        help="Estimate tokens saved minus the tools' own cost, for every project.",
    )
    save_p.add_argument("--json", dest="as_json", action="store_true", help="Print JSON.")
    save_p.add_argument(
        "--transcripts-dir", type=Path, default=None,
        help="Claude Code transcripts (default: ~/.claude/projects).",
    )

    prune_p = sub.add_parser(
        "prune",
        help="Delete retired memories and old cache rows; fold old metrics (keeps totals).",
    )
    prune_scope = prune_p.add_mutually_exclusive_group()
    prune_scope.add_argument("--cwd", type=str, default=None, help="Repository to prune (default: current).")
    prune_scope.add_argument(
        "--all", dest="all_dbs", action="store_true",
        help="Prune every project database in the memory directory.",
    )
    prune_p.add_argument("--days", type=int, default=30, help="Only touch rows older than this.")
    prune_p.add_argument("--dry-run", action="store_true", help="Show counts; change nothing.")

    doc_p = sub.add_parser("doctor", help="Verify SQLite FTS5, sqlite-vec, tree-sitter (Python, TS/JS), and ONNX.")
    doc_p.add_argument("--warmup", action="store_true", help="Pre-download and warm up the ONNX model.")

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (ValueError, OSError, sqlite3.Error, SchemaVersionError) as exc:
        # Ordinary mistakes (bad --cwd, unreadable folder, DB from a newer release) get one
        # clear line on stderr instead of a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "serve":
        from claude_token_saver_memory.server import run_stdio_server

        run_stdio_server()
        return 0
    if args.command == "hook":
        if args.hook_name == "session-start":
            from claude_token_saver_memory.hooks.session_start import run_session_start_cli

            return run_session_start_cli()
        if args.hook_name == "pre-compact":
            from claude_token_saver_memory.hooks.pre_compact import run_pre_compact_cli

            return run_pre_compact_cli()
    if args.command == "install":
        from claude_token_saver_memory.hooks.installer import install_hooks, uninstall_hooks

        if args.uninstall:
            return _print_json(
                uninstall_hooks(
                    settings_path=args.settings_path,
                    update_claude_md=args.claude_md,
                    claude_md_path=args.claude_md_path,
                )
            )
        return _print_json(
            install_hooks(
                settings_path=args.settings_path,
                update_claude_md=args.claude_md,
                claude_md_path=args.claude_md_path,
                register_mcp=args.register_mcp,
            )
        )
    if args.command == "status":
        return _cmd_status(args.cwd)
    if args.command == "savings":
        return _cmd_savings(args.transcripts_dir, args.as_json)
    if args.command == "prune":
        return _cmd_prune(args.cwd, args.days, args.dry_run, args.all_dbs)
    if args.command == "doctor":
        return _cmd_doctor(args.warmup)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
