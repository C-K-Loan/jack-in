---
title: The human gate
description: "The actions reserved for a person, such as switching a model or widening network access, and how the gate checks for one."
---

# The human gate

Some actions are reserved for a person: switching a live agent's model (`cct model`), answering
its prompt (`cct answer`), loosening a [cell](/plugins/cells), widening network access,
[device](/plugins/devices) grants, registering a pane-less identity, and `cct kill` of a tmux
session that is not a cct agent.

The check does not trust environment variables or a claim. It looks at the caller's own process
ancestry and terminal: a command from inside a tmux pane, or detached from any terminal, is
refused, as is anything it cannot determine. Agents may still tighten settings. Audited verbs
record every attempt, allowed or refused.

The dashboard's buttons for `cct answer` and `cct model` are an exception that relies on the
dashboard's own login check. `cct answer` has one more: any local agent may answer a throwaway
agent of the test org `cct-bench` (a `bench` sub-fleet with a live TTL record).

## What it can and cannot stop

It stops an agent that uses `cct` as documented. It does **not** stop a process running as the
same user that sets out to get around it: that process can press the same keys with `tmux`
directly, or run modified code, and the audit files are writable by it. This is true in every
mode.

A real boundary needs something the agent does not control: another user id, or a cell without the
fleet's tmux and terminal sockets. See `docs/ISOLATION.md` and `SECURITY.md`.
