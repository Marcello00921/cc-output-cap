---
name: growth
description: Measure how fast this machine's Claude Code sessions grow their context, per Claude Code version, and what the output cap has trimmed.
disable-model-invocation: true
argument-hint: "[--days N] [--by-model]"
allowed-tools: Bash(python "${CLAUDE_PLUGIN_ROOT}/context_growth.py" *) Bash(python "${CLAUDE_PLUGIN_ROOT}/output_cap.py" --report) Bash(python3 "${CLAUDE_PLUGIN_ROOT}/context_growth.py" *) Bash(python3 "${CLAUDE_PLUGIN_ROOT}/output_cap.py" --report)
---

Run these two commands with the Bash tool, each in its own call. Give the first a timeout of 600000 ms:
a large history takes minutes. Run each command alone, without `||` or `&&`, or it asks for permission.
If `python` is not found, run the same command with `python3`.

```sh
python "${CLAUDE_PLUGIN_ROOT}/context_growth.py" --days 1 $ARGUMENTS
python "${CLAUDE_PLUGIN_ROOT}/output_cap.py" --report
```

Show both outputs as they are, in code blocks. Then say in at most three sentences where to look:

- `growth/tool` is the tokens added per tool call. Compare it between versions before `growth/call`,
  which also rises when a model puts more tool calls in one response.
- The line under the table says how much of the shell output came from a few large results. The hook
  trims results above 12,000 characters.
- The rows are not a controlled comparison: the work differed between versions. Do not say that a
  version is better or worse, and do not guess a cause.
