---
title: "CLI reference: inspect agents and hosts"
description: "Usage for ls, who, peek, log, monitor, top, idle, budget, doctor, errors, agent-status, verify and the other read commands in cct."
---

Run `cct ls` to see your agents and `cct peek <name>` to read what one just said. This page lists every verb that reports on agents and hosts.

## cct ls

Lists live, dormant and adoptable sessions.

```
cct ls [--all [--unscoped]] [--json] [--table|--plain]
cct ls --archived [--json]
cct ls --names [--live] [--remote] [--json]
cct ls [--role r] [--active] [--host h] [--org o] [--fleet f] [--no-subfleets]
cct ls --no-fleet [--json]
```

`--all` widens the listing, and `--unscoped` (only with `--all`) drops the scoping of the adoptable scan. `--names` prints names only. `--no-fleet` lists agents with no fleet, or a fleet no org owns. Who: anyone.

```sh
cct ls --fleet myrepo --active
```

Guide: [Fleets and tags](/fleets-tags#cct-ls-renders-two-ways).

## cct who

Lists managed sessions with their state and warnings.

```
cct who [target] [--tag t] [--host h] [--json]
```

Who: anyone. Guide: [Fleets and tags](/fleets-tags#whos-running).

## cct peek

Shows the tail of a session's transcript.

```
cct peek <name|host:name> [lines] [--json]
```

The default is 14 lines. A private fleet's text is not shown. Who: anyone.

```sh
cct peek dev 40
```

Guide: [Verified delivery](/model/verified-delivery).

## cct draft

Inspects the text sitting unsent on an agent's input line.

```
cct draft <name> [--recover|--restore]
```

Plain `draft` only reads. `--recover` saves the draft and clears the line; it refuses when a client is attached. `--restore` retries an interrupted stash. Who: anyone; refused for a private fleet. Guide: [Send](/send).

## cct log

Shows recent fleet activity.

```
cct log [n] [project] [--json]
```

The default is 30 rows. Who: anyone. Guide: [Send](/send).

## cct human-log

Shows when the human typed to an agent on this host (metadata only, no text).

```
cct human-log [--since ISO] [--until ISO] [--all] [--json]
```

Rows for bench and harness agents need `--all`. Who: anyone. Guide: [Privacy](/privacy).

## cct errors

Reads this host's structured error log.

```
cct errors [-n N] [--by-signature] [--since 24h] [--component c] [--json]
```

The default is the last 20 rows. `--by-signature` groups them. Who: anyone.

```sh
cct errors --since 24h --by-signature
```

Guide: [Doctor](/doctor).

## cct top

A live view of resource use by managed sessions.

```
cct top [--interval <s>]
```

Who: anyone. Guide: [Picker and top](/picker-top#cct-top).

## cct grid

Opens a tmux grid of a fleet's panes.

```
cct grid <fleet>
```

Who: anyone. Guide: [Fleets and tags](/fleets-tags).

## cct monitor

Watches live sessions, classifies their state and can act on idle ones.

```
cct monitor [--once] [--auto] [--reap] [--dry] [--heal-dry] [--interval s]
```

`--once` makes one pass. `--auto` nudges recoverable sessions. `--reap` enables the idle reaper and `--dry` only lists what it would do. `--heal-dry` lists what a healer would fix. `CCT_REAP=off` overrides `--reap`. Who: anyone. Guide: [Monitor and reap](/monitor-reap).

## cct idle

Lists sessions idle for days and what the reaper plans for them.

```
cct idle [--days N] [--json]
```

The default is 2 days. Read-only. Who: anyone. Guide: [Monitor and reap](/monitor-reap#the-idle-reaper).

## cct budget

Shows weekly quota use and agents over their daily cap.

```
cct budget [--json]
```

It needs `CCT_BURN_URL` to point at a usage stats exporter. It only warns. Who: anyone. Guide: [Config](/config).

## cct hosts

Checks that each configured remote host is reachable.

```
cct hosts check
```

`check` is the only subverb. Who: anyone. Guide: [Cross-host fleets](/model/cross-host-fleets).

## cct doctor

Runs read-only checks on the host.

```
cct doctor
cct doctor tmux-cgroup
cct doctor hid-lockdown
```

`tmux-cgroup` exits 1 if the tmux server would die with a service restart. `hid-lockdown` comes with the [devices plugin](/plugins/devices). Who: anyone. Guide: [Doctor](/doctor).

## cct plugins

Lists plugins, or checks one plugin's requirements.

```
cct plugins
cct plugins check <name> [--json]
```

`check` exits 1 when a hard requirement is missing. Who: anyone. Guide: [Plugins](/plugins).

## cct agent-status

Records an agent's state.

```
cct agent-status <state> [reason] [--on human|agent|machine|other] [--name <n>]
cct agent-status import [<directory>|<file>] [--dry-run|--apply]
```

States are `working`, `waiting`, `blocked`, `idle`, `done`. `blocked --on human` means it needs you. `import` loads status files into the [central DB](/db). Who: the agent itself, or anyone with `--name`.

```sh
cct agent-status blocked "need a test key" --on human
```

Guide: [Handoff](/model/handoff#tasks-and-status).

## cct set-task

Records what an agent is working on.

```
cct set-task "<text>" [--ref type:id] [--done "<outcome>"] [--clear] [--name n]
```

With no arguments it shows the current task. Who: the agent itself, or anyone with `--name`.

```sh
cct set-task "fix the empty input case"
```

Guide: [Handoff](/model/handoff#tasks-and-status).

## cct verify

Checks that the journal and message ledger history is intact.

```
cct verify chain [--deep]
```

`chain` is the only subverb. `--deep` re-hashes every sealed segment. Exit 7 means the history was tampered with. Read-only. Who: anyone. Guide: [Verified delivery](/model/verified-delivery).

## Questions

### How do I see what an agent is doing right now?

```sh
cct peek <name>
```

### How do I find the agents that are waiting for me?

Run [`cct prompts`](/reference/messaging#cct-prompts) for blocked prompts and `cct inbox --all` for posted items.

### How do I check that this host is set up correctly?

Run `cct doctor`, then `cct engines`.

## Related

- [Doctor](/doctor)
- [Monitor and reap](/monitor-reap)
- [Picker and top](/picker-top)
- [CLI index](/reference/cli)
