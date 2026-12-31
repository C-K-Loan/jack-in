---
title: "goose engine (--engine goose)"
description: "How cct runs goose: the launch command, resume and identity, model flags, send check and known limits."
---

Start goose with `cct helper --engine goose`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: by name.

## What it is

`goose` is Block's open source agent. You install it and log in yourself; `cct engines goose` says whether cct can find it and a login. Screen and version notes were captured on: 1.60.2.

## How cct runs it

```sh
goose session --name <id> [--model <m>]
goose session --resume --name <id>   # resume
```

cct sets `GOOSE_TELEMETRY_OFF=1` so the first run usage data question cannot park a detached spawn.

## Resume and identity

cct names the goose session with its own id and resumes by that name, if goose's session database still holds it.

## Model flags

`--model <model>`. The provider comes from goose's own config.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- There is no bypass flag: the approval mode is `GOOSE_MODE` or goose's config, so `--yolo` passes nothing.
- goose paints plain text while a reply streams; cct treats recent output as working.
- cct does not set up its MCP tools for goose, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a goose agent?

```sh
cct helper --engine goose
```

### How do I choose the model for goose?

Pass the model flag on spawn:

```sh
cct helper --engine goose -m <model>
```

### How do I resume a goose agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
