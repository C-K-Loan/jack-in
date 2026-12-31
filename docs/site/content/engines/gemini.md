---
title: "Gemini CLI engine (--engine gemini)"
description: "How cct runs Gemini CLI: the launch command, resume and identity, model flags, send check and known limits."
---

Start Gemini CLI with `cct helper --engine gemini`; {{product}} runs it in a named tmux session, sends to it and watches its screen. Resume: by id.

## What it is

`gemini` is Google's coding CLI. You install it and log in yourself; `cct engines gemini` says whether cct can find it and a login. Screen and version notes were captured on: 0.70.0.

## How cct runs it

```sh
gemini --skip-trust --session-id <uuid> [-m <m>] [--approval-mode yolo]
gemini --skip-trust --resume <uuid>   # resume
```

`--skip-trust` keeps the folder trust dialog from parking a detached spawn. cct also points `GEMINI_CLI_SYSTEM_SETTINGS_PATH` at a settings file that turns self update off.

## Resume and identity

cct mints the conversation id and records it at spawn. Resume needs Gemini to still hold the session file; Gemini deletes a session that never got a message, and cct then starts fresh and says so.

## Model flags

`-m <model>`. Login is Gemini's own Google login or `GEMINI_API_KEY`.

## Send check

**Screen.** cct can only see that the screen went busy. That cannot tell your turn from one already running, so treat a confirmation as weaker than a transcript check ([Verified delivery](/model/verified-delivery)).

## Known limits

- A tool permission dialog reads as `blocked`.
- cct does not set up its MCP tools for Gemini CLI, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a Gemini CLI agent?

```sh
cct helper --engine gemini
```

### How do I choose the model for Gemini CLI?

Pass the model flag on spawn:

```sh
cct helper --engine gemini -m <model>
```

### How do I resume a Gemini CLI agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
