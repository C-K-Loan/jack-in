# Installing cct

## Requirements

| Dependency | Version | Notes |
|---|---|---|
| Python | 3.10+ | standard library only; these docs were checked on 3.10 and 3.12 |
| tmux | 3.2+ | checked on 3.4 |
| git | any | to get the code |
| an engine | | Claude Code, `codex`, `opencode`, ...: you install and log in yourself |

Install them with your system's package manager. Checked on Linux only; **macOS is not verified**
(there are no launchd units, and some identity checks need Linux).

## From a checkout (recommended)

```sh
git clone <repository-url> cct && cd cct
mkdir -p ~/.local/bin && ln -s "$PWD/bin/cct" ~/.local/bin/cct   # ~/.local/bin must be on PATH
cct --version
cct doctor    # read-only
cct init      # writes ~/.cct/config (mode 600) once
```

`cct init` finishes with no engine installed and then points at the `dummy` demo. It and
`cct doctor` say for each installed engine whether a login was found, without opening the file,
starting the engine or using the network. A found login is not tested.

The dashboard (`dash/`) runs from the checkout; see [Dashboard](#dashboard-optional).

## Dashboard (optional)

From the checkout:

```sh
CCT_DASH_BIND=1 CCT_DASH_PORT=8765 python3 dash/app.py    # then open http://127.0.0.1:8765
```

With `CCT_DASH_BIND` set it listens on loopback only (and skips its background disk and process
sampling). Without it, it still listens on loopback only; `CCT_DASH_TAILNET=1` adds this
machine's Tailscale address (read SECURITY.md first). It has **no login**: any process or user that can connect to
`127.0.0.1` on this machine can use it. Do not run it on a shared machine.

`cct selfcheck` starts a fake agent in a throwaway home and state folder, sends it one message,
stops it and prints GREEN or RED. It needs no model and no account, and it says nothing about
your real engine or login. Where your own `~/.cct/config` says `CCT_CGROUP=on`, the fake agent
starts under those limits too, through your systemd user manager. Like any start there, this sets
the usual limits on cct's own systemd slices, which stay.

## Single file (`cct.pyz`)

```sh
python3 scripts/build_pyz.py dist/cct.pyz
python3 dist/cct.pyz --version
python3 dist/cct.pyz doctor
```

Built in a git checkout, the file holds tracked files only and `--version` names the commit
(elsewhere it shows `(unknown)`). Sessions, sends and the kill guard work from the file. Keep it
executable if you install timers (`chmod +x`): systemd units run it directly. `make pyz` also
writes `dist/SHA256SUMS`.

The file holds its own fake engine: `--engine dummy` works with no model and no account (it only
echoes what it is sent). Not inside the file, so these need a checkout: the dashboard, `etc/`
(sandbox cells, the shipped role document, the Gemini and Qwen update-off settings, so those two
may update themselves), the clipboard shim, and any [plugin](#plugins).

`pip install` and `pipx` do **not** give you a `cct` command: `pyproject.toml` declares no script
entry point. `pip install -e ".[dev]"` is for development only.

## Plugins

The core (checkout or `cct.pyz`) ships no plugin switched on, and `cct.pyz` holds no plugin
code at all. Plugins are installed and enabled **per host**: do this on every host that needs
one. The interface and trust rules are in [PLUGINS.md](PLUGINS.md).

**Where the files live.** A plugin is loaded from `<CCT_DIR>/plugins/<name>/` (default
`~/.cct/plugins/<name>/`), else from `plugins/<name>/` of the checkout cct runs from. A
checkout needs no install step. An installed copy **wins over the checkout**, so on a checkout
host remove a stale one, or it goes on being loaded after `git pull`. The **security plugins**
(`calls`, `cellclaude`, `cells`, `fetch`, `devices`, `sbie`) are different: a checkout loads them from itself only
and refuses every command while `<CCT_DIR>/plugins/<name>` exists. Only a `cct.pyz` loads them from
there ([PLUGINS.md](PLUGINS.md)).

**Install next to a `cct.pyz`.** Build the archives from the same source as the `.pyz`, copy
them to the host and extract:

```sh
python3 scripts/build_pyz.py --plugin all          # dist/plugins/<name>.zip; or --plugin sbie
mkdir -p ~/.cct/plugins
python3 -m zipfile -e dist/plugins/sbie.zip ~/.cct/plugins/
chmod go-w ~/.cct                                  # cct loads no plugin that others can write:
chmod -R go-w ~/.cct/plugins                       # a umask of 002 leaves both group-writable
```

To upgrade, move the old `~/.cct/plugins/<name>/` away first: extracting over it keeps files the
new version dropped.

**Enable.** List the names in `~/.cct/config`, then restart the dashboard and any cct service:

```ini
CCT_PLUGINS=sbie,fetch
```

An unknown name prints a warning and is skipped. A feature whose plugin is not loaded refuses
and names it.

**Upgrading past a plugin move.** When a release moves a feature out of the core into a plugin,
add the plugin's name to `CCT_PLUGINS` **first**, then deploy, then restart the services. The
release's deploy note names the exact line. A service that runs the moved code gets one deploy
of grace: without the entry it loads the plugin from the checkout, prints one warning naming the
missing entry, and runs. Launch, revive and containment checks get no grace: they refuse without
the plugin.

**The shipped plugins**

| plugin | gives |
|---|---|
| `home` | dashboard only: the "last messages from <human>" route and list in the fleet report |
| `sbie` | `cct sandbox-model box-proxy`, `box-proxy-unit`, `box-allow` (the tool a cell calls) and boxd: the sandbox plugin, a Windows sandbox (Sandboxie) |
| `fetch` | a sandbox cell's download helper: search and download legal files (for example public-domain and openly licensed media, Linux ISOs). Only download files you are legally allowed to. jack-in does not endorse downloading anything illegal. Gives `cct sandbox-model brief`, `template` |
| `devices` | USB devices for a sandbox cell: `cct devices`, `cct doctor hid-lockdown` |
| `kanban` | dashboard only: the "Board" tab (`/api/kanban`), columns from task status |
| `preview` | dashboard only: a tab that shows a local dev server in phone, tablet and desktop sizes |
| `calls` | voice calls from the dashboard: `cct calls` |
| `cellclaude` | the host side of a Claude in a sandbox cell: `cct sandbox-model claude-unit`, `claude-key`, `claude-proxy` |

A plugin's manifest is the `PLUGIN` dict in its `__init__.py` (see `docs/PLUGINS.md`); there is no `cct plugins` verb.

The `.pyz` carries no `etc/` and no dashboard: whatever uses them (sandbox cells, and so `fetch`
and `devices`; the dashboard, and so `home`) runs from a checkout. boxd runs on the Windows box
host: extract `sbie.zip` into `<dir>\plugins\` there and run `python -m plugins.sbie.sbiemain`
from `<dir>`. Its `config.json` must say which GPU state endpoint to ask
(`"gpu_url": "https://host.example/state"`; no answer counts as busy), or `"gpu_url": ""` to run
without the GPU hold signal. Without the key boxd does not start.

**Coming:** `cells` (the sandbox cells themselves) is still being moved out of the core. Until then
it is part of the core and needs no `CCT_PLUGINS` entry.

## Permission prompts (`--yolo`)

`--yolo` turns the engine's permission prompts off for one spawn; `cct yolo forever` does it for
every new spawn (only the human may: an agent is refused), `cct yolo status` shows the setting and
`cct yolo off` undoes it.

## Claude Code skills (optional)

`skills/` holds short [Claude Code skills](../skills) for an agent that runs under cct: sending
messages, publishing its state, starting a helper agent and reaching the human. Nothing installs them
for you. From a checkout:

```sh
etc/skills/install-skills           # copy into ~/.claude/skills/
etc/skills/install-skills --link    # or link them, so a `git pull` updates them
```

`--dest <dir>` picks another skills folder (another account's config folder, for example). The script
never overwrites or removes anything: a skill file that differs is reported and left as it is (rc 1). To take
a newer copy, move yours aside and run it again.

## What cct writes

- `~/.cct/` (or `CCT_DIR`): settings, session mappings, the message log, status records. A new directory is
  created private (0700); state files follow your umask inside it. If you made it yourself, check it
  with `ls -ld ~/.cct` and `chmod 700 ~/.cct` on a shared machine.

- Engine configuration. Before a spawn cct records the start directory as trusted (for engines
  with a trust file, such as `~/.claude.json`). For every Claude launch it adds a `PreToolUse`
  hook (the kill guard) to that account's `settings.json`; for a bypass launch it may also set
  `crossSessionInbound` to `accept` there (turn that off with `CCT_INBOUND_ACCEPT=off` or
  `--no-accept-inbound`).

## First check

```sh
mkdir -p ~/demo && cd ~/demo
# from cct.pyz: use `python3 /path/to/cct.pyz` for `cct`
cct demo --new --detach --engine dummy
cct send --from me demo "hello"
cct kill demo
```

## What is core and what is optional

Core, on one machine: spawn, resume, send, peek, ls, kill, `agent-status` and `set-task`, the task
store, the inbox, `cct run`, the MCP server (`cct mcp`).

Optional, partly tied to the lab cct grew up in: the `~/Agent/<org>/<project>` layout and `cct org`,
a central database replica and backup, sandbox cells, systemd user
units (Linux), Tailscale access to the dashboard, voice notes, [plugins](PLUGINS.md)
(trusted code with full access; none is loaded unless you list it in `CCT_PLUGINS`). These were
not exercised for these docs.

Also optional: agents on other machines over ssh. Between two Linux hosts, spawn, send in both
directions, peek and kill were checked with the fake engine. What the other host needs is in
[Remote](site/content/remote.md#what-the-other-host-needs).

## Removing cct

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
