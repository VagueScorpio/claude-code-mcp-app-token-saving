"""Tests for the Tree-sitter TypeScript/JavaScript skeletonizer."""

from __future__ import annotations

from pathlib import Path

from claude_token_saver_memory.compaction.ast_typescript import (
    skeletonize_tsx,
    skeletonize_typescript,
)
from claude_token_saver_memory.compaction.router import compact_artifact_content
from claude_token_saver_memory.db.store import MemoryStore
from claude_token_saver_memory.embeddings.provider import NullEmbeddingProvider

SAMPLE_TS = """import { Injectable } from "@angular/core";

/** Computes order totals.
 * Second line of detail. */
export class OrderService<T> extends Base implements Svc {
  @Input() label: string = "orders";
  private static count = 0;
  constructor(private http: Http) { super(); }

  /** Returns the total in cents. */
  async total(items: Item[], discount = 0): Promise<number> {
    let sum = 0;
    for (const it of items) { sum += it.price * it.qty; }
    return Math.round(sum * (1 - discount));
  }
  abstract audit(): void;
  onClick = (e: MouseEvent) => {
    console.log("SECRET_BODY_MARKER", e);
  };
}

export interface Item { price: number; qty: number }
export type Id = string | number;
export enum Status { Open, Closed }
export const helper = async (x: number): Promise<number> => {
  const y = x * 2;
  return y;
};
const config = {
  retries: 3,
  timeoutMs: 1000,
};
export function plain(a: number): number {
  return a + 1;
}
namespace Util { export function inner() { return 42; } }
export { plain as alias };
"""

SAMPLE_JSX = """import React, { useState } from "react";
export default function Counter({ start }) {
  const [n, setN] = useState(start);
  return <button onClick={() => setN(n + 1)}>{n}</button>;
}
module.exports = { Counter };
"""


def test_typescript_skeleton_keeps_signatures_and_types_and_strips_bodies() -> None:
    out = skeletonize_typescript(SAMPLE_TS)
    for kept in (
        'import { Injectable } from "@angular/core";',
        "/** Computes order totals. ... */",
        "export class OrderService<T> extends Base implements Svc {",
        '@Input() label: string = "orders"',
        "constructor(private http: Http) { ... }",
        "/** Returns the total in cents. */",
        "async total(items: Item[], discount = 0): Promise<number> { ... }",
        "abstract audit(): void",
        "onClick = (e: MouseEvent) => { ... }",
        "export interface Item { price: number; qty: number }",
        "export type Id = string | number;",
        "export enum Status { Open, Closed }",
        "export const helper = async (x: number): Promise<number> => { ... }",
        "const config = ...",
        "export function plain(a: number): number { ... }",
        "export function inner() { ... }",
        "export { plain as alias };",
    ):
        assert kept in out, kept
    for stripped in ("SECRET_BODY_MARKER", "Math.round", "return a + 1", "retries"):
        assert stripped not in out


def test_jsx_and_commonjs_parse_with_tsx_grammar() -> None:
    out = skeletonize_tsx(SAMPLE_JSX)
    assert "export default function Counter({ start }) { ... }" in out
    assert "module.exports = { Counter }" in out
    assert "<button" not in out


def test_crlf_input_matches_lf_output() -> None:
    assert skeletonize_typescript(SAMPLE_TS.replace("\n", "\r\n")) == skeletonize_typescript(SAMPLE_TS)


def test_deep_class_nesting_is_bounded() -> None:
    depth = 200
    code = "".join(f"namespace N{i} {{ " for i in range(depth)) + "function f() {}" + " }" * depth
    out = skeletonize_typescript(code)
    assert "namespace N0 {" in out
    assert "..." in out


def test_router_detects_ts_and_js_languages_and_caches(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "m.db", embedder=NullEmbeddingProvider())
    for path, lang in (("src/a.ts", "typescript"), ("src/a.tsx", "tsx"), ("src/a.mjs", "javascript")):
        first = compact_artifact_content(content=SAMPLE_TS if lang != "javascript" else SAMPLE_JSX,
                                         file_path=path, store=store)
        assert first.kind == "code"
        assert first.language == lang
        assert first.cache_hit is False
        assert first.compacted_tokens < first.original_tokens
        again = compact_artifact_content(content=SAMPLE_TS if lang != "javascript" else SAMPLE_JSX,
                                         file_path=path, store=store)
        assert again.cache_hit is True


def test_unparseable_input_falls_back_without_raising() -> None:
    assert skeletonize_typescript("") == ""
    assert isinstance(skeletonize_tsx("}}}} ((( <<< garbage"), str)


def test_if_and_try_blocks_with_declarations_are_kept() -> None:
    code = (
        'if (typeof window !== "undefined") {\n'
        "  function inner(a: number): number { return a; }\n"
        "} else {\n"
        "  doThing();\n"
        "}\n"
        "try { var polyfill = require('p'); } catch (e) { log(e); }\n"
        "if (debug) { console.log('noise'); }\n"
    )
    out = skeletonize_typescript(code)
    assert 'if (typeof window !== "undefined") {' in out
    assert "function inner(a: number): number { ... }" in out
    assert "} else {" in out
    assert "} catch (e) {" in out
    assert "noise" not in out and "return a" not in out
