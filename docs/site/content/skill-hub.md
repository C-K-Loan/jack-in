---
title: "Skill hub"
description: "Every skill bundled with jack-in, how to install and use them, and how to write your own."
---

A skill is a folder with a `SKILL.md` file that teaches a coding agent one job. These five ship with jack-in.

## cct-send

Use when you need to message another agent or a whole fleet that runs under cct, or to judge whether a message you sent arrived.

## cct-inbox

Use when you need the human under cct - a question, something to look at, a blocker or a heads-up - because the inbox verbs are the only way to reach them.

## cct-agent-status

Use at the end of every turn whose state changed, when you start waiting or get blocked, and during long work, to publish what you are doing under cct.

## cct-spawn

Use when a task is worth handing to a separate helper agent under cct, to start it with a brief, check the brief arrived, and put it to sleep when it is done.

## install-cct

Install jack-in on this machine. Use only when the user asks to install or set up jack-in.

## Skills you can copy

- [Hill-climb](/skill-hill-climb): improve a benchmark score without overfitting it. Not bundled.

## Install and use

In a source checkout, run `etc/skills/install-skills` to copy the `cct-*` skills into `~/.claude/skills`. It never overwrites or removes a file that differs. Claude Code then picks a skill by its description when the job comes up. `install-cct` is for installing jack-in itself.

Agents on other engines can follow the same steps from [Skills: how an agent uses cct](/skills).

## Write your own

Make a folder named after the skill and put a `SKILL.md` in it:

```markdown
---
name: run-the-tests
description: Use when a change is finished and before you report it done, to run the project's tests.
---

# Running the tests

1. Run `make test`.
2. If it fails, fix the cause or report the failing test by name.
```

The `description` says when to use the skill, so write it as "Use when ...". Keep the body short: the steps, the commands and what to report. Put the folder in `~/.claude/skills`.

## Related

- [Skills: how an agent uses cct](/skills)
- [Agent roles](/agent-roles)
