---
title: "CLI reference: messaging and reporting commands"
description: "Usage, flags and permissions for send, broadcast, prompts, answer, inbox, outbox, handoff, digest, fleet-report, mcp and related verbs."
---

You message an agent with `cct send <name> "<msg>"`, and it reports success only as far as it can prove delivery. This page covers every messaging and reporting verb.

## cct send

Delivers a message to an agent and verifies it.

```
cct send [--high] [--fast] [--on-wake] [--file f] [--from s[@host]] [--as-worker-of <parent>] <name|host:name> <msg>
cct send --async [flags] <name> <msg>
cct send --status <id> [--json] [--wait S]
```

| Flag | Effect |
|---|---|
| `--high` | interrupt a busy agent first (Escape), then deliver |
| `--fast` | skip the settle wait; a blocked pane is still refused |
| `--on-wake` | for a dormant agent, park the message instead of reviving it |
| `--file f` | read the message from a UTF-8 file, so the shell never parses it |
| `--from s` | set the sender label |
| `--as-worker-of <parent>` | send as a worker of `<parent>`; local targets only |
| `--async` | print a message id at once and send in the background |
| `--status <id>` | read that send's record; exits with the send's own code, or 9 while in flight |

Who: any agent or you. A human channel name is refused as a target: use `cct send-human`.

```sh
cct send reviewer --file ./notes.txt
```

### Send exit codes

| Code | Meaning | Retry? |
|---|---|---|
| 0 | delivered and verified, or provably queued by the target | no |
| 5 | typed and Enter pressed, turn unconfirmed | no; peek first |
| 9 | queued on the sender because the host is unreachable | no |
| 2 | blocked: dialog, usage cap or rate limit | yes, once clear |
| 3 | failed, nothing delivered | yes |
| 4 | the target needs a login | after login |
| 6 | a human was typing in the target | check first |
| 8 | held by the target's inbound gate; its human must review it | no |
| 1 | usage error | fix the command |

Code 7 belongs to [`cct verify chain`](/reference/inspect#cct-verify) only. Guide: [Send](/send).

## cct send-human

Sends a message to you, the human; it appears in the dashboard Inbox.

```
cct send-human [--high] [--fyi] [--file <path>] "<message>"
```

`--fyi` puts it in the FYI feed. `--on-wake`, `--fast` and `--as-worker-of` are refused. Who: any agent or you. Guide: [Send](/send#the-human-and-broadcast).

## cct dm

**Deprecated** since 1.1.0 and due for removal in 1.3.0. It is an alias of [`cct send-human`](#cct-send-human) that prints a warning.

```
cct dm [--high] [--fyi] "<message>"
```

Who: same as `send-human`. Guide: [Versioning](/versioning#deprecation-policy).

## cct broadcast

Sends one message to every member of a fleet, a tag, all live agents, or named agents.

```
cct broadcast [--high] [--wake] [--on-wake] [--fleet f|--all|--tag t|<name>...] [--file f] [--] <msg>
```

`--wake` resumes dormant members; `--on-wake` parks for them. The two cannot be combined. With named targets, quote the message or put it after `--`. Who: any agent or you.

```sh
cct broadcast --fleet myrepo "pull main before your next change"
```

Guide: [Fleets and tags](/fleets-tags#broadcast).

## cct paste

Sends a clipboard image, or an image file, to a local or remote session.

```
cct paste <name|host:name> ["caption"]
cct paste --file <path> <name|host:name> ["caption"]
cct paste --install
```

The image is saved and the agent gets its path in a normal send. `--install` installs the clipboard shims. Who: anyone. Guide: [Remote](/remote).

## cct model

Switches the model of a live Claude session.

```
cct model [--why <text>] <name|host:name> <model-id>
cct model --log [<name>] [--json]
```

Who: **human only**; every switch is audited. `--log` is read-only and open to anyone. A dormant or non-Claude session is refused. Guide: [The human gate](/model/human-gate).

## cct compact

Types `/compact` into an idle Claude session.

```
cct compact [--timeout s] [--from s[@host]] <name|host:name> ["keep text"]
```

It refuses (exit 2, nothing typed) when the agent is busy or has a draft. Exit 0 means compacted, 5 means typed but not confirmed. Who: anyone. Guide: [Monitor and reap](/monitor-reap#context-compaction).

## cct prompts

Lists the agents on any host that are waiting on input, with the screen tail, options and a screen hash.

```
cct prompts [--json] [--local]
```

Who: anyone; read-only. Guide: [The human gate](/model/human-gate).

## cct answer

Answers a waiting agent's prompt.

```
cct answer <name|host:name> --hash H (--pick N... | --text T | --keys K,...)
```

It is refused if the screen changed since the hash was taken. Who: **human only**. One exception: a local agent may answer a throwaway agent of the `cct-bench` test org.

```sh
cct answer dev --hash <hash> --pick 1
```

Guide: [The human gate](/model/human-gate).

## cct inbox

Lists and manages typed items that wait for you.

```
cct inbox [--all] [--name <n>] [--json]
cct inbox post --q|--review|--hard|--fyi "<text>" [--artifact <abs-path>]... [--on human|agent|machine|other] [--name <n>] [--json]
cct inbox done <id> [--host <poster-host>] [--answer "<text>"] [--json]
```

`post` needs exactly one kind flag: question, review, hard or FYI. `done` closes an item. Who: any agent or you.

```sh
cct inbox post --q "which database should this use?"
```

Guide: [Handoff](/model/handoff).

## cct outbox

Shows sends still in flight and cross-host messages waiting in the queue.

```
cct outbox [--name <target>] [--json] [--flush] [--timer on|off]
```

`--flush` delivers queued cross-host messages now. `--timer on` installs a systemd user timer that revives the queue every minute. Who: anyone. Guide: [The sleeping-host queue](/model/sleeping-host-queue).

## cct handoff

Hands a file or directory to you for review.

```
cct handoff <file|dir> [--note <text>] [--to <org>/<fleet>] [--max-mb <n>] [--force-path]
cct handoff ls [--json]
```

The target host is set by `CCT_HANDOFF_HOST`. Secret-looking files, oversized files and paths outside your project (without `--force-path`) are refused. Who: any agent or you; sandbox cells are refused. Guide: [Handoff](/model/handoff#files-for-the-human).

## cct digest

Writes a one-page summary of the day: done, in flight, and what needs you.

```
cct digest [--hours N] [--post] [--quiet] [--timer on|off]
```

`--hours` is 1 to 720, default 24. `--post` adds an Inbox item. `--timer on` installs a daily user timer (13:30 Europe/Berlin). Who: anyone. Guide: [Dashboard](/dashboard).

## cct fleet-report

Writes or shows a fleet's board card.

```
cct fleet-report set [--fresh] [--cooking "<text>"] [...item flags] [--fleet f] [--name n] [--force] [--json]
cct fleet-report show [--fleet f] [--name n] [--json]
cct fleet-report view [--fleet f|--pane <id>] [--watch <s>] [--pager] [--no-color]
cct fleet-report split --pane <id>
cct fleet-report tmux-keys [--install [--conf <file>]]
cct fleet-report import [<directory>|<file>] [--dry-run|--apply]
```

Item flags of `set` (all repeatable):

| Section | Flags |
|---|---|
| roadmap | `--roadmap-add item[=state[=note]]`, `--roadmap-done`, `--roadmap-drop`, `--roadmap-check`, `--roadmap-why`, `--roadmap-task`, `--roadmap-agent`, `--roadmap-since`, `--roadmap-yn` |
| lanes | `--lane lane:a1,a2[:doing]`, `--lane-since`, `--lane-done` |
| needs you | `--needs-human item[=why]`, `--needs-done`, `--needs-check`, `--needs-blocks`, `--needs-task`, `--needs-agent`, `--needs-since`, `--needs-yn`, `--needs-recommendation` |

`set` merges; `--fresh` replaces the card. `--needs-human` and the other `--needs-*` flags manage items waiting on the human. `view` draws the card, `split` opens it beside a pane, `tmux-keys` prints or installs key bindings, and `import` loads card files into the [central DB](/db).

Who: `set` is for the fleet's manager; another role is refused unless `--force`. `show` is refused for a private fleet.

```sh
cct fleet-report set --cooking "release checks" --lane tests:tester
```

Guide: [Dashboard](/dashboard).

## cct mcp

Runs an MCP server on stdio that exposes fleet verbs as typed tools.

```
cct mcp [--profile core|full|voice] [--require-identity]
cct mcp install
cct mcp install --desktop [--merge FILE]
```

The identity of the server is its process. `voice` is a reduced, token-gated profile for your own front end. `install` prints setup lines; `install --desktop` prints or merges the Claude Desktop entry. Who: engines start it; you run `install`. Guide: [Skills](/skills).

## Questions

### How do I know if a message arrived?

Check the exit code: 0 and 5 both mean the text reached the agent. For 5, look with [`cct peek`](/reference/inspect#cct-peek) before sending again.

### How do I send a long message safely?

Put it in a file.

```sh
cct send dev --file ./brief.txt
```

### How does an agent ask me a question?

It posts to the Inbox with `cct inbox post --q "<question>"`.

## Related

- [Send](/send)
- [Verified delivery](/model/verified-delivery)
- [The human gate](/model/human-gate)
- [CLI index](/reference/cli)
