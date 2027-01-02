---
title: "CLI reference: spawn and attach commands"
description: "Every cct command and flag that starts an agent: the bare form, spawn flags, up, branch, adopt, run, roles, engines and init."
---

You start or attach to an agent with `cct <name>`. This page lists every spawn flag and the commands that create agents.

## Spawn or attach

```
cct                     pick a session (in a terminal)
cct <name>              live: attach. dormant: resume. otherwise: spawn
cct <role>              project from $PWD, given role
cct <project> <role>    explicit project
cct <name> --id <uuid>  resume a specific conversation under <name>
cct <host>:<name>       attach to a session on another host
```

Who: anyone. Without a terminal on stdin, `--detach` is implied. A first word that looks like a mistyped verb is refused; use `--new` to create that name anyway. See [Spawn and resolve](/spawn-resolve).

## Spawn flags

| Flag | Effect |
|---|---|
| `--engine <e>` | engine to run, see [Engines](/engines) |
| `-m`, `--model <model>` | model override |
| `--effort <e>` | `low`, `medium`, `high`, `xhigh`, `max` or `ultra` |
| `--project <repo>` | project, instead of the one inferred from `$PWD` |
| `--cwd <abs>` | working directory |
| `--allow-topdir` | human override for a `--cwd` at a top-level directory that is not an org |
| `--fleet <f>` | fleet to join |
| `--tag <t>` | add a tag (repeatable) |
| `--role <r>` | role documents a new agent reads first: `dev` (default), `master`, `research`, `empty` |
| `-a`, `--account <x>` | engine [account](/accounts) |
| `--new`, `--fresh` | new session even if a dormant one exists |
| `--force-new-identity` | `--new`, also on an archived name |
| `--last` | codex: resume its newest conversation when no id is known (can cross sessions) |
| `--yolo` | skip the engine's permission prompts |
| `-d`, `--detach` | do not attach |
| `--brief "<msg>"` | first message once the agent is ready |
| `--ttl <dur\|none>` | kill and archive after a time such as `30m` or `2h` |
| `--test` | a throwaway; defaults to a 2h TTL |
| `--bench` | benchmark job, placed in the fleet's bench sub-fleet |
| `--mcp` | give the session the [`cct mcp`](/reference/messaging#cct-mcp) tools |
| `--host <alias>` | spawn on another [host](/remote); `--host auto` with `--new` picks the one with most headroom |
| `--local` | spawn on this host, ignoring a default host |
| `--pty`, `--no-pty` | run, or do not run, under the PTY supervisor (on by default) |
| `--no-accept-inbound` | skip the Claude inbound settings update for this launch |

`--would-accept` also exists: `cct move` uses it as a preflight that spawns nothing.

## cct up

Spawns one detached agent per role for a project.

```
cct up <project> [--engine e] [-m model] [-a account] [--fleet f] [--brief msg] [--host h] [--pty|--no-pty] <role>...
```

The fleet defaults to the project name. Who: anyone.

```sh
cct up myrepo dev reviewer tester
```

Guide: [Fleets and tags](/fleets-tags).

## cct branch

Forks a child conversation off a parent, inheriting its account and fleet.

```
cct branch <topic> "<question>" [--from <parent>] [--cwd <dir>] [--allow-topdir] [--as <name>] [--no-brief] [--new] [--pty|--no-pty]
```

The child is named `<parent>-branch-<topic>` unless `--as` is given. `--no-brief` makes an idle clone with no question; wait for it to render before you send to it. Who: anyone.

```sh
cct branch cache-design "compare the two cache options"
```

Guide: [Branching and backup](/branch-backup).

## cct adopt

Brings an engine conversation that cct does not manage under cct.

```
cct adopt [<uuid|title> --as <name>]
```

With no arguments it lists the unmanaged transcripts. Who: anyone.

```sh
cct adopt
cct adopt "fix the parser" --as parser-dev
```

Guide: [Fleets and tags](/fleets-tags).

## cct run

Runs a headless engine command and registers it under a fleet.

```
cct run --fleet <f> --name <lane> [--project p] [--engine e] -- <command...>
cct run ls [--fleet f] [--open] [--json]
```

Who: anyone.

```sh
cct run --fleet myrepo --name nightly-review -- ./review.sh
```

## cct roles

Lists the spawn role profiles and their documents.

```
cct roles
```

Who: anyone. To change a running agent's role, use [`cct role`](/reference/organize#cct-role).

## cct engines

Says whether each engine is installed and signed in, and why a spawn would fail.

```
cct engines [engine] [--json]
```

Read-only and local. With an engine name it exits 1 when that engine would not spawn. Who: anyone. Guide: [Engines](/engines).

## cct init

First-run setup: checks the host and writes a profile.

```
cct init [--human NAME] [--root DIR] [--yes]
```

An existing profile is left untouched. Nothing is written when a required check fails. Who: the person setting up the host. Guide: [Install](/install).

## Questions

### How do I start an agent without attaching to it?

Add `-d` and, if you like, a first message.

```sh
cct myrepo dev -d --brief "run the tests and report"
```

### How do I start a second session under a name that already exists as dormant?

Use `--new`. For an archived name use `--force-new-identity`, or bring the old one back with [`cct unarchive`](/reference/lifecycle#cct-unarchive).

## Related

- [Spawn and resolve](/spawn-resolve)
- [Engines](/engines)
- [Lifecycle commands](/reference/lifecycle)
- [CLI index](/reference/cli)
