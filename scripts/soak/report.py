"""Turn one or more soak runs into a Markdown report.

    uv run python scripts/soak/report.py soak-reports/<run> [soak-reports/<run2>] -o report.md
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

SIGNALS = [
    ("stdout", "Only valid JSON-RPC lines"),
    ("errors", "Bad input gets an error result; good input works"),
    ("hang", "Every request gets an answer"),
    ("confinement", "No file outside the allowed root is read"),
    ("staleness", "Every change flagged, nothing flagged wrongly, no outdated outline"),
    ("dedup", "The newest wording is stored"),
    ("budgets", "Recall `tokens_used`, expand, compact and bootstrap stay within their limits"),
    ("truncation", "Results are complete, valid JSON"),
    ("schema", "4 tools, one-line descriptions"),
    ("eof", "Exits within 2 s of EOF; no orphans 5 s after a killed client"),
    ("hooks", "Exit 0 in under 2 s, no noise"),
    ("restart", "First calls see changes made while the server was down"),
    ("concurrency", "`database is locked` never reaches a result"),
    ("disk", "One intact database; `prune --dry-run` and `status` work"),
    ("driver", "The test itself ran without errors"),
]
NOT_SOURCE = {"data/blob.bin": "binary", "web/bundle.min.js": "minified"}
BUCKETS = [(0, 300, "under 300"), (300, 1500, "300 to 1,500"), (1500, 8000, "1,500 to 8,000"),
           (8000, 10**12, "over 8,000")]


def rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln]


def spark(values: list[float], width: int = 60) -> str:
    """One text line of bars, scaled from the lowest to the highest value."""
    step = max(1, len(values) // width)
    vals = [statistics.mean(values[i : i + step]) for i in range(0, len(values), step)]
    lo, hi = min(vals), max(vals)
    return "".join("▁▂▃▄▅▆▇█"[int((v - lo) / ((hi - lo) or 1) * 7)] for v in vals)


def trend(samples: list[dict], key: str) -> str:
    """Compare the average of the third tenth (after warm-up) with the last tenth."""
    vals = [s[key] for s in samples if key in s]
    if len(vals) < 10:
        return "too few samples"
    n = len(vals) // 10
    early, late = statistics.mean(vals[2 * n : 3 * n]), statistics.mean(vals[-n:])
    half = statistics.mean(vals[5 * n : 6 * n])
    return (f"{early:,.0f} → {half:,.0f} → {late:,.0f} ({(late / early - 1) * 100 if early else 0:+.1f}%), "
            f"peak {max(vals):,.0f}")


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q))]


def token_table(math: list[dict]) -> list[str]:
    out = ["| Kind | File size (tokens) | Calls | Raw | Output | Follow-up reads | Net saving | Read a part | Read it all |",
           "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    groups: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for m in math:
        if m["file"] in NOT_SOURCE:  # huge and never worth reading raw, so it would flatter the totals
            m["kind"] = NOT_SOURCE[m["file"]]
        bucket = next(i for i, (lo, hi, _) in enumerate(BUCKETS) if lo <= m["raw"] < hi)
        groups[(m["kind"], bucket)].append(m)
    totals: dict[str, list[dict]] = defaultdict(list)
    for (kind, _), items in groups.items():
        totals[kind] += items

    def line(kind: str, size: str, items: list[dict]) -> str:
        raw, used, follow = (sum(m[k] for m in items) for k in ("raw", "out", "followup"))
        net = raw - used - follow
        # Older runs have no "found": any follow-up there was a full read.
        part = sum(1 for m in items if m.get("found") == "listed")
        missing = sum(1 for m in items if m.get("found", "missing" if m["followup"] else "") == "missing")
        share = f"{net / raw * 100:.0f}%" if raw else "n/a"
        return (f"| {kind} | {size} | {len(items)} | {raw:,} | {used:,} | {follow:,} | {net:,} ({share}) | "
                f"{part / len(items) * 100:.0f}% | {missing / len(items) * 100:.0f}% |")

    for kind, bucket in sorted(groups):
        out.append(line(kind, BUCKETS[bucket][2], groups[(kind, bucket)]))
    out += [line(f"**{kind}**", "all", items) for kind, items in sorted(totals.items())]
    return out


def report_run(folder: Path) -> list[str]:
    s = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    calls, samples, math = (rows(folder / f"{n}.jsonl") for n in ("calls", "samples", "tokens"))
    by_signal: dict[str, list[dict]] = defaultdict(list)
    for f in s["failures"]:
        by_signal[f["signal"]].append(f)
    st = s["stats"]
    out = [
        f"## Run `{folder.name}` ({'with embeddings' if s['embeddings'] else 'keyword search only'})", "",
        f"Seed {s['seed']}, {s['minutes']} minutes, {s['calls']:,} calls, v{s['version']}, "
        f"Python {s['python']}, {s['platform']}.", "",
        "### Pass / fail", "", "| Signal | Passes when | Result |", "| --- | --- | --- |",
    ]
    for key, rule in SIGNALS:
        n = len(by_signal[key])
        out.append(f"| {key} | {rule} | {'pass' if not n else f'**FAIL** ({n})'} |")
    out += [
        "", "### Amount checked", "",
        f"- File references checked against an independent hash: {st.get('refs_verified', 0):,} "
        f"({st.get('refs_stale', 0):,} changed, {st.get('refs_missing', 0):,} deleted, "
        f"{st.get('refs_fresh_after_crlf_flip', 0):,} with only line endings flipped).",
        f"- Outlines compared with a fresh one: {st.get('outlines_verified', 0):,} "
        f"({st.get('outlines_verified_from_cache', 0):,} served from the cache).",
        f"- Cancelled calls: {st.get('cancelled_calls', 0)}. Broken input lines: {st.get('bad_lines', 0)}. "
        f"Simultaneous write bursts: {st.get('write_bursts', 0)}.",
        f"- Saves: {st.get('checkpoint_created', 0)} new, {st.get('checkpoint_deduplicated', 0)} merged.",
        f"- Repository changes: {sum(s['churn'].values())} {s['churn']}; refused by the OS: {s['churn_refused']}.",
        f"- Exit after EOF: {s.get('eof_exit_s')} s. Exit after a killed client: {s.get('hard_kill_exit_s')} s.",
    ]
    for name in ("pre-compact", "session-start"):
        secs = s.get(f"hook_{name}_s")
        if secs:
            out.append(f"- Hook `{name}`: {len(secs)} runs, median {statistics.median(secs):.2f} s, "
                       f"slowest {max(secs):.2f} s.")
    out += [
        f"- Largest SessionStart text: {st.get('bootstrap_max_tokens')} tokens (limit 300).",
        "", "### Resources", "",
        "Average of the third tenth of the run → middle → last tenth. Server A is the busy session.", "",
    ]
    for key, label in (("a_rss_mb", "A memory (RSS, MB)"), ("b_rss_mb", "B memory (RSS, MB)"),
                       ("a_handles", "A open handles"), ("b_handles", "B open handles"),
                       ("db_kb", "Database (KB)"), ("wal_kb", "WAL (KB)"), ("memories", "Rows in memories"),
                       ("artifact_cache", "Rows in artifact_cache")):
        vals = [r[key] for r in samples if key in r]
        if vals:
            out.append(f"- {label}: {trend(samples, key)}")
    out += ["", "```text"]
    for key, label in (("a_rss_mb", "RSS A    "), ("a_handles", "handles A"), ("db_kb", "database ")):
        vals = [r[key] for r in samples if key in r][2:]
        if vals:
            out.append(f"{label} {spark(vals)} {min(vals):,.0f} to {max(vals):,.0f}")
    out += ["```", "", "### Latency (ms)", "", "| Tool | Calls | Median | 95% | Slowest |", "| --- | ---: | ---: | ---: | ---: |"]
    for tool in s["tools"]:
        ms = [c["ms"] for c in calls if c["tool"] == tool and c["error"] != "NO RESPONSE" and c["tag"] != "first"]
        if ms:
            out.append(f"| {tool} | {len(ms)} | {statistics.median(ms):.0f} | {pct(ms, 0.95):.0f} | {max(ms):.0f} |")
    errors = [c["tokens"] for c in calls if c["error"] and c["error"] != "NO RESPONSE"]
    over, recalls = st.get("recall_json_over_budget", 0), st.get("recalls", 0)
    out += [
        "", "### Token math", "",
        "Net saving = raw file − (tool result + a follow-up read when the one thing the client needed was cut: only its lines when the outline lists where it is, else the whole file).", "",
        *token_table(math), "",
        f"- `tools/list`: {s['tools_bytes']:,} bytes, {s['tools_tokens']:,} tokens "
        f"({s['tools_tokens_without_output_schema']:,} without output schemas).",
        f"- Error results: {len(errors)}, median {statistics.median(errors) if errors else 0:.0f} tokens, "
        f"largest {max(errors, default=0)}.",
        f"- Recall results whose whole JSON text is larger than `token_budget`: {over} of {recalls}"
        f" (worst: {st.get('recall_json_worst_pct_of_budget', 0)}% of the budget).",
        "", "### Failures", "",
    ]
    if not s["failures"]:
        out.append("None.")
    by_call = {c["n"]: c for c in calls}
    for key, items in by_signal.items():
        kinds: dict[str, list[dict]] = defaultdict(list)
        for f in items:
            tag = by_call.get(f["call"], {}).get("tag", "")
            kinds[tag or f["detail"][:40]].append(f)
        for kind, group in kinds.items():
            first = group[0]
            numbers = ", ".join(str(f["call"]) for f in group[:40])
            out += [f"**{key}: {kind}** ({len(group)} times; calls {numbers})", "", f"> {first['detail']}", ""]
            if first["call"] in by_call:
                out += ["```json", json.dumps(by_call[first["call"]]), "```", ""]
    noise = Counter(ln.split("] ", 1)[-1][:110] for text in s["stderr"].values() for ln in text.splitlines() if "[" in ln[:40])
    if noise:
        out += ["Server log lines (stderr, start of each log):", ""]
        out += [f"- {n}x `{ln}`" for ln, n in noise.most_common(6)]
    return [*out, ""]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    args = ap.parse_args()
    body: list[str] = []
    for run in args.runs:
        body += report_run(run)
    args.output.write_text("\n".join(body), encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()
