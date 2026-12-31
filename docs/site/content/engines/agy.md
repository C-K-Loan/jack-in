---
title: "Antigravity CLI engine (--engine agy)"
description: "How cct runs Antigravity CLI: the launch command, resume and identity, model flags, send check and known limits."
---

Start Antigravity CLI with `cct helper --engine agy`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: newest conversation, not by id.

## What it is

`agy` is Google's Antigravity command line agent. You install it and log in yourself; `cct engines agy` says whether cct can find it and a login. Screen and version notes were captured on: not verified.

## How cct runs it

```sh
agy [--model <m>] [--dangerously-skip-permissions]
agy --continue                  # resume
```

A first run folder trust question is accepted automatically by the spawn.

## Resume and identity

cct cannot capture the conversation id. Resume continues the newest conversation, so two agents in one folder can cross. `cct ls` warns about this.

## Model flags

`--model <model>`. cct does not know where it keeps its login, so `cct engines` reports it as unknown.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- Screen markers are from observation and are not verified against a pinned version.
- cct does not set up its MCP tools for Antigravity CLI, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a Antigravity CLI agent?

```sh
cct helper --engine agy
```

### How do I choose the model for Antigravity CLI?

Pass the model flag on spawn:

```sh
cct helper --engine agy -m <model>
```

### How do I resume a Antigravity CLI agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
