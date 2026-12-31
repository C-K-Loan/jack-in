---
title: Doctor and troubleshooting
description: "Run the read-only host checks of cct doctor and fix what they report."
---

# `cct doctor` and troubleshooting

```
cct doctor                  # read-only host checks
cct doctor --json           # the same checks as JSON: {"ok", "checks": [{check, ok, detail, required}]}
cct doctor tmux-cgroup      # exit 1 if the tmux server sits in a service cgroup
cct engines [engine]        # is each engine installed and signed in, and why a spawn would fail
```

`cct doctor` writes nothing. It prints one line per check, marked `ok`, `note` or `FAIL`, and
exits 1 only when a required check fails.

| Check | Required | What it looks at |
|---|---|---|
| `python`, `tmux` | yes | minimum versions (3.10, 3.2) |
| `engine` | no | which engines are on `PATH`; with none it points at the dummy demo |
| `login` | no | for each installed engine, whether a login was found (not tested) |
| `state dir` | yes | the state directory is writable, or can be created |
| `backup` | no | shown when the transcript backup leaves out this host's shared opencode `tool-output` folder because a backup-off agent uses it |
| `state perms` | no | shown when group or others can write the state directory |
| `profile` | no | whether `~/.cct/config` exists (`cct init` writes it) |
| `agent root` | no | where new agents start |
| `session dir` | no | the dashboard reads the directory cct writes |
| `permissions` | no | whether permission bypass is on for every spawn |
| `history` | no | whether Claude Code may delete old transcripts: every Claude config home here (accounts and cells) needs `cleanupPeriodDays` of 3650 or more in its `settings.json`; the note names the fix |
| `machines` | no | hosts that are named but have no display name in `~/.cct/machines` |

A plugin can add a named check, for example `cct doctor hid-lockdown` from the
[devices plugin](/plugins/devices).

## The tmux status bar

cct sets per-session tmux options that a status bar can read (`@acct`, `@fleet`) and offers
`cct _hb-status <session>` for the [heartbeat](/heartbeat) countdown. A snippet ships at
`docs/tmux.conf.example`. cct never edits your `~/.tmux.conf`.

## Common situations

- **`cct send` returned non-zero.** Read the [exit code](/send). 0 and 5 both mean delivered.
- **A spawn did not come up.** Run `cct engines <engine>`: it says whether the binary and a login
  are there.
- **A remote host does not answer.** `cct hosts check` probes every configured alias. Sends to it
  are [queued](/model/sleeping-host-queue).
- **The machine or tmux crashed.** See [Recover](/model/recover).
- **Something failed quietly.** `cct errors` shows this host's structured error log, and
  `cct log` the recent fleet activity.
