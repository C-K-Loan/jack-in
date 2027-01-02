---
title: "jack-in core: what is always there"
description: "The jack-in core is the engine itself: starting agents, sending them messages, seeing what they do, organizing them and bringing them back. It is always installed and there is nothing to switch on."
---

When you install jack-in you get the whole core. There is no list to choose from and no setting to turn on. [Plugins](/plugins) are extras on top of it; the core works without any of them.

| Core feature | What it does | Commands |
|---|---|---|
| **Spawn** | start an agent by name, on any supported engine | `cct <project> <role>`, `cct up` ([guide](/reference/spawn)) |
| **Send** | give an agent a message and check that it arrived | `cct send`, `cct broadcast` ([guide](/send)) |
| **See** | who is running, what they said, what needs you | `cct ls`, `cct who`, `cct peek`, `cct prompts`, `cct top` |
| **Message log** | every message in one place | `cct log` ([guide](/message-log)) |
| **Reach you** | agents write to you and hand you files to review | `cct send-human`, `cct inbox`, `cct handoff` |
| **Organize** | orgs, fleets and roles | `cct org`, `cct roles` ([guide](/agent-hierarchy)) |
| **Status** | what each agent is working on | `cct agent-status`, `cct set-task` |
| **Keep and bring back** | stop, archive, resume, recover after a crash | `cct kill`, `cct archive`, `cct restart`, `cct recover` |
| **Adopt** | take over a session you started without jack-in | `cct adopt` ([guide](/adopting)) |
| **More than one machine** | the same commands for agents on another host | `host:name`, `cct hosts check` |
| **Health** | check the machine and the install | `cct doctor`, `cct selfcheck`, `cct errors` |

Sandboxing is optional and not part of the core: see [Security](/security).

## The core skills

Five skills teach your agents to use the core: `install-cct`, `cct-spawn`, `cct-send`, `cct-inbox` and `cct-agent-status`. They are instructions for an agent, not extra features: every command above works without them. See [Skills](/skills).

## Core or plugin?

If a `cct` command works with an empty `CCT_PLUGINS` setting, it is core. Everything you have to name in `CCT_PLUGINS` is a plugin. `cct plugins` lists the plugins; core features never appear there.
