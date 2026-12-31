---
title: Monitor & reap
description: "How the live monitor classifies every session and how the idle reaper frees resources without losing a conversation."
---

# Monitoring and the idle reaper

## Live monitor

```
cct monitor [--once] [--interval N] [--auto] [--reap] [--dry] [--heal-dry]
```

The monitor classifies every session's state from its pane (cooking, idle, rate-limited,
usage-capped, blocked) through the **one** engine marker table (`cct/engines.py`), the same table
`cct send` and `cct top` use. `--once` prints a single pass. `--reap` turns the reaper on, `--dry` only lists what it would do,
`--auto` also arms the rate-limit recovery keystrokes, and `--heal-dry` lists what a healer would fix.
Legend: `● cooking  ✦ rate-limited  ✗ usage-capped  ! blocked  ○ idle`.

For a richer, btop-style view, use [`cct top`](/picker-top).

## Title-drift healing

If an agent renames itself in-TUI, the monitor reconciles that title back into the mapping after two
stable passes (claude only), skipping on a name collision rather than clobbering an existing session.

It never reverts a `cct rename`, though: when the drifting title is the session's recorded
`former_name`, the **title** is what is stale, so the monitor re-issues `/rename` toward the mapping
name (at most once per stability window) and leaves the mapping alone. See
[rename](/resume-identity#rename).

## Context compaction

`cct compact <name>` types `/compact` into an idle Claude agent. Set `CCT_AUTOCOMPACT_TOKENS` to have
the monitor do that for an idle agent whose context is at or over the limit (off by default).

## The idle reaper

The reaper frees resources by killing sessions that are safely idle, **losslessly**, since the
conversation resumes from its mapping. It only reaps a session that is:

- past the idle threshold with no activity,
- `claude` (has a proven lossless resume),
- has a recorded uuid,
- **not** on a protect-list, **not** attached (a human is watching), and **not** running a live
  heartbeat, and has **no** running background shells/monitors (an `idle_bg` pane is never a
  candidate) and **no** open fleet-report item waiting on the human.

```
CCT_REAP=on|dry|off     reaper mode (off is the kill-switch; it beats an explicit --reap)
CCT_REAP_AFTER=<secs>   idle threshold
CCT_REAP_PROTECT=<...>  protect list: names or shell patterns
CCT_REAP_ASK=off        reap without asking (default: ask first)
CCT_REAP_ASK_WINDOW=<s> seconds a session has to answer KEEP (default 900)
CCT_REAP_ASK_MAX=<n>    most sessions asked per sweep (default 5; each ask costs a model turn)
CCT_REAP_KEEP_DEFER=<s> seconds a KEEP defers the reap (default 86400)
```

### The polite reaper

A due session is first **asked**: `cct-reaper: you have been idle 3d. Reply KEEP within 15m …`.
A session with live work answers `cct send cct-reaper KEEP`, which defers its reap for
`CCT_REAP_KEEP_DEFER`. With no KEEP when the window ends, and no new activity on the pane, the
session is reaped (resumable, bus row `reap`). Activity after the window cancels the reap, and so does a client attaching during the window
(the session's own reply turn is expected and does not).

The reaper is off unless `CCT_REAP=on` or `--reap` is given. `cct monitor --once --dry` kills and
sends nothing; it lists `would-ask`
sessions, outstanding asks, and each session `spared` with the guard that protected it.

A reaped session is never *lost*: it becomes dormant and `cct <name>` brings it back with full
context. `-grid` viewer sessions are excluded from monitoring and reaping.
