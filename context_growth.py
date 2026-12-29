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
import shutil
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


def with_progress(files: list):
    """Yield the paths of (path, bytes) pairs, saying on stderr how much is left to read.

    A terminal gets one line that is rewritten; a pipe or a log gets only the first line."""
    total = sum(size for _, size in files)
    live = sys.stderr.isatty()
    size = f"{total / 1e6:,.0f}" if total >= 1e6 else "under 1"
    text = f"reading {len(files):,} transcripts, {size} MB"
    if files:
        print(text, end="" if live else "\n", file=sys.stderr, flush=True)
    done = shown = 0
    for path, length in files:
        yield path
        done += length
        if live and time.monotonic() - shown > 0.5:
            shown = time.monotonic()
            print(f"\r{text}: {done / max(total, 1):.0%} ", end="", file=sys.stderr, flush=True)
    if files and live:
        print("\r" + " " * (len(text) + 7) + "\r", end="", file=sys.stderr, flush=True)


def transcripts(root: Path, include_sidechains: bool):
    """Transcripts below a folder. Sub-agents keep theirs in `subagents` folders, often most of
    the bytes on disk, so those are opened only when their calls are asked for."""
    if root.is_file():
        yield root
        return
    for folder, subfolders, names in os.walk(root):
        subfolders[:] = sorted(d for d in subfolders if include_sidechains or d != "subagents")
        for name in sorted(names):
            if name.endswith(".jsonl"):
                yield Path(folder, name)


def collect(paths, days, include_sidechains: bool, by_model: bool = False, by_atis: bool = False) -> dict:
    cutoff = time.time() - days * 86400 if days else 0
    stats: dict = {}
    files = []
    for root in paths:
        for f in transcripts(Path(root), include_sidechains):
            try:
                info = f.stat()
            except OSError:
                continue
            if not cutoff or info.st_mtime >= cutoff:
                files.append((f, info.st_size))
    for f in with_progress(files):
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
                "shell_chars": sum(shell),
                "shell_big_results": sum(n > big for n in shell),
                "shell_big_chars": sum(n for n in shell if n > big),
                "shell_median": round(statistics.median(shell)) if shell else 0,
                "shell_p90": p90,
                "shell_big_pct": round(100 * sum(1 for n in shell if n > big) / len(shell), 1)
                if shell
                else 0.0,
            }
        )
    return rows


# Columns left out first when the terminal is narrower than the table.
HIDE_FIRST = ("cmd med", "tools/resp", "max ctx", "read/tool", "Bash n", "p90", "avg ctx")


def render(rows: list, big: int, width: int = 0) -> str:
    """The table as text. With a width, columns are dropped until it fits."""
    columns = [("version", 12, lambda r: r["version"])]
    model_width = max([len(r.get("model", "")) for r in rows] + [0])
    if model_width:
        columns.append(("model", model_width + 2, lambda r: r.get("model", "")))
    if any("atis" in r for r in rows):
        columns.append(("atis", 8, lambda r: r.get("atis", "")))
    names = len(columns)
    columns += [
        ("calls", 8, lambda r: f"{r['calls']:,}"),
        ("growth/call", 13, lambda r: f"{r['growth_per_call']:,}"),
        ("growth/tool", 13, lambda r: f"{r['growth_per_tool']:,}"),
        ("read/tool", 11, lambda r: f"{r['read_per_tool']:,}"),
        ("avg ctx", 10, lambda r: f"{r['avg_ctx']:,}"),
        ("max ctx", 10, lambda r: f"{r['max_ctx']:,}"),
        ("Bash n", 8, lambda r: f"{r['shell_results']:,}"),
        ("median", 8, lambda r: f"{r['shell_median']:,}"),
        ("p90", 8, lambda r: f"{r['shell_p90']:,}"),
        (f">{big:,}", 9, lambda r: f"{r['shell_big_pct']}%"),
        ("tools/resp", 12, lambda r: f"{r['tools_per_response']:.2f}"),
        ("cmd med", 9, lambda r: f"{r['command_median']:,}"),
    ]
    hidden = []
    for name in HIDE_FIRST:
        if not width or sum(c[1] for c in columns) <= width:
            break
        columns = [c for c in columns if c[0] != name]
        hidden.append(name)

    def line(cells):
        return "".join(
            f"{cell:<{c[1]}}" if i < names else f"{cell:>{c[1]}}" for i, (c, cell) in enumerate(zip(columns, cells))
        )

    head = line([c[0] for c in columns])
    out = [head, "-" * len(head)] + [line([c[2](r) for c in columns]) for r in rows]
    if hidden:
        out.append(f"(hidden to fit your terminal: {', '.join(hidden)}; --wide shows them)")
    return "\n".join(out)


def big_share(rows: list, big: int) -> str:
    """One line: how much of the shell output in context came from the few large results."""
    results = sum(r["shell_results"] for r in rows)
    chars = sum(r["shell_chars"] for r in rows)
    large = sum(r["shell_big_results"] for r in rows)
    if not large:
        return f"No Bash or PowerShell result was over {big:,} characters."
    share = sum(r["shell_big_chars"] for r in rows) / chars
    return (
        f"Bash and PowerShell results over {big:,} characters: {large / results:.1%} of the results, "
        f"{share:.0%} of the characters."
    )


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
    ap.add_argument("--wide", action="store_true", help="keep every column even if the terminal is too narrow")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    paths = args.paths or [default_root()]
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        hint = "" if args.paths else (". Claude Code creates it in its first session; if yours keeps its files "
                                      "elsewhere, set CLAUDE_CONFIG_DIR or pass the folder")
        print(f"not found: {', '.join(map(str, missing))}{hint}", file=sys.stderr)
        return 2
    rows = summarize(collect(paths, args.days, args.sidechains, args.by_model, args.by_atis), args.big)
    if not rows:
        print("no Claude Code calls found in the selected transcripts", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    fit = sys.stdout.isatty() and not args.wide
    print(render(rows, args.big, shutil.get_terminal_size().columns if fit else 0))
    print("\n" + big_share(rows, args.big))
    return 0


if __name__ == "__main__":
    sys.exit(main())
