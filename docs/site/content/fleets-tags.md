---
title: Fleets & tags
description: "Group agents into fleets and tags, and see how cct who, the dashboard and broadcast use them."
---

# Fleets and tags

A **fleet** groups agents that work on the same repo or effort. The fleet tag drives grouping in
`cct who`, the dashboard, `broadcast`, and `restore`.

## Bring up and restore a fleet

```
cct up <project> [flags] <role> <role> …    spawn a whole fleet at once
cct restore <fleet>                          resume every dormant member of a fleet
cct restore --tag <t>                        resume by tag instead of fleet
```

## Who's running

```
cct who [<fleet>] [--tag <t>] [--json]
```

`who` unions the registry with live mappings, so a resumed or fresh-fallback member shows up (with
its ⚠ status) even before it self-registers. `cct ls` lists live sessions plus adoptable
(unmanaged) transcripts.

### `cct ls` renders two ways

```
cct ls                  aligned table on a terminal, frozen format in a pipe
cct ls --plain          force the pipe format on a terminal
cct ls --table          force the table when piping (debugging)
cct ls --json           unaffected by either
```

On a **terminal** you get an aligned table (state glyph, name, age, fleet, cwd) with one shared
column grid across all four buckets (live, dormant, adoptable, broken). A long name is printed in
full and may run past the grid; a long cwd is truncated from the **left**, keeping the part that
identifies the directory. In a **pipe** you get the original format, byte for byte, because tools
parse it: anything that scrapes `cct ls` keeps working.
That is the whole reason the split exists: the table is for you, the frozen rows are for them.

## Broadcast

```
cct broadcast --fleet <f> "<msg>"      deliver to every matched target (bounded-parallel)
cct broadcast --all "<msg>"            every live session
cct broadcast --on-wake ... "<msg>"    park for dormant members; never resumes them
cct broadcast --tag <t> "<msg>"        by tag (repeatable = OR)
cct broadcast --wake --fleet <f> "…"   also resume + deliver to dormant members
```

Each delivery carries the same exactly-once `cct send` invariant; dormant members are skipped unless
`--wake`.

## Tags

```
cct tag <name> +urgent -stale          add/remove session tags
```

Tags are session-scoped labels. Along with names (validated at one choke point), uuids
(mapping-authoritative), and task ids (project-scoped), they are a **cross-fleet identifier**: every
such identifier ships with an ownership guard so, e.g., a bare tag can't collide across fleets.

## Adopt an unmanaged session

```
cct adopt [<uuid|title> --as <name>]   bring a hand-started agent under cct management
```
