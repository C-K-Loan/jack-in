---
title: "pi engine (--engine pi)"
description: "How cct runs pi: the launch command, resume and identity, model flags, send check and known limits."
---

Start pi with `cct helper --engine pi`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: by id.

## What it is

`pi` is the pi coding agent (npm `@earendil-works/pi-coding-agent`). You install it and log in yourself; `cct engines pi` says whether cct can find it and a login. Screen and version notes were captured on: 1.6.0.

## How cct runs it

```sh
pi --session-id <uuid> [--model <m>]
pi --session <uuid>             # resume
```

cct starts it in the project directory.

## Resume and identity

cct mints the id at spawn. Resume is by id while pi still holds the session file.

## Model flags

`--model <model>`. Provider keys are in pi's own `~/.pi/agent/auth.json`.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- **pi never asks before running a tool.** There is no approval mode, so `--yolo` changes nothing. Run it only where that is acceptable.
- cct does not set up its MCP tools for pi, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a pi agent?

```sh
cct helper --engine pi
```

### How do I choose the model for pi?

Pass the model flag on spawn:

```sh
cct helper --engine pi -m <model>
```

### How do I resume a pi agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
