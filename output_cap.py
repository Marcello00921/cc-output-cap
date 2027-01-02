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
rewrite output. By then Claude Code has cut the result to its first ~10,000 characters and the
end is gone. The opt-in keep-tail mode (OUTPUT_CAP_KEEP_TAIL=1, a PreToolUse hook) covers that
case: before a test or build command runs, it adds a pipe to this script, which passes short
output through and cuts long output to head + path + tail. `set -o pipefail` keeps the exit code.
It never sends a permission decision, so your permission rules still judge the new command.

`python output_cap.py --report` prints what the hook has trimmed so far.
`python output_cap.py --tail-rules` prints the two permission rules keep-tail mode may need.

Settings (environment):
  OUTPUT_CAP_CHARS  cap in characters (default 12000)
  OUTPUT_CAP_DIR    where raw outputs go (default: <system temp>/cc-output-cap); files older
                    than 7 days are removed on the next trim.
  OUTPUT_CAP_KEEP_TAIL  1 turns keep-tail mode on (default: off)
"""
import copy
import json
import os
import pathlib
import re
import shlex
import sys
import tempfile
import time

__version__ = "0.3.1"

HEAD = 4000
TAIL = 3000
SHORT_STDERR = 2000
KEEP_DAYS = 7
EXEMPT = re.compile(r"cc-output-cap|#\s*no-cap")
FAIL_LIMIT = 9500  # bytes; a failed command keeps only its first ~10,000 characters
RUNNERS = re.compile(
    r"(?:[A-Za-z_]\w*=[\w./:,-]* +)*"  # CI=1 pytest
    r"(?:python[\d.]*|py|pytest|tox|nox|uv|poetry|node|npm|npx|pnpm|yarn|bun|deno|jest|vitest|tsc|eslint"
    r"|make|cmake|ctest|ninja|cargo|go|mvn|bundle|rake|rspec|composer|phpunit|swift)(?= |$)")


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


def _file_path(data: dict) -> pathlib.Path:
    tid = re.sub(r"[^A-Za-z0-9]", "", str(data.get("tool_use_id", "")))[-8:] or "noid"
    name = re.sub(r"[^A-Za-z0-9_]", "_", str(data.get("tool_name", "tool")))[:40]
    return out_dir() / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}_{tid}.txt"


def _prune_old(d: pathlib.Path) -> None:
    now = time.time()
    # retention: raw output serves the session, it is not an archive. scandir, not glob + stat: on Windows the
    # listing already carries the dates, and this runs on every trim.
    with os.scandir(d) as entries:
        for old in entries:
            try:
                if old.name.lower().endswith(".txt") and now - old.stat().st_mtime > KEEP_DAYS * 86400:
                    os.unlink(old.path)
            except OSError:
                pass


def _new_file(data: dict) -> pathlib.Path:
    d = out_dir()
    d.mkdir(parents=True, exist_ok=True)
    _prune_old(d)
    return _file_path(data)


def _save(data: dict, raw: str, f: pathlib.Path = None) -> str:
    if f is None:
        f = _new_file(data)
    else:
        f.parent.mkdir(parents=True, exist_ok=True)
        _prune_old(f.parent)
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
    f = _file_path(data)
    path = str(f)
    new_out = _trim(out, path) if len(out) > HEAD + TAIL else None
    if new_out is not None and len(new_out) >= len(out):
        new_out = None
    new_err = _trim(err, path) if len(err) > max(SHORT_STDERR, HEAD + TAIL) else None
    if new_err is not None and len(new_err) >= len(err):
        new_err = None
    if new_out is None and new_err is None:
        return None  # nothing worth trimming
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    raw = f"$ {cmd}\n\n=== stdout ({len(out)} chars) ===\n{out}\n\n=== stderr ({len(err)} chars) ===\n{err}\n"
    _save(data, raw, f)
    new = copy.deepcopy(resp)  # copy everything and swap only strings: the tool's output shape is kept
    if new_out is not None:
        new["stdout"] = new_out
    if new_err is not None:
        new["stderr"] = new_err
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
    if len(joined) <= cap() or len(joined) <= HEAD + TAIL:
        return None
    f = _file_path(data)
    path = str(f)
    trimmed = _trim(joined, path)
    if len(trimmed) >= len(joined):
        return None
    _save(data, joined, f)
    _log(data, len(joined), len(trimmed), path)
    if isinstance(resp, str):
        return trimmed
    if isinstance(resp, list):
        return [{"type": "text", "text": trimmed}]
    new = copy.deepcopy(resp)
    new["content"] = trimmed if isinstance(resp.get("content"), str) else [{"type": "text", "text": trimmed}]
    return new


def tail_command() -> str:
    """The command keep-tail mode pipes into: this interpreter, this file."""
    parts = (sys.executable or "python", os.path.abspath(__file__))
    return " ".join(shlex.quote(p.replace("\\", "/") if os.name == "nt" else p) for p in parts) + " --keep-tail"


def tail_rules() -> list:
    """What to add to permissions.allow when Bash is not allowed as a whole."""
    return ["Bash(set -o pipefail)", f"Bash({tail_command()})"]


def _one_command(cmd: str) -> bool:
    """True when the shell would see one command: no unquoted operator, redirect, comment or newline."""
    quote, i = "", 0
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and quote != "'":
            i += 1
            if cmd[i:i + 1] in ("", "\n", "\r"):
                return False
        elif quote:
            if c == quote:
                quote = ""
            elif quote == '"' and (c == "`" or cmd.startswith("$(", i)):
                return False
        elif c in "'\"":
            quote = c
        elif c in ";&|<>()`\r\n#":
            return False
        i += 1
    return not quote


def _keep_tail(data: dict):
    """PreToolUse: the same command with its output piped through --keep-tail, or None."""
    if os.environ.get("OUTPUT_CAP_KEEP_TAIL", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command")
    if data.get("tool_name") != "Bash" or not isinstance(cmd, str) or tool_input.get("run_in_background"):
        return None
    if _exempt(cmd):
        return None
    cd, rest = "", cmd.strip()
    m = re.match(r"cd +(\"[^\"]*\"|'[^']*'|[^\s\"']+) +&& +", rest)
    if m and _one_command(m.group(1)):
        cd, rest = m.group(0), rest[m.end():]
    rest = re.sub(r" +2>&1$", "", rest)
    if not RUNNERS.match(rest) or not _one_command(rest):
        return None
    new = dict(tool_input, command=f"set -o pipefail; {cd}{rest} 2>&1 | {tail_command()}")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": new}}


def _char_edge(b: bytes, i: int, step: int) -> int:
    """Move a cut off the middle of a UTF-8 character (at most 3 bytes)."""
    for _ in range(3):
        if 0 < i < len(b) and b[i] & 0xC0 == 0x80:
            i += step
    return i


def keep_tail(src, dst) -> None:
    """Copy src to dst. Past the limit: head, the path of the full output, then the tail at the end."""
    limit = max(HEAD + TAIL, min(cap(), FAIL_LIMIT))
    held, sent, total, raw, path = b"", 0, 0, None, ""
    while True:
        chunk = src.read1(65536)
        if not chunk:
            break
        total += len(chunk)
        held += chunk
        if not sent and total > HEAD:  # the head goes out now: a command that times out still shows it
            sent = _char_edge(held, HEAD, -1)
            dst.write(held[:sent])
            dst.flush()
        if raw is None and total > limit:
            try:
                f = _new_file({"tool_name": "Bash", "tool_use_id": f"p{os.getpid()}"})
                raw, path = open(f, "wb"), str(f)
                raw.write(held)
            except OSError:
                raw, path = False, ""
            where = f"full output in {path} - read it with offset/limit" if path else "the full output could not be saved"
            dst.write(f"\n\n[... output_cap: middle trimmed; {where} ...]\n\n".encode("utf-8"))
            dst.flush()
        elif raw:
            try:
                raw.write(chunk)
                raw.flush()
            except OSError:
                raw = False
        if raw is not None:
            held = held[-(TAIL + 3):]
    if raw is None:
        dst.write(held[sent:])
    else:
        held = held[_char_edge(held, max(0, len(held) - TAIL), 1):]
        dst.write(held)
        if raw:
            raw.close()
        _log({"tool_name": "Bash"}, total, sent + len(held), path)
    dst.flush()


def decide(data: dict):
    """Takes the hook input; returns the JSON output dict, or None (leave the result alone)."""
    if data.get("hook_event_name") == "PreToolUse":
        return _keep_tail(data)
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
    if sys.argv[1:] == ["--tail-rules"]:
        print(",\n".join(json.dumps(r) for r in tail_rules()))
        return 0
    if sys.argv[1:] == ["--keep-tail"]:
        keep_tail(sys.stdin.buffer, sys.stdout.buffer)
        return 0
    if sys.argv[1:]:
        usage = "Usage: python output_cap.py [-h | --help | --report | --tail-rules | --keep-tail]"
        if sys.argv[1:] in (["-h"], ["--help"]):
            print(usage)
            print("""
With no arguments, read a Claude Code hook event as JSON on stdin.
  --report      Show how much output the hook has trimmed.
  --tail-rules  Print the permission rules for keep-tail mode.
  --keep-tail   Read command output from stdin and keep the head and tail.

Environment:
  OUTPUT_CAP_CHARS      Character limit (default 12000)
  OUTPUT_CAP_DIR        Raw output directory (default <system temp>/cc-output-cap)
  OUTPUT_CAP_KEEP_TAIL  Set to 1 to enable keep-tail mode (default off)""")
            return 0
        print("Unexpected arguments:", *map(ascii, sys.argv[1:]), usage, file=sys.stderr)
        return 2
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
