---
title: Verified delivery
description: "What each cct send exit code means, and whether to send again."
---

# Verified delivery

The rule: cct does not report success for a message it cannot place.

| Exit | Meaning | Send again? |
|---|---|---|
| 0 | a turn started, or the engine's queue provably holds the message | no |
| 5 | typed and submitted, but nothing proves it ran or queued | **no**; `cct peek --full` first |
| 9 | host unreachable; [queued](/model/sleeping-host-queue) on the sender | no |
| 2 | a dialog is open, or the engine is rate limited or capped | after it clears |
| 3 | failed, nothing delivered | yes, after a peek |
| 4 | the engine needs login | after login |
| 6 | a human was typing in that input line; the draft was left alone | no; look first |
| 8 | held by the receiving harness for its human | no |

How strong "verified" is depends on the [engine](/engines): with a transcript it is proof; with
only the screen it is weaker, and cct says so.

## Surviving the sender

Each send is journaled before anything is typed. If the sender is killed, the row stays, and it
is replayed the next time the target is proven idle. A message that may already have been
submitted is never typed again without a transcript to check against; it is reported as
undelivered-unknown instead.

Details, carriers and pacing: [Send](/send).
