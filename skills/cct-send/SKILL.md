---
name: cct-send
description: Use when you need to message another agent or a whole fleet that runs under cct, or to judge whether a message you sent arrived.
---

# Talking to other agents

Use only the cct verbs. Never type into another agent's pane yourself.

## Send

- `cct send <name> "<msg>"`: one verified delivery. cct adds the sender line; do not write your own.
- Long text, backticks or `$(...)`: put it in a file and run `cct send --file <path> <name>`. The shell
  would otherwise run or mangle parts of the message.
- `cct send --fast <name> "<msg>"` does not wait for an idle prompt; the engine queues it mid-turn.
- `cct send --high <name> "<msg>"` interrupts a busy target. Only for something urgent.
- `cct send --on-wake <name> "<msg>"` parks the message for a stopped agent until it next wakes.
- `cct broadcast --fleet <fleet> "<msg>"` messages every member of a fleet, one result per member.
  `--on-wake` parks it for stopped members; `--wake` starts them first. Never pass both.

## Read the exit code (the rc contract)

| rc | meaning | what you do |
|---|---|---|
| 0 | delivered; `DELIVERED-QUEUED` on stderr is normal (the target's own queue holds it) | do not resend |
| 5 | UNCONFIRMED: typed, but nothing proves it ran; it may be stranded in the input line | do NOT resend; look first with `cct peek <name>` |
| 9 | queued on this host, the target host is unreachable; delivered later, once | do not resend |
| 8 | held by the target's inbound gate: it did not reach the agent | do not resend; tell the target's owner |
| 2 | blocked (dialog, usage or rate limit) | stop, report it |
| 6 | a human was typing there | stop, do not retry now |
| 3 | failed, nothing delivered | peek, then retry at most once |
| 4 | the target needs a login | report it |

## Do not wake agents for nothing

A plain send revives a stopped agent, and that spends quota. Never send an FYI, thanks or status note
to a stopped agent. Send only what needs action, or use `--on-wake`. `cct who` shows who is live.

## With the MCP tools

If you have `mcp__cct__send`, prefer it: the result has a `status` (`delivered_unconfirmed` is rc 5:
do not resend). Pass `dedup_key` so a repeated call never types the message twice. The other tools
here are `mcp__cct__peek` and `mcp__cct__who`.
