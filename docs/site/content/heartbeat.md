---
title: Heartbeat
description: "Make an agent re-prompt itself on a cadence, for long watch loops."
---

# Heartbeat: self-kick reminders

A heartbeat makes an agent re-prompt itself on a cadence, useful for long-running watch loops.

```
cct heartbeat "<message>" <interval> <duration>    # e.g. cct heartbeat "check CI" 30m 8h
cct heartbeat --stop
cct heartbeat --list
```

Run from *inside* the session you want to kick. A detached child re-runs `cct send <self>
"[heartbeat] <message>"` every `<interval>` until `<duration>` elapses, then exits and leaves an
"expired" row. The beater only sleeps: each beat is a fresh `cct` process, so an update of cct
between two beats does not break it.

No row is deleted: a stopped, replaced or expired one is first copied to `heartbeats/archive/`.
`--stop` touches only the heartbeat of the session you run it in. A heartbeat whose beater is gone
(`○stale`), or whose beats do not get through (`●late`), shows in `--list` and `status`, and the
session that owns it is told once (by `cct monitor` or the outbox timer). Intervals and durations accept `Ns` / `Nm` / `Nh` or a bare number of seconds.

## Safety

- The message is delivered as a single **argv token**, never interpolated into a shell string: a
  body containing `$(…)`, backticks, `;`, or quotes is delivered literally and never evaluated.
- Beats go through normal `cct send`, so they inherit the delivery invariant, the throttle, and the
  `[heartbeat]` prefix.
- The beater is pinned to the session that started it: it stamps an identity token into its own
  environment and the state file, and a replacement/stop only ever SIGTERMs *that* process, never a
  pid the OS has recycled onto an unrelated program.
- A heartbeat **survives a rename**. Its state file moves with the session, and the beater addresses
  its target by identity rather than by the name it was armed under, so beats keep landing (and the
  expiry tombstone lands under the current name) after `cct rename`.

## Status-bar countdown

`cct _hb-status <session>` prints a compact live line for a session with an active heartbeat:

```
♥ 29m58s ↻30m · 7h59m
```

That is the countdown to the **next** beat, the `↻` interval, and the `·` total time remaining. It prints
nothing (fast) for a session without a heartbeat. This is what your `~/.tmux.conf` `status-right`
reads; the format is a contract (see the snippet in [Doctor & troubleshooting](/doctor)).
