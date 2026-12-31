---
title: Send
description: "How cct send delivers a message exactly once, what each exit code means and when it is safe to retry."
---

# `cct send`: the exactly-once delivery invariant

```
cct send [--high] [--fast] [--on-wake] [--file <f>] [--from <s>] [--as-worker-of <parent>] <name> "<message>"
```

For anything longer than a sentence use `--file`: the shell never parses the body.

**Exit 0 means a turn started, or the target's own queue provably holds the message** (QUEUED);
`--on-wake` to a dormant agent is reported as accepted-and-parked, not delivered. This is the
contract the whole tool is built around. A send never reports success when the message went nowhere useful.

## What "verified" means

- For **claude**, **codex**, **opencode** and **vibe**, cct looks for the message in the engine's own
  session store (a file or a database). For codex and opencode this works once cct knows the
  conversation id.
- For the other engines, and before an id is known, cct can only see the screen go busy. It still
  refuses to claim success when the pane is blocked.

The per-engine table is on the [Engines](/engines) page.

## Exit codes: the SUCCESS family and the NOT-DELIVERED family

Read this table by its two halves, because the halves are what callers get wrong.

**SUCCESS: the message is in the target's hands. Do not send it again.**

| Situation | Exit | Behavior |
|---|---|---|
| turn started | 0 | delivered, and verified against the target's own transcript |
| target mid-turn | 0 | claude/codex: cct types at once and the engine's own queue takes it (see Sending to a busy claude or codex); other engines: cct waits for it to settle, then delivers (once) |
| proven QUEUED by the target's own transcript | 0 | stderr says DELIVERED-QUEUED: the queue-operation record shows the engine holds the message right now (it runs, or is merged into the running turn, when the engine gets to it). **DO NOT RETRY BLIND: while the queue holds it, re-sending duplicates the message; if a peek shows it never ran, the entry was discarded and re-sending is correct.** |
| delivered but the turn could not be confirmed | 5 | Enter FIRED, but nothing proves it ran or queued. **DO NOT RETRY BLIND: while the queue holds it, re-sending duplicates the message; if a peek shows it never ran, the entry was discarded and re-sending is correct.** |

**NOT DELIVERED: nothing was typed, or nothing was submitted. Safe to retry once the cause clears.**

| Situation | Exit | Behavior |
|---|---|---|
| dialog open | 2 | refused; nothing typed |
| usage-capped / rate-limited | 2 | refused, reported |
| needs login | 4 | refused; no retry storm |
| host unreachable over ssh (cross-host send) | 9 | **queued on the SENDER**, fsynced before the hop (`cct outbox` shows it and its age). Delivered later, in order per target, exactly once: by an automatic backoff retrier (0.3 s doubling to a 6 s cap, one per host, gone when the queue is empty), the next send to that host, any cct call, `cct monitor`, `cct outbox --flush`, or (opt-in) the systemd user timer `cct outbox --timer on` (it only runs while you are logged in unless user lingering is on: `loginctl enable-linger $USER`; `--timer on` warns when it is off and never changes it). A refusal that is only transient (a busy or blipping target) never drops the message; only a permanent refusal (target unknown there) or 24 h undelivered fails it, and then the SENDER is told (message + bus row `undelivered-final`) and the row stays in `cct outbox` for 7 days. Nothing is deleted after that: what leaves the queue file is in `outbox/net-archive/<host>.jsonl` first. `cct outbox` warns when a queued message is older than `CCT_OUTBOX_WARN_MIN` (10) minutes; the receiver dedupes by message id, so a replay after an uncertain delivery never types twice. **Do not re-send** (that queues a second copy); not a failure |
| the first send with this `--dedup-key` is still running | 12 | nothing was typed by this call: ask again later with the **same** key and you get the first send's verdict. `cct broadcast` also exits 12 when nothing failed but a member's first send is still running (that member reads `in_progress`; MCP `status: in_progress`): ask again with the same key. A key covers target and message only, so adding `--high` or `--fast` changes nothing; keys are per proven sender and live 24 h; `--async` sends keep their own keys, so retry in the same form |
| stuck / Enter refused | 3 | clean failure, no partial state |
| a human was typing in the target's input line | 6 | refused; the draft is left untouched |
| held by the target's inbound gate | 8 | the socket line reached the harness of a target running with permissions bypassed, which HOLDS unattested cross-session inbound for its human: Claude has NOT seen it. A re-send is held the same way: not a duplicate, not a delivery. The receiver's human reviews it in that pane (`cct peek` shows the hold and exits 8 too), or the account's operator sets `crossSessionInbound`. cct never changes a target's setting |

8 is the one row of that table the retry note does not cover: nothing in cct's hands clears it. The
line sits with the receiver's harness until a human there reviews it, so re-sending only adds
another held copy; the bus row carries `status=held-by-inbound-gate` so nothing downstream counts
it as delivered.

The split matters because **5 is a success**. It is the one code that looks like a failure and
is not: retrying it BLIND is how a fleet duplicates its own messages. Peek first: if the
message never ran, the queue entry was discarded and re-sending is the remedy, not a duplicate. 6 is its mirror: a refusal that
means *investigate*, not *retry harder*, and it fires only on positive evidence of foreign text
in the input line, never because cct could not see the whole message (a bounded input box hides
the tail of a long paste; that is not a contest).

Codes 0-4 are a frozen contract (UX-04); 5 and 6 were added additively and never renumbered the
rest.

`--high` is urgent: it does not wait for the agent to be idle, and a busy engine queues the message.
It never interrupts the running turn.

## Carriers: the pen, the socket, keystrokes

`cct send` has three ways to put a line in front of the target, resolved once per send:

| carrier | when | what it owns | what it proves |
|---|---|---|---|
| **pen** (`target_state: pty`) | the target runs under the PTY supervisor (the default for new agents) and it answers | the pane's input line, typed through the face's control socket, Enter included | a byte receipt on the bus row: `receipt: written=N echo=observed echo_ms=M [cleared=K] [queued=Q]` |
| **socket** (`target_state: ipc`) | claude ≥ 2.1.224 exposes a per-session socket under the pane | nothing in the pane: one stream-json user line, queued by the engine itself mid-turn | the engine's own transcript record (a bypass-permissions target may HOLD it: rc 8) |
| **keystrokes** (the pane state, e.g. `idle`) | everything else | the pane: settle wait, paste, Enter, the human-draft guards by pane read | the transcript turn count |

`CCT_SEND_TRANSPORT` picks: `auto` (default) = **pen > socket > keystrokes**, the order measured
on the dummy ; `pty` and `ipc` REQUIRE
their carrier (rc 3 without it, nothing typed); `control` / `scrape` are the two keystroke
observers. Whatever carried the line, **the verdict is the same**: a receipt or a socket write is
not a turn; rc 0 still means the transcript grew.

Two things the pen changes and one it does not:

- **A human's draft is counted, not guessed.** The face tracks every unsubmitted byte a human
  typed. An ATTACHED client with bytes pending refuses rc 3 and the draft is byte-intact ; a DETACHED pane with a stale remnant is cleared by the face (one Ctrl-U per
  pending line, `cleared=K` in the receipt) and the engine never sees the remnant.
- **A pty-mapped target whose face is down is refused, never typed blind.** After the settle wait
  the sender waits up to 2 s for the face (a respawn takes ~30 ms), then rc 3 naming the socket
  path. There is no keystroke fallback: the mapping promised receipts.
- **The settle wait still runs** (the pen owns the input line, so a cooking target is waited for,
  not queued into: that is the socket's trick, and the one place it is faster).

The on-wake inbox drain and the outbox replay ride the SAME carrier as the payload that follows
them, on the send path and from the titler alike, so a backlog is never split across two carriers.

## Sending to a busy claude or codex

A target that is MID-TURN is no longer waited for: `cct send` types the line at once and the
engine's own input queue takes it 
Be precise about what that means: **the engine merges lines queued mid-turn into the RUNNING turn
as one input** (`absorbed_mid_turn` in the transcript), exactly as if a human had typed while it
worked. They are not separate turns, and several quick sends can arrive as one input.

What does not change: a pane that is booting, compacting or blocked is still waited for or
refused, a human draft in the input box is still refused (never overwritten), and a just-resumed
pane still waits. `CCT_SEND_WAIT_IDLE=1` restores the old wait-for-the-turn-to-end behaviour.
`--fast` / `CCT_SEND_FAST=1` remain the stronger form: they skip the wait for every non-blocked
state.

## `--fast`: stop waiting for things already proven

`--fast` (or `CCT_SEND_FAST=1`) is for a sender that does not need the settle wait. It changes
WHEN cct stops waiting, never what it claims:

- **The settle wait is skipped.** A blocked pane is still refused and the input line is still
  verified: `--fast` is not `--force`.
- **A PROVEN queue verdict returns as soon as it is proven**, after a short grace
  (`CCT_SEND_QUEUED_GRACE`, default 0, i.e. return at once) in case the turn starts immediately. The exit code is
  **rc 0, DELIVERED-QUEUED**, the target's own record proving it holds the message.
  The grace is why a CONFIRMED turn is still reached when the turn does start at once. Before this, a sender
  with proof in hand sat out the full timeout anyway.
- **It crosses a remote hop as an ENV PREFIX**, not a flag: a peer on an older build would read
  an unknown flag as a session name.
- **One remote hop is capped** by `CCT_REMOTE_DEADLINE` (default 170s). A wedged hop now fails
  LOUD as unconfirmed instead of hanging the sender indefinitely.

`cct broadcast` fans out **bounded-parallel** (`CCT_BROADCAST_WORKERS`, default 5). Every delivery
still takes the global throttle, so the typing is serialized and exactly-once stays a per-target
property; what overlaps is the per-target verify. The report stays in **target order**, never
completion order, so two runs can be diffed. Setting it to 1 reproduces the old sequential
behaviour exactly, and 0 means 1 rather than crashing.

## `--on-wake`: park it instead of waking them

By default `cct send` to a dormant agent REVIVES it and delivers. That stays. `--on-wake` is the
opt-in opposite: for a dormant target the message is parked and the agent is **not** resumed.

- Store: one append-only JSONL per target, `CCT_DIR/inbox/<name>.jsonl` (`CCT_INBOX_DIR`), rows
  `{ts, from, text}`. It is included in `cct backup` snapshots.
- Drain: on the next wake, the whole backlog is injected in **append order**, which is the
  chronology, since `ts` is a one-second wall-clock stamp that carries no ordering information
  for a burst and can disagree with append order after a clock step.
- Ordering: the backlog always precedes whatever woke the agent. A normal send to a target with
  parked mail drains the backlog first, then delivers its own payload.
- A **live** target gets ordinary immediate delivery and its inbox is left alone.
- Exit code: rc 0, reported as `PARKED`: accepted, not delivered, and not a revive.
- `--wake` and `--on-wake` are refused together: they are opposites, and honouring both would
  have to pick one silently.
- `--on-wake` does not cross a host hop yet; it is refused there rather than dropped, because a
  dropped flag would revive the remote agent, which is the one thing the flag prevents.

Nothing polls. An agent that never wakes keeps its backlog, which is the requested behaviour.

## Pacing: a per-pane min-gap, slept before the lock 

Every pane injection holds one global lock so keystrokes never interleave, and `CCT_SEND_THROTTLE`
(default 0: no gap) can keep consecutive messages into one input line apart. 
- The gap is now **per target**: `CCT_DIR/send-stamps/<name>.last` (`CCT_SEND_STAMP_DIR`). Sends
  to different panes never wait for each other; two sends to the same pane keep the configured gap.
- The remaining gap is slept **before** the lock is taken, then the stamp is re-read under the
  lock; if it moved meanwhile (someone typed into that pane) the lock is released, the rest of
  their gap is slept outside it, and the lock is taken again. The lock is never held during a
  sleep: it is held for the keystrokes only.
- The titler's `/rename` is lock-only: a slash command is not a message, so it neither pays the
  gap nor stamps the pane. A `--brief` kickoff is a message and does.
- `CCT_SEND_STAMP` (the legacy global stamp) is still written by `throttle(cfg)` without a target
  and is still the path foreign builds share.

## No kill-loss: the in-flight journal 

`cct send` keeps no resident process, so every send is journaled first: only a file can outlive
a sender that is killed mid-flight.

- Store: `CCT_DIR/outbox/<target>.jsonl` (`CCT_OUTBOX_DIR`), event rows per send: `open`
  (written BEFORE any settle wait, lock wait or keystroke), `entered` (written BEFORE the Enter
  or the socket write), `close` (any verdict: confirmed, unconfirmed, queued, refused). A row
  whose last op is not `close` is **in flight**; in flight with a dead writer is **stranded**.
- A refusal is a verdict: the caller got an rc and owns the retry, so the row closes. Only a
  sender that never answered (SIGKILL, a crash, Ctrl-C) strands one, and Ctrl-C says so:
  "journaled in flight ... do not re-send blind".
- Replay runs wherever cct next proves the target idle: the next send to it (stranded rows go
  first, in open order, before its own payload), its revive, or the monitor sweep. Under the
  global injection lock, re-classified under it, through the same human-draft guards
  as a first send. A pane that is not deliverable leaves the rows for the next pass.
- The rule for an `entered` row: with a transcript, wait out the verify window since that
  Enter watching for the payload, then re-type only if it is absent; **without a transcript it
  is never re-typed**: it is closed as `undelivered-unknown`, loudly (bus row + stderr), so the
  operator checks by eye. Loss is never silent; neither is a duplicate.
- Replay verdicts are bus rows with `kind: replay` (`replayed-confirmed`, `replayed-found`,
  `replayed-queued`, `replayed-unconfirmed`, `undelivered-unknown`).
- `cct outbox [--name <n>] [--json]` lists what is in flight and what is stranded. The journal
  rides `cct rename` and is in `cct backup` snapshots.

## Exactly-once, under failure

The send loop has layered idempotency guards so a message lands **exactly once** even across a
SIGKILL between typing and Enter, a control-channel death mid-verify (it fails over to the scrape
path without re-typing), or a transcript flush that lags the pane. It re-injects only when the pane
is provably idle with no growth.

**Retry input hygiene:** before any re-type, cct clears the input line first, so a partial-eat (a
TUI that ingested only half the keystrokes) followed by a retry delivers the message byte-exact,
never doubled or garbled.

## Attribution

The pane shows `[from <sender>] <message>` (the sender is your session name, or `human-cli` from the
shell). This prefix is **pane-injection only**: the append-only message bus always records the RAW
message. For cross-host sends the origin is `[from <session>@<host>]`; see [Remote](/remote).

## The human, and broadcast

```
cct send-human [--high] [--fyi] "<msg>"   a message for the human, shown in the dashboard Inbox
cct broadcast --fleet <f> "<msg>"         fan out to a fleet (or --all / --tag)
```

See also [Verified delivery](/model/verified-delivery) and
[The sleeping-host queue](/model/sleeping-host-queue).
