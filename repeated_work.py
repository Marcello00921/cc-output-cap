#!/usr/bin/env python3
"""Do the extra tool calls bring anything new, or does Claude Code repeat itself?

context_growth.py says how fast a session grows. It cannot say whether the added
output is new to the session. This script reads the transcripts Claude Code keeps
on your machine (~/.claude/projects/**/*.jsonl) and prints, for each version:

- sessions: sessions with at least one tool call on that version;
- tools/session: median tool calls per session;
- failed: tool calls whose result came back as an error;
- same call: calls with the same tool and the same input as an earlier one;
- seen before: characters of tool output, in lines that an earlier result of
  the same session had already shown;
- new/session: median characters of tool output per session in lines that had
  not been shown before.

"Same call" alone misses a lot: a model that puts several commands in one call
rarely writes the same call twice. "Seen before" compares the output line by
line, so bundling does not hide a repeat. Lines under 20 characters are left
out. Line numbers and file names added by Read, cat -n or grep -n are ignored.

It is a floor: a repeat that comes back in another format is counted as new.

What it cannot tell you: whether the new output was needed, or whether the task
came out better. Seeing a line again can also be right, for instance when a file
is read again after an edit. Compare rows only when the work was similar.

See anthropics/claude-code#116934 and #118276.

Only the standard library. Nothing leaves your machine: the script prints
numbers, never the content of a command or a result.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

SHORT_LINE = 20
# "12<tab>text" (Read, cat -n), "12:text" (grep -n), "src/app.py:12:text" (grep -rn)
# A time (10:00:01), a date (2026-12-27) or an address with a port is content, not a line number.
NOT_A_NUMBER = r"(?!\d{1,2}:\d{2}(?!\d)|\d{4}-\d{2}(?!\d)|\d{1,2}-\d{1,2}-\d|\d+(?:\.\d+){3}:)"
LINE_NUMBER = re.compile(
    r"^\s*" + NOT_A_NUMBER + r"(?:(?:[A-Za-z]:)?[^\s:]*[./\\][^\s:]*:)?" + NOT_A_NUMBER + r"\d+(?:\t|→|:|-)")


def version_key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else -1 for p in v.split("."))


def result_text(content) -> str:
    """Text of a tool_result content: a string or a list of blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def lines_of(text: str):
    """Comparable lines: no line number, no outer spaces, none that is too short to mean a repeat."""
    for line in text.splitlines():
        line = LINE_NUMBER.sub("", line).strip()
        if len(line) >= SHORT_LINE:
            yield line


def scan_file(path: Path, by_model: bool = False, tools_seen=None) -> dict:
    """{version or (version, model): counts} for the main thread of one session."""
    out: dict = {}
    owner: dict = {}  # tool_use id -> row it belongs to
    calls, shown = set(), set()
    tools_seen = set() if tools_seen is None else tools_seen
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with handle:
        for raw in handle:
            if '"tool_' not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("isSidechain"):
                continue
            msg = row.get("message")
            if not isinstance(msg, dict):
                continue
            blocks = msg.get("content")
            for block in blocks if isinstance(blocks, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and row.get("type") == "assistant":
                    ident = block.get("id")
                    if not ident or ident in tools_seen:  # a resumed session copies its rows
                        continue
                    tools_seen.add(ident)
                    version = row.get("version") or "?"
                    key = (version, msg.get("model") or "?") if by_model else version
                    b = out.setdefault(key, {"tools": 0, "failed": 0, "same": 0, "seen": 0, "new": 0})
                    owner[ident] = b
                    b["tools"] += 1
                    asked = block.get("input")
                    if isinstance(asked, dict):  # the description of a command is free text
                        asked = {k: v for k, v in asked.items() if k != "description"}
                    call = hash((block.get("name"), json.dumps(asked, sort_keys=True)))
                    b["same"] += call in calls
                    calls.add(call)
                elif block.get("type") == "tool_result":
                    b = owner.pop(block.get("tool_use_id"), None)
                    if b is None:
                        continue
                    b["failed"] += bool(block.get("is_error"))
                    fresh = set()
                    for line in lines_of(result_text(block.get("content"))):
                        code = hash(line)
                        b["seen" if code in shown else "new"] += len(line)
                        fresh.add(code)
                    shown |= fresh
    return out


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


def collect(paths, days: float = 0, by_model: bool = False) -> dict:
    """{row key: [counts of each session]}"""
    cutoff = time.time() - days * 86400 if days else 0
    files = []
    for root in map(Path, paths):
        for path in [root] if root.is_file() else sorted(root.rglob("*.jsonl")):
            if "subagents" in path.parts and path != root:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            if info.st_mtime >= cutoff:
                files.append((info.st_mtime, path, info.st_size))
    files.sort(key=lambda f: f[0])  # the original session before its resumed copy
    stats: dict = {}
    tools_seen: set = set()
    for path in with_progress([(p, size) for _, p, size in files]):
        for key, counts in scan_file(path, by_model, tools_seen).items():
            stats.setdefault(key, []).append(counts)
    return stats


def summarize(stats: dict) -> list:
    def order(key):
        return (version_key(key[0]), key[1]) if isinstance(key, tuple) else (version_key(key), "")

    rows = []
    for key in sorted(stats, key=order):
        sessions = stats[key]
        total = {k: sum(s[k] for s in sessions) for k in sessions[0]}
        text = total["seen"] + total["new"]
        row = {"version": key[0], "model": key[1]} if isinstance(key, tuple) else {"version": key}
        row.update(
            sessions=len(sessions),
            tools_per_session=statistics.median(s["tools"] for s in sessions),
            failed_pct=round(100 * total["failed"] / total["tools"], 1),
            same_call_pct=round(100 * total["same"] / total["tools"], 1),
            seen_before_pct=round(100 * total["seen"] / text, 1) if text else 0.0,
            new_chars_per_session=round(statistics.median(s["new"] for s in sessions)),
        )
        rows.append(row)
    return rows


def render(rows: list) -> str:
    named = "model" in rows[0]
    head = ["version", *(["model"] if named else []), "sessions", "tools/session", "failed", "same call", "seen before", "new/session"]
    lines = [head]
    for r in rows:
        lines.append([
            r["version"], *([r["model"]] if named else []), f"{r['sessions']:,}", f"{r['tools_per_session']:,.0f}",
            f"{r['failed_pct']}%", f"{r['same_call_pct']}%", f"{r['seen_before_pct']}%", f"{r['new_chars_per_session']:,}",
        ])
    widths = [max(len(line[i]) for line in lines) for i in range(len(head))]
    left = 2 if named else 1
    return "\n".join(
        "  ".join(c.ljust(w) if i < left else c.rjust(w) for i, (c, w) in enumerate(zip(line, widths))).rstrip()
        for line in lines
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="How much of Claude Code's tool output the session had already seen, per version.")
    parser.add_argument("paths", nargs="*", help="transcript files or folders (default: ~/.claude/projects)")
    parser.add_argument("--days", type=float, default=7, help="only files changed in the last N days; 0 = all (default 7)")
    parser.add_argument("--by-model", action="store_true", help="one row per version and model")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    paths = [Path(p) for p in args.paths] or [Path(base) / "projects"]
    missing = [p for p in paths if not p.exists()]
    if missing:
        hint = "" if args.paths else (". Claude Code creates it in its first session; if yours keeps its files "
                                      "elsewhere, set CLAUDE_CONFIG_DIR or pass the folder")
        print(f"not found: {missing[0]}{hint}", file=sys.stderr)
        return 2
    rows = summarize(collect(paths, args.days, args.by_model))
    if not rows:
        print("no tool calls found in the selected transcripts", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=2) if args.json else render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
