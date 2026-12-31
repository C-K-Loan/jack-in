---
title: Recover after a crash
description: "Bring back the sessions that were live before a crash with cct recover."
---

# Recover

```sh
cct recover                    # dry run: what was live and is gone
cct recover --apply            # clear stale debris and revive
cct recover <name> --apply
```

`recover` lists agents whose last status said they were alive and that nothing hosts now. Anything
live is never touched. An engine that ended by itself (for example `/exit`) counts as **exited**,
not crashed, when cct has the evidence, and is only revived with `--include-exited` or by name.
A revival that does not end with a live session is reported as failed.

## Engines outlive tmux

Agents started under the PTY supervisor (the default) keep their engine running when the tmux
server dies, for `CCT_PTY_ORPHAN_TTL` seconds (3600 on the default tmux server). `cct recover`,
`cct <name>`, `cct restart` and a `cct send` wake give that same engine a new pane, so a
conversation never gets two writers. `cct restart <name> --fresh` stops it and starts a new one.

## Automatic revival

When the tmux server dies **unexpectedly**, the cct daemon can revive the agents that were live, a
few at a time and waiting while the load is high (`CCT_AUTOREVIVE=off` stops it).
A new tmux server that starts within seconds of the crash does not hide it.

```sh
cct autorevive status
cct autorevive hold      # before a deliberate tmux kill-server or a deploy
```

Engines that outlived tmux do not wait: they only need a pane. After 15 minutes of high load
(`CCT_AUTOREVIVE_MAX_WAIT`) you get a second alert and the rest comes back one at a time.

An agent whose pane takes tmux down again is not revived for ever: each further attempt waits
longer, and after `CCT_AUTOREVIVE_MAX_TRIES` in a row (3) it is left down and one inbox item says so.
`cct autorevive status` lists the agents left down; `cct recover <name> --apply` brings one back.
When a person starts it (that command, `cct <name>`, `cct restart` or the dash), it counts from zero.

A whole host that was off is not treated as a tmux crash: use `cct recover`. To resume every
dormant member of a fleet, use `cct restore <fleet>`.
