---
title: The sleeping-host queue
description: "What happens when you send to a host that cannot be reached: the message is queued on the sender and the send exits 9."
---

# The sleeping-host queue

A send to a host that cannot be reached is not an error. It is **queued on the sender**, written
to disk before the network is touched, and returns **exit 9**.

- Delivery is later, **in order per target**, and once: the receiver ignores a message id it has
  already seen.
- Attempts come from a backoff retrier, from the next send to that host, from any later cct call,
  from `cct monitor` or from `cct outbox --flush`. `cct outbox --timer on` installs a systemd user
  timer; it runs only while you are logged in unless user lingering is enabled.
- A busy target does not drop the message. An unknown target, or 24 hours undelivered, fails it,
  and then the **sender is told**.
- **Do not send it again.** That queues a second copy.

```sh
cct outbox              # what is queued or in flight, and how old
cct outbox --flush      # try now
```

[`cct handoff`](/model/handoff) uses the same queue for files.

## Parking for a dormant agent

This is a different thing. By default a send wakes a dormant agent. `cct send --on-wake` stores
the message and delivers it, in order, the next time the agent wakes (exit 0, reported as
`PARKED`). It does not cross hosts yet.
