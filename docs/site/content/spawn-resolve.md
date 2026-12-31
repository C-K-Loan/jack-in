---
title: Spawn & resolve
description: "How cct turns one word into an action: spawn a role, attach to a live session, resume a dormant one or start fresh."
---

# Spawning and the resolve ladder

cct turns a single word into the right action with a fixed, predictable ladder. `cct <word>`
resolves in this order:

1. **role**: a bare role (`dev`, `manager`, `reviewer`, …) in a project directory spawns a new
   agent for that project+role.
2. **live**: an existing live session by that name → attach.
3. **dormant**: a mapping with a recorded uuid but no live session → resume the *same*
   conversation.
4. **fresh**: otherwise, spawn fresh.

`cct <project> <role>` is the explicit two-word form (cwd becomes `~/Agent/<project>` if it exists).
A first word that is a near-miss of a known subcommand (e.g. `cct sedn`) is treated as a **typo**:
cct suggests the command and refuses, rather than silently spawning an agent named `sedn`.

## Spawn flags

```
--engine <e>        which engine (see Engines); default claude
-m/--model <model>  model override
--effort <e>        reasoning effort (only engines that have the concept)
--project <repo>    explicit project (overrides inference from $PWD)
--cwd <abs>         absolute working directory
--fleet <f>         fleet tag (drives who / broadcast / restore grouping)
--role <r>          which role documents a new agent reads first (`cct roles`)
-a/--account <x>    subscription account (see Accounts)
--new / --fresh     force a fresh session even if a dormant one exists
--yolo              skip permission prompts for this spawn
-d/--detach         do not attach
--brief "<msg>"     deliver a first message once the agent is ready
--tag <t>           attach a session tag (repeatable)
--ttl <dur|none>    kill and archive after a while (test names default to 2h)
--host <alias>      spawn on another host; --local pins this one
--mcp               give the session cct's MCP tools
--pty / --no-pty    run the engine under cct's PTY supervisor (default for new agents)
```

`claude`, `codex` and `opencode` agents get cct's MCP tools by default (`CCT_MCP_DEFAULT=off`
opts out).

## The mapping-before-tmux contract

For every spawn, cct generates the uuid up front and writes the session **mapping** to disk before
starting tmux. Everything after `new-session` (the in-TUI rename, the status pills) is best-effort
cosmetics that can never break the spawn or strand an agent. This is why a crash mid-spawn leaves no
orphan and no half-written state.

A new agent starts in `CCT_ROOT` (default `~/Agent`) when that directory exists, otherwise in the
directory you run `cct` from; `--cwd` and `--project` override it. A `~/Agent` that exists but is
write-locked is refused: pass one of the two flags.

## Cheap sub-agents on Mistral models

Mistral models run through the opencode engine:

```
cct helper --engine opencode -m mistral/mistral-large-latest --fleet <fleet> --detach
```

A `mistral/` model reads a key file under `~/.cct/keys/` (a per-fleet file if present, else the
shared one, mode 600). You create these files; if one is missing the spawn refuses and names it.
`CCT_MISTRAL=off` turns the special handling off.
