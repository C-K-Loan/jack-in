---
title: "Mistral Vibe engine (--engine vibe)"
description: "How cct runs Mistral Vibe: the launch command, resume and identity, model flags, send check and known limits."
---

Start Mistral Vibe with `cct helper --engine vibe`; {{product}} confirms sends from Vibe's own session store and resumes by id.

## What it is

`vibe` is Mistral's coding agent (PyPI package `mistral-vibe`). You install it and log in yourself; `cct engines vibe` says whether cct can find it and a login. Screen and version notes were captured on: 3.2.3.

## How cct runs it

```sh
vibe --add-dir <cct>/etc/roles --session-id <uuid> [--model <m>] [--auto-approve]
vibe --add-dir <cct>/etc/roles --resume <uuid>   # resume, no --model
```

cct turns Vibe's auto update and update checks off for the launch and records the start directory in `trusted_folders.toml` in Vibe's home.

- `cct compact` works.
- Vibe's trust and question dialogs show in `cct prompts`, and the human can answer them with `cct answer`.
- Context size is shown in `cct ls --json` and the dashboard.

## Resume and identity

cct mints the session id at spawn. Resume is by id; if Vibe no longer holds the session, cct starts fresh, says so and names the dropped id. A revive is reported as done only when the tmux session really is live.

## Model flags

`--model <model>` on a new session only. Vibe refuses it on a resume, so cct does not replay it and the session keeps its own model. The key is `MISTRAL_API_KEY` or what `vibe --setup` stored.

## Send check

**Transcript** (Vibe's session store). A long send that Vibe collapses into `[Pasted N characters]` is recognised as cct's own and submitted.

## Known limits

- cct does not set up its MCP tools for Vibe, and `--mcp` is refused. The agent uses the `cct` command line, or you register the server by hand with `cct mcp install` ([Skills](/skills)).
- The idle reaper never stops it, account switching does not apply, and `--effort` is refused.

## Questions

### How do I start a Mistral Vibe agent?

```sh
cct helper --engine vibe
```

### How do I choose the model for Mistral Vibe?

Pass the model flag on spawn:

```sh
cct helper --engine vibe -m <model>
```

### How do I resume a Mistral Vibe agent?

Run `cct <name>` with the name you spawned. The engine is remembered in the mapping, so you do not repeat `--engine`.

## Related

- [All engines](/engines)
- [Spawn and resolve](/spawn-resolve)
- [Send](/send)
- [Resume and identity](/resume-identity)
