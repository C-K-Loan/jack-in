---
title: "CLI reference: stop, resume, move and archive"
description: "Usage for kill, restart, restore, recover, switch, move, rollback, wait, archive, heartbeat and the other agent lifecycle commands in cct."
---

`cct kill <name>` stops an agent and keeps it resumable; `cct <name>` brings it back. This page lists every verb that changes a running or stored agent.

## cct kill

Kills the agent's tmux session and keeps the mapping.

```
cct kill <name|host:name> [--dry-run]
```

`--dry-run` only says what would happen. A pane-less identity is refused. Who: anyone, subject to the [kill guard](/model/killguard) on protected processes.

```sh
cct kill reviewer --dry-run
```

Guide: [Resume and identity](/resume-identity).

## cct restart

Stops an agent and resumes the same conversation.

```
cct restart <name|host:name> [--pty|--no-pty] [--fresh] [--dry-run]
```

`--fresh` stops an orphaned engine (one with no pane) instead of reattaching it. Switching to PTY supervision needs a ready pane. Who: anyone. Guide: [Recover](/model/recover#engines-outlive-tmux).

## cct restore

Resumes every dormant member of a fleet or tag.

```
cct restore <fleet> | --tag <t> [--dry-run]
```

For one agent use `cct <name>`. Who: anyone.

```sh
cct restore myrepo --dry-run
```

Guide: [Fleets and tags](/fleets-tags#bring-up-and-restore-a-fleet).

## cct recover

After a crash, lists what was live and revives it.

```
cct recover [<name>...] [--apply] [--include-exited] [--since <hours>]
```

Without `--apply` it only reports. `--include-exited` also revives engines that ended on their own. Who: anyone. Guide: [Recover](/model/recover).

## cct autorevive

Controls the daemon's automatic revival after an unexpected tmux server death.

```
cct autorevive [status | hold | tick]
```

`status` is the default. `hold` marks the next tmux server exit as deliberate. `tick` runs one pass now. Who: anyone. Guide: [Recover](/model/recover#automatic-revival).

## cct wait

Blocks until agents you spawned report done, or a named agent goes idle.

```
cct wait --children [--any|--all] [--timeout S] [--idle] [--fresh | --since-turn N] [--name <me>] [--json]
cct wait --idle <name>... [--any|--all] [--timeout S] [--fresh | --since-turn N] [--json]
cct wait --orphans [--json]
```

`--orphans` lists live children whose spawner is gone. Exit codes: 0 done, 20 needs an answer, 21 timeout, 22 refused, 23 no signal, 24 peer gone. Who: anyone.

```sh
cct wait --idle tester --timeout 600
```

Guide: [Handoff](/model/handoff#tasks-and-status).

## cct rollback

Cuts a Claude conversation back some turns into a new session.

```
cct rollback <name> [--turns N | --to <msg-uuid>] [--why TEXT] [--dry-run | --apply] [--wait-idle] [--json]
```

It only reports unless `--apply` is given. The old transcript is kept. Files written and messages sent in the cut turns are not undone. Claude only; refused for a private fleet. Who: anyone.

## cct switch

Moves a session, or a fleet, to another engine account while keeping the conversation.

```
cct switch <name> <account|a> [--dry-run]
cct switch --fleet <fleet> <account|a> [--force]
```

`a` is the default account. With `--fleet`, busy members are skipped unless `--force`. Who: anyone. Guide: [Accounts](/accounts#switch-a-live-session).

## cct move

Moves an agent or a fleet (working directory, transcript and mapping) to another host.

```
cct move <name> <host> | --many a,b,c <host> | --fleet <fleet> <host>
    [--apply] [--force] [--yolo] [--wait-idle[=SECS]] [--mark] [--big] [--force-preflight]
    [--dormant] [--set-fleet f] [--exclude pat]... [--merge | --no-copy | --to-cwd path | --cwd-map name=path...]
```

| Flag | Effect |
|---|---|
| `--apply` | do it; the default is a dry run |
| `--force` | also move a busy or attached agent |
| `--wait-idle` | wait until the agent is idle |
| `--dormant` | move without any model call or message |
| `--exclude`, `--big` | skip paths; allow an unusually large copy |
| `--merge`, `--no-copy`, `--to-cwd`, `--cwd-map` | handle a target directory that already exists or differs |
| `--mark` | leave a `MOVED-TO-<HOST>.md` note in the source |
| `--force-preflight` | override the preflight refusal |
| `--yolo`, `--set-fleet` | launch flags and fleet on the target |

Who: anyone. A move that would loosen a protected agent's isolation is for the human.

```sh
cct move dev host-b
cct move dev host-b --apply
```

Guide: [Cross-host fleets](/model/cross-host-fleets#moving-an-agent).

## cct rollout

Reloads PTY supervisor processes that still run code from before an upgrade.

```
cct rollout [--apply] [<name>...]
```

Without `--apply` it compares running and on-disk code. The engine and the conversation are not touched. Who: anyone. Guide: [Versioning](/versioning).

## cct refresh-env

Restarts idle, unattached Claude agents that carry a stale SSH environment.

```
cct refresh-env [--apply] [--max N] [--json]
```

Dry run by default; `--apply` restarts at most `--max` (3) per run, resuming the same conversation. Who: anyone. Guide: [Doctor](/doctor).

## cct gate-route

Tells the agent that owns a pull request when the merge gate marks it failed.

```
cct gate-route [--dry-run] [--max N] [--stats] [--json]
```

Off by default: a real pass needs `CCT_GATE_ROUTE=1`. It only sends messages. It reads a merge-gate results file, so it is useful only if your pipeline writes one. Who: anyone. Guide: [Send](/send).

## cct archive

Moves stale mappings into a reversible archive.

```
cct archive <name>... [--why text] [--moved-to host] [--dry-run]
cct archive --broken|--unplaced|--older-than <days> [--apply]
```

Selector forms preview until you add `--apply`. Who: anyone, except that archiving a pane-less identity is **human only**. Guide: [Resume and identity](/resume-identity#abandoned-names-are-not-free-names).

## cct unarchive

Brings archived mappings back without touching transcripts.

```
cct unarchive <name>... [--why text]
```

Who: anyone, except that restoring a pane-less identity is **human only**. To restore transcript backups use [`cct transcripts`](/reference/maintenance#cct-transcripts). Guide: [Resume and identity](/resume-identity).

## cct heartbeat

Sends the current session a message on a schedule.

```
cct heartbeat "<msg>" <interval> <duration>
cct heartbeat --stop
cct heartbeat --list
cct heartbeat status [name]
```

Run it inside the session to be kicked. Times are `Ns`, `Nm`, `Nh` or seconds. `status` exits 0 live, 1 stale, late or expired, 2 never armed. `--stop` touches only your own row; rows are archived, never deleted. Who: the agent itself, or you inside its session.

```sh
cct heartbeat "check CI" 30m 8h
```

Guide: [Heartbeat](/heartbeat).

## cct pty-host

**Internal.** Runs an engine under cct's PTY supervisor inside the pane. Do not run it yourself.

```
cct pty-host --ident <id> --launch <token> -- <engine argv>
```

Who: cct only. Guide: [Send](/send#carriers-the-pen-the-socket-keystrokes).

## cct sandbox-model

Shows the model settings and budget of the sandbox orgs; some subverbs come from plugins.

```
cct sandbox-model [show | usage]
```

| Subverb | Does | Plugin |
|---|---|---|
| `show` (default) | mode, orgs, model and allowlist | core |
| `usage` | the model key's USD budget | core |
| `brief`, `template <org>` | download helper brief and template | [fetch](/plugins/fetch) |
| `box-proxy`, `box-proxy-unit [show\|install]`, `box-allow` | the Sandboxie proxy and its service | [sbie](/plugins/sbie) |

A plugin subverb needs that plugin listed in `CCT_PLUGINS`. Who: anyone can read; settings that widen a cell stay behind the [human gate](/model/human-gate). Guide: [Cells](/plugins/cells).

## Questions

### How do I stop an agent without losing its conversation?

Run `cct kill <name>`. Later, `cct <name>` resumes it.

### How do I bring everything back after a reboot?

Preview, then apply.

```sh
cct recover
cct recover --apply
```

### How do I move an agent to another machine?

Run `cct move <name> <host>` to see the plan, then add `--apply`.

## Related

- [Recover](/model/recover)
- [Resume and identity](/resume-identity)
- [Cross-host fleets](/model/cross-host-fleets)
- [Spawn commands](/reference/spawn)
- [CLI index](/reference/cli)
