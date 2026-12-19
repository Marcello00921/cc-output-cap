#!/usr/bin/env python3
"""Measure how fast Claude Code sessions grow their context, per Claude Code version.

Reads the session transcripts Claude Code writes on your machine
(~/.claude/projects/**/*.jsonl) and prints, for each Claude Code version:

- calls: model calls counted (each message id once);
- growth/call: sum of the positive call-to-call increases in context
  (input + cache read + cache write tokens) divided by the calls;
- avg ctx and max ctx: context size per call, in tokens;
- Bash results: how many, median and 90th percentile size in characters,
  and the share above --big characters (default 10,000).

This is the method used in anthropics/claude-code#118276 to show that
sessions grew about 3x faster per call from 2.1.351 on, driven by larger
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


def scan_file(path: Path, stats: dict, include_sidechains: bool) -> None:
    """Add one transcript's calls and shell results to stats[version]."""
    seen_ids: set = set()
    shell_ids: set = set()
    last_ctx = None
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for line in handle:
            if '"assistant"' not in line and '"tool_result"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind not in ("assistant", "user"):
                continue
            if row.get("isSidechain") and not include_sidechains:
                continue
            version = row.get("version") or "unknown"
            msg = row.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            bucket = stats.setdefault(
                version, {"calls": 0, "growth": 0, "ctx": [], "shell": []}
            )
            if kind == "assistant":
                if isinstance(content, list):
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_use"
                            and block.get("name") in SHELL_TOOLS
                        ):
                            shell_ids.add(block.get("id"))
                usage = msg.get("usage")
                mid = msg.get("id")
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
                        bucket["shell"].append(result_chars(block.get("content")))


def collect(paths, days, include_sidechains: bool) -> dict:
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
            scan_file(f, stats, include_sidechains)
    return stats


def summarize(stats: dict, big: int) -> list:
    rows = []
    for version in sorted(stats, key=version_key):
        b = stats[version]
        if not b["calls"] and not b["shell"]:
            continue
        shell = sorted(b["shell"])
        p90 = shell[min(len(shell) - 1, int(0.9 * len(shell)))] if shell else 0
        rows.append(
            {
                "version": version,
                "calls": b["calls"],
                "growth_per_call": round(b["growth"] / b["calls"]) if b["calls"] else 0,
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
    head = (
        f"{'version':<12}{'calls':>8}{'growth/call':>13}{'avg ctx':>10}{'max ctx':>10}"
        f"{'Bash n':>8}{'median':>8}{'p90':>8}{'>' + format(big, ','):>9}"
    )
    out = [head, "-" * len(head)]
    for r in rows:
        out.append(
            f"{r['version']:<12}{r['calls']:>8,}{r['growth_per_call']:>13,}"
            f"{r['avg_ctx']:>10,}{r['max_ctx']:>10,}{r['shell_results']:>8,}"
            f"{r['shell_median']:>8,}{r['shell_p90']:>8,}{r['shell_big_pct']:>8}%"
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
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    paths = args.paths or [default_root()]
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        print(f"not found: {', '.join(map(str, missing))}", file=sys.stderr)
        return 2
    rows = summarize(collect(paths, args.days, args.sidechains), args.big)
    if not rows:
        print("no Claude Code calls found in the selected transcripts", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=2) if args.json else render(rows, args.big))
    return 0


if __name__ == "__main__":
    sys.exit(main())
