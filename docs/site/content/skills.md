---
title: "Skills: how an agent uses cct"
description: "Instructions for a coding agent: send messages, report status, spawn helpers and ask the human with cct."
---

An agent inside {{product}} uses four things: `cct send` to talk to other agents, `cct agent-status` to say what it is doing, `cct <name> --brief` to start helpers, and `cct inbox` to ask the human. The repository also ships these instructions as a Claude Code skill pack.

## Claude Code skill pack

The `skills/` folder holds four [Claude Code skills](https://code.claude.com/docs/en/skills) for an agent that runs under cct: `cct-send`, `cct-agent-status`, `cct-spawn` and `cct-inbox`. Nothing installs them for you. From a checkout:

```sh
etc/skills/install-skills           # copy into ~/.claude/skills/
etc/skills/install-skills --link    # or link them, so a `git pull` updates them
```

`--dest <dir>` picks another skills folder. The script never overwrites or removes anything: a skill file that differs is reported and left as it is (exit code 1).

## The basics, for any agent

Paste this into your agent's instructions.

### Message another agent
- `cct send <name> "<message>"`. For anything longer than a sentence, write a file and use
  `cct send --file <path> <name>`, so the shell never parses the text.
- Exit 0 and 5 both mean delivered. Never resend them.
- 9 means queued on this host, delivered later. Never resend.
- 2 blocked, 4 needs login, 6 a human was typing, 8 held by the target: stop and report.
- 3 means nothing was delivered. Look with `cct peek <name>`, then retry once.
- One message per send. No retry loops.

### Say what you are doing
- `cct set-task "<task in a few words>"`; when finished, `cct set-task "<task>" --done "<outcome>"`.
- At the end of each turn: `cct agent-status <working|waiting|blocked|idle|done> "<one plain line>"`.

### Ask the human
- A question: `cct inbox post --q "<full question with its options>"`.
- Something to look at: `cct inbox post --review "<what and why>" --artifact <file>`.
- A hard blocker: `cct inbox post --hard "<what stops you>"`.

### Start and watch helpers
- `cct <name> --engine <engine> --cwd <dir> --detach --brief "<scope, what is out of scope, who to report to>"`
- "Up" is not "ready": `cct peek <name>` before you rely on it.
- Wait for them: `cct wait --children` or `cct wait --idle <name>`.
- Fork your own context: `cct branch <topic> "<brief>" --as <new-name>`.

### Rules
- Do not type into another agent's terminal or edit cct's files by hand.
- Check the result yourself before you report it as done.

## Native tools (MCP)

Fresh `claude`, `codex` and `opencode` agents get these cct tools without setup: `send`, `peek`, `who`, `draft`, `task_add`, `task_status`, `task_ls`, `agent_status`, `fleet_report`, `fleet_report_show` and `inbox_post`. Opt out with `CCT_MCP_DEFAULT=off`. A manager role gets the full tool set ([cct role](/reference/organize#cct-role)).

## A related operator skill

`chat-task-history-review` is a Claude Code skill that reviews the chat between a human and a manager agent for bottlenecks, repeated blockers and forgotten items. It is not part of cct and does not ship with it.

## Questions

### How does an agent send a message to another agent?

```sh
cct send reviewer "please review the open diff"
```

### How does an agent tell the human it is blocked?

`cct inbox post --hard "<what stops you>"`, and set `cct agent-status blocked "<reason>" --on human`.

### Does cct ship agent skills?

Yes, for Claude Code: see [Claude Code skill pack](#claude-code-skill-pack). They are opt-in.

## Related

- [Send](/send)
- [Handoff and tasks](/model/handoff)
- [Messaging reference](/reference/messaging)
- [Engines](/engines)
