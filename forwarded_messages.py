#!/usr/bin/env python3
"""Count the messages Claude Code copied from your main session into its subagents.

Since about 2.1.347, a subagent can start with your recent messages to the main
session placed before its own prompt, and can get more of them when it is
resumed. See anthropics/claude-code#118256, #118552 and #119180.

This script reads the transcripts Claude Code writes on your machine
(~/.claude/projects/**/subagents/agent-*.jsonl) and prints one row per Claude
Code version, permission mode and kind of subagent:

- kind: "workflow" for subagents started by the Workflow tool, "agent" for the
  others;
- agents: subagents started after you had sent at least one message, built-in
  and nested ones included;
- with copies: how many of them hold at least one copied message;
- repeated: how many hold the same message more than once;
- msgs med, chars med, chars max: copied messages and characters per subagent,
  over the subagents that have copies.

The mode is the one stored with the last message you sent to the main session
before the subagent started. If you changed the mode after that message, the
row can be wrong. "unknown" means the main transcript is missing or stores no
mode.

A copy is an "attachment" row of type "queued_command" with "forwardedIntent".
Counting rows matters: the same text is also stored in the saved API request,
so a plain text search counts it twice.

Only the standard library. Nothing leaves your machine: the script prints
counts, never the content of a message.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path


def default_root() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects"


def version_key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else -1 for p in v.split("."))


def rows(path: Path, needle: str, first: int = 0):
    """Yield the JSON objects of the first lines and of every later line that contains needle."""
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for number, line in enumerate(handle):
            if number >= first and needle not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def prompt_text(prompt) -> str:
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return "\n".join(b.get("text") or "" for b in prompt if isinstance(b, dict))
    return ""


def session_modes(main: Path) -> list:
    """[(timestamp, mode)] for each message of the main session that stores a mode."""
    out = []
    for row in rows(main, '"permissionMode"'):
        mode, stamp = row.get("permissionMode"), row.get("timestamp")
        if row.get("type") == "user" and isinstance(mode, str) and isinstance(stamp, str):
            out.append((stamp, mode))
    return sorted(out)


def agent_files(root: Path):
    """Subagent transcripts below a projects folder, one project or one session.

    Session folders also hold large tool results, so only `subagents` is walked."""
    for pattern in ("subagents", "*/subagents", "*/*/subagents"):
        for folder in sorted(root.glob(pattern)):
            yield from sorted(folder.rglob("agent-*.jsonl"))


def read_agent(path: Path) -> dict:
    """Version, start time and copied messages (length, digest) of one subagent."""
    version = start = None
    copies = []
    for row in rows(path, '"forwardedIntent"', first=200):
        version = version or row.get("version")
        att = row.get("attachment")
        if (
            row.get("type") == "attachment"
            and isinstance(att, dict)
            and att.get("type") == "queued_command"
            and att.get("forwardedIntent")
        ):
            text = prompt_text(att.get("prompt"))
            copies.append((len(text), hashlib.sha256(text.encode("utf-8", "replace")).digest()))
        else:  # a copy keeps the time you sent it, which is before the subagent started
            start = start or row.get("timestamp")
    return {"version": version or "unknown", "start": start, "copies": copies}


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


def collect(paths, days: float = 0) -> dict:
    """{(version, mode, kind): [copies of each subagent]}"""
    cutoff = time.time() - days * 86400 if days else 0
    stats: dict = {}
    modes: dict = {}
    files = []
    for root in paths:
        for path in agent_files(Path(root).resolve()):
            try:
                info = path.stat()
            except OSError:
                continue
            if not cutoff or info.st_mtime >= cutoff:
                files.append((path, info.st_size))
    for path in with_progress(files):
        agent = read_agent(path)
        if not agent["start"]:
            continue
        # <project>/<session>/subagents/... belongs to <project>/<session>.jsonl
        at = len(path.parts) - 1 - path.parts[::-1].index("subagents")
        session = Path(*path.parts[:at])
        main = session.with_name(session.name + ".jsonl")
        if main not in modes:
            modes[main] = session_modes(main)
        known = modes[main]
        mode = "unknown"
        if known:
            i = bisect.bisect_right(known, (agent["start"], "\uffff"))
            if not i:  # started before your first message: nothing to copy
                continue
            mode = known[i - 1][1]
        kind = "workflow" if "workflows" in path.parts[at:] else "agent"
        stats.setdefault((agent["version"], mode, kind), []).append(agent["copies"])
    return stats


def table(stats: dict) -> str:
    head = ("version", "mode", "kind", "agents", "with copies", "repeated", "msgs med", "chars med", "chars max")
    lines: list = [head]
    for key in sorted(stats, key=lambda k: (version_key(k[0]), *k[1:])):
        agents = stats[key]
        having = [c for c in agents if c]
        repeated = sum(len({digest for _, digest in c}) < len(c) for c in having)
        chars = [sum(n for n, _ in c) for c in having]
        lines.append((
            *key, str(len(agents)), str(len(having)), str(repeated),
            f"{statistics.median(len(c) for c in having):,.0f}" if having else "-",
            f"{statistics.median(chars):,.0f}" if having else "-",
            f"{max(chars):,}" if having else "-",
        ))
    widths = [max(len(line[i]) for line in lines) for i in range(len(head))]
    return "\n".join(
        "  ".join(c.ljust(w) if i < 3 else c.rjust(w) for i, (c, w) in enumerate(zip(line, widths))).rstrip()
        for line in lines
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Count main-session messages copied into Claude Code subagents.")
    parser.add_argument("paths", nargs="*", help="project folders (default: ~/.claude/projects)")
    parser.add_argument("--days", type=float, default=30, help="only transcripts changed in the last N days; 0 = all (default 30)")
    args = parser.parse_args(argv)
    paths = [Path(p) for p in args.paths] or [default_root()]
    missing = [p for p in paths if not p.is_dir()]
    if missing:
        print(f"not a folder: {missing[0]}", file=sys.stderr)
        return 2
    stats = collect(paths, args.days)
    if not stats:
        print("no subagent transcripts found", file=sys.stderr)
        return 1
    print(table(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
