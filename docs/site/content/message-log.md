---
title: "The message log: every agent message in one place"
description: "Every message your agents send through jack-in lands in one plain file, ~/.cct/messages.jsonl. Filter it across all agents, pull out only what the human said, and build your own views on it."
---

Ten agents, ten conversations, and you want to know who told whom to do what. You do not have to open ten transcripts. **Every message that jack-in delivers is written to one file**: agent to agent, you to an agent, broadcasts, and messages to you, whatever engine the agents run on.

```
~/.cct/messages.jsonl
```

One message is one line of JSON. There is nothing to install and nothing to export.

## What a line looks like

```json
{"ts": "2027-01-01T09:00:00Z", "from": "user", "to": "web-dev", "project": "web", "priority": "normal", "kind": "send", "text": "fix the login page"}
```

| Field | Meaning |
|---|---|
| `ts` | when, in UTC |
| `from`, `to` | the sender and the receiver, by name |
| `project` | the project it belongs to |
| `priority` | `normal` or `high` |
| `kind` | `send`, `dm` (a message to you) and others |
| `text` | the message itself, as it was sent |

Some lines carry more fields after `text`, such as a delivery `status`. Ignore the ones you do not need.

## Read it

```sh
cct log              # the last 30 messages
cct log 100 web      # the last 100 of project "web"
cct log 500 --json   # the same as JSON, for your own tools
```

## Only what the human said

Across every agent at once, in one line:

```sh
cct log 1000 --json | jq -r '.[] | select((.from | split("@")[0]) == "user" and .kind != "send-outcome") | "\(.ts)  \(.to): \(.text)"'
```

```
2027-01-01T09:00:00Z  web-dev: fix the login page
2027-01-01T09:05:00Z  api-dev: pause the import
```

`user` is the default name for you; if you set another one with `cct init`, use that (it is `CCT_HUMAN` in `~/.cct/config`). The `split` also catches messages from your other devices, which look like `user@laptop`. `send-outcome` lines are delivery notes about an earlier message, so they are left out.

More one-liners:

```sh
cct log 1000 --json | jq -r '.[] | select(.to == "web-dev") | "\(.from): \(.text)"'   # everything one agent was told
cct log 1000 --json | jq -r '.[].from' | sort | uniq -c | sort -rn                    # who talks the most
cct log 1000 --json | jq -r '.[] | select(.priority == "high") | .text'               # only the urgent ones
```

## Build on it

Because it is one stream in one format, a small script is enough for a daily summary, a timeline of your own decisions, a map of which agents work together, or a review of how well your fleet communicates.

Use `cct log --json` for that and not the raw file: it leaves out the text of messages to and from agents in a private fleet. The raw file holds them.

## Messages and transcripts are two things

| | Message log | Transcript |
|---|---|---|
| Holds | what was sent through jack-in | one agent's whole conversation: your typing in its window, its answers, its tool calls |
| Where | one file for all agents | one file per conversation, kept by the engine |
| Good for | who asked whom for what | what an agent did, and what it cost |

Something you type straight into an agent's own window goes to its transcript. `cct human-log` lists when you typed to which agent from both sources, without the text.

## Kept, and across machines

- **Nothing is dropped.** Lines are only ever added. Past 32 MB the file moves aside to a numbered one next to it, and a new one starts.
- **Each machine has its own log.** To read all of them as one, turn on the [central database](/db) with the message store: `CCT_DB_STORES=orgs,bus`. `cct log` then answers for every connected machine.
- **It is plain text on your disk.** Anyone who can read your account's files can read it, so do not send passwords to agents.

See also: [Send](/send), [`cct log`](/reference/inspect#cct-log), [Privacy](/privacy).
