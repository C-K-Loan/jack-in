---
title: Claude Code
description: "How cct runs Claude Code, the default engine: conversation id, resume and spawn options."
---

# Claude Code (`claude`)

The reference engine and the default.

- **Identity**: cct chooses the conversation id before launch (`--session-id`) and writes the
  mapping first, so an interrupted spawn leaves nothing orphaned.
- **Resume**: `--resume <id>`. A conversation that rolled into a new transcript file is followed
  ([Resume and identity](/resume-identity)).
- **Send check**: the transcript. Claude Code 2.1.224 or newer also offers a per-session socket that
  cct can use instead of typing.
- **Accounts**: one config home per account (`CLAUDE_CONFIG_DIR`); `cct switch` moves a live
  session without losing the conversation ([Accounts](/accounts)).
- **Extras**: in-TUI rename, `cct compact`, the idle reaper, cct's MCP tools
  (`--mcp-config`, on by default).
- **What cct writes**: it marks the start directory as trusted, adds the
  [kill guard](/model/killguard) hook to the account's `settings.json` (no launch without it), and for bypass launches may
  accept cross-session messages (`CCT_INBOUND_ACCEPT=off` to prevent that).
- **Permissions**: agents ask before acting unless you pass `--yolo`.

```sh
cct reviewer --engine claude -m <model> --cwd /path/to/repo --brief "review the open diff"
```
