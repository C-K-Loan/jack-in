---
title: Dummy engine
description: "The fake terminal engine that lets you try cct without an API key or a network."
---

# The dummy engine (`dummy`)

A fake, Claude-shaped terminal UI in `test/dummy-engine/`. It costs nothing, needs no network or
API key, and writes a transcript like Claude does. Use it to try the commands, and it is what many
tests run against.

```sh
cct demo --new --detach --engine dummy
cct send --from me demo "hello"
cct peek demo --full
cct kill demo
```

It works from a checkout and from `cct.pyz`, with no setup. Environment variables make it simulate trouble, for example `DIALOG=1`, `RATELIMIT=1`,
`LOGIN401=1`, `USAGE_CAP=1`, `BUSY_SECONDS=n` or `SLOW_BOOT=n`, which is how blocked and busy
sends are exercised.
