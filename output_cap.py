# -*- coding: utf-8 -*-
"""output_cap: a Claude Code PostToolUse hook that trims large tool output before it enters context.

Every tool result stays in the conversation and is re-read on every following turn, so one
fat log costs tokens again and again. This hook keeps the HEAD and the TAIL of a large result
(in logs the error is usually at the end), saves the full raw output to a file, and tells the
model where to read the rest.

What Claude Code does natively (checked on Claude Code 2.1.291):
  * a valid Bash result up to ~30,000 characters goes inline IN FULL; above that it is saved
    to a file and the model gets a preview of only the first ~2,000 characters (no tail);
  * `bashOutputMaxChars` moves that ceiling (4,000 to 128,000); the preview above it stays head-only;
  * MCP output is truncated above MAX_MCP_OUTPUT_TOKENS (25,000 tokens by default).
So this hook acts in the band between its cap (12,000 by default) and the native ceiling.
Above the native ceiling Claude Code persists the output before PostToolUse runs and the
replacement is ignored: the native preview wins.

Rules:
  * stdout above the cap -> head + marker with the raw-file path + tail;
  * stderr up to 7,000 chars is never trimmed: that is where the warning lives;
  * images, commands that read the raw-output folder itself, and commands containing the
    comment `# no-cap` pass through untouched;
  * any exception -> exit 0 and print nothing: the hook must never break a result.
  * every trim is appended to <dir>/_log.jsonl (chars before/after), so savings are measurable.

PostToolUse fires only on success; failed commands go to PostToolUseFailure, which cannot
rewrite output, so error results are never touched by this hook.

`python output_cap.py --report` prints what the hook has trimmed so far.

Settings (environment):
  OUTPUT_CAP_CHARS  cap in characters (default 12000)
  OUTPUT_CAP_DIR    where raw outputs go (default: <system temp>/cc-output-cap); files older
                    than 7 days are removed on the next trim.
"""
import copy
import json
import os
import pathlib
import re
import sys
import tempfile
import time

__version__ = "0.2.0"

HEAD = 4000
TAIL = 3000
SHORT_STDERR = 2000
KEEP_DAYS = 7
EXEMPT = re.compile(r"cc-output-cap|#\s*no-cap")


def cap() -> int:
    try:
        return int(os.environ.get("OUTPUT_CAP_CHARS", "12000"))
    except ValueError:
        return 12000


def out_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("OUTPUT_CAP_DIR") or (pathlib.Path(tempfile.gettempdir()) / "cc-output-cap"))


def _exempt(cmd: str) -> bool:
    if EXEMPT.search(cmd):
        return True
    d = str(out_dir())
    return bool(d) and (d in cmd or d.replace("\\", "/") in cmd)


def _trim(text: str, path: str) -> str:
    dropped = len(text) - HEAD - TAIL
    return (text[:HEAD]
            + f"\n\n[... output_cap: {dropped} characters trimmed from the middle; full output in "
            + f"{path} - read it with offset/limit ...]\n\n"
            + text[-TAIL:])


def _save(data: dict, raw: str) -> str:
    d = out_dir()
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in d.glob("*.txt"):  # retention: raw output serves the session, it is not an archive
        try:
            if now - old.stat().st_mtime > KEEP_DAYS * 86400:
                old.unlink()
        except OSError:
            pass
    tid = re.sub(r"[^A-Za-z0-9]", "", str(data.get("tool_use_id", "")))[-8:] or "noid"
    name = re.sub(r"[^A-Za-z0-9_]", "_", str(data.get("tool_name", "tool")))[:40]
    f = d / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}_{tid}.txt"
    f.write_text(raw, encoding="utf-8", errors="replace")
    return str(f)


def _log(data: dict, before: int, after: int, path: str) -> None:
    try:
        with open(out_dir() / "_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": data.get("tool_name"),
                                "before": before, "after": after, "raw": path,
                                "agent": data.get("agent_type")}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _shell(data: dict, resp: dict):
    if resp.get("isImage"):
        return None
    out = resp.get("stdout")
    err = resp.get("stderr") or ""
    if not isinstance(out, str) or not isinstance(err, str):
        return None
    if len(out) + len(err) <= cap():
        return None
    if len(out) <= HEAD + TAIL and len(err) <= max(SHORT_STDERR, HEAD + TAIL):
        return None  # nothing worth trimming
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    raw = f"$ {cmd}\n\n=== stdout ({len(out)} chars) ===\n{out}\n\n=== stderr ({len(err)} chars) ===\n{err}\n"
    path = _save(data, raw)
    new = copy.deepcopy(resp)  # copy everything and swap only strings: the tool's output shape is kept
    if len(out) > HEAD + TAIL:
        new["stdout"] = _trim(out, path)
    if len(err) > max(SHORT_STDERR, HEAD + TAIL):
        new["stderr"] = _trim(err, path)
    _log(data, len(out) + len(err), len(new["stdout"]) + len(new.get("stderr") or ""), path)
    return new


def _mcp_texts(resp):
    """(list of texts, has_non_text) for the shapes MCP tools return."""
    blocks = resp.get("content") if isinstance(resp, dict) else resp
    if isinstance(blocks, str):
        return [blocks], False
    if not isinstance(blocks, list):
        return None, False
    texts, other = [], False
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif isinstance(b, str):
            texts.append(b)
        else:
            other = True  # image, resource or unknown block: leave the result alone
    return texts, other


def _mcp(data: dict, resp):
    texts, other = _mcp_texts(resp)
    if texts is None or other:
        return None
    joined = "\n".join(texts)
    if len(joined) <= cap():
        return None
    path = _save(data, joined)
    trimmed = _trim(joined, path)
    _log(data, len(joined), len(trimmed), path)
    if isinstance(resp, str):
        return trimmed
    if isinstance(resp, list):
        return [{"type": "text", "text": trimmed}]
    new = copy.deepcopy(resp)
    new["content"] = trimmed if isinstance(resp.get("content"), str) else [{"type": "text", "text": trimmed}]
    return new


def decide(data: dict):
    """Takes the hook input; returns the JSON output dict, or None (leave the result alone)."""
    if data.get("hook_event_name") != "PostToolUse":
        return None
    name = str(data.get("tool_name", ""))
    resp = data.get("tool_response")
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    if _exempt(cmd):
        return None
    if name in ("Bash", "PowerShell") and isinstance(resp, dict):
        new = _shell(data, resp)
    elif name.startswith("mcp__"):
        new = _mcp(data, resp)
    else:
        new = None
    if new is None:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": new}}


def report() -> str:
    """What the hook trimmed so far, from its own log."""
    log = out_dir() / "_log.jsonl"
    before = after = count = 0
    since = ""
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    b, a = int(row["before"]), int(row["after"])
                except (ValueError, KeyError, TypeError):
                    continue
                count, before, after = count + 1, before + b, after + a
                since = since or str(row.get("ts") or "")[:10]
    except OSError:
        pass
    if not count:
        return f"nothing trimmed yet (no entries in {log})"
    return (f"{count:,} large outputs trimmed since {since}: {before:,} characters became {after:,} "
            f"({1 - after / before:.0%} less). Log and full outputs: {out_dir()}")


def main() -> int:
    if sys.argv[1:] == ["--report"]:
        print(report())
        return 0
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        out = decide(data)
        if out is not None:
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass  # a hook that breaks a result is worse than a hook that does not trim
    return 0


if __name__ == "__main__":
    sys.exit(main())
