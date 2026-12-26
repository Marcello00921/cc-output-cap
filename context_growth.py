#!/usr/bin/env python3
"""Measure how fast Claude Code sessions grow their context, per Claude Code version.

Reads the session transcripts Claude Code writes on your machine
(~/.claude/projects/**/*.jsonl) and prints, for each Claude Code version:

- calls: model calls counted (each message id once);
- growth/call: sum of the positive call-to-call increases in context
  (input + cache read + cache write tokens) divided by the calls;
- growth/tool: the same growth divided by the tool calls;
- read/tool: context processed by all the calls, divided by the tool calls;
- avg ctx and max ctx: context size per call, in tokens;
- Bash results: how many, median and 90th percentile size in characters,
  and the share above --big characters (default 10,000);
- tools/resp: tool calls per response, over the responses that use tools;
- cmd med: median length of the Bash command the model wrote, in characters.

The last two, like growth, describe what the model asks for; --by-model keeps
a model change from being read as a version change.

Read growth/call together with growth/tool. A model that puts three tool calls in
one response grows about three times as much per call for the same tool work,
and it re-reads its context fewer times: growth/tool stays level and read/tool
can fall. In both, calls that use no tool still count in the numerator.

--by-atis adds one row per value of "atis-latch", a row Claude Code writes to
the transcript (the server-side experiment header, see
anthropics/claude-code#75607). Only the first 6 characters are printed; "none"
means the session had no such row before the call, "empty" an empty value.
Compare atis rows inside one version and model: nothing says the values are
assigned at random over your work.

This is the method of anthropics/claude-code#118276, where one user measured
sessions growing about 3x faster per call from 2.1.351 on, mostly from larger
Bash results. Run it before and after a change (a new version, the
output_cap.py hook, a CLAUDE.md rule) and compare the rows.

Only the standard library. Nothing leaves your machine: the script reads
the files and prints numbers, never the content of a message.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

SHELL_TOOLS = {"Bash", "PowerShell"}


def default_root() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def version_key(v: str) -> tuple:
    parts = []
    for p in v.split("."):
        parts.append(int(p) if p.isdigit() else -1)
    return tuple(parts)


def result_chars(content) -> int:
    """Characters of a tool_result content: a string or a list of blocks."""
    if isinstance(content, str):
        return len(content)
    total = 0
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                total += len(block.get("text") or "")
    return total


def new_bucket() -> dict:
    return {"calls": 0, "growth": 0, "ctx": [], "shell": [], "tools": {}, "cmd": []}


def scan_file(path: Path, stats: dict, include_sidechains: bool, by_model: bool = False, by_atis: bool = False) -> None:
    """Add one transcript's calls and shell results to stats[version], or to
    stats[(version, model, atis)] when a split is asked for (None where it is not)."""
    seen_ids: set = set()
    shell_ids: dict = {}  # tool_use id -> stats key
    last_ctx = None
    atis = "none"
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for line in handle:
            if '"assistant"' not in line and '"tool_result"' not in line and '"atis-latch"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind == "atis-latch":
                atis = str(row.get("atis") or "")[:6] or "empty"
                continue
            if kind not in ("assistant", "user"):
                continue
            if row.get("isSidechain") and not include_sidechains:
                continue
            version = row.get("version") or "unknown"
            msg = row.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if kind == "assistant":
                model = msg.get("model") or "unknown"
                if model == "<synthetic>":  # written by Claude Code itself, not a model call
                    continue
                key = version
                if by_model or by_atis:
                    key = (version, model if by_model else None, atis if by_atis else None)
                bucket = stats.setdefault(key, new_bucket())
                mid = msg.get("id")
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        tool_id = block.get("id")
                        if mid:
                            bucket["tools"].setdefault(mid, set()).add(tool_id)
                        if block.get("name") in SHELL_TOOLS and tool_id not in shell_ids:
                            shell_ids[tool_id] = key
                            command = (block.get("input") or {}).get("command")
                            if isinstance(command, str):
                                bucket["cmd"].append(len(command))
                usage = msg.get("usage")
                if not isinstance(usage, dict) or not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                ctx = sum(
                    int(usage.get(k) or 0)
                    for k in (
                        "input_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                )
                if not ctx:  # a zero row would make the next call count its whole context as growth
                    continue
                bucket["calls"] += 1
                bucket["ctx"].append(ctx)
                if last_ctx is not None and ctx > last_ctx:
                    bucket["growth"] += ctx - last_ctx
                last_ctx = ctx
            elif isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_result"
                        and block.get("tool_use_id") in shell_ids
                    ):
                        key = shell_ids[block.get("tool_use_id")]
                        bucket = stats.setdefault(key, new_bucket())
                        bucket["shell"].append(result_chars(block.get("content")))


def collect(paths, days, include_sidechains: bool, by_model: bool = False, by_atis: bool = False) -> dict:
    cutoff = time.time() - days * 86400 if days else 0
    stats: dict = {}
    for root in paths:
        root = Path(root)
        files = [root] if root.is_file() else sorted(root.rglob("*.jsonl"))
        for f in files:
            try:
                if cutoff and f.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            scan_file(f, stats, include_sidechains, by_model, by_atis)
    return stats


def summarize(stats: dict, big: int) -> list:
    rows = []
    def order(key):
        version, model, atis = key if isinstance(key, tuple) else (key, None, None)
        return version_key(version), model or "", atis or ""

    for key in sorted(stats, key=order):
        b = stats[key]
        version, model, atis = key if isinstance(key, tuple) else (key, None, None)
        if not b["calls"] and not b["shell"]:
            continue
        shell = sorted(b["shell"])
        p90 = shell[min(len(shell) - 1, int(0.9 * len(shell)))] if shell else 0
        tools = [len(ids) for ids in b.get("tools", {}).values()]
        n_tools = sum(tools)
        cmd = b.get("cmd", [])
        rows.append(
            {
                "version": version,
                **({"model": model} if model else {}),
                **({"atis": atis} if atis else {}),
                "tools_per_response": round(statistics.mean(tools), 2) if tools else 0.0,
                "command_median": round(statistics.median(cmd)) if cmd else 0,
                "calls": b["calls"],
                "growth_per_call": round(b["growth"] / b["calls"]) if b["calls"] else 0,
                "tool_calls": n_tools,
                "growth_per_tool": round(b["growth"] / n_tools) if n_tools else 0,
                "read_per_tool": round(sum(b["ctx"]) / n_tools) if n_tools else 0,
                "avg_ctx": round(statistics.mean(b["ctx"])) if b["ctx"] else 0,
                "max_ctx": max(b["ctx"]) if b["ctx"] else 0,
                "shell_results": len(shell),
                "shell_median": round(statistics.median(shell)) if shell else 0,
                "shell_p90": p90,
                "shell_big_pct": round(100 * sum(1 for n in shell if n > big) / len(shell), 1)
                if shell
                else 0.0,
            }
        )
    return rows


def render(rows: list, big: int) -> str:
    width = max([len(r.get("model", "")) for r in rows] + [0])
    model_head = f"{'model':<{width + 2}}" if width else ""
    by_atis = any("atis" in r for r in rows)
    atis_head = f"{'atis':<8}" if by_atis else ""
    head = (
        f"{'version':<12}{model_head}{atis_head}{'calls':>8}{'growth/call':>13}{'growth/tool':>13}{'read/tool':>11}{'avg ctx':>10}{'max ctx':>10}"
        f"{'Bash n':>8}{'median':>8}{'p90':>8}{'>' + format(big, ','):>9}{'tools/resp':>12}{'cmd med':>9}"
    )
    out = [head, "-" * len(head)]
    for r in rows:
        out.append(
            f"{r['version']:<12}{format(r.get('model', ''), '<' + str(width + 2)) if width else ''}{format(r.get('atis', ''), '<8') if by_atis else ''}{r['calls']:>8,}{r['growth_per_call']:>13,}{r['growth_per_tool']:>13,}{r['read_per_tool']:>11,}"
            f"{r['avg_ctx']:>10,}{r['max_ctx']:>10,}{r['shell_results']:>8,}"
            f"{r['shell_median']:>8,}{r['shell_p90']:>8,}{r['shell_big_pct']:>8}%{r['tools_per_response']:>12.2f}{r['command_median']:>9,}"
        )
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Context growth per call and Bash result size, per Claude Code version."
    )
    ap.add_argument("paths", nargs="*", help="transcript files or folders (default: ~/.claude/projects)")
    ap.add_argument("--days", type=float, default=7, help="only files changed in the last N days (0 = all; default 7)")
    ap.add_argument("--big", type=int, default=10000, help="size in characters counted as a large Bash result")
    ap.add_argument("--sidechains", action="store_true", help="include sub-agent calls (default: main thread only)")
    ap.add_argument("--by-model", action="store_true", help="one row per version and model")
    ap.add_argument("--by-atis", action="store_true", help="split rows by the atis-latch value in the transcript")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    paths = args.paths or [default_root()]
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        print(f"not found: {', '.join(map(str, missing))}", file=sys.stderr)
        return 2
    rows = summarize(collect(paths, args.days, args.sidechains, args.by_model, args.by_atis), args.big)
    if not rows:
        print("no Claude Code calls found in the selected transcripts", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=2) if args.json else render(rows, args.big))
    return 0


if __name__ == "__main__":
    sys.exit(main())
