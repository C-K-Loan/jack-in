---
title: Plugins and features that are coming
description: ACP, file reservations, devcontainer and schedule are not merged yet. This page says what each is planned to do.
---

None of the items on this page is merged, so you cannot use them yet. Details may change before they land.

## ACP (coming)

An `acp` plugin for the Agent Client Protocol: run an ACP agent in a normal `cct` pane, or let an ACP client such as an editor talk to a running agent. In review.

## File reservations (coming)

A `reserve` plugin that lets an agent claim files with a time limit, so others see who holds them. The claims are advisory, with an optional git pre-commit check. In review.

## Devcontainer (coming)

A `devcontainer` plugin that runs an agent's engine inside the project's devcontainer, after the human approves that file. It is a development convenience, not a security boundary: use [cells](/plugins/cells) for that. In review.

## Schedule (coming)

Planned. Today [`cct heartbeat`](/heartbeat) re-prompts an agent on a cadence.

## Questions

### How do I review an agent's changes today?

Turn on the `diffreview` [plugin](/plugins) (`CCT_PLUGINS=diffreview`, then restart the dashboard). Its "Diff" tab shows a local agent's changes and sends your line comments to the agent as one message. Or run `git diff` in its working folder and [send](/send) your remarks.

### How do I run something on a schedule today?

Use [`cct heartbeat`](/heartbeat) to prompt an agent at an interval.

## Related

- [Plugins](/plugins)
- [Sandbox cells](/plugins/cells)
- [Heartbeat](/heartbeat)
