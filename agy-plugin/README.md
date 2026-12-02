# trimtok — Antigravity plugin

Makes Antigravity CLI actually use [trimtok](../../README.md) instead of merely
seeing its MCP tools.

## What it does

| Lever | Deterministic? | What happens |
| --- | --- | --- |
| `PreToolUse` hook on `run_command` | **yes** | Allowlisted PowerShell commands are rewritten to run through `trimtok` compression; exit code is preserved and the raw original lands in CCR |
| `skills/trimtok-compress` | model-driven | Teaches the agent to compress big files / tool results first and pull the raw text back from CCR only when needed |

Antigravity hooks cannot rewrite a tool result *after* it ran (`PostToolUse`
returns `{}`), so `PreToolUse.overwrite` is the only deterministic lever — that
is what the hook uses.

## Install

```bash
agy plugin validate --strict ./agy-plugin
agy plugin install ./agy-plugin
agy plugin list
```

The MCP server itself is registered separately (and already is on this machine):

```bash
trimtok install        # or: trimtok mcp  (stdio JSON-RPC)
```

This plugin deliberately does **not** bundle `mcp_config.json`: the server is
already registered globally, and a second copy would double the tool schemas in
every prompt.

## Verify it is working

```bash
# 1. hook is loaded
agy -p "run: git status"        # then inside the TUI: /hooks

# 2. telemetry proves the hook fired (surface must be "agy-hook")
tail -3 ~/.trimtok/usage.jsonl

# 3. savings
trimtok gain --days 1
```

A wrapped command writes a row like:

```json
{"hook":"terminal","surface":"agy-hook","cmd":"git","gate":"ok",
 "before":48120,"after":3120,"saved":45000,"shape":"repeat","version":"5.10.0"}
```

## Safety

- Fails open: any hook error, bad stdin or unknown tool emits
  `{"decision":"allow"}` and exits 0. (Antigravity blocks a tool call when a
  hook fails, so this matters.)
- Skips interactive / long-running / streaming commands: `npm run dev`,
  `* --watch`, `Start-Process`, `Read-Host`, `tail -f`, `git commit` without
  `-m`, `git rebase -i`, `python -i`, …
- Skips anything already mentioning `trimtok` (no double wrapping).
- Kill switch for one session: `TRIMTOK_AGY_DISABLE=1`.
- Tune the threshold: `TRIMTOK_AGY_MIN_CHARS` (default `2048`).

## Known limits

- Output is buffered until the command finishes (needed to compress it), so
  long builds lose live streaming — that is why they are skipped by default.
- The nested PowerShell adds ~0.5–1s of startup per wrapped command.
- PowerShell-native exit codes survive; PowerShell *cmdlet* failures inside a
  successful script are reported as `exit 0` (same as Antigravity itself).
