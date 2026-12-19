# cc-output-cap

[![tests](https://github.com/Marcello00921/cc-output-cap/actions/workflows/tests.yml/badge.svg)](https://github.com/Marcello00921/cc-output-cap/actions/workflows/tests.yml)

A Claude Code `PostToolUse` hook that trims large Bash, PowerShell and MCP output. It keeps the
**head and the tail** and saves the full output to a file the model can read on demand.

## The problem

Every tool result stays in the conversation and is sent again on every following turn. A
20,000-character build log costs those tokens on every later request in the session. Claude
Code has a native limit, but it leaves a gap:

| output size (valid Bash result) | native Claude Code (checked on 2.1.291) | with this hook (default cap 12,000) |
|---|---|---|
| up to 12,000 chars | inline | inline |
| 12,000 to about 30,000 | **inline, in full** | head 4,000 + tail 3,000 + path to the full file |
| above about 30,000 | file + preview of the **first ~2,000 chars only** | same as native: the hook's replacement is ignored |

In logs the error is usually at the end, so a head-only preview often hides the line you need.
`bashOutputMaxChars` accepts 4,000 to 128,000, so it can lower the ceiling, but above it Claude
still gets a head-only preview of about 2,000 chars ([docs](https://code.claude.com/docs/en/settings-reference#bashoutputmaxchars)).

For MCP tools the hook trims text results above the cap. That is far below the native
`MAX_MCP_OUTPUT_TOKENS` default of 25,000 tokens.

## What it does

- stdout above the cap: head, a marker with the path of the full output, and tail;
- stderr up to 7,000 chars is never trimmed, because that is where the warning that decides
  the next step lives;
- images, MCP results with non-text blocks, commands that read the hook's own output folder,
  and commands containing `# no-cap` pass through untouched;
- the tool output shape is preserved: only the strings are replaced;
- failed commands are never touched: `PostToolUse` fires only on success;
- any internal error makes the hook exit 0 without output, so it can never break a result;
- every trim is appended to `_log.jsonl` (chars before and after), so you can measure what it
  saved.

## Example

A synthetic `make all` log of 561 lines (21,342 chars) whose only error is on the last line.
Natively it would go inline in full and be resent on every later turn. With the hook, the
model gets 7,257 chars:

```text
[build] compiling module_000.c ... ok
[build] compiling module_001.c ... ok
...                                    (first 4,000 chars)

[... output_cap: 14342 characters trimmed from the middle; full output in
<temp>/cc-output-cap/20261122_093604_Bash_xample01.txt - read it with offset/limit ...]

...                                    (last 3,000 chars)
[build] compiling module_559.c ... ok
[build] ERROR: undefined reference to `parse_config' in main.o
```

The error line survives, and the middle 14,342 chars stay one `Read` away instead of riding
along in every request. (The marker is on one line in real output; it is wrapped here.)

## Install

Python 3.8+ and the standard library only. From your project's root, no clone needed:

```sh
curl -fsSL --create-dirs -o .claude/hooks/output_cap.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/output_cap.py
```

On Windows PowerShell type `curl.exe` instead of `curl`. Then register it in
`.claude/settings.json`:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Bash|PowerShell|mcp__.*",
        "hooks": [
          {
            "type": "command",
            "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/output_cap.py\"",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Use `python3` instead of `python` if that is the name of the interpreter on your system.

## Settings

| environment variable | default | meaning |
|---|---|---|
| `OUTPUT_CAP_CHARS` | `12000` | trim when stdout + stderr is longer than this |
| `OUTPUT_CAP_DIR` | `<system temp>/cc-output-cap` | where full outputs and `_log.jsonl` go; `.txt` files older than 7 days are deleted on the next trim |

To get one specific output in full, add `# no-cap` to the command, or read the saved file with
`Read` and `offset`/`limit`.

## Measure your own context growth

Guide: [Claude Code context filling up faster](https://marcello00921.github.io/claude-code-context-filling-up-fast/) (the reports, the native limits and both fixes).

`context_growth.py` reads the session transcripts Claude Code keeps on your machine
(`~/.claude/projects/**/*.jsonl`) and prints one row per Claude Code version: model calls,
context growth per call (input + cache read + cache write tokens), average and largest context,
and the size of Bash and PowerShell results. It is the method of
[anthropics/claude-code#118276](https://github.com/anthropics/claude-code/issues/118276), where
sessions grew about 3x faster per call from 2.1.351 on, mostly from larger Bash results.

```sh
curl -fsSL -o context_growth.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/context_growth.py
python context_growth.py              # last 7 days, main thread only
python context_growth.py --days 30 --sidechains --json
```

Real output from one Windows machine, last 4 days, main thread only (19 December 2026):

```text
version        calls  growth/call   avg ctx   max ctx  Bash n  median     p90  >10,000
--------------------------------------------------------------------------------------
2.1.341       10,359        1,984    97,044   339,593   7,862     740   5,263     1.1%
2.1.351       17,065        2,086   104,832   318,629  12,543     755   5,351     1.3%
```

On this machine Bash results already pass through an output cap, and growth per call barely
moved between the two versions; the issue reports about 1,600 before 2.1.351 and 4,804 on it.
That is one machine and not a controlled comparison. Run it
before and after you install `output_cap.py`, upgrade, or add a rule to `CLAUDE.md`, and compare
growth per call and the `>10,000` column. It reads only token counts and result sizes and never
prints message content. Standard library only; it uses `CLAUDE_CONFIG_DIR` if you set one.

## Platform notes

Pure standard library, and it works the same on Windows, macOS and Linux. CI runs the suite on
Windows and Ubuntu (Python 3.10 and 3.13) and macOS (Python 3.13) on every push. The hook depends on Claude Code's `updatedToolOutput` field for
`PostToolUse`: Claude Code ignores a value that does not match the built-in tool's output shape
and uses the original output.

## Tests

```sh
python -m unittest -v
```

The suite covers the hook's decision and the real hook path (JSON on stdin, JSON on stdout,
rc 0, nothing printed for invalid input), and `context_growth.py` on synthetic transcripts
(each message id counted once, compaction drops not counted as growth, sub-agents only on
request, message content never printed).

## License

MIT, see [LICENSE](LICENSE).
