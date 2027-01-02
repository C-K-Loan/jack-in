---
title: "Install, the nitty-gritty way"
description: "Every step, option and choice of installing jack-in by hand, for people who want to know."
---

This is the full explanation. The [short install](/install) gets the same result with an agent doing the typing.

## 1. Requirements

| Need | Version | Notes |
|---|---|---|
| Linux | | the checked platform; macOS and Windows are not verified |
| Python | 3.10+ | standard library only |
| tmux | 3.2+ | every agent runs in a named tmux session |
| a coding agent | | Claude Code, `codex`, `opencode`, `vibe`, `gemini`, `qwen`, `pi`, `goose`, `aider`, `crush`, `agy`; you install and sign in yourself |
| git | any | only to install from a checkout |

Check: `python3 --version` and `tmux -V`.

## 2. Get jack-in

**The release file (`cct.pyz`).** One file. In an empty folder, download it together with its checksum list and the release notes, and compare the SHA-256 of the file with **both** the checksum list and the line in the release notes. Install only if all three agree:

```sh
curl --proto '=https' -fLO https://github.com/C-K-Loan/jack-in/releases/download/v0.0.2/cct.pyz
curl --proto '=https' -fLO https://github.com/C-K-Loan/jack-in/releases/download/v0.0.2/SHA256SUMS
curl --proto '=https' -fL -o release-notes https://github.com/C-K-Loan/jack-in/releases/tag/v0.0.2
h=$(sha256sum cct.pyz | cut -d' ' -f1)
grep -qxF "$h  cct.pyz" SHA256SUMS && grep -qF "cct.pyz sha256 $h" release-notes && echo "ALL-THREE-OK $h"
```

No `ALL-THREE-OK`: stop, do not install. Then:

```sh
mkdir -p ~/.local/bin && install -m 755 cct.pyz ~/.local/bin/cct   # ~/.local/bin must be on PATH
cct --version
```

Do not install it from a package index by name: `pip install` and `pipx` do not give you a `cct` command.

**From a checkout** (you want the dashboard, the plugins or the skills folder):

```sh
git clone --branch v0.0.2 https://github.com/C-K-Loan/jack-in cct-src && cd cct-src
mkdir -p ~/.local/bin && ln -s "$PWD/bin/cct" ~/.local/bin/cct
cct --version
```

## 3. First checks

```sh
cct doctor       # read-only check of this machine
cct init         # writes ~/.cct/config once (--yes skips the name question)
cct selfcheck    # starts a fake agent, sends one message, stops it: GREEN or RED
cct engines      # which engines are installed and signed in, and why a spawn would fail
```

## 4. Your first agents

```sh
cct demo --new --detach --engine dummy    # a fake engine that only echoes
cct send demo "hello"
cct peek demo
cct kill demo
cct builder --new --detach --engine claude --brief "fix the failing test"   # a real one, in your project folder
```

A send to a stopped agent wakes it. `cct ls` lists agents; `cct <name>` attaches or resumes.

## 5. Structure and existing agents

`cct adopt` lists conversations that were started outside jack-in; `cct adopt "<title>" --as <name>` takes one under jack-in. `cct org add`, `cct org add-fleet` and `cct set-fleet` arrange agents into orgs and fleets. See [Agent hierarchy and structure](/agent-hierarchy) and [Formations](/agent-roles#formations).

## 6. Optional parts

| Part | How |
|---|---|
| **Dashboard** | from a checkout: `CCT_DASH_BIND=1 CCT_DASH_PORT=8765 python3 dash/app.py`, then open `http://127.0.0.1:8765`. It has no login: keep it on loopback and off shared machines. |
| **Voice** | a separate speech-to-text service on your own machine, see [Voice](/dashboard) |
| **Plugins** | switched on with `CCT_PLUGINS=<names>` in `~/.cct/config`; `cct plugins` lists them |
| **Skills for your agent** | from a checkout: `etc/skills/install-skills` (copies into `~/.claude/skills/`; `--link` links them; `--dest` picks another folder). It never overwrites: a file that differs is reported and left. |
| **Other machines** | install on each, list your ssh aliases in `~/.cct/hosts`, address agents as `host:name` |

## 7. What jack-in writes

- `~/.cct/` (or `CCT_DIR`): settings, session mappings, the message log and status records. A new folder is created private (mode 0700).
- **Your engine's configuration.** Before a spawn it records the start folder as trusted where the engine has a trust file. For every Claude launch it adds one `PreToolUse` hook (the kill guard) to that account's `settings.json`. For a bypass launch it may also set `crossSessionInbound` to `accept` there; turn that off with `CCT_INBOUND_ACCEPT=off` or `--no-accept-inbound`.
- Nothing else: no `sudo`, no startup files, no services, unless you start one yourself.

## 8. Permission prompts

jack-in adds no `--yolo` unless you ask. `--yolo` turns the engine's permission prompts off for one spawn; `cct yolo forever` does it for every new spawn (only you may run it, an agent is refused); `cct yolo status` shows it and `cct yolo off` undoes it. Whether an engine asks before it acts is up to the engine.

## 9. Safety in one paragraph

The boundary is your user account, not jack-in. Any process running as you can type into your agents, read their screens and edit `~/.cct`. For code you do not trust, use [a cell](/plugins/cells). Read the security notes before real work.

## 10. Remove it

```sh
cct uninstall           # lists what it would change; changes nothing
cct uninstall --apply   # does it; only you may run this, not an agent
```

Stop your agents first. It deletes none of your data: it moves `~/.cct` into `~/.cct-removed-<UTC>/` with a file that says how to undo.
