---
title: Handoff
description: "How cct hands results over so they do not vanish into a download folder."
---

# Handoff

Handing results over, so they neither vanish into a download folder nor depend on someone reading
a terminal.

## Files for the human

```sh
cct handoff <file|dir> [--note <text>] [--to <org>/<fleet>] [--max-mb <n>] [--force-path]
cct handoff ls
```

The file is copied into a review tree on the host named by `CCT_HANDOFF_HOST` (no default; the
root is `CCT_HANDOFF_ROOT`), never overwriting anything, and the human gets an Inbox notice. It
refuses secret-looking names and contents, paths outside the caller's own project (unless
`--force-path`), files over the size cap (200 MB) and sandbox cells. If the host is asleep the copy
is [queued](/model/sleeping-host-queue), and every check runs again at delivery.

## Tasks and status

Handing work from one agent to another is a [send](/send), and the state is published where others
can read it:

```sh
cct agent-status waiting "tests are running; report follows"
cct set-task "make the export command handle empty input"
cct task add "<title>"
cct wait --children       # block until the agents you spawned report done
```

A question only visible in a terminal reaches nobody; put it in the Inbox
(`cct inbox post --q "<question>"`).
