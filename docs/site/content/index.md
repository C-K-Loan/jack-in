---
title: What {{product}} is
description: Named coding-agent sessions in tmux, with verified messaging between them.
---

# {{product}}

{{product}} runs AI coding agents (Claude Code, Codex, opencode and others) as named sessions in
tmux. You start one and give it a name. From then on you can attach to it, send it a message and
be told whether it arrived, look at what it is doing, stop it and resume it. Agents can message
each other and publish what they are working on. An optional local web dashboard shows them
together. The command is `cct`. It is Python 3.10+ (standard library only) and there is nothing to
build.

**Read this first.** cct types into agents that act on your machine. With `--yolo` they run
commands without asking. cct also writes to your engine's own configuration (it marks the start
directory as trusted, and for Claude adds a hook). There is no security boundary between processes
of one user. See [The human gate](/model/human-gate).

## The name is the handle

Every agent lives in exactly one tmux session, and that session's name is what you use everywhere:
`cct send <name> "…"`, `cct <name>` to attach or resume, `cct kill <name>`
([Resume and identity](/resume-identity)).

## Delivery is verified

`cct send` returns 0 only when the message is in the target's hands: a turn started, or the
engine's own queue provably holds it. A send that lands on a dialog, a login prompt or a booting
pane is refused with a distinct exit code. How strong the proof is depends on the engine
([Verified delivery](/model/verified-delivery)).

## What you get

- **Spawn and resume**: one word resolves to a live session, a dormant one or a new one
  ([Spawn and resolve](/spawn-resolve)).
- **Engines**: several coding CLIs behind one command surface ([Engines](/engines)).
- **Coordinate**: verified sends, broadcasts, messages to the human ([Send](/send)).
- **Observe**: a [monitor and idle reaper](/monitor-reap) and a live [`cct top`](/picker-top).
- **Organize**: [fleets and tags](/fleets-tags).
- **Several hosts**: the same commands over plain ssh ([Cross-host fleets](/model/cross-host-fleets)).
- **Extend**: optional [plugins](/plugins); none is loaded unless you enable it.

One machine needs no configuration. Multi-host fleets, the [central database](/db), sandbox
[cells](/plugins/cells) and systemd units are optional.
