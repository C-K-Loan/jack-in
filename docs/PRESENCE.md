# Presence signal: design note (#62)

Status: DESIGN ONLY. Not built; the build is not small (see "Cut"), so this note asks for a go on
slice 1 before any code.

## Problem
Agents reach the human through the Inbox (`cct send-human`, `ask`/`review`/`blocker`/`fyi` become a bus
row plus a typed inbox item, #61). Nothing ever goes to a pane, because cct cannot tell whether
the human is at a terminal. The goal: at a terminal -> a human-facing message may also land in their
pane; away or in a browser -> Inbox item only. cct already knows the per-pane "attended" fact
(rc 2/6, `tmux has_human_client`). It has no *global* "is the human here" fact.

## The signal
One local file, `~/.cct/presence.json`, written atomically (tmp+rename, mode 0600):

    {"schema": 1, "host": "host-a", "ts": "2026-11-18T10:00:00Z", "idle_s": 42,
     "focus": "terminal" | "browser" | "other" | "locked", "source": "manual" | "probe"}

No window titles, no content, no keystrokes: only idle seconds and a four-value focus class.
A reader treats a file older than 30 s, missing, or unparseable as UNKNOWN, and UNKNOWN always
means Inbox-only (the safe direction: nothing is ever typed into a pane on a guess).

`state(cfg)` is the ONE reader every consumer calls and returns `here | away | unknown`:
`here` = fresh AND focus == terminal AND idle_s < 120 (threshold in `~/.cct/config`,
`CCT_PRESENCE_IDLE`); `away` = fresh and anything else; `unknown` = stale/absent.

## Writers (two, both optional)
1. Manual: `cct presence here|away|auto` writes `source: manual` with a TTL (default 4 h), the
   successor of the dash's `dash-afk.json` button. A manual `away` always wins over a probe.
2. Probe: a small per-host loop (`cct presence daemon`, started by the user or the dash, never
   by an agent) reading idle time from the platform: X11 `xprintidle`/XScreenSaver, COSMIC/
   Wayland idle via `loginctl show-session -p IdleHint,IdleSinceHint`, macOS `ioreg -c
   IOHIDSystem` HIDIdleTime. Focus class from `xdotool getwindowfocus`/`WM_CLASS` mapped to the
   four classes where the platform allows; otherwise `other`. Every probe is best-effort: no
   tool -> no write -> the file goes stale -> `unknown`. Stdlib only, no new dependency: the
   tools are shelled out to if present.

## Consumers
- dash badge (here / away N min), replacing the manual-only AFK.
- `messaging._human_deliver`: keep writing the bus row + inbox item always. Additionally when
  `state == here` AND the message is `--high` or an `ask/blocker`, type a one-line pointer into
  the human's registered terminal pane via the existing guarded send path (so draft-guard, rc 2/6
  attended refusals and dedup all still apply). Never for `fyi`.
- A pane delivery that is refused (the human is mid-sentence, rc 2/6) is not an error: the Inbox item
  is the delivery of record.

## Privacy / safety
Local file only, never replicated (excluded from the DB mirror and `cct db`); never sent over
the relay; no agent can write it (the writer refuses when `CCT_ROUTED`/an agent session
identity is present, same guard as other human-only verbs). Idle seconds + a 4-value class is
the entire surface.

## Cut (what is small, what is not)
- Slice 1 (small, ~1 PR): `cct/presence.py` (schema, atomic write, `state()`), `cct presence
  here|away|auto|show`, dash reads it. No daemon, no routing change. Safe: consumers unchanged.
- Slice 2 (medium): probe daemon per platform (Linux X11 + loginctl first; mac after, needs a mac
  to verify; COSMIC/Wayland focus class is not reliably available -> `other`).
- Slice 3 (medium, the actual behaviour change): the pane pointer in `_human_deliver`, which
  needs the registered-human-pane lookup (which terminal is the human's) that does not exist yet.

## Questions for the human
1. Is a one-line pointer in the pane when `here` what you want, or only a dash/badge change?
2. Which terminal is "yours" when several are open (last-attached tmux client is the likely
   answer: `tmux list-clients` activity)?
3. OK to start with slice 1 only?
