---
title: Kill guard
description: "The kill guard that stops one agent from killing pid 1, tmux servers, the cct daemon or other protected processes."
---

# The kill guard

A safety net against one agent taking the whole fleet down by killing the wrong process. It
protects **pid 1, the user's `systemd --user` manager, tmux servers, the cct daemon and the
dashboard**.

It works in two places:

1. **A hook for Claude agents.** cct adds a `PreToolUse` Bash hook to the account's settings.
   - **Every kill by pattern is refused**, whatever the pattern: `pkill`, `killall`, `skill`,
     `fuser -k`, `kill-port`, `kill $(pgrep ...)` and pids fed through a pipe. A pattern also
     matches other agents' engines. Find the pid, check it with `ps -o pid,args -p <pid>`, then
     `kill <pid>`, or use `cct kill <name>`.
   - `kill <pid>` is refused when the pid is protected, or when the guard cannot prove it safe from
     the command alone: a computed parent pid, a variable set outside the command.
   - Also refused: `systemctl --user stop|kill|exit`, stopping or restarting a unit that holds a
     protected process, `loginctl terminate-*|kill-*`, `tmux kill-server`, and a tmux kill whose
     target is computed instead of named.
   - A command line given to `ssh` is read the same way, quoted or not.
   - So is the line given to `sudo -s`/`-i`, `sg` or `newgrp`. A kill handed to `at`, `batch` or
     `crontab` is refused: by the time it runs, the pid may belong to another process.
   - Also refused: a number no pid can be, and a command word the shell builds from a glob or by
     splitting on an `IFS` the command sets.

   Plain forms keep working: `cct kill <name>`, `kill <pid>`, `kill $!`, `kill -0 <pid>`,
   `tmux kill-session -t <name>`. `cct doctor` runs the wired hook once
   and says when it no longer works.
   **An agent cannot override a refusal.** The old `# cct-allow-kill <reason>` comment is ignored.
   You need no override: your own terminal has no hook.
2. **cct's own kill paths.** `cct kill` and `cct sweep` skip and log a protected process.
   `cct kill` of a tmux session with no cct mapping, such as your own session on the same tmux
   server or a `cct grid` viewer, passes the [human gate](/model/human-gate) or is refused. The
   dashboard's kill button cannot pass it: use a plain terminal.

**It is not containment.** It reads the command text, so a kill inside a script file gets past the
hook. If the guard itself breaks or its files are missing, commands that name a kill or `git` are
refused and the rest runs. A Claude agent does not start when the hook cannot be added to its
settings. Other engines do not get the hook; `cct doctor` says so.
