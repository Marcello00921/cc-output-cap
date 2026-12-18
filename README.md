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
`bashOutputMaxChars` can only raise the native ceiling (up to 128,000), not lower it.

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

## Platform notes

Pure standard library, and it works the same on Windows, macOS and Linux. CI runs the suite on
Windows and Ubuntu (Python 3.10 and 3.13) on every push; macOS runs too but does not block. The hook depends on Claude Code's `updatedToolOutput` field for
`PostToolUse`: Claude Code ignores a value that does not match the built-in tool's output shape
and uses the original output.

## Tests

```sh
python -m unittest -v
```

The suite covers the hook's decision and the real hook path (JSON on stdin, JSON on stdout,
rc 0, nothing printed for invalid input).

Written up in Portuguese for Brazilian developers: [Claude Code field guide (PT-BR)](https://guia.agrodocai.com.br/).
Related, in Portuguese: [8 habits for spending fewer tokens in Claude Code](https://guia.agrodocai.com.br/claude-code-gastar-menos-tokens/).

## License

MIT, see [LICENSE](LICENSE).
