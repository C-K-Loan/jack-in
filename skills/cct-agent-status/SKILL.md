---
name: cct-agent-status
description: Use at the end of every turn whose state changed, when you start waiting or get blocked, and during long work, to publish what you are doing under cct.
---

# Publishing your state

The dashboard and your manager read this record; they do not read your mind or your terminal.

```sh
cct agent-status <state> "<why>"
```

`<state>` is one of `working`, `waiting`, `blocked`, `idle`, `done`.

- `working`: you are on it. `waiting`: a run or a reply is pending. `idle`: nothing to do.
  `done`: the task you were given is finished.
- `blocked`: you cannot continue at all. Name what you wait on with `--on human`, `--on agent`,
  `--on machine` or `--on other`. If only one part is stuck, stay `working` and say so in the reason.
- Write `<why>` in plain words: what you are doing and why it matters, one line. Put ticket numbers,
  branches and paths at the end.

## When

- At the end of every turn in which the state or reason changed.
- While a long run goes on: again at least every 30 minutes, so the label does not look stale.
- When you are blocked or done, before you stop.

## Good to know

- Every call REPLACES the whole record. Restate anything that must stay.
- `cct set-task "<what you work on>"` records the task itself;
  `cct set-task --done "<outcome>"` closes it.
- A question for the human belongs in the inbox (see the cct-inbox skill), not only in chat text.
- With the MCP tools, use `mcp__cct__agent_status`.
