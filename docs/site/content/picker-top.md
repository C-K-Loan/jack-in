---
title: Picker & top
description: "The interactive session picker and the live top view, and how to use them."
---

# The interactive picker and live top

Two curses UIs, both restored cleanly on exit, both stdlib-only.

## The picker

A bare `cct` on a TTY opens an **interactive picker** of your sessions (live, dormant, and adoptable)
so you can jump to one without typing its name. Navigate, filter as you type, and Enter to act
(attach a live session, resume a dormant one, adopt an unmanaged transcript). It is **read-only until
you select**: browsing and quitting leaves your state directories byte-identical. On a non-TTY (or a
dumb terminal), bare `cct` prints usage instead of opening the picker.

Selection routes through the same spawn/adopt choke points as the CLI, with a uuid re-validation, so
the picker can never dispatch to a stale target.

## `cct top`

```
cct top [--fleet <f>] [--tag <t>] [--host <h>] [--all] [--interval <s>] [--json [--full]]
```

A btop/htop-style live dashboard of the fleet: per-session name, kind, state, engine, account, fleet,
tags, age, cwd, pid, and RSS. The header aggregates totals and per-state counts. It auto-refreshes on
a timeout and sorts by state / fleet / name. `--host` folds in remote hosts' snapshots (an
unreachable host shows a placeholder rather than hanging). `--json` prints a single stable-schema
snapshot and exits (no animation loop) for scripting. The JSON lists managed sessions only
(live, dormant, broken); add `--full` to also list every adoptable unmanaged transcript
(tens of thousands of rows on a big store).

`top` reads state through the same `cct/engines.py` marker table as the monitor, so its state column
never diverges from `cct send`'s view of "cooking".
