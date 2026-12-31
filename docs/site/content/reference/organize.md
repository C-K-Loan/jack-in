---
title: "CLI reference: names, fleets, orgs and tasks"
description: "Usage for rename, tag, role, set-fleet, org, account, settings, yolo, register, project, task, pr and devices, with who may run each."
---

Agents are organized by name, tags, fleets and orgs, each with its own cct verb. This page covers those verbs plus configuration, tasks and pull requests.

"Human only" below means the [human gate](/model/human-gate) refuses agents.

## cct rename

Renames a session and keeps its identity and conversation.

```
cct rename <old> <new> [--dry-run]
```

A taken name and a pane-less identity are refused. A rename that would loosen a protected agent is human only. Guide: [Rename](/resume-identity#rename).

## cct rename-fleet

Renames every member of a fleet.

```
cct rename-fleet <old-fleet> <new-fleet> [--dry-run]
```

Who: anyone; human only when it would loosen a protected fleet. Guide: [Fleets and tags](/fleets-tags).

## cct relocate

Repairs sessions after you move a project directory.

```
cct relocate <old-dir> <new-dir> [--dry-run] [--restart-live] [--recent-seconds N]
```

Move the directory first. Sessions written to recently (120 seconds by default) block the move. Who: anyone.

```sh
cct relocate ~/work/old-name ~/work/new-name --dry-run
```

Guide: [Resume and identity](/resume-identity). To change one session's record only, use [`cct repoint`](/reference/maintenance#cct-repoint).

## cct tag

Adds or removes tags on a session.

```
cct tag <name> [+tag -tag ...] [--dry-run]
```

Who: anyone.

```sh
cct tag dev +release -wip
```

Guide: [Tags](/fleets-tags#tags).

## cct role

Shows or changes an agent's role without restarting it.

```
cct role <name> [<role>] [--no-tell]
```

With no role it prints the current one. The running agent is told unless `--no-tell`. The manager roles are `manager`, `master`, `lead`, `architect` and `co-manager`. Making a non-manager into one is **human only**; other changes are free. Run it on the agent's own host. Guide: [Skills](/skills).

## cct set-fleet

Changes which fleet an agent belongs to. The fleet must belong to an org.

```
cct set-fleet <name|host:name> <fleet>
```

It works for live, dormant and remote agents. Who: anyone; human only when it loosens a protected agent. It is not `cct account set-fleet`. Guide: [Fleets and tags](/fleets-tags).

## cct org

Manages the org registry and each org's limits, network and isolation.

```
cct org <subverb> ... [--json]
```

Writes accept `--queue` (ship later) and, for `add`, `rm`, `add-fleet`, `move-fleet`, `remove-fleet` and `set-*`, `--dry-run`. Most writes need the [central DB](/db).

### Registry

| Subverb | Does | Who |
|---|---|---|
| `ls`, `show <org>` | list orgs, or one | anyone |
| `export [--out <path>]` | print the registry as JSON | anyone |
| `import <file> [--overlay f] [--dry-run] [--replace] [--allow-unknown-keys]` | load a registry file | anyone |
| `add <org> [--mission t]`, `rm <org>` | create or remove an org | anyone |
| `set-mission <org> <text>`, `set-folder <org> <folder>` | mission; directory under the agent root | anyone, note 1 |
| `add-fleet <org> <fleet> [--create-org] [--parent f [--kind bench]]` | add a fleet | anyone, note 1 |
| `move-fleet <fleet> <org>`, `remove-fleet <fleet>` | move or remove a fleet | anyone, note 1 |
| `set-parent <fleet> (--parent f [--kind bench] \| --none)` | sub-fleet link | anyone |
| `prefix add\|rm <org> <prefix>` | agent name prefix of an org | anyone |
| `hide\|unhide fleet\|agent-prefix <pattern>` | hidden list | anyone |

Note 1: human only if the change would loosen a protected agent's isolation.

### Limits, sandbox, runner and isolation

| Subverb | Does | Who |
|---|---|---|
| `limits [<org>]`, `set-limits <org> [--fleet f] mem=8G cpu=400% pids=4000 [mem_high= swap= weight=]` or `clear` | resource limits | read: anyone; raising: human |
| `sandbox [<org>]`, `set-sandbox <org> [--fleet f] on\|off\|clear [net= exclude= deny_read= allow_write=]` | the engine's own per-command sandbox | anyone |
| `runner [<org>]`, `set-runner <org> [--fleet f] scope\|container\|clear` | which runner starts agents | read: anyone; loosening: human |
| `provision-runner <org> [--fleet f] [--probe\|--script]` | print the sudo steps for a container runner; runs nothing | anyone |
| `isolation [<org>] [--fleet f [--agent a]]`, `set-isolation <org> [--fleet f] [on\|off\|clear] [key=value...]` | [cell](/plugins/cells) settings | loosening: human |
| `net [<org>] [--fleet f]`, `set-net <org> [--fleet f] none\|allowlist\|web-vpn\|full [allow=host:port,..] [ports=80,443]` | network mode of a cell | widening: human |
| `cell-profile show [locked\|builder\|web-vpn] [<org>] [--fleet f]` | print a preset's commands; runs nothing | anyone |
| `set-private <org> --fleet f on\|off` | no transcript or pane text of the fleet is read or shown | **human only** |
| `set-backup <org> --fleet f on\|off` | transcript backup for a fleet | off, or on for a private fleet: human |

### Relay and service units

Each takes `print` (default), `status`, `install`, `enable`, `disable` or `rm`. `print` and `status` are open to anyone; the other four are **human only**.

| Subverb | Does |
|---|---|
| `egress-unit <org> [--fleet f] [verb]` | a cell's egress broker service |
| `cell-report <org> [--fleet f] --agent <name> [--port n] [verb]` | one-way report relay for a cell agent |
| `vpn-relay [--service vpn\|model\|report\|ctl] [--port n] [verb]` | fixed-target local relay service |

`egress-serve`, `cell-report-serve` and `relay-serve` are internal processes started by these units.

```sh
cct org add acme --mission "web apps"
cct org add-fleet acme myrepo
cct org show acme
```

Guide: [Central DB](/db), [Cells](/plugins/cells).

## cct devices

Gives a sandbox cell access to USB devices. It comes with the [devices plugin](/plugins/devices).

```
cct devices grant <org> --fleet <f> devices=<by-id path,...> [transmit=filtered|full]
cct devices clear <org> --fleet <f>
cct devices reattach <org> --fleet <f>
cct devices ls [<org>] [--json]
```

A grant or a widening is **human only** and requires `cct doctor hid-lockdown` to pass. `clear` only tightens, so an agent may run it. `ls` shows grants. Guide: [Devices](/plugins/devices).

## cct account

Manages engine accounts.

```
cct account ls [--engine e]
cct account add <name> [--engine claude|codex]
cct account set-fleet <fleet> <account|a>
```

`set-fleet` sets the default account of a fleet's future spawns. Who: anyone. Guide: [Accounts](/accounts).

## cct settings

Reads or writes settings at global, org, fleet or account scope.

```
cct settings get <key> [--global|--org o|--fleet f|--account a]
cct settings set <key> <value> [--json] [scope flag]
cct settings ls [scope flag]
```

`--json` treats the value as JSON. Sandbox cell keys are refused: use the `cct org` verb for them. Who: anyone.

```sh
cct settings ls --fleet myrepo
```

Guide: [Config](/config).

## cct yolo

Makes every future spawn skip the engine's permission prompts.

```
cct yolo forever|off|status
```

`status` is the default. There is no human gate on this verb, so treat it with care. Guide: [Config](/config).

## cct register

Records an agent's line in the fleet roster.

```
cct register "<desc>" [--project p] [--fleet f] [--org o] [--name s] [--also n] [--create-org] [--engine e] [-m model]
cct register --headless --name <s> --project <p> [--fleet f] [--engine e] "<desc>"
```

`--headless` creates a pane-less identity whose messages are stored in its inbox; it is **human only**. The plain form is open to any agent.

```sh
cct register "handles the API tests" --fleet myrepo
```

Guide: [Fleets and tags](/fleets-tags).

## cct project

Registers and lists projects.

```
cct project register --project <p> [--fleet f] [--tier t] [--review-target r] [--path /abs] [--org o] [--display-name n] [--json]
cct project ls [--json]
cct project show <p> [--json]
```

Each takes `--name <agent>` to act as another session. Who: anyone. Guide: [Handoff](/model/handoff#tasks-and-status).

## cct task

The task store, one file per project.

```
cct task add "<title>" [--project p] [--priority critical|high|medium|low|backlog] [--assign name] [--role r] [--ref t:id] [--desc "<text>"] [--depends 1,2] [--json]
cct task status <id> <word> [--note "<text>"] [--assign name] [--project p] [--json]
cct task ls [--project p | --all] [--status s] [--assigned n] [--open] [--json]
cct task show <id> [--project p] [--json]
cct task import <file> [--dry-run] [--json]
```

`import` is a one-time import from an older task database. Every subverb takes `--name <agent>`. If `CCT_HOOK_READY` is set, that command can veto a move to ready. Who: anyone.

```sh
cct task add "handle empty input" --priority high
cct task ls --open
```

Guide: [Handoff](/model/handoff#tasks-and-status).

## cct pr

Opens and checks the GitHub pull request of this worktree's branch, using `gh`.

```
cct pr open [<branch>] --body-file <f> [--title t] [--base b] [--ready] [--task <id>]
cct pr ready [<branch>] [--body-file <f>]
cct pr status [<branch>] [--task <id>] [--json]
```

PRs are drafts unless `--ready`. It never merges. The branch must be pushed. Who: anyone with `gh` access.

```sh
cct pr open --body-file ./pr.md
```

Guide: [Dashboard](/dashboard).

## cct widget

Says which of your private web apps may show the chat of one agent, as a widget in the corner of the app.

```
cct widget allow <https://host[:port]> <agent> [--label l] [--mic]
cct widget rm <https://host[:port]>
cct widget ls [--json]
```

`--mic` gives the chat a Mic button: your dashboard's own speech service writes down what you say into the box, and you press Send. The sound is not stored. Read what it costs before you use it: the browser asks in the name of the app's page, so **the app itself can then use the microphone as well**, and its scripts can record without asking again. To change the mark, `rm` the app and `allow` it again.

One app shows one agent of this machine. An agent of a private fleet is refused, and an open widget stops working when its agent's fleet becomes private, when the agent moves to another fleet, or after `rm`. Who: only the human may `allow`; anyone may `rm` and `ls`.

```sh
cct widget allow https://notes.example notes-agent
```

The human check guards the command, not the file behind it (`~/.cct/widget-apps.json`): a program that runs as you can write that file. The dashboard checks every entry again when it reads it.

Guide: [Dashboard](/dashboard#show-a-chat-in-your-own-app).

## Questions

### How do I move an agent into another fleet?

```sh
cct set-fleet <name> <fleet>
```

### How do I make one agent a fleet manager?

Run this from your own terminal; agents cannot grant it.

```sh
cct role <name> manager
```

### How do I change a setting for one fleet only?

Use `cct settings set <key> <value> --fleet <fleet>`.

## Related

- [Fleets and tags](/fleets-tags)
- [Central DB](/db)
- [The human gate](/model/human-gate)
- [CLI index](/reference/cli)
