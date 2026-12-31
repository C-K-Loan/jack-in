---
title: Install and requirements
description: "The requirements and the steps to install cct on a machine."
---

# Install

## Requirements

| Dependency | Version | Notes |
|---|---|---|
| Python | 3.10+ | standard library only |
| tmux | 3.2+ | |
| git | any | to get the code |
| an engine | | Claude Code, `codex`, `opencode`, …: you install and log in yourself |

Linux is the checked platform. **macOS is not verified**: there are no launchd units and some
identity checks need Linux.

## From a checkout (recommended)

```sh
git clone <repository-url> cct && cd cct
mkdir -p ~/.local/bin && ln -s "$PWD/bin/cct" ~/.local/bin/cct   # ~/.local/bin must be on PATH
cct --version
cct doctor    # read-only
cct init      # writes ~/.cct/config once (--yes: no name question)
```

## Single file (`cct.pyz`)

```sh
python3 scripts/build_pyz.py dist/cct.pyz
python3 dist/cct.pyz doctor
```

The file holds the [dummy engine](/engines/dummy); the dashboard is not inside it. `pip install` and
`pipx` do **not** give you a `cct` command; `pip install -e ".[dev]"` is for development only.

## What cct writes

- `~/.cct/` (or `CCT_DIR`): settings, session mappings, the message log and status records. New
  state directories are private (0700), with two exceptions that sandbox cells must reach.
  Existing directories are never changed, and most files follow your umask. On a shared machine
  run `chmod 700 ~/.cct`.
- Engine configuration. Before a spawn cct records the start directory as trusted (for engines
  with a trust file). For every Claude launch it adds the [kill guard](/model/killguard) hook to
  that account's `settings.json`, and does not start the agent when it cannot. For a bypass launch it may also set `crossSessionInbound` to
  `accept` there; turn that off with `CCT_INBOUND_ACCEPT=off` or `--no-accept-inbound`.

## Removing it

`cct uninstall` takes cct's own traces off your account. It deletes none of your data. Run it in
your own shell, not from inside an agent:

```sh
cct uninstall           # dry run: lists what it would change and what it leaves; changes nothing
cct uninstall --apply   # does it; only you may run this, an agent is refused
```

Before `--apply`, stop your agents (`cct ls`, `cct kill <name>`), quit any engine still running and
stop the dashboard and cct services; it refuses while one of these is running.

It removes cct's kill-guard hook and `cct` MCP entry from Claude's settings, the line in your tmux
config that sources cct's keys, and links in `~/.local/bin` that point into the cct it runs from. It
moves your state folder (`~/.cct/`, or the `CCT_DIR` your config names), cct's systemd user units
and a single-file `~/.local/bin/cct` into one folder, `~/.cct-removed-<UTC>/`. Files it edits are
copied there first. `sh ~/.cct-removed-<UTC>/RESTORE.txt` undoes the steps.

It leaves these, and lists them: root's files (`/etc/cct-*`, the human-proof file, sudoers entries,
user lingering), cells and their containers, other users' homes, account folders (`~/.claude-*`),
backups and replicas, folders you trusted in an engine, `crossSessionInbound` in Claude Code's
settings, shell completion, the marked block in `~/.zshrc`, the install skill, tmux helpers beside
cct, a `[mcp_servers.cct]` block you pasted into Codex's config, and the checkout.

**By hand**, if `cct uninstall` cannot run: stop your agents, then delete the `~/.local/bin/cct` link
(or file) and the checkout. `~/.cct/` holds your history; keep it unless you are sure you do not want
it. Remove the hook and the other engine settings [listed above](#what-cct-writes) yourself.

Next: the [Quickstart](/quickstart).
