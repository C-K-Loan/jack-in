---
title: Engines
description: "What an engine is, how to pick one per spawn and which engines cct can run."
---

# Engines

An **engine** is the coding CLI that runs inside an agent's tmux session. You install it and log
in yourself. Pick one per spawn with `--engine <name>` (default `claude`); `cct engines` says
whether each one is installed and signed in.

**Send check** is how strong the proof is that a message reached the agent. `transcript`: cct
finds your text in the engine's own session store. `screen`: cct can only see that the screen went
busy, which cannot tell your turn from one already running.

| Engine | Send check | Resume | `--yolo` passes | Captured on |
|---|---|---|---|---|
| [`claude`](/engines/claude) (reference) | transcript | by id | `--dangerously-skip-permissions` | socket send needs 2.1.224+ |
| [`codex`](/engines/codex) | transcript once the conversation id is known | by captured id | `--dangerously-bypass-approvals-and-sandbox` | 0.174.0 (send check) |
| [`opencode`](/engines/opencode) | transcript once the session is known, else screen | by id, else fresh (reported) | no flag | 1.19.x |
| [`dummy`](/engines/dummy) | transcript | by id | claude-shaped fake | ships with cct |
| `vibe` | transcript | by id, else fresh | `--auto-approve` | 3.2.3 |
| `gemini` | screen | by id | `--approval-mode yolo` | 0.70.0 |
| `qwen` | screen | by id | `--approval-mode yolo` | 0.28.4 |
| `pi` | screen | by id | no flag: **pi never asks** | 1.6.0 |
| `goose` | screen | by name | no flag (goose's own mode) | 1.60.2 |
| `aider` | screen | from its history file | `--yes-always` | 0.86.2 |
| `crush` | screen | **no**: starts fresh | `-y` | 0.102.0 |
| `agy` | screen | newest conversation, not by id | `--dangerously-skip-permissions` | not verified |

"Captured on" is the engine version the screen markers were recorded from. Other versions may be
read wrongly. The automated tests use fixtures, stubs and captured screens, not live models.

Account switching works for `claude` and `codex`. The idle reaper only stops `claude` sessions
(and the dummy).

## Replacing the binary

`CCT_ENGINE_CMD_<NAME>` replaces the launch binary for an engine. It is split like a shell
command line but run without a shell, is read again on every launch, and cct prints a notice each
time.
