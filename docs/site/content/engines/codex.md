---
title: Codex
description: "Run Codex agents under cct: spawn options, effort levels and resume."
---

# Codex (`codex`)

```sh
cct builder --engine codex --effort <level>
```

- **Identity**: codex picks its own conversation id; cct captures it.
- **Resume**: by the captured id, and refused without one. `--last` resumes codex's newest
  conversation instead, which can cross sessions.
- **Send check**: the rollout transcript once the id is known.
- **Accounts**: one `CODEX_HOME` per account: `cct account add <x> --engine codex`.
- **MCP tools**: a fresh codex agent is launched with `--no-daemon -c mcp_servers.cct.*`; your
  `~/.codex/config.toml` is never written. A codex without `--no-daemon` launches without the
  tools and says so. Opt out with `CCT_MCP_DEFAULT=off`.
- **Dialogs**: codex's startup dialogs are read as `blocked`, and a send does not type into them.
- **Human drafts**: a half-typed line in the composer is detected and never typed over.
- **Context size**: shown in `cct ls --json` and the dashboard.
- **Idle reaper**: never stops a codex session.
