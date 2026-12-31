# SND-21 turnkey probe — control-mode degradation, pre-warmed by the reviewer

Pre-staged before SND lands so the both-transport matrix + the control-channel-
death check are instant at gate 3. The SINK-side assertion primitive below is
already REHEARSED against the live dummy (2026-07-11): a hostile metachar payload
records exactly ONE literal arrival in `received-<sid>.jsonl`, PWNED canary never
fires. What's pending is the send module + its honoring of the reserved hooks.

## Seam contract the send module MUST honor (reserved in config.py:59-61)

- `CCT_SEND_TRANSPORT = control | scrape | auto` (default auto). Tests force
  each. `auto` = control-first, scrape-fallback.
- `CCT_TEST_CONTROL_DIE = <point>` — test hook: the control channel dies at the
  named point mid-send. Minimum points I will exercise:
  - `before_begin` — channel dead before any injection → clean fallback to
    scrape, deliver exactly once.
  - `after_type_before_enter` — the NASTIEST corner: message bytes reached the
    pane via control, then the channel drops before the turn is confirmed. The
    fallback MUST re-check the transcript user-count (SND-16 idempotency) and NOT
    re-type — else the target double-turns. Assertion: exactly ONE user record.
  - `after_enter_before_confirm` — turn started but confirmation lost → fallback
    must observe the transcript growth and report success, not resend.
- `CCT_SEND_KILL_AFTER = type` — SND-20 deterministic SIGKILL point (separate case).

If the send module can't be forced onto a transport or can't inject a mid-send
death at these points, SND-21 is untestable → REJECT (I told manager this at
gate 1; the seam now exists, so the bar is: honor it).

## The assertion primitive (REHEARSED, works today)

For any send of payload P to a dummy-hosted target with uuid SID:
```
recs = [json.loads(l) for l in open(f"{DUMMY_STATE}/received-{SID}.jsonl")]
arrivals = [r for r in recs
            if not r["text"].startswith("/rename ") and r["text"] == P]
assert len(arrivals) == 1          # exactly once — the SND-16/21 spine
assert arrivals[0]["text"] == P    # literal, not shell-evaluated (SND-11)
```
Cross-checks that ride along every send: transcript `user_line_count` grew by
exactly 1; bus has exactly 1 send record on success / 0 on failure (SND-19);
`/tmp/PWNED_SND` never created across the whole suite (SND-11 canary).

## The both-transport matrix (how I run it)

Every delivery-affecting case (SND-01/02/03/06/10/11/12/16) runs TWICE:
```
for T in control scrape:
    env CCT_SEND_TRANSPORT=$T  → run case → assert identical observable outcome
```
A case that passes on one transport but not the other = FAIL (they are ONE
section). The dummy sink is transport-agnostic — it records pty arrivals
regardless of how cct injected them — which is exactly why the primitive above
is valid on both paths.

## SND-21 case body (turnkey — fill target/payload at gate time)

```
# 1. spawn dummy target, wait ready + titler done (so /rename isn't in the sink)
# 2. force control transport WITH a mid-send death:
env CCT_SEND_TRANSPORT=control CCT_TEST_CONTROL_DIE=after_type_before_enter \
    cct send <target> "<payload>"
#    → assert rc: success IF the fallback delivered, OR explicit failure (never
#      silent). Per SND-02: rc==0 ⇔ transcript grew.
# 3. assert exactly-once primitive on received-<sid>.jsonl  (NO double-type)
# 4. assert transcript user_line_count grew by exactly 1  (NO double-turn)
# 5. repeat for before_begin (clean fallback) and after_enter_before_confirm
#    (no resend), each asserting exactly-once
# 6. control-unsupported path: CCT_SEND_TRANSPORT=control on a tmux that can't
#    do -C (simulate by pointing at a stub) → must degrade to scrape, same
#    invariant. (If the rebuild detects -C support at runtime, force the negative.)
```

## My own adversarial add-ons at gate 3 (beyond dev's tests)

- **Transport-switch double-send hunt:** kill the control channel at
  `after_type_before_enter` for a payload, then assert BOTH: exactly one user
  record AND the scrape fallback did not re-type (inspect received.jsonl has one
  arrival, not two). This is the single most likely real bug in the whole
  section — a fallback that re-types across the switch.
- **Control-mode injection:** send a payload that is itself a valid control-mode
  command line (`%exit`, `%%output …`) under the control transport; assert it
  lands as literal text in received.jsonl, never interpreted by the channel.
- **Interleave under load:** 8 concurrent sends to one target, half forced
  control half scrape, all through the shared throttle → exactly 8 user records,
  serialized (X-01 + SND-14 + SND-21 crossed).

## Rehearsal status (2026-07-11, pre-warm)

- ✅ received.jsonl exactly-once + literal-delivery primitive proven against live
  dummy (hostile metachar payload, PWNED canary clean).
- ✅ transport seam + CCT_TEST_CONTROL_DIE / CCT_SEND_KILL_AFTER reserved in
  config; `send_transport` plumbed from env.
- ⏳ end-to-end control-die injection: blocked on the send module (gate 3). The
  moment it lands, steps 1-6 above are runnable as written.
