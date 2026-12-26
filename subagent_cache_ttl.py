#!/usr/bin/env python3
"""Would a 1-hour prompt cache make your Claude Code subagents cheaper than 5 minutes?

Subagents write 5-minute cache by default. After a longer pause the next request
writes the context again. `subagentPromptCacheTtl: "1h"` avoids that, but then
every cache write costs 2x the input price instead of 1.25x. Which side wins
depends on how often your subagents pause. See anthropics/claude-code#120261,
#110403 and #99808.

This script reads the subagent transcripts Claude Code keeps on your machine
(~/.claude/projects/**/subagents/agent-*.jsonl) and prices the same requests
both ways. One row per agent type, the ones the Workflow tool started apart:

- agents: subagents of that type;
- paused: how many had at least one pause of 5 to 60 minutes;
- rewrites: requests after such a pause that read back less than half of the
  context from cache;
- share: tokens those rewrites wrote, as a share of all cache writes while on
  the 5-minute cache ("-" if the type never used it);
- 5m, 1h: cache reads and writes in US dollars at list price;
- 1h vs 5m: negative means 1 hour is cheaper.

It is a simulation, because no subagent ran both ways:

- a rewrite after a 5 to 60 minute pause on the 5-minute cache would have been a
  read on the 1-hour cache;
- a read after such a pause on the 1-hour cache would have been a rewrite on the
  5-minute cache, except for the part the subagent already found in cache on its
  first request (system prompt and tools, which other subagents keep warm).

List prices are not your subscription limit: how cache writes count toward that
is not documented. Output and uncached input cost the same both ways and are
left out. Prices below were checked on 2026-12-25; models that are not in the
table are skipped and reported.

Only the standard library. Nothing leaves your machine, and no message content
is printed. Agent type names are printed: check them before you share a table.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# US dollars per million input tokens, cache read multiplier
# https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-fable-5-2": (8, 0.025),
    "claude-fable-5-1": (10, 0.025),
    "claude-fable-5": (10, 0.1),
    "claude-opus-5-6": (4, 0.05),
    "claude-opus-5-5": (4, 0.05),
    "claude-opus-5": (5, 0.1),
    "claude-opus-4-8": (5, 0.1),
    "claude-opus-4-7": (5, 0.1),
    "claude-opus-4-6": (5, 0.1),
    "claude-opus-4-5": (5, 0.1),
    "claude-sonnet-5-6": (2, 0.05),
    "claude-sonnet-5-5": (2, 0.05),
    "claude-sonnet-5": (2, 0.1),
    "claude-sonnet-4-6": (3, 0.1),
    "claude-sonnet-4-5": (3, 0.1),
    "claude-haiku-5-5": (0.10, 0.1),  # 0.50 above 100,000 tokens, see price()
    "claude-haiku-4-5": (1, 0.1),
}
WRITE = {"5m": 1.25, "1h": 2.0}
SHORT, LONG = 300, 3600  # seconds


def price(model: str, context: int):
    """(input price, read multiplier), or None for a model that is not in the table."""
    name = re.sub(r"-\d{8}$", "", re.sub(r"\[.*\]$", "", model or ""))
    if name == "claude-haiku-5-5" and context > 100_000:
        return 0.50, 0.1
    return PRICES.get(name)


def seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def read_requests(path: Path) -> list:
    """One dict per API request, in order. A message spans several rows with the same id."""
    out, seen, sent = [], set(), None
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
                stamp = seconds(row["timestamp"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if row.get("type") == "user":
                sent = stamp
            if row.get("type") != "assistant" or not isinstance(row.get("message"), dict):
                continue
            msg = row["message"]
            usage, ident = msg.get("usage"), msg.get("id")
            if not isinstance(usage, dict) or not ident or ident in seen:
                continue
            seen.add(ident)
            tiers = usage.get("cache_creation") or {}
            write = usage.get("cache_creation_input_tokens") or 0
            read = usage.get("cache_read_input_tokens") or 0
            total = write + read + (usage.get("input_tokens") or 0)
            if not total:  # API error or interrupt
                continue
            five, hour = tiers.get("ephemeral_5m_input_tokens") or 0, tiers.get("ephemeral_1h_input_tokens") or 0
            out.append({
                "sent": stamp if sent is None else sent, "answered": stamp, "model": msg.get("model"),
                "write": write, "read": read, "context": total,
                "ttl": "1h" if hour > five else "5m" if five else None,
            })
    return out


def simulate(requests: list) -> dict:
    """Cost of one subagent's cache with each TTL, and what its pauses did."""
    res = {"5m": 0.0, "1h": 0.0, "paused": 0, "rewrites": 0, "rewritten": 0, "written_5m": 0, "unpriced": 0}
    shared = requests[0]["read"] if requests else 0
    previous = ttl = None  # ttl: lifetime of the cache this request can read
    for req in requests:
        write, read = req["write"], req["read"]
        moved = {"5m": 0, "1h": 0}  # tokens that go from read to write (+) or back (-)
        if previous and ttl and SHORT <= req["sent"] - previous["answered"] < LONG:
            res["paused"] = 1
            cold = read < 0.5 * previous["context"]
            res["rewrites"] += cold
            if ttl == "5m" and cold:
                res["rewritten"] += write
                moved["1h"] = -min(write, max(0, previous["context"] - read))
            elif ttl == "1h" and not cold:
                moved["5m"] = max(0, read - shared)
        ttl = req["ttl"] or ttl
        if ttl == "5m":
            res["written_5m"] += write
        rate = price(req["model"], req["context"])
        if rate is None:
            res["unpriced"] += 1
        else:
            for target in WRITE:
                tokens = (write + moved[target]) * WRITE[target] + (read - moved[target]) * rate[1]
                res[target] += tokens * rate[0] / 1e6
        previous = req
    return res


def agent_type(path: Path) -> str:
    try:
        with open(path.with_name(path.stem + ".meta.json"), encoding="utf-8") as handle:
            name = json.load(handle).get("agentType")
    except (OSError, ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and name else "unknown"


def agent_files(root: Path):
    """Subagent transcripts below a projects folder, one project or one session."""
    for pattern in ("subagents", "*/subagents", "*/*/subagents"):
        for folder in sorted(root.glob(pattern)):
            yield from sorted(folder.rglob("agent-*.jsonl"))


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
    """{agent type: totals over its subagents}"""
    cutoff = time.time() - days * 86400 if days else 0
    stats: dict = {}
    seen = set()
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
        requests = read_requests(path) if path.name not in seen else None
        if not requests:
            continue
        seen.add(path.name)  # the same transcript can be in two config folders
        at = path.parts[::-1].index("subagents")
        name = ("workflow: " if "workflows" in path.parts[-at:] else "") + agent_type(path)
        total = stats.setdefault(name, {"agents": 0})
        total["agents"] += 1
        for key, value in simulate(requests).items():
            total[key] = total.get(key, 0) + value
    return stats


def add(rows) -> dict:
    out: dict = {}
    for row in rows:
        for key, value in row.items():
            out[key] = out.get(key, 0) + value
    return out


def table(stats: dict, least: int = 10) -> str:
    head = ("agent type", "agents", "paused", "rewrites", "share", "5m", "1h", "1h vs 5m")
    named = [(k, v) for k, v in stats.items() if v["agents"] >= least]
    few = [v for v in stats.values() if v["agents"] < least]
    rows = sorted(named, key=lambda kv: -kv[1]["5m"])
    if few:
        rows.append((f"(types with under {least})", add(few)))
    rows.append(("all", add(stats.values())))
    lines: list = [head]
    for name, t in rows:
        lines.append((
            name, f"{t['agents']:,}", f"{t['paused']:,}", f"{t['rewrites']:,}",
            f"{t['rewritten'] / t['written_5m']:.0%}" if t["written_5m"] else "-",
            f"{t['5m']:,.2f}", f"{t['1h']:,.2f}",
            f"{t['1h'] / t['5m'] - 1:+.0%}" if t["5m"] else "-",
        ))
    widths = [max(len(line[i]) for line in lines) for i in range(len(head))]
    return "\n".join(
        "  ".join(c.rjust(w) if i else c.ljust(w) for i, (c, w) in enumerate(zip(line, widths))).rstrip()
        for line in lines
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Price your Claude Code subagents' cache with a 5-minute and a 1-hour lifetime.")
    parser.add_argument("paths", nargs="*", help="projects folders (default: ~/.claude/projects)")
    parser.add_argument("--days", type=float, default=30, help="only transcripts changed in the last N days; 0 = all (default 30)")
    parser.add_argument("--least", type=int, default=10, help="put agent types with fewer subagents in one row (default 10)")
    args = parser.parse_args(argv)
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    paths = [Path(p) for p in args.paths] or [Path(base) / "projects"]
    missing = [p for p in paths if not p.is_dir()]
    if missing:
        print(f"not a folder: {missing[0]}", file=sys.stderr)
        return 2
    stats = collect(paths, args.days)
    if not stats:
        print("no subagent transcripts found", file=sys.stderr)
        return 1
    print(table(stats, args.least))
    unpriced = sum(t["unpriced"] for t in stats.values())
    if unpriced:
        print(f"\n{unpriced:,} requests left out of the prices: model not in the table", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
