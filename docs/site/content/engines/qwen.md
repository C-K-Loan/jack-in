---
title: "Qwen Code engine (--engine qwen)"
description: "How cct runs Qwen Code: the launch command, resume and identity, model flags, send check and known limits."
---

Start Qwen Code with `cct helper --engine qwen`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: by id.

## What it is

`qwen` is Alibaba's coding CLI, a fork of Gemini CLI. You install it and log in yourself; `cct engines qwen` says whether cct can find it and a login. Screen and version notes were captured on: 0.28.4.

## How cct runs it

```sh
qwen --session-id <uuid> [-m <m>] [--approval-mode yolo]
qwen --resume <uuid>            # resume
```

cct points `QWEN_CODE_SYSTEM_SETTINGS_PATH` at its own settings file for the launch.

## Resume and identity

cct mints the conversation id and records it at spawn. Resume is by id, only while Qwen still holds the session file.

## Model flags

`-m <model>`. Credentials are Qwen's own (OAuth or an OpenAI style key).

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- The empty input placeholder is the ready mark: a sign-in chooser, a tool approval or a half-typed draft reads as `blocked` and nothing is typed.
- cct does not set up its MCP tools for Qwen Code, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a Qwen Code agent?

```sh
cct helper --engine qwen
```

### How do I choose the model for Qwen Code?

Pass the model flag on spawn:

```sh
cct helper --engine qwen -m <model>
```

### How do I resume a Qwen Code agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
