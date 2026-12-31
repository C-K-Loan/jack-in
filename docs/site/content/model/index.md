---
title: Distributed and fault model
description: "What cct guarantees when hosts sleep, processes die and senders get killed, and where the guarantee stops."
---

# Distributed and fault model

{{product}} assumes hosts sleep, processes die and senders get killed. This section says what is
guaranteed, and where the guarantee stops.

| Failure | What happens | Page |
|---|---|---|
| the target is busy | the engine's queue takes the message, or cct waits | [Verified delivery](/model/verified-delivery) |
| a dialog, login or usage cap | refused with a distinct code, nothing typed | [Verified delivery](/model/verified-delivery) |
| the sender is killed mid-send | the journaled send is replayed or reported | [Verified delivery](/model/verified-delivery) |
| the other host is asleep | queued on the sender, delivered later | [The sleeping-host queue](/model/sleeping-host-queue) |
| tmux or the machine crashes | engines are reattached or resumed | [Recover](/model/recover) |
| a result must reach the human | copied over, with a notice | [Handoff](/model/handoff) |
| an agent kills the wrong process | refused by the kill guard | [Kill guard](/model/killguard) |
| an agent tries to widen its own rights | refused by the human gate | [The human gate](/model/human-gate) |

There is no consensus protocol and no daemon between hosts: each host keeps its own state, ssh is
the transport, and the optional [central database](/db) has one primary.
