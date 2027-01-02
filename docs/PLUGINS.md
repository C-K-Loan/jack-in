# cct plugins (PLG-01, slice 1: loader skeleton + core hooks)

cct has a lean core; everything personal or site-specific ships as an **optional
plugin**. A plugin is trusted code with the same access as core (it sees every
send, spawn and status), so discovery is one auditable knob and the set of places
a plugin may load from is deliberately tiny.

## Turning plugins on

`CCT_PLUGINS` (a profile key, `~/.cct/config`) is a comma list of plugin names.
Empty or unset — the default, and the shipped default — loads **nothing**: cct
behaves exactly as a no-plugin build.

```ini
CCT_PLUGINS=sbie,fetch,home
```

Each name is looked up in exactly two allowlisted places, in order:

1. `<CCT_DIR>/plugins/<name>/` — the host's installed plugins (`~/.cct/plugins/...`)
2. `<repo>/plugins/<name>/` — the checkout's own dev plugins

Nothing else is ever imported.

**An installed plugin must be private to you.** Before anything is imported from
`<CCT_DIR>/plugins/`, the CLI and the dash check `<CCT_DIR>`, `plugins/` (which may not be a link),
the plugin's folder and every file and folder in it: each belongs to you or root and is not group-
or world-writable, else it is refused and the path named, with the `chmod` to run. A link inside a
plugin folder must be relative and never leave that folder. The folders above the real `<CCT_DIR>`
are checked as ssh checks them: yours or root's, and writable by others only when sticky (`/tmp`).
The plugin is imported by the real path that was checked. This is every
plugin there, not only the security ones: any plugin runs in the same process as the rest. cct
writes no bytecode for them. These rules protect against **other users** only, **not against
another process of the same user**, which can rewrite a plugin, `cct.pyz` or the checkout.

**Security plugins** (`calls`, `cellclaude`, `cells`, `fetch`, `devices`, `sbie`) hold a security boundary and
load from `<repo>/plugins/<name>/` **only**. If `<CCT_DIR>/plugins/<name>` also exists (a directory,
a file or a link), cct refuses, naming both paths: move or delete that copy. A checkout never uses
a copy there, not even when it has none of its own. The single file `cct.pyz` ships no plugin code,
so it alone loads them from `<CCT_DIR>/plugins/<name>/` ([INSTALL.md](INSTALL.md#plugins)).

A name with **no plugin** in those two dirs (a typo, a moved plugin, a copy that
sits somewhere else) or a **malformed name** (a path in it) prints one stderr
warning per name per process, naming the plugin, the dirs and the fix. That name is
skipped and the rest load; the command's stdout and exit code are unchanged. What
needs the plugin still refuses: a cell with a devices grant does not start unless
`devices` actually loaded, and `cct doctor hid-lockdown` does not exist without it.
A verb spelled like the missing plugin's name (`cct devices`) is refused; other
verbs of an absent plugin are unknown to cct and are treated like any unknown word.

A plugin that is **there but broken** (manifest, import, register) is refused with a
clear error on every invocation. The same holds for a security plugin with a second copy.
**Every `cct` command then refuses, `cct kill`, `cct ls` and `cct send` included**; only `--help`
and `--version` still answer. To recover:

1. Read the error: it names the plugin (and, for a second copy, the path to remove).
2. Need a command right now? Override the list for that one call:
   `CCT_PLUGINS= cct kill <name>`. Nothing loads in that call, so whatever needs a plugin still
   refuses.
3. Fix or delete the broken plugin (or the second copy), or drop its name from `CCT_PLUGINS` in
   `~/.cct/config`. Background units read the same file; restart the ones that stopped.

Containment is checked on the **resolved** paths: a symlinked
`plugins/<name>` (or a symlinked `__init__.py`) whose target lives outside the
allowlisted root is refused, not loaded from its target — `is_file()` follows
links, so the allowlist resolves every hop first.

A plugin that is **present but not enabled** is disabled: its declared verbs
answer `cct: '<verb>' is a plugin verb — it needs plugin '<name>' (set
CCT_PLUGINS in your profile to enable it)` instead of falling through to spawn.
The manifest is read statically (ast, no import), so a disabled plugin's code
never runs. A disabled plugin whose `__init__.py` does not parse is skipped: it never
stops another command (`cct plugins` lists it as BROKEN).

## The manifest (`plugin.json`)

Every plugin declares what it needs in `plugins/<name>/plugin.json`, a static file checked
without importing the plugin. Its shape is `cct/plugin.schema.json`; unknown fields are refused.

| field | what it declares |
|---|---|
| `name`, `version` | must equal the directory name and the `PLUGIN` dict in `__init__.py` |
| `description` | one line, shown by `cct plugins` |
| `requires.python` | `{"stdlib": true}`, or `{"venv": "CCT_..."}`: the key naming a venv dir or its python; `"hard": false` when the plugin loads without it |
| `requires.host` | `os` (`linux`, `macos`, `windows`), optional `note` |
| `requires.binaries` | `name`, `hard` |
| `requires.credentials` | `name`, `from` (`secret-provider`, `env`, `file`, or `external`: a login or token command of the plugin's own, always UNKNOWN), `config` (key that renames the secret), `hard`; never a value |
| `requires.units` | systemd units the plugin adds: `name`, `scope`, `fix` (the install command), `hard` |
| `requires.config` | `key`, `default` (string or null), `required`, `hard`; a key ending `_` is a family |
| `requires.network` | `kind` (`listen`, `outbound`), `address`, `scope` (`loopback`, `tailnet`, `lan`, `internet`), `config` |
| `requires.privileges` | `who` (`root`, `sudo`, `human`), `step` |
| `requires.depends_on`, `requires.conflicts` | other plugin names |
| `dash` | what `dash.py` serves: `get_routes`, `post_routes`, `raw_routes`, `spa_paths` (lists of paths), `panel` (its path); anything else it registers is refused |
| `unverified` | what nobody could verify; reported as UNKNOWN |

**Loading.** A plugin with a missing or bad `plugin.json`, or a missing HARD requirement (the OS,
a venv, a `depends_on`, an active `conflicts`, or any entry with `"hard": true`), is not loaded:
one stderr line names the file and field, or the requirement and its fix. Other commands keep
working; what needs the plugin refuses, its verbs included. A missing soft binary or credential
warns once and the plugin loads. A plugin installed in `<CCT_DIR>/plugins/` needs a `plugin.json` too.

**Checking.** `cct plugins` lists every plugin found (enabled or not, version, one line).
`cct plugins check <name> [--json]` prints each requirement as PASS, MISSING or UNKNOWN with a
fix; rc 1 when a hard one is missing or the manifest is bad. It opens no socket, starts no process
and never reads a secret: with `CCT_SECRET_CMD` set, a secret is UNKNOWN. Every enabled plugin loads (its code runs) before any `cct` command, `plugins check` and `doctor` included; a disabled one is never run. `plugin.json` must be a regular file of at most 256 KB with no control or invisible characters in its strings, and a credential's `config` may not name a `CCT_SECRET_*` variable. `cct doctor` shows one
row per enabled plugin.

**Looking.** `cct plugin list` and `cct plugin info <name>` (both with `--json`) show what a plugin
declares: tier (`security` when core's own list names it, else `optional`), version, enabled or not,
settings as set or not set (never the value), credentials by name, network, units, privileges, and
the sha256 of its `plugin.json` (which does not cover its code). They run before any plugin loads:
no plugin code runs, no secret is looked up, no process starts, nothing is written. They also work
when a broken plugin makes every other command refuse. A plugin cct would not load is listed as
REFUSED with its folder name and the reason, nothing else from its files.

**Bundles.** `bundles/<name>.json` in this checkout is a named, public list of plugins: `bundle`
(equals the file name), `version`, `description`, `visibility` (must be `public`) and `items`
(`{"plugin": "<name>", "optional": true}`). `cct plugin` shows them; it installs and enables nothing.

**In a PR.** Paste the output of `python3 scripts/plugin_deploy_note.py <base-ref>` (committed
changes) into the PR body: the `CCT_PLUGINS` addition first, then new requirements, secrets,
units to restart and ports.

## The interface

A plugin is a directory `plugins/<name>/` with a `plugin.json` (above), an `__init__.py` exposing a
`PLUGIN` manifest dict (a plain literal — it is read without importing the
module) and one function:

```python
PLUGIN = {
    "name": "sbie",
    "version": "1",
    "cli": True,          # informational
    "verbs": ["sandbox", "box-proxy"],   # every verb and alias register() adds
    "keys": [("CCT_PLUGIN_SBIE_LIMIT", "profile", "...")],  # (name, tier, doc) knownkey rows
    "hooks": ["spawn", "send"],          # the events register() subscribes to
    "doctor": ["box-check"],             # the `cct doctor <name>` checks it adds
    "subcommands": ["sandbox-model box-proxy"],  # the core seams it serves
    "services": [],                      # the core services it serves
}

def register(api):          # called once at startup, after the manifest check
    api.add_command(Command(...), handler)   # a CLI verb, same contract as a core one
    api.add_hook("spawn", fn)                # a core-event subscriber
    api.add_keys(PLUGIN["keys"])             # config keys, only CCT_PLUGIN_<NAME>_*
```

All of these lists (not `cli`) are enforced: registering anything they do not list is
refused with an error that names the plugin and the missing entry. The loader compares with the
literal in the file, so code that changes `PLUGIN` at run time gains nothing.

### `api.add_command(cmd, handler)`

`cmd` is a `cct.commands.Command` row (name, group, args, blurb); the handler has
the same contract as a core handler: `handler(cfg, argv_after_the_verb) -> exit
code`. The verb is appended to every registry the core derives from the command
table — `--help` (both `cct <verb> --help` and the rendered subcommand section),
the typo-guard, and the reserved session names — so a plugin verb behaves like a
core verb and can never spawn a session. The name and every alias must be free
across the whole verb space: the public registry, the dispatch table's underscore
internals (`_relaunch` & co. are load-bearing entrypoints), the RETIRED words
and the reserved names — a verb that would shadow any of them is refused, as is
any `_`-prefixed name.

### `api.add_hook(event, fn)`

Four events, emitted at exactly one choke point each:

| event | fired when | ctx keys |
|---|---|---|
| `spawn` | a session launch completed (fresh, resume, restart, relaunch, or a fork: `mode` is `branch`) | `name, engine, model, fleet, cwd, mode, uuid, pty` |
| `send` | a send outcome settled (delivered, undelivered/unconfirmed, or a reaper KEEP reply) | `sender, target, project, priority, kind, msg, status` (+ `outcome` on the first two) |
| `status` | an agent's status record was written | `name, identifier, state, reason, on, prev_state` (`prev_state` is the state before an `agent-status` write, `None` for any other write) |
| `inbox` | a message was parked for a dormant target | `name, sender, text` |

`fn` is called synchronously as `fn(**ctx)`; take `**_ctx` for keys you don't
use (the set is additive, like the bus). Hooks are best-effort: a subscriber
that fails — any failure, including a `sys.exit()` — gets one stderr warning
and **never** breaks the core path that emitted (a real Ctrl-C still
interrupts). With no subscribers, `emit` is a no-op. The DB bus row stays the
durable audit trail; hooks are the live, in-process seam. An unknown event name
is refused at `add_hook` time — a typo there would subscribe to silence.

### `api.add_doctor_check(name, fn)`

Register a `cct doctor <name>` sub-check: `fn(cfg, out) -> exit code` (0 pass, 1 fail),
read-only like every doctor check, printing its findings to `out`. The name must be a free
plain lowercase word — never `tmux-cgroup` (the core check) or an already-registered name;
a shadow is refused at register time. The devices plugin registers `hid-lockdown` this way.
The check has the same trust as a core one: it may refuse a grant, so it fails closed and
names exactly what to ask the operator for when it cannot read its state.

### `api.add_subcommand(verb, sub, handler)`

Serve one sub-verb that a core verb delegates; `handler(cfg, argv_after_the_verb) -> exit code`.
Core declares the seams (`_SEAMS` in `cct/plugins.py`), today `sandbox-model box-proxy`,
`box-proxy-unit` and `box-allow` (the `sbie` plugin), `brief` and `template` (the `fetch`
plugin), Anything else, or a second registration, is refused. Without the plugin the core verb
answers that it needs it.

### `api.add_service(name, obj)`

Hand core the object it CALLS for a declared seam (not a CLI word). Today `fetch` (`obj.allow(cfg)`
and `obj.secret(cfg)`), served by the plugin of the same name. Core reads it through
`plugins.require`, which refuses unless the plugin actually loaded.

The `fetch` plugin serves the download helper of a sandbox cell: search and download legal files (for example public-domain and openly licensed media, Linux ISOs). Only download files you are legally allowed to. jack-in does not endorse downloading anything illegal. Without it, a cell whose
settings resolve `fetch=on` does not launch and no provisioning script is printed for it, so the
token secret and the proxy route are never silently dropped. The setting itself, its human gate,
the runner's `torrent_token` secret row and the in-box files stay in core.

The `cellclaude` plugin is the host side of a claude in a cell: one proxy per cell that holds the
model key, checks every request and keeps a daily budget (`docs/ISOLATION.md`, "A claude in a cell").

### `api.add_keys(keys)`

`(name, tier, doc)` rows merged into this process's knownkeys check, so the
CFG-03 unknown-profile-key warning stays quiet for them. A key must start with
`CCT_PLUGIN_<NAME>_` (the plugin's name in upper case, `-` as `_`), so a plugin can never
redefine a core key, and a key another plugin registered is refused. (CONFIG.md carries the rows for the shipped plugins' keys, e.g. `CCT_PLUGIN_KANBAN_*`.)

## User hooks (config-level, no plugin needed)

Two optional profile keys run YOUR command through the same `status` event the plugins subscribe to.
Both are off unless set (see docs/CONFIG.md for the rows):

| key | runs | blocks? |
|---|---|---|
| `CCT_HOOK_STATE` | when an agent's state changes to one of `CCT_HOOK_STATES` (default `idle,blocked,waiting,done,crashed`; also `working`; `needs-input` = `waiting`) | never |
| `CCT_HOOK_READY` | before `cct task status <id> ready-for-review` | only on exit code 2 |
| `CCT_HOOK_TIMEOUT` | seconds before the command is killed (default 5, 1..60) | |
| `CCT_HOOK_PRIVATE_FLEETS` | comma list of private fleets the hooks may also run for (default: none) | |

The command is split like a shell word list but run **without a shell**, in the caller's working
directory, with the user's own rights, in its own process group (killed whole on timeout).
It reads one JSON object on stdin: `{"event":"state","name","fleet","state","prev_state",
"needs_input","reason","on","ts"}` or `{"event":"ready","id","project","by","note","ts"}`. The state
hook also gets four arguments after your own: agent name, fleet, old state, new state (old or fleet
may be empty).

**Which executable is run.** The first word must be an absolute path (no `~`, no `PATH` lookup) to
an executable file owned by you or root and not group- or world-writable, in directories that are
owned by you or root and that no one else can write (a sticky directory like `/tmp` is fine). With
the usual umask 002 a new script is group-writable: `chmod go-w` it. Anything else is refused and
not run. Every directory and link on the way to the file is checked. Words after the first are
your own arguments and are not checked, so name your script itself, not `sh /path/to/script`.

The file is opened once, checked, and run through that open descriptor. So a script sees its own
path (`$0`, `__file__`) as `/proc/self/fd/N`: do not load neighbouring files relative to it.

This check keeps OTHER users out. Your agents run as you, so it does not stop an agent from editing
your hook script.

**Crashed.** `crashed` fires when an agent's process dies without `cct kill`/`stop`/move/ttl behind
it (the same event that writes the `pane-gone` record); a clean `/exit` does not fire it.

**Private fleets.** Neither hook runs for an agent of a private fleet unless your profile names that
fleet in `CCT_HOOK_PRIVATE_FLEETS`. While any fleet is private, an agent whose mapping is missing
or unreadable counts as private.

What a hook can see: those fields (state words, the agent or task id, the agent's own one-line
reason or note) plus everything the user's account can reach, since it is the user's command. What it
cannot see from cct: no `CCT_*` variable, token or session env (the environment is `PATH HOME LANG
USER LOGNAME` only), no transcript, pane, message body or draft, no other agent's record. Its output
is discarded, except the first 2000 characters a ready gate prints when it vetoes. The state hook is fire-and-forget: it is started detached
(a small supervisor process owns its timeout and group kill), so `cct agent-status` returns at once
and a slow hook never stalls an agent; it prints nothing into any pane. The ready gate is
synchronous by design: a refused or missing command, crash, timeout or non-zero exit other than 2
warns on stderr and the move stands.

A failure of either hook is written to `cct errors` once, and again only after the hook has
succeeded or has failed differently. Nothing is retried. The ready gate fails open, so a broken script never wedges a dev; only an explicit exit
2 refuses. Hooks are installed by the `cct` CLI entry point, so a status write that does not go through it
(an in-process service) does not run them.

## The dash side

The dash reads the same `CCT_PLUGINS` list and the same two directories (`dash/srv/plugins.py`; it
imports nothing from `cct`, so the rules are restated there). A plugin with a `dash.py` beside its
`__init__.py` may define any of:

```python
get_routes  = {"/api/x": fn}   # fn(app, h) -> (status, json object)
post_routes = {"/api/x": fn}   # fn(app, h, body) -> (status, json object); body is the parsed JSON
raw_routes  = {"/x/": fn(app, h, rest) -> (code, ctype, bytes, headers)}  # GET of anything under the prefix /x/ (not /api/); the dash sends the bytes as they are
spa_paths   = ["/x"]           # page URLs that serve the app shell
panel       = {"path": "x", "tab": "My tab", "html": "<p>...</p>"}   # one nav tab; no <script>/<style>
                                                                      # optional "script": JS text, served as a hashed
                                                                      # /assets/plugin-<hash>.js and loaded after the <main>
```

Every route, raw prefix, page path and the panel must also be listed under `dash` in `plugin.json`,
which is read before `dash.py` is imported:

```json
"dash": {"get_routes": ["/api/x"], "post_routes": ["/api/x"], "spa_paths": ["/x"], "panel": "x"}
```

An undeclared one skips the plugin as a whole. The manifest is there so a reader can see what a
plugin serves; it is not a sandbox, a loaded plugin is trusted code.

`app` is the dash module and `h` the request handler. Plugin routes run after the dash's own auth
checks (a POST also needs the per-boot token) and core routes always win. Unlike the CLI, the dash
never refuses to start over a plugin: a missing, broken or greedy one is skipped as a whole, with
one stderr line naming it. Plugins load at dash start; restart the dash after a change.

`dash.py` is dash code and follows the dash rules: `make dash-ruff` lints it and `make dash-cov`
holds it at 100%. ruff, mypy and the pytest coverage of core exclude `plugins/*/dash.py`; every
other file of a plugin, `__init__.py` included, stays under the core rules.

## Scope so far

`devices`, `fetch`, `sbie`, `home`, `kanban`, `preview` and `diffreview` ship in the tree. The `home` plugin (`plugins/home`) serves
the "last messages from <human>" route and list in the fleet report (also read by
`cct fleet-report show`). The `kanban` plugin (`plugins/kanban`) adds the dash "Board" tab: `/api/kanban` (columns from task status; a card moves to In progress when its assigned agent is working and to Done when a `PR #N` it names is merged, display only; each `gh` lookup has 5 s, a failed one shows "PR status unavailable" and is cached like an answer; optional token keys `CCT_PLUGIN_KANBAN_GH_TOKEN_FILE` (dash user's, mode 0600) else `CCT_PLUGIN_KANBAN_GH_TOKEN_CMD`, given to `gh` only as `GH_TOKEN`) and `/api/kanban/move` (`cct task status`, owner's devices only). The `preview` plugin (`plugins/preview`) adds the dash "Preview" tab: the port of an agent's dev server, a path, and desktop/tablet/phone sizes around an iframe on `/preview/<port>/<path>`, which the dash relays from `127.0.0.1:<port>` only, and only for the ports listed in `CCT_PLUGIN_PREVIEW_PORTS` (comma list, default empty = nothing; never the dash's own), only for the owner's own devices even when the peer check only logs; GET only; no redirects followed, no cookies; 10 s per read, 15 s and 8 MB per answer, at most 4 at once (then 503); the page runs sandboxed with an opaque origin, so it cannot reach the dash's token or API, and its own fetch()/XHR and absolute `/paths` do not work). The `diffreview` plugin (`plugins/diffreview`) adds the dash "Diff" tab: `GET /api/diff` reads a local agent's worktree changes (since it left the nearest main/master, or not committed yet; new files included) through a throwaway git dir, so the agent's own git config never runs a command and its repo is never written; the comments a person puts on lines go to the agent as one ordinary dash message (`/api/send`). Agents on other hosts and private fleets are not shown. It reads only the folder cct recorded for the agent (its cwd), never one that touches a private agent's folder, and shows nothing when the private-fleet list cannot be read. Files named like secrets (`.env*`, `*.pem`, `*key*`, `*credential*`, `id_*`, `.netrc`, ...) are listed as "not shown". One request has 20 s in all. `cct plugin install` and the other moves land in later slices.

## Packaging

`scripts/build_pyz.py` puts `cct/` only into the core `cct.pyz`. `--plugin NAME|all` builds each
plugin alone into a reproducible `dist/plugins/<name>.zip` (`make plugin-zips`); it packs every
file of the plugin dir except caches and dot files, and refuses a symlink. Installing and
enabling one on a host: [INSTALL.md](INSTALL.md#plugins).

### Moving code into a plugin: the deploy rule

A PR that moves code into a plugin, or adds one a running service needs:

1. Its deploy note names the exact `CCT_PLUGINS` addition (the whole line) as the **first** step,
   before the deploy.
2. A systemd unit or other service entry point that runs the moved code keeps working for **one**
   deploy when the plugin is not in `CCT_PLUGINS`: it loads it from the checkout's `plugins/`,
   prints one warning naming the missing entry, and runs. The PR tests that.
3. The grace is only for service entry points. Launch, revive and containment checks still refuse
   without the plugin.
