---
title: "Crush engine (--engine crush)"
description: "How cct runs Crush: the launch command, resume and identity, model flags, send check and known limits."
---

Start Crush with `cct helper --engine crush`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: none, it starts fresh.

## What it is

`crush` is Charm's terminal coding agent. You install it and log in yourself; `cct engines crush` says whether cct can find it and a login. Screen and version notes were captured on: 0.102.0.

## How cct runs it

```sh
crush [-y]
```

cct starts it in the project directory with no extra arguments.

## Resume and identity

**There is no resume.** Starting a dormant crush agent starts a new conversation in the same directory.

## Model flags

cct has no model flag for Crush: `--model` is refused. Choose the model in `crush.json`.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- Earlier context is lost on restart. Ask the agent to write down what matters.
- A choice dialog reads as `blocked`.
- cct does not set up its MCP tools for Crush, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a Crush agent?

```sh
cct helper --engine crush
```

### How do I choose the model for Crush?

cct has no model flag for Crush. Set the model in `crush.json`.

### How do I resume a Crush agent?

You cannot: Crush starts a new conversation each time.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
