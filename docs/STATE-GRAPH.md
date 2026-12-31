# Pane state as a kernel-truth state graph (#77): design + slice plan

Status: DESIGN. Slice 1 (shadow mode, nothing user-visible) follows in its own PR. This note fixes
the shape so the slices stay small and the promotion (slice 3) is a measured decision, not a hope.
The full proposal, the interrupt-family addendum and the prompt-catalog plan are in #77; this is the
buildable subset and the decisions the issue left open.

## The problem in one line
`engines.classify` reads STATE from GLYPHS (ready marker, busy marker, two dialog literals). Every
PAINPOINTS class is a glyph that lied: a queued `[from …]` row painted a busy word, a compaction
read idle, a mac glyph drifted, an update banner read idle. The fix is to decide busy/idle from
signals the engine cannot paint, and keep the glyph regex only as the last tiebreaker.

## Observables (`cct/probes.py`): each returns a value or UNKNOWN, never raises
| probe | slice 1 source | meaning |
|---|---|---|
| `alive` | `#{pane_dead}` + `/proc/<pid>` | the pane's engine process exists |
| `net` | `/proc/<pid>/fd` socket inodes ∩ `/proc/net/tcp{,6}` ESTABLISHED, over the engine's process TREE | an outbound connection that is not loopback. Debounced by the state machine (it needs two consecutive ticks to open or close), not by sleeping in the probe |
| `work` | `/proc/<pid>/task/*/children` + `/proc/<pid>/stat` utime | a TRANSIENT child (a pid absent from the baseline taken at the last READY) or a baseline child whose CPU time grew since the previous tick |
| `out_quiet` | slice 1: tmux `#{window_activity}` (1 s resolution); slice 2: `pipe-pane` byte stream (ms) | seconds since the pane last changed |
| `tail` | the existing capture, last 2 non-empty lines | `prompt` / `dialog` / `login` / `cap` / `compacting` / `none`: the ONLY per-engine text left, built from the markers `engines.py` already owns (no second marker table) |
| `draft` | existing `_input_empty` capture + attended guard | human text in the input box |
Hooks (`turn_start`/`turn_end`) and the transcript `store` witness are accelerators for slice 2+,
never ground truth. macOS: no `/proc`; the probes return UNKNOWN there and the shadow records
`unknown` rather than guessing (an `lsof` path is slice 2, on its own clock).

## State graph (`cct/state.py`): pure `step(machine, obs, now) -> machine`
No I/O, no clock reads, no sleeps: time enters only as `now` and timers live in the machine value,
so every edge is a table test. States: `SPAWN BOOTING READY DRAFTING SUBMITTED THINKING TOOLING
SETTLING DIALOG NEEDS_LOGIN CAPPED EXITED DEAD UNKNOWN`. Edges are the issue's graph; the rules that
matter for slice 1:
- `alive` false -> DEAD (pane dead) / EXITED (pane alive but no engine pid) from any state.
- `tail=dialog` -> DIALOG, `tail=login` -> NEEDS_LOGIN, `tail=cap & !net` -> CAPPED, from any state.
- Any probe UNKNOWN that the edge needs -> UNKNOWN. UNKNOWN is a real state, never a guess; it is
  what writes a corpus entry.
- `net` or `work` true with an engine tail -> a busy state (THINKING when net, TOOLING when only work);
  `tail=compacting` stays THINKING (compaction is a model call, net is open).
- busy -> SETTLING when `!net & !work`; SETTLING -> READY when `out_quiet > Q` and `tail=prompt`.
- READY/DRAFTING <-> by `draft`. SUBMITTED (the Enter-seen edge) is slice 2: it needs the send path
  to tell the machine, and slice 1 must not touch send.
Timers: `Q` (quiet) 1.5 s, net/work debounce 2 ticks, all constants in one place, all overridable by
env only in tests.

## Shadow mode (slice 1): measure, change nothing
`monitor_pass` already classifies every live session each sweep. With `CCT_STATE_SHADOW=1` (default
OFF; the operator turns it on where data is wanted) it additionally builds the probe tuple, steps a
per-session machine persisted at `<cct_dir>/shadow/<name>.json` (a sweep may be a one-shot process),
maps the new state onto the old vocabulary and compares:

| new state | old word(s) it agrees with |
|---|---|
| BOOTING, SPAWN | booting |
| READY | idle, idle_bg |
| DRAFTING | input_busy |
| THINKING, TOOLING, SETTLING, SUBMITTED | cooking |
| DIALOG | blocked |
| NEEDS_LOGIN / CAPPED | needs_login / usage_capped, rate_limited |
| DEAD / EXITED | dead-pane (EXITED also `dormant`) |
| UNKNOWN | (not compared: counted separately) |
`wedged` and `dormant` from the old side are not compared (they are overlays, not pane states).

Disagreements go to `<cct_dir>/shadow/disagreements.jsonl` (rotated at 1 MiB to `.000001`,
`.000002`, ...: every generation is kept), one row `{ts, name, engine, old, new, probes, since}`, plus a corpus entry per
distinct normalised tail (last 40 lines, dedup by hash, capped at 200 files per engine) at
`<cct_dir>/corpus/<engine>/<hash>.txt` for every DISAGREEMENT or UNKNOWN. `cct state-shadow` is NOT
added in slice 1; the log is read with `jq`/`cct doctor` later.

DEVIATION from the issue, on purpose: disagreements do NOT go to the bus. The bus is what `cct log`
and `peek`'s "recent messages" print, so a shadow row there would be user-visible, which the
acceptance for slice 1 forbids. A separate file carries the same data.

Cost guard: the probes walk `/proc` for one pid tree per pane per sweep (a few hundred syscalls);
that is why the default is OFF and why cct-39's CPU lesson applies: measure before enabling fleet-wide.
Any exception inside the shadow is swallowed and counted (`shadow.errors`), because a measuring
instrument must never break the thing it measures.

## Slices
1. (next PR) `probes.py`, `state.py`, `shadow.py`, the `monitor_pass` hook behind `CCT_STATE_SHADOW`;
   table tests, one arm per edge, 100% branches; loopback "model" socket + dummy child for `net`/`work`.
2. `pipe-pane` out_quiet, the SUBMITTED edge from the send path (`turn_started` as a witness), the
   interrupt-family states (ASKING, RESIDUE, INJECT_BLOCKED via `#{pane_in_mode}`), macOS probes.
3. Promote `state.step` to the classifier with the old one as fallback for one train; `engines.py`
   keeps the tail regexes only. Gate: the measured disagreement rate per engine and state, reviewed.

## Out of scope here
The injection-channel changes (opencode HTTP), the chaos dummy, the live swarm and the federation of
verdicts (§C, §D of #77): each builds on a classifier that exists. Slice 1 is the instrument.
