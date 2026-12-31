---
title: Branch & backup
description: "Fork a conversation with cct branch and snapshot cct's state with cct backup."
---

# Branching and backup

## Branch a conversation

```
cct branch <topic> ["<question>"] [--from <parent>] [--cwd <dir>]
                   [--as <final-name>] [--no-brief] [--new]
```

Branching forks a new session from a parent conversation to explore a sub-topic without derailing
the parent. The branch is a first-class session with its own name (`<parent>` + `<topic>`), mapping,
and lineage recorded (`is_branch`, `parent`, `topic`). Legacy branch-shaped mappings (those with
only the branch fields and no uuid/engine) remain parseable forever.

A fork **inherits the parent's context**: its account (both the recorded field and the config-home
the process actually launches on) and its fleet, so a branch of an account-b agent runs on account b
instead of quietly spending the default account's quota. It also inherits the parent's cwd; pass
`--cwd <dir>` for the one thing that often differs per branch. `--cwd` must be an absolute path that
exists: a typo refuses rather than silently reparenting the fork. The model, the cct tools and the
command the parent was launched with come along too, and a fork of a time-boxed agent gets the time
its parent has left.

A fork runs inside every limit of its parent (container cell, sandbox) or it is refused; `--cwd`
cannot take it across a cell's wall, or into an org whose sandbox is off or allows more. A refused fork leaves no copy of the conversation and no name
behind. The fork belongs to the agent that asked for it (`cct wait --children`), which with
`--from` need not be the agent it was copied from.

`<topic>` is normalized first (lowercased, spaces become hyphens), and the resulting
`<parent>-branch-<topic>` is capped at 64 characters like any other session name.

### Naming the clone yourself

```
cct branch <topic> --as <final-name>       name the fork at birth
```

`--as` names the fork's tmux session, mapping and in-TUI title the final name **from the moment it
is created**, instead of minting `<parent>-branch-<topic>` and renaming afterwards. That is not
just shorter: a rename has an in-TUI half that can be swallowed, and a fork with no rename step
cannot enter that failure mode at all. `<topic>` is still required: it labels the fork's context;
`--as` overrides the name only.

Because the name is yours to choose, it goes through the same gates as any other new session name:
the reserved-name and character rules, the 64-character cap (measured on the final name), the
near-miss check, and the refusal to reuse a name a rename moved a live conversation away from.
All of them run **before** anything is forked, and `--new` overrides the last two.

### Cloning without a first message

```
cct branch <topic> --no-brief              fork an idle clone that waits
```

**What a fork actually inherits.** The parent's whole transcript, copied under the fork's own id.
Where no copy is made (`--cwd` elsewhere, `CCT_FORK_FULL_HISTORY=off`, an unreadable parent),
`--fork-session` is the fallback: it gives the branch the parent's context back to the parent's **last compaction boundary** (the same context a plain resume loads)
in its own transcript. Once Claude Code compacts, earlier history survives only as
compaction's own summary, and cct has no control over that. `cct branch` prints the boundary
at fork time (`context from parent turn N of M`), so what you got is visible when you fork
rather than discoverable weeks later. A parent that has never compacted really does carry
everything, and the line says so.

`--no-brief` forks the session with the parent's context but injects nothing: the clone boots
to an idle prompt and waits for you. No `<question>` is needed with this flag.

Put together, one line clones an agent:

```
cct branch demo --as demo-clone --no-brief --from team-lead
```

**Wait for the clone's pane to render before sending to it.** A first send to a session that is
still booting can be delivered twice.

## Backup

```
cct backup [--dest <path>]
```

`backup` snapshots cct's state (mappings, the message bus, heartbeats, status, the fleet→account
map) into a timestamped archive. It is read-only with respect to live state (it never mutates what
it copies). Use it before a risky migration or to move a machine's fleet to another host.
