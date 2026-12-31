# cc-output-cap

[![tests](https://github.com/Marcello00921/cc-output-cap/actions/workflows/tests.yml/badge.svg)](https://github.com/Marcello00921/cc-output-cap/actions/workflows/tests.yml)

**See what makes your Claude Code sessions grow, then trim it.** Four scripts read the transcripts
already on your machine. One hook trims large tool output. None of them
uses the network.

![The growth table for four Claude Code versions, then a 21,902-character build log cut to 7,196 with its last-line error kept](docs/demo.gif)

**Look first.** Nothing to install or configure (Python 3.8+):

```sh
curl -fsSL -o context_growth.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/context_growth.py
python context_growth.py --days 1
```

On Windows PowerShell type `curl.exe` instead of `curl`. If your system only has `python3`, use that name.

**Then install the plugin.** It turns the hook on in every project and adds `/cc-output-cap:growth`,
the same table inside Claude Code. In your terminal (Claude Code 2.1.292 or later):

```sh
claude plugin install cc-output-cap --marketplace Marcello00921/cc-output-cap
```

Restart Claude Code, then [check that it is on](#check-that-it-is-on).

| your question | run |
|---|---|
| Why does my context grow so fast? | [`context_growth.py`](#measure-your-own-context-growth) |
| Are the extra tool calls new work, or the same output again? | [`repeated_work.py`](#check-whether-the-extra-output-is-new) |
| Would a 1-hour cache save me money on subagents? | [`subagent_cache_ttl.py`](#price-a-1-hour-cache-for-your-subagents) |
| Are my messages being copied into subagents? | [`forwarded_messages.py`](#count-messages-copied-into-subagents) |
| How do I stop a 20,000-character log from riding along in every request? | [the hook](#install) |
| Why can't Claude see the last lines of a failed test run? | [keep-tail mode](#keep-the-end-when-a-command-fails) |

The table in the picture is real output from one Windows machine that runs agents day and night
(two days up to 26 December 2026), with the wait shortened. The work differed between versions, so it
shows where to look, not which version is better. The build log is synthetic; its two sizes were read
in Claude Code 2.1.354 sessions without and with the plugin.

## The problem

Every tool result stays in the conversation and is sent again on every following turn. A
20,000-character build log costs those tokens on every later request in the session. Claude
Code has a native limit, but it leaves a gap:

| output size (valid Bash result) | native Claude Code (checked on 2.1.354) | with this hook (default cap 12,000) |
|---|---|---|
| up to 12,000 chars | inline | inline |
| 12,000 to about 30,000 | **inline, in full** | head 4,000 + tail 3,000 + path to the full file |
| above about 30,000 | file + preview of the **first ~2,000 chars only** | same as native: the hook's replacement is ignored |
| above about 10,000, **command failed** | **first ~10,000 chars only**, no file | same as native, unless [keep-tail mode](#keep-the-end-when-a-command-fails) is on |

In logs the error is usually at the end, so a head-only preview often hides the line you need.
`bashOutputMaxChars` accepts 4,000 to 128,000, so it can lower the ceiling, but above it Claude
still gets a head-only preview of about 2,000 chars ([docs](https://code.claude.com/docs/en/settings-reference#bashoutputmaxchars)).

For MCP tools the hook trims text results above the cap. That is far below the native
`MAX_MCP_OUTPUT_TOKENS` default of 25,000 tokens.

## What the hook does

- stdout above the cap: head, a marker with the path of the full output, and tail;
- stderr up to 7,000 chars is never trimmed, because that is where the warning that decides
  the next step lives;
- images, MCP results with non-text blocks, commands that read the hook's own output folder,
  and commands containing `# no-cap` pass through untouched;
- the tool output shape is preserved: only the strings are replaced;
- failed commands are not touched, because `PostToolUse` fires only on success;
  [keep-tail mode](#keep-the-end-when-a-command-fails) covers them;
- it costs one Python start per matching tool call: median 0.26 s on one busy Windows machine;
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

As a plugin, for every project (needs Python 3.8+ as `python` or `python3` on your PATH):

```sh
claude plugin install cc-output-cap --marketplace Marcello00921/cc-output-cap
```

On a Claude Code older than 2.1.292, run `/plugin marketplace add Marcello00921/cc-output-cap` and then
`/plugin install cc-output-cap@cc-output-cap` inside it. On Windows the plugin's hook needs Git Bash (it
comes with Git for Windows) or PowerShell 7. To remove it: `claude plugin uninstall cc-output-cap`.

### Check that it is on

Restart Claude Code and paste this prompt:

> Run this with the Bash tool: `python -c "print('x' * 20000)"`

The result Claude gets has `output_cap: 13000 characters trimmed from the middle` in it. From then on,
`/cc-output-cap:growth` also says how many characters the hook has kept out.

### Copy into one project

Without the plugin, from your project's root:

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

## Keep the end when a command fails

When a command fails, Claude Code 2.1.354 gives the model the first 10,000 characters and drops the rest.
A test suite prints its summary last, so the summary is what goes missing
([claude-code#116911](https://github.com/anthropics/claude-code/issues/116911)). No hook can bring it back
afterwards. Keep-tail mode, off by default, saves it beforehand: it adds a pipe to test and build commands.

```sh
pytest -q                                                                # what Claude asks for
set -o pipefail; pytest -q 2>&1 | python .../output_cap.py --keep-tail   # what runs
```

Up to 9,500 bytes pass through unchanged. Above that, Claude gets the first 4,000 bytes, the path of the full
output and the last 3,000. The exit code is still the command's own.

The same script, 6,000 numbered lines and then `THE REAL END`, in real 2.1.354 sessions on Windows:

| | characters Claude got | `THE REAL END` | full output on disk |
|---|---|---|---|
| exit 3, mode off | 10,040 | missing | no |
| exit 3, mode on | 7,179 | there | yes |
| exit 0, mode on | 7,167 | there | yes |

To turn it on, add this to `~/.claude/settings.json`, or to `.claude/settings.json` for one project:

```json
{ "env": { "OUTPUT_CAP_KEEP_TAIL": "1", "PYTHONUNBUFFERED": "1" } }
```

The second variable is for Python scripts. Without it Python holds back the last lines of stdout, so a traceback can
land before them and miss the final 3,000 bytes. Leave it out if you don't run Python.

The plugin already has the hook it needs. If you [copied the script](#copy-into-one-project), also register it
under `PreToolUse`, next to `PostToolUse`:

```json
"PreToolUse": [
  {
    "matcher": "Bash",
    "hooks": [
      {
        "type": "command",
        "command": "python \"$CLAUDE_PROJECT_DIR/.claude/hooks/output_cap.py\"",
        "timeout": 10
      }
    ]
  }
]
```

### If you allow only some commands

The hook never approves anything: Claude Code checks the rewritten command against your rules. In the tests, a
`deny` rule for the command still blocked it, and `"allow": ["Bash"]` needed nothing else. With a narrow rule
such as `Bash(pytest *)`, the two added parts need approval too, so an unattended session is refused. This
prints the two rules to add to `permissions.allow`:

```sh
python .claude/hooks/output_cap.py --tail-rules
```

The second rule contains the script's full path. A plugin's path changes with each version, so with narrow rules
the copied script is the better choice.

### Limits

- **One command at a time.** It handles a single test or build command (`pytest`, `npm`, `make`, `cargo`, `go`,
  `python` and the others in `RUNNERS`), with `cd somewhere &&` in front if needed. Commands with other pipes,
  `&&`, `;`, redirects, `$(...)` or several lines run as they are, and so do background commands.
- **A process left behind holds the call.** If the command exits but leaves a server writing to the same output,
  the call waits for that server too, as with any pipe. Add `# no-cap` to those commands.
- **Output is merged and late.** stderr goes into stdout, and nothing shows between the first 4,000 bytes and the end.
- **The command runs in a subshell**, as in any pipe: a variable it sets doesn't carry over. The `cd` in front does.
- **Another hook that rewrites commands** can win over this one: Claude Code
  [doesn't merge rewrites](https://code.claude.com/docs/en/hooks-guide#limitations).
- It covers the Bash tool, not PowerShell. It adds two Python starts to each command it rewrites. I haven't tried
  it in auto mode.

## Settings

| environment variable | default | meaning |
|---|---|---|
| `OUTPUT_CAP_CHARS` | `12000` | trim when stdout + stderr is longer than this |
| `OUTPUT_CAP_KEEP_TAIL` | off | `1` turns [keep-tail mode](#keep-the-end-when-a-command-fails) on |
| `OUTPUT_CAP_DIR` | `<system temp>/cc-output-cap` | where full outputs and `_log.jsonl` go; `.txt` files older than 7 days are deleted on the next trim |

`python output_cap.py --report` adds up what the hook has trimmed, from `_log.jsonl`.

To get one specific output in full, add `# no-cap` to the command, or read the saved file with
`Read` and `offset`/`limit`.

## Measure your own context growth

Guide: [Claude Code context filling up faster](https://marcellozamproni.com/claude-code-context-filling-up-fast/) (the reports, the native limits and both fixes).

`context_growth.py` reads the session transcripts Claude Code keeps on your machine
(`~/.claude/projects/**/*.jsonl`) and prints one row per Claude Code version: model calls,
context growth per call (input + cache read + cache write tokens), average and largest context,
and the size of Bash and PowerShell results. Two more columns show what the model asked for:
`tools/resp` (tool calls per response that uses tools) and `cmd med` (median characters of the Bash
command it wrote; only the length, never the text). Use `--by-model` when a model release falls
inside the period, so it is not read as a version change. It is the method of
[anthropics/claude-code#118276](https://github.com/anthropics/claude-code/issues/118276), where
one user measured sessions growing about 3x faster per call from 2.1.351 on, mostly from larger
Bash results.

Read `growth/call` together with `growth/tool` (the same growth divided by the tool calls). A model
that puts three tool calls in one response grows about three times as much per call for the same tool
work. `read/tool` is the context processed by all the calls divided by the tool calls; it can go down
while `growth/call` goes up. A lower `read/tool` is not a saving by itself: cache writes cost far more
per token than cache reads. The point comes from a user who measured it in
[#118276](https://github.com/anthropics/claude-code/issues/118276): there, growth per call tripled
and growth per tool call stayed almost flat.

```sh
curl -fsSL -o context_growth.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/context_growth.py
python context_growth.py              # last 7 days, main thread only
python context_growth.py --by-model   # one row per version and model
python context_growth.py --by-model --by-atis   # also split by the atis-latch value
python context_growth.py --days 30 --sidechains --json
```

It first says how many transcripts and megabytes it has to read; more than 1 GB can take a minute or
more. In a narrow terminal it hides the less important columns and names them; `--wide` keeps them all.
The last line says how much of your shell output came from the few results above 10,000 characters.
The hook trims those above 12,000.

`--by-atis` splits the rows by the `atis-latch` value Claude Code writes to each transcript (the
server-side experiment header discussed in
[#75607](https://github.com/anthropics/claude-code/issues/75607)); only its first 6 characters are
printed. It shows which value goes with which growth, not that the value causes it.

One Windows machine, Opus 5.5, 16 days up to 22 December 2026, not controlled:

- Six values had at least 200 calls in the same version as the empty value. Their growth per call
  was within 11% of it.
- `f14fa5` could not be compared that way: 14 of its 16 sessions of 8 to 30 calls ran on 2.1.352,
  where there were too few with the empty value. Their median was 4,664 tokens per call; for the
  empty value it was 1,786 over all versions together.
- Short sessions alone mislead: on 2.1.346, `c9b126` had a median of 4,182 against 1,856 for the
  empty value, yet over all its calls on that version the two were 2,501 and 2,549.

Real output from one Windows machine, last 4 days, main thread only (22 December 2026, before the
`growth/tool` and `read/tool` columns were added):

```text
version        calls  growth/call   avg ctx   max ctx  Bash n  median     p90  >10,000  tools/resp  cmd med
-----------------------------------------------------------------------------------------------------------
2.1.349        1,781        2,432   490,022   766,934   1,795     835   5,192     1.0%        1.49      418
2.1.351        6,459        2,068   110,588   353,656   4,706     895   5,830     1.3%        1.21      268
2.1.352        6,277        3,152   510,479   767,138   6,763   1,271   7,184     2.2%        1.64      562
2.1.354        2,737        4,081   123,758   326,716   2,823   2,763   8,244     4.6%        1.84      378
```

Bash results on this machine already pass through an output cap, and the rows still differ. They are
not controlled: the model and the work changed between them, so compare with `--by-model`.

Fixed on 22 December 2026: transcript rows with all-zero usage (API errors, interrupts) made the next
call count its whole context as growth. Re-run older tables before comparing them.
That is one machine and not a controlled comparison. Run it
before and after you install `output_cap.py`, upgrade, or add a rule to `CLAUDE.md`, and compare
growth per tool call and the `>10,000` column. It reads only token counts and result sizes and never
prints message content. Standard library only; it uses `CLAUDE_CONFIG_DIR` if you set one.

## Check whether the extra output is new

A session that reads more is not always wasting it. `repeated_work.py` compares the output of every
tool call, line by line, with what earlier calls in the same session had already shown:

```sh
curl -fsSL -o repeated_work.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/repeated_work.py
python repeated_work.py --days 1
python repeated_work.py --days 7 --by-model
```

It prints tool calls per session, the share that failed, the share that was the same call again, the
share of output `seen before`, and the characters of new output per session.

I used it on 11 recurring prompts run headless on one Windows machine, Opus 5.5 on 2.1.351
(479 sessions) against Opus 5.6 on 2.1.354 (41 sessions), December 2026. Median of the per-prompt
values:

| | 5.5 on 2.1.351 | 5.6 on 2.1.354 |
|---|---:|---:|
| output seen before | 4.5% | 4.0% |
| new output per session | 1x | 2.9x |
| tool calls per session | 1x | 1.3x |

So there the growth was mostly new material, not repeats. Those runs also took 1.44 times as long
(95% interval 1.20 to 2.11), and I found no sign that more of them finished. The rise in tool calls
is the weakest row: with only the 7 prompts that have 3 or more sessions on each side it is 1.09x
(0.92 to 1.51), while new output is still 2.40x (1.87 to 3.43). Read `seen before` as a floor: a repeat
that comes back in another format is missed. Counting runs of 8 words instead of lines gave 15% and
18% on the same sessions, and the same 2.8x to 2.9x more new text. Model and version changed on the
same day, so this cannot tell them apart.

It covers the main thread only: work done inside subagents is not counted. It cannot tell whether
the new output was needed or the task came out better. Reading a file again
after an edit also counts as seen before, and that can be the right thing to do.

## Count messages copied into subagents

Since about 2.1.347, subagents can start with your recent messages to the main session placed
before their own prompt, and can get them again when they are resumed
([#118256](https://github.com/anthropics/claude-code/issues/118256),
[#118552](https://github.com/anthropics/claude-code/issues/118552)). Whether it happens depends on
the permission mode of the main session
([#119180](https://github.com/anthropics/claude-code/issues/119180)).

`forwarded_messages.py` shows if it happens to you, with one row per version, mode and kind of subagent:

```sh
curl -fsSL -o forwarded_messages.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/forwarded_messages.py
python forwarded_messages.py             # last 30 days
python forwarded_messages.py --days 0    # everything
```

On one Windows machine (desktop app, December 2026), from 2.1.347 on, leaving out the built-in
WebFetch, Explore and guide subagents:

| mode of the main session | subagents with copied messages |
|---|---:|
| `auto` | 196 of 202 |
| `auto`, started by the Workflow tool | 0 of 86 |
| `bypassPermissions` | 0 of 93 |

That is normal work, not a controlled test. The script also counts the built-in
subagents, so its totals are larger. In #119180, `manual` and `acceptEdits` gave no copies,
and from 2.1.354 on neither did subagents limited to Read, Grep and Glob. There is no setting to
turn the copies off as of 2.1.358. The script prints counts and never message content.

## Price a 1-hour cache for your subagents

Subagents write 5-minute cache by default, so a subagent that waits longer than that writes its
context again on the next request
([#120261](https://github.com/anthropics/claude-code/issues/120261)). `subagentPromptCacheTtl: "1h"`
avoids it, but then every cache write costs 2x the input price instead of 1.25x.

`subagent_cache_ttl.py` prices the requests in your own transcripts both ways, one row per agent type:

```sh
curl -fsSL -o subagent_cache_ttl.py https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/subagent_cache_ttl.py
python subagent_cache_ttl.py             # last 30 days
python subagent_cache_ttl.py --days 0    # everything
```

A negative `1h vs 5m` means 1 hour is cheaper for that type. On one Windows machine (subagents up to
25 December 2026, mostly Opus 5.5, list prices, cache reads and writes only):

| cache they ran on | started by | subagents | paused 5 to 60 min | 1h vs 5m |
|---|---|---:|---:|---:|
| 5 minutes | Agent tool | 415 | 26% | -23% |
| 5 minutes | Workflow tool | 423 | 9% | +32% |
| 1 hour | Agent tool | 3,557 | 18% | -1% |
| 1 hour | Workflow tool | 11,329 | 6% | +26% |

It is a simulation: no subagent ran both ways, and list prices are not the weekly limit of a
subscription. The script prints counts, prices and agent type names, never message content.

## Platform notes

Pure standard library, and it works the same on Windows, macOS and Linux. CI runs the suite on
Windows and Ubuntu (Python 3.10 and 3.13) and macOS (Python 3.13) on every push. The macOS job
uses an Intel machine, because GitHub is short of Apple silicon ones and was cancelling the job
before any test ran. Nothing in the code depends on the processor.

The hook depends on Claude Code's `updatedToolOutput` field for `PostToolUse`: Claude Code ignores a value that does not match the built-in tool's output shape
and uses the original output.

## Tests

```sh
python -m unittest -v
```

The suite covers the hook's decision and the real hook path (JSON on stdin, JSON on stdout,
rc 0, nothing printed for invalid input), `context_growth.py` on synthetic transcripts
(each message id counted once, compaction drops not counted as growth, sub-agents only on
request, message content never printed), `forwarded_messages.py` (the mode in force when the
subagent started, repeated copies, message content never printed), `subagent_cache_ttl.py`
(both prices around a pause, the pause limits, each message id counted once, message content never
printed). It also runs the plugin's hook command as written in `hooks.json`, and the steps of this page.

## License

MIT, see [LICENSE](LICENSE).
