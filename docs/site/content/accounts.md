---
title: Accounts
description: "Run one engine under several subscription accounts on a single machine, and switch one session or a whole fleet between them."
---

# Subscription accounts

An **account** lets one machine host agents logged into different subscriptions of the same engine
(e.g. two Claude accounts, or a Codex account). Accounts are **engine-generic**: each engine driver
declares its config-home env var, its base directory, which subpaths are symlink-shared for resume
continuity, and its creds file. `add` / `ls` / `switch` / `set-fleet` all dispatch through the
driver: nothing is Claude-special-cased.

Key-based engines (opencode / OpenRouter) are **not** accounts: they use per-fleet keys, and
`--account` on them refuses with a fleet-key pointer.

## Manage accounts

```
cct account add <x> [--engine claude|codex]    scaffold a non-default account dir
cct account ls [--engine <e>]                   list accounts + the fleet→account map
cct account set-fleet <fleet> <account|a>       default account for a fleet's future spawns
cct account keep-history                        stop Claude Code deleting old transcripts here
```

The default account (`a`) prepends **no** environment: it is byte-identical to no-account. A
non-default account's resume state is symlinked to the default's store, so a conversation resumes
seamlessly across accounts. Account names are slug-validated before any directory is created.

`add` refuses a home that was logged in before it and has a real store directory of its own: its
conversations are not shared until you move them over. `set-fleet` refuses an account that is not
set up on this host. It changes new spawns only: a member keeps the account it ran on when it
restarts.

Claude Code deletes transcripts that were idle for 30 days unless `cleanupPeriodDays` in the config
home's `settings.json` says otherwise. `add` sets it to 3650 for a claude account, and
`keep-history` does so for every claude config home on this host, the default one included. A larger
value and every other setting stay; a `settings.json` that is not valid JSON is refused and left
alone. `cct doctor` lists the homes that still lack it.

## Switch a live session

```
cct switch <name> <account|a>       move ONE session to another account, losslessly
```

`switch` resumes the *same* conversation under the new config-home (self-safe: you can switch the
session you're in). The agent keeps its org sandbox, cgroup scope and launch command, and a
switch that would lose the sandbox or the cgroup limits is refused and names them (so is one whose pane tmux cannot
report); only the human can go on
without them, with `--drop-limits`. Where `CCT_CGROUP=on` and the host cannot set the limits,
the switch is refused with the flag too: nothing starts there. A live agent
in a container cell is refused: `cct kill` it first. A turn that is running is lost, and `switch`
says so. Exit codes: 0 moved, 3 refused or the engine exited after the move (stderr
says which), 4 the new account needs a login, 5 the agent stands at a dialog.
A switch to an account with its own store is refused unless that store holds the whole
conversation in the same folder; the refusal says how to carry it over.

## Bulk fleet move

```
cct switch --fleet <fleet> <account|a> [--force]
```

Moves **every live member** of a fleet, iterating the same per-session `switch`, **and** updates
the fleet's default in one action, so the "I set the default but the live agents didn't move"
surprise can't happen. It is idempotent (members already on the target are skipped), and a **cooking
member is skipped** unless `--force` (which switches it now, losing its turn), never a silent
mid-turn kill. The summary lists moved / skipped / failed, and the exit code is non-zero if any
member failed. A **dormant** member has nothing to restart: its record is moved, so it wakes on the
new account. `cct account set-fleet` points you at this command for the live half.
