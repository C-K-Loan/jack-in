---
title: Versioning & releases
description: "Version identity, schema versions and how releases are built."
---

# Versioning, schema, and releases

## Version identity

```
cct --version            cct <semver> (<commit>)
cct --version --json     { name, version, commit, python, contract, features, host }
```

The JSON form reports the semantic version, a best-effort commit sha (build-embedded, else git, else
`unknown`), the Python runtime, and the pinned integration **contract** version (`v1`). The contract
version is what remote peers handshake on.

## Agents still on the old code after an update

An agent's pane process keeps the code it started with. `cct rollout` lists each live one against
the code on disk; `cct rollout --apply` reloads the idle ones, and their engines keep running.

| Exit code | Meaning |
|---|---|
| 0 | every live pane process is proven to run the code on disk |
| 1 | wrong usage, or a named agent is not live or has no such process |
| 3 | at least one is not proven current: it is old, does not answer, is missing, or git did not say which commit it runs or is on disk. The output names each one |

A script that checks an update can rely on 0 only. `cct restart <name>` renews one that is missing
or does not answer.

## Artifact schema versioning

Every state artifact (mapping, heartbeat state, bus record) may carry an optional, additive `schema`
integer. The rules:

- **A missing `schema` means baseline (v1).** Every artifact written by an older cct is baseline and
  stays valid forever: missing is never treated as "unknown/newer".
- A reader that meets a `schema` **strictly newer** than it understands **refuses** that one
  artifact loudly (a downgrade could corrupt it), but a diagnostic or list command **degrades**
  (skips it with a notice) rather than crashing; only an operate-on-it command hard-refuses.
- The field is written only when a class is bumped past baseline, so current artifacts stay
  byte-frozen. Consumers must treat an absent `schema` as baseline and must never reject a
  schema-less artifact.

## Deprecation policy

Removing or renaming a flag/subcommand requires at least one minor release where the old spelling
still **works and warns**, and the warning names the replacement and the removal version. A registry
enforces the policy: a removal owes users a warned grace period.

## Reproducible releases

`cct.pyz` is a byte-reproducible zipapp: the same source tree produces an identical artifact, and
`SOURCE_DATE_EPOCH` is honored for downstream reproducible-build pipelines. Releases follow
[keep-a-changelog](https://keepachangelog.com/) and are tagged `vX.Y.Z`.
