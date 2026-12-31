---
name: cct-spawn
description: Use when a task is worth handing to a separate helper agent under cct, to start it with a brief, check the brief arrived, and put it to sleep when it is done.
---

# Starting a helper agent

A helper costs quota. Start one only for work that can run on its own.

## Start

```sh
cct <name> --new --fleet <fleet> --cwd <project-dir> --detach --brief "<task>"
```

- `<name>` must not be a cct verb, and a typo of a verb is read as a name, which starts a stray agent.
- `--engine <engine>` and `--model <model>` pick what runs; the default is the configured one.
- Names that look like a test or sandbox get a 2 hour time to live (killed and archived). Pick another
  name, or pass `--ttl none`.
- The brief is all the helper knows: the goal, the files to read, what is out of scope, and how to
  report, for example `cct send <your-name> "DONE <summary>"`.
- Give it its own directory or git worktree. Two agents writing one tree corrupt it.

## Check the brief landed

"up" is not "ready". Look at the helper before you rely on it:

```sh
cct peek <name> 40
```

You should see your brief and the agent working on it. An engine may stop on a trust or login dialog
that swallows the brief. Only if cct said your brief was NOT typed or NOT delivered,
send it once with `cct send --file <path> <name>`. If you merely do not see it, do not send it again: it
may be queued or stand in the input line. Peek again later. At a dialog, do not answer it and do not type
into the pane; report it.

## Wait, then put it to sleep

- `cct wait --children` blocks until the sessions you started report done (rc 20: one needs an answer,
  rc 21: timeout).
- After it reported DONE and you checked the result: `cct kill <name>`. This stops the process and
  keeps the conversation; `cct <name>` resumes it. `cct kill <name> --dry-run` shows what would happen.
- Kill only agents you started. Sending a message to a stopped one wakes it again.
