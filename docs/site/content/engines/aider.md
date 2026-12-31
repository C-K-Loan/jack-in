---
title: "aider engine (--engine aider)"
description: "How cct runs aider: the launch command, resume and identity, model flags, send check and known limits."
---

Start aider with `cct helper --engine aider`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: from its history file.

## What it is

`aider` is a line based pair programming CLI. You install it and log in yourself; `cct engines aider` says whether cct can find it and a login. Screen and version notes were captured on: 0.86.2.

## How cct runs it

```sh
aider --chat-history-file ~/.cct/aider/<id>.md --input-history-file ~/.cct/aider/<id>.input [--model <m>] [--yes-always]
# resume adds --restore-chat-history
```

Every launch also passes `--no-check-update --no-analytics --no-show-release-notes --no-gitignore --no-show-model-warnings`.

## Resume and identity

aider has no session ids, so cct names the history file of the conversation and restores from it.

## Model flags

`--model <model>`. Provider keys are aider's own.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- A yes or no question on the last row reads as `blocked`.
- aider streams plain text; cct treats recent output as working.
- cct does not set up its MCP tools for aider, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a aider agent?

```sh
cct helper --engine aider
```

### How do I choose the model for aider?

Pass the model flag on spawn:

```sh
cct helper --engine aider -m <model>
```

### How do I resume a aider agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
