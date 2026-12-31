# Isolation cells (sandbox orgs and fleets)

An isolated agent runs inside a **cell**: its own Linux user and container, no network of its own,
and one way out, the org's egress broker, which passes only what the cell's allowlist names.
Isolation is one setting you can put on two levels. Code: `cct/isolation.py`.

```
cct org set-isolation <org> [--fleet F] [on|off|clear] [model=<mode>] [fetch=on|off] [allow=host:port|@pkg-mirrors|@git-mirrors,...] [project=<folder>] [root=on|off] [tools=<names>] [rate=N hostrate=N conns=N down=<size> up=<size>]
cct org isolation [<org>] [--fleet F [--agent A]] [--json]     what a launch there gets, and why
```

## The setting

| Field | Values | Meaning |
|---|---|---|
| state | `on` / `off` | the cell exists (`on`) or not (`off`) |
| `model=` | `openrouter` / `local` | which model endpoint the cell's opencode gets |
| `fetch=` | `on` / `off` | the download helper (`cct-fetch`: search and download legal files (for example public-domain and openly licensed media, Linux ISOs)): its secret and its allowlist entry. It also gives rate-limited read access to the public web through the queue proxy |
| `allow=` | `host:port,host:port` | extra hosts on the cell's allowlist (the model endpoint is added for you) |
| `project=` | one folder name | a FLEET cell's one visible folder under the org folder (default: the fleet's name); see Project scope |

`key=` with nothing after it drops that field; `clear` drops the whole row at that level.

## Two levels, most specific wins

The levels are **org** and **fleet** (`--fleet F`). Each field resolves on its own: fleet beats
org beats the default. A level that says nothing inherits. So a fleet can inherit its org's `on`
and override only `model`. `allow=` is not merged: the most specific non-empty list replaces the
rest. With no level setting a field, state is `off` and model and fetch come from the older global
keys (`CCT_SANDBOX_MODEL`, `CCT_SANDBOX_FETCH`); an org listed in `CCT_SANDBOX_ORGS` counts as
`on` at the org level until a row says otherwise (any case).

`CCT_SANDBOX_MODEL` also decides whether such an org is isolated, so a word that is no mode refuses the
launch, and `off` counts only from the profile: cct refuses an `off` that only the environment says.

`cct org isolation <org> --fleet F` prints the resolved result (`--json` adds which level set each
field). Run it after every change.

**One agent alone cannot be isolated.** A launch, its model, its egress broker and its provisioning
know only the org and the fleet, and an agent's name is no boundary (`cct rename` and `cct branch`
change it). `cct org set-isolation ... --agent A` is therefore refused for everyone, except `clear`,
which removes a row an older cct stored. Give the agent its own fleet instead:
`cct org set-isolation <org> --fleet <new> on`, `cct set-fleet A <new>`, `cct restart A`. A stored agent row
changes nothing; `cct org show` and `cct org isolation <org> --fleet F --agent A` print it as
`NOT applied` beside what the agent really gets.

## What a cell is

The cell is `<org>` (an org-level `on`, shared by every fleet and agent below that inherits it) or
`<org>/<fleet>` (a fleet-level `on`, a cell of its own with its own user, container, podman
secrets and egress log). An agent never gets a cell of its own. An `off` below an `on` takes that level out
of the cell. An isolated cell always runs in the container, whatever `cct org runner` says: never
fail-open.

Set it up with `cct org provision-runner <org> [--fleet F]` (prints the sudo steps; `--script` makes
one script to run once as root).

## Only the human may loosen

An agent may only **tighten**: `on`, `fetch=off`, fewer `allow=` hosts. These are
**human-only** and an agent gets "refused" (exit blocked):

- `off` or `clear` on a level that resolves `on` (it removes the box),
- `fetch=on` (besides the download queue it gives the cell rate-limited read access to the public web through the queue proxy, whatever the `net` row says),
- adding any host to `allow=`,
- changing `project=`,
- any write, `on` included, that moves a fleet from its own cell to the whole-org cell (more
  folders, the org's egress), or into a cell whose egress lets out more; the refusal names the fleet,
- changing `model=` on a box that is on (the model's key and route go with it),
- `cct org set-runner` to `scope` or `clear` when that takes a launch out of the container,
- every `cct org set-limits` write: raising a limit frees an org, lowering one can kill all of its
  agents. For the human too, a value one agent cannot run in is refused (the least: `mem=512M`,
  `mem_high=256M`, `pids=64`, `cpu=10%`),
- `cct org set-sandbox` (the vendor per-command sandbox) to `off` or `clear`, and an `on` whose lists
  let commands do more than the ones in force: a host added to `net=` (or the list emptied), a command
  added to `exclude=`, a folder added to `allow_write=` or taken from `deny_read=`. `on` with the same
  or narrower lists is free,
- `cct yolo forever`, which starts every new agent without permission prompts (`off` and `status` are
  free),
- `cct org set-net` on a cell (its egress is the human's to widen or narrow; also gated whenever the fleet has a cell Linux user). Adding a host counts in every mode, `none`
  too, because the stored list stays for the next mode; a mode change that puts a stored list in
  force names every host on it.

Addresses in settings are not approvals. `CCT_SANDBOX_LOCAL`, `CCT_SANDBOX_PROXY` and
`CCT_SANDBOX_FETCH_ADDR` live in the profile, which any agent can edit, so each must be one plain
`host:port`, and only the cell's stored lists (`set-net`, `set-isolation allow=`) approve it:
- a launch whose model address is on neither list is refused (unless `net` is `none`: nothing leaves),
- `provision-runner` prints the `set-net` line for a new address as a comment and says which setting it
  came from; the human checks it and runs it by hand,
- `cct org vpn-relay --service model install` wants an explicit `--port` when the setting moved it.

A shipped address (openrouter.ai:443, the path filter's 127.0.0.1:18793) needs no approval only when
the human stored the cell's model (`set-isolation model=`). A cell with no stored model follows
`CCT_SANDBOX_MODEL`, so its route must be on the row like any other. `CCT_ROOT` and `CCT_DIR` must be
plain absolute paths before `provision-runner` prints a step. `CCT_BOXPROXY_ADDR` opens no route: it
only sets how long a tunnel to an already allowed address may stay idle.

**The caller's environment cannot hide an org's isolation settings.** A launch reads the runner, the isolation rows,
the vendor sandbox and the resource scope from the host's own profile first, found through the
account's home and not `HOME` or `CCT_PROFILE` (`cct/hostcfg.py`, `containerrunner.launch_view`). So
`CCT_DB=off`, `CCT_DB_STORES`, `CCT_DB_DIR`, `CCT_DIR`, `CCT_SETTINGS_FILE` or `HOME` in front of a
`cct` command hide nothing; a setting there can only add a box. `~` and `$HOME` in that profile
mean the account's home; any other `$NAME` in a path or switch the lookup needs refuses the launch. A
launch without a fleet belongs to the org whose folder its directory really is in, symlinks and `..`
followed. Where the profile does not mention
`CCT_DB`, a database that exists still counts. A registry or settings store that cannot be read
refuses the launch. This guards cct's launch, not the engine: the same user can still start an
engine without cct. Not covered yet: WHICH fleet an agent is in still comes from the caller's record
or `--fleet` when it starts, restarts or wakes; only `cct switch` of a live agent also asks this
host's own record.

Those rows are looked up through `agent -> fleet -> org`, so **leaving** a protected scope is
gated and audited the same way (`cct/membership.py`): `cct set-fleet`, `cct move --set-fleet`, `cct register --fleet`,
`cct <name> --fleet` on an existing agent, `cct rename`, `cct rename-fleet`, and
`cct org add-fleet|move-fleet|remove-fleet|set-folder|import`, whenever the change takes an agent out of a
private fleet, a cell, a container or the command sandbox (`set-sandbox`), or puts it somewhere looser
in the same one (for the sandbox: wider lists, or another org's folder to write). `cct rename-fleet`
takes the fleet's own sandbox row to the new name, so that rename stays free; a new name that already
has a looser row is the human's. Moving an
existing agent **into** a private fleet is gated too, because a member may read that fleet's text;
a NEW agent is judged as a move from its spawner's proven fleet (from no fleet when there is no
proof), so only a private fleet's own agents, or the human, spawn into it;
`cct branch` is judged the same way (the fork holds the parent's conversation), and so is a fresh start
or another conversation (`--id`) under an existing agent's name. The target of a `cct move` accepts a
private fleet's agent when the central DB records that conversation in that fleet on another host, and
says no in the preflight otherwise, before the source is touched;
joining a cell or a container is free, and so is every other move. The dash's click-assign runs the
same verbs, so a gated move is refused there too: run it from your own terminal, on that host.

The generic `cct settings set` and `cct db import settings` refuse the `isolation`, `isolation@<agent>`, `net`, `runner`, `limits` and `sandbox` keys (among other gated ones) for everyone, with a pointer to these verbs (an import is refused only when it adds or changes such a row, and the primary checks again when it applies one).

`cct db apply --stdin` on the primary takes raw ops from the human or a replica's ssh hop only
(rc 2 for anyone else, nothing of that batch is applied); a refused raw `set` op on any of those keys
also leaves an audit row. A replica's own gated verbs reach the primary through this command over ssh,
judged on the host where they were typed: they pass, each with a
`"by": "relay"` audit row. What counts as that ssh hop is read from the process tree and the kernel's
connection table, never from `SSH_CONNECTION` and the like. While any ssh connection from the primary to
itself is open, no hop counts, so a replica's gated verb is refused until it is closed (the refusal says
so). This is a speed bump, not proof. Ways round it that stay:

- an agent on a replica that runs ssh to the primary itself looks like the relay,
- an ssh from a container or VM on the primary comes from another address,
- a connection that was reset leaves the table while its sshd can be held stopped,
- on a kernel before 6.11 only: a process in its own user and mount namespace can cover the `/proc` files
  read here. A newer kernel is asked for the user namespace by a syscall, which nothing can cover.

Only a relay credential closes them (a follow-up).

With the command sandbox on, an engine command (`CCT_ENGINE_CMD_CLAUDE`, `CCT_ENGINE_CMD_CODEX`) that
brings its own box flags is the human's to launch: claude's `--settings`, codex's `--sandbox` with
anything but `read-only` or `workspace-write`, its `-C`/`--cd`, `-p`/`--profile`, `-c profile*`,
`-c sandbox_*`, `-c permissions*` and `-c default_permissions`, and `--add-dir` for both. An agent, or a revive with no human at it, is
refused and the refusal names the flag. codex's `--yolo` is dropped, as its long form always was.

"Human" is measured the same way `cct model` and `cct answer` do, not claimed, and the gate FAILS
CLOSED: the verdict comes from the caller's own /proc parent chain — the one thing a same-uid
process cannot choose — and NO environment variable reaches it (`TMUX`, `TMUX_PANE`,
`CCT_TMUX_SOCKET` are all caller-settable). A chain holding a tmux server (identified by the
kernel's name for the process — the `tmux: server` title, or bare `tmux` where the host's `ps`
shows only the executable name — its socket read from the server's own file descriptors) is a
caller inside a tmux pane — WHOEVER owns the server, because a same-uid process can start one,
so server ownership can never prove humanness — and is never proven human by the legacy gate; a
server that does not answer changes nothing (refused, the evidence records why). A chain walked
to init with no tmux server anywhere in it is the TIGHTENED bare shape: a LOCAL bare allow
also needs the caller's OWN controlling terminal (the `/proc/<pid>/stat` tty_nr) and a
login/terminal ancestor in the chain — the process that allocated that pty: `sshd`, a
login, a `*getty` or a terminal emulator. A person at a terminal (gnome-terminal, an ssh
login) passes; the shed shapes — `setsid -f`, a double fork, `systemd-run --user`, cron —
and a chain that ends at the user systemd manager with nothing in between (a systemd
`--user` child with no tty) are REFUSED — with ONE narrow exception:
`cct answer` and `cct model` pass when the dash serves an AUTHENTICATED request. The dash's
own login/session check is the human proof for those two verbs: the dash mints a one-time
token IN-PROCESS (cct/dashproof.py, TTL-bounded, consumed on first use) and passes it on the
spawned cct's STDIN via the bare `--dash-proof` flag — never an environment variable, never
an argv value, never a reusable value. A token cannot lift the marker or in-pane refusals,
and every other verb (set-private, set-net, set-backup, register --headless, archive, ...)
has no token path at all. Same-uid residual, stated plainly (see also "What the gate can and
cannot stop" below): TODAY any same-uid agent can
reach `cct answer` and `cct model` through this exception — it can mint a token itself
(`cct.dashproof` is same-uid importable and the store is same-uid writable) and run
detached, no dash driving needed; the exception is a deliberate convenience for the dash's
dialog buttons, not a closed door. Every other human-gated verb has NO such path: no
token exists for them, and the /proc rules refuse the detached shapes. In strict mode
(`sudo -k cct-human-proof`, #1327) `cct model` and `cct answer` need the root proof like every other
gated verb and the exception does not exist (the dash's own model picker and prompt buttons are
refused then), so `cct` itself refuses a
self-minted token; that does not stop the same keys being pressed without `cct`. A mint secret
held in the running dash's memory would NOT close this: the caller's own `cct` process would
check it, and the caller can replace that check. A relayed hop
(`CCT_ROUTED`, read for `cct model` and `cct answer` only, the two gated verbs `cct` relays) keeps its own rule and is exempt from the ctty requirement (a relay runs
over pipes): the sshd ancestor counts only when its OWN parent is the root-owned sshd
(uid 0, read from `/proc/<pid>/status` — world-readable, so the same-uid caller can check
exactly the process it must check). An sshd NAME alone proves nothing: comm and the exe
basename are chosen by whoever exec'd the binary, so a same-uid agent can exec a copy it
named `sshd` itself — parented to its own shell, that is refused; uid is the one thing it
cannot paint on, and only root can make a root-owned parent. The ssh-to-self KNOWN LIMIT
stays, and so does `sudo NOPASSWD:ALL` (root processes on demand): the root
proof closes the former inside `cct`, not against a caller that goes around it. A host without /proc (macOS: the ps fallbacks' comm
spellings cannot be verified from this Linux box) is refused outright — the gate's evidence
is /proc-anchored end to end. A chain that cannot be walked is undecidable and refused.
Residual, the documented legacy KNOWN LIMIT: a same-uid process that forges the whole shape
(its own pty plus a comm named like a terminal) is indistinguishable by /proc alone; inside
`cct` only the strict root proof refuses it. Every such write, allowed or
refused, appends a row to `~/.cct/isolation-audit.jsonl` (`scope`, `verb`, `to`,
`by` = human|agent|unverified, `verdict` = ok|refused, `proof` = root|legacy|legacy-unverified, `evidence` = the measured chain (the matched server always its
last entry) / server pid+socket+session behind it — and `loosens` when it did).

**Only the strict proof names a human.** Until root installs it (#1327), whatever the legacy check
lets through is recorded as `by: unverified, proof: legacy-unverified` (the measured chain stays in
`evidence`), every loosening prints a one-line warning, and `cct doctor` shows the proof as missing.
A write naming a fleet of another org is refused, and a fleet the registry does not know is judged
under every org.

**The proof covers one process.** `sudo -k cct-human-proof` writes its own pid and start time into the
proof and then becomes the command, with the account's own HOME and no `CCT_*` setting. The same
words run by anybody else are refused, also within the 60 seconds. After an update of
`scripts/cct_human_proof.py` root installs it again.

**The primary compares.** When the settings are in the DB, a write of a cell setting carries a digest
of the cell rows and the org registry it was judged by. The primary refuses it when its own differ
(`cct db pull`, then repeat; a held raw row has no judgement: the human runs `cct db drain --guarded`
on the primary, or ships it on the primary). With the settings or the registry in a FILE there is no second copy to
compare with: a caller who points `CCT_SETTINGS_FILE` or `CCT_DIR` elsewhere is not caught there yet.

**One broker per cell.** `cct org egress-serve` refuses a cell whose socket a broker holds, whose
egress is disabled, or that has a unit (only that unit's own process may serve it).

**What the gate can and cannot stop.** The gate is a check that `cct` makes on itself, inside
the caller's own process. It does stop an agent that uses `cct` as documented: the verb is
refused, and an attempt on an audited verb leaves a row. It does NOT stop a same-uid process
that sets out to get around it, in any mode, strict (#1327) included:

- `cct answer` and `cct model` act by typing into a tmux pane. The same uid can reach that
  tmux server and press the same keys with `tmux send-keys`, without running `cct`: no gate
  runs and no audit row is written.
- The same uid can run `cct`'s own code with the check replaced.
- The files behind the other gated verbs, and the audit files, belong to the same uid.

A real boundary has to be enforced by something the agent does not control: run the agent as
another uid, or in a cell that does not mount the fleet's tmux and pty sockets (and gives no
other way to them).

How the gate tells one server from another is recorded the same way, and none of it can turn a
refusal into a pass: whether the caller's own pane session is a REGISTERED AGENT's (looked up on
the ancestry-derived socket, checked against cct's registry — a registered agent's session is
named in the refusal), and what the server's OWN ancestry shows about who started it (tmux
daemonizes its server — the client forks it and exits at once, so MEASURED the orphan's parent
is pid 1 and the starter's pane is gone from /proc within milliseconds; the walk records the rare
surviving shape: another tmux server in the server's ancestry, whose pane child's session —
looked up on THAT server's own /proc-derived socket and checked against the same registry —
names an agent-started server). The fleet socket cct itself uses is deliberately NOT recorded:
it is environment-derived (`CCT_TMUX_SOCKET`), and the audit row must stay identical under
every environment override.

## Project scope and the cell root (fleet cells)

A FLEET cell sees ONE folder (`project=`, default the fleet's name), and it lives OUTSIDE `/home`.
`provision-runner <org> --fleet F --script` sets no ACL under the login home. The cell is
`/srv/cct-cells/<slug>/{project,sock,seccomp.json}`, owned by the operator; the cell user has
`--x` on the root and on `sock` and `rwX` on `project` only. `~/Agent/<org>/<project>` becomes a
symlink to that `project` (made by the script when absent, never over a real folder). Only the
resolved `project` is mounted, a `--cwd` under the link is translated for the box, and a spawn with
`--cwd` outside it is refused; any other symlink is refused. The egress socket directory, the
egress unit's `ReadWritePaths` and the seccomp profile move with the root. A cell whose root does
not exist yet keeps the old layout until it is re-provisioned (recreate its container with
`podman rm -f`). `cct-enter` v13 accepts only that cell's own project, socket directory, state,
socket env and seccomp profile; the project and state mounts must carry `nosuid,nodev` (root in the
container cannot plant a setuid binary or a device node; `noexec` is not set, projects run
scripts). A net row's widening (`none`->`allowlist`, more `allow=` hosts, `full`, `web-vpn`, a
full-mode exception) is the human's on EVERY fleet, cell or not yet, and every attempt is audited;
narrowing stays free. A whole-org cell (legacy `CCT_SANDBOX_ORGS`, or an org-level `on`)
keeps its folder under `/home`.

`cct-enter` v18 creates EVERY cell only with `--cap-drop=all`, `--network=none` and
`no-new-privileges`, takes exactly one positional argument (the image, last), pins the `/tmp`
tmpfs options and the `/dev/cct/dev<n>` device destination, and requires a provisioned cell's
`seccomp.json` to be root-owned (the provisioning script installs it; after a change of the profile
re-run that script). A cell with no cell root may mount only `$HOME/state`,
`<operator home>/Agent/<cell>` and, read-only, `<operator home>/.cct/egress-sock/<cell>`.

One symlink rule for every cell: a path is resolved once, the RESOLVED path is used, and one that
leaves the folder the box mounts is refused. A `--cwd` through any link is given to the box as its
real path. A project folder that is a link gets the read-only `.git/hooks` mount of its target, or
none (with a warning) when the target is outside. `cct-enter` (since v19) refuses any volume source that
goes through a symlink, in every cell, and tests the mounts of a stopped container again before it
starts it, because podman resolves them anew at each start: rc 66 names the source that is now
missing or a link (usually a renamed or deleted project), and `podman rm -f <cell user>` (as that
user) lets the next launch recreate it. A container that is still stopping, or that another launch
is starting right now, answers rc 75: try again.

Every cell script also writes an explicit DENY ACL for the cell user on the folders data disks are
mounted under, `/mnt` and `/media`, plus whatever `CCT_RUNNER_DENY_PATHS` (`:`-separated) lists. A
whole-org cell whose own folder lies under one of them is denied every other mount point there
instead; when the mounts cannot be read, the cell is not provisioned. For such a cell, a disk
mounted there AFTER provisioning is not denied until the script runs again. A disk without ACLs
(vfat, some nfs) stops the script with a message that names it. The setting only ADDS: no setting
removes a built-in entry (that would be a loosening and would need its own key behind the
human-only gate, which does not exist). `provision-runner ...
--probe` warns about every other mount point that is world-readable (add it to the list, then
provision again). The script also masks `pipewire`, `pipewire-pulse` and `wireplumber` for the
cell user.
`provision-runner <org> [--fleet F] --teardown` prints the removal
of every ACL entry provisioning added, on every path, before the user is deleted. It refuses to
emit the image-build step from a dev worktree (run the deployed `cct-prod`).

The egress broker dials only public IPv4 addresses in `allowlist` and `full` mode: the special
ranges `web-vpn` refuses are refused there too, and so is every IPv6 answer. A private address the
human wrote literally in `allow=` still works. `full` mode also refuses the addresses in
`CCT_EGRESS_HOME_IP` (the egress unit's environment) when it is set.

## A claude in a cell: the proxy (`plugins/cellclaude`)

**Slice 1: only the host side exists. No cell has the `claude=proxy` setting yet, so the proxy
refuses every call.** The aim: the cell holds a placeholder, never a login or a key.

- **One process and one socket per cell**, `<cell root>/sock/claude.sock`, in the folder the cell
  mounts read-only. It does not pass the egress broker, so the proxy reads the cell's setting and net
  mode again for every request, and every 5 s while an answer runs (`net` `none` cuts it).
- **Only** `POST /v1/messages` and `POST /v1/messages/count_tokens`. The body is checked against a
  list of allowed fields per level (`vet.py`); anything else is a 400 that names the field. The
  vendor's servers can fetch URLs, call MCP servers and run tools, which would be a way around the
  broker: so images and documents travel inline only, and tools that run at the vendor are refused.
  The lists follow the Claude Code version pinned in the `Containerfile`: bump both together.
- **Budget:** in dollars a day and per cell. A call is charged before it is made, at the dearest
  price it can cause; only a complete answer with its
  `usage`, or an error from before the model runs, gives the rest back. The input is estimated
  (ASCII at 2 characters a token, other text at 1 byte a token, 5000 for an image, the whole context
  window for a PDF), so a call can cost more than it reserved: at most about twice for odd text, and
  the real cost is then booked. A model without a price in `money.py` is refused.
- **Audit:** one JSON line per call in `<CCT_DIR>/egress/claude-<cell>.log`: model, tokens, cost,
  verdict. Never a body, a header or a key. Rotated, kept.
- **The key:** every cell has its own secret, `cellclaude_key_<cell>`, so one can be disabled
  without stopping the others. A oneshot unit writes it into the operator's in-memory runtime folder,
  systemd hands a copy to the proxy (`LoadCredential`), and the file is removed again. That only this
  unit reads it is a rule among the operator's own processes, not a wall: any of them can ask the
  secret provider. The wall is the one between the cell and the host. After the vendor refuses the
  key, the proxy does not look for a new one: restart the unit. The key's workspace must keep
  `global` as its default inference geography: with `us` the vendor charges 1.1 times the price, and
  the budget would count 10 % too little.
- **Hardening:** the proxy reads hostile bytes, so its unit hides the operator's logins,
  and sockets such as docker's, from it. Add
  the secret provider's own store with `CCT_PLUGIN_CELLCLAUDE_HIDE`. systemd skips such settings
  silently where it cannot apply them, so the proxy checks and refuses to start when it can still
  read one of those paths, or when none of them exists.

`cct sandbox-model claude-unit <org> <fleet>` prints both units and writes nothing. A deploy
installs them.

## The egress broker as a unit

`cct org egress-unit <org> [--fleet F] [print|install|enable|disable|status|rm]` manages the
systemd user unit `cct-egress-<cell_slug>.service` that runs the cell's egress broker (unix socket
only, never TCP; the allowlist is read live, not baked into the unit). `print` (default) and
`status` write nothing; `install`, `enable`, `disable` and `rm` are human-only. With a unit
installed, a launch starts the unit instead of a detached broker, and a cell whose unit was
`disable`d blocks its launches until `enable`, also after `rm`. `disable` and `rm` stop whatever
broker serves the cell, one started detached before the unit existed too: its socket file is
removed, the broker ends itself within about 5 s with its open tunnels, and the command waits for
that (a broker that stays is an error naming its pid). A launch starts an inactive unit even when
such a broker still answers, so the unit takes over.

A name must be a plain host name (letters, digits, inner hyphens, one trailing dot) before it is
matched against the list, looked up or dialled; one the setting refuses is never looked up. An open
tunnel is judged again every 5 s by the live setting: `set-net none`, or a list without its target,
cuts it (`CUT <target> setting changed: ...`), within about 10 s at most. When an address is refused the cell reads one fixed
text; the reason is in the decision log only. That log lists at most 300 refusals a minute and then
one row with the count of the rest. The decision log `~/.cct/egress/<slug>.log` rotates
at 8 MiB into compressed files that are kept (never deleted).

## Reporting out of a cell: `cct-fetch report` (one way)

A contained agent has no cct verbs. `cct-fetch report "<text>"` (in the cell, <= 1500 chars) is its
one note to the host: it POSTs to `CCT_REPORT_ADDR` (default `127.0.0.1:8192`) through the cell's
egress broker, so that exact loopback address must be on the cell's allowlist. On the host a user
unit per cell, `cct org cell-report <org> [--fleet F] --agent <cell agent> [--port N]
[print|install|enable|disable|status|rm]` (`print`/`status` write nothing; `install`, `enable`,
`disable`, `rm` are human-only), runs a listener bound to 127.0.0.1 only. It checks the post, strips
escape sequences, control and format characters and brackets (one printable line), allows 10 reports
an hour per cell (kept on disk, survives restarts) and sends
`[cell report, UNTRUSTED text from <agent>] <text>` to ONE session, the receiver, always and only
there (the request cannot name a session, verb or path). Nothing comes back: the cell sees only
ok / refused. Every post, accepted or refused, is a line in `~/.cct/cell-report/<slug>.log`.

**The receiver** is `CCT_CELL_REPORT_TO=<session>` in the `~/.cct/config` of the account the unit
runs as. It has no default, no environment variable changes it, and an edit counts from the next
report. While it is unset, or names no usable session (a reserved name, a channel, the human, any
sandbox cell's agent), or cannot be checked, nothing is sent: `cct-fetch report` fails in the cell
(HTTP 502), the log line says why, and `install` and `enable` are refused. `cct org cell-report ...
status` shows who gets the reports. A name this host has no record of is taken for a session on
another machine and `status` says "not known on this host": this host cannot check such a receiver,
so make sure yourself that it is no cell's agent.

## Example

```
cct org set-isolation acme on                          # whole org is one cell
cct org set-isolation acme --fleet dl on fetch=on      # fleet `dl` gets its own cell, with cct-fetch
cct org set-isolation acme --fleet dl model=local
cct org isolation acme --fleet dl                      # shows what every agent of dl really gets
```

See also `plugins/fetch/DOWNLOAD-AGENT.md` (`cct-fetch`) and `docs/CONFIG.md` (`CCT_SANDBOX_*`).


## Permission profiles (S1: fields, resolver, gate)

Extra fields of the `isolation` row, resolved per field like the rest (fleet beats org beats default):
`root=on|off` (default off), `tools=` (names from the catalog `build sqlite media` (python, jq, zip/unzip, ffmpeg and 7z are already in every cell image);
anything else is refused, `tools=` empty clears) and the egress limits `rate` (60/min), `hostrate` (20/min),
`conns` (16), `down` (2G/day), `up` (200M/day). They are CELL-WIDE, like every field: an agent row (`--agent`)
is refused, and a stored one is ignored. `cct org isolation` shows them (and the `net` mode);
`cct org set-net <org> web-vpn [ports=80,443]` stores the new mode; the broker answers every connection of a web-vpn cell
through the VPN upstream below (S4); until the exit guard (S6, below) has verified the exit every connection is refused. Only ONE cell may be web-vpn at a time (the exit IP
is shared): a second `set-net ... web-vpn` is refused until the first is switched off. `ports=` (web-vpn only, default
80,443) can never include 25, 465 or 587; a stored row out of range is narrowed when read, adding a port is a loosening.

### web-vpn rules (`cct/vpnrules.py`, pure, FAIL CLOSED)

`decide_vpn(host, port, addrs, ports=, home_ips=, exit_ips=)` says which addresses may be dialled; any doubt refuses.
Refused always: names under the install's private suffixes and `.local .lan .internal .home.arpa .ts.net .localhost`, `localhost`, single-label names,
names with a numeric last label (`127.1`), anything but a plain DNS name; every address that is not public IPv4
(RFC1918, loopback, link-local, CGNAT/tailnet 100.64/10, multicast, reserved; IPv6 is not carried, v4-mapped included);
the home IP and the VPN exit IP (both must be known, else everything is refused); ports outside `ports`. One bad answer
refuses the whole name, and `vet()` re-resolves at every call, so a name that turns private (DNS rebinding) is
refused on the next connection. No raw TCP/UDP: only CONNECT to the listed ports.

Loosening is human-only and audited like `set-net`: root off->on, adding a tool, raising any limit, widening `net`
(none < allowlist < web-vpn < full, or more allowlist hosts). An agent may tighten (root off, drop tools, lower limits,
narrow net). `set-net web-vpn` is human-only for every caller, cell or not.
`cct org cell-profile show [locked|builder|web-vpn] [<org>] [--fleet F]` PRINTS the preset's lines and runs nothing.

## Fixed-target relays (`cct org vpn-relay`)

A broker confined to `AF_UNIX` has no IP stack; the only TCP it can reach is through a relay whose single target is a loopback constant. `cct org vpn-relay [--service vpn|model|report|ctl] [--port N] install|enable|...` manages `cct-relay-<svc>.service` (`RestrictAddressFamilies=AF_UNIX AF_INET`): it listens on `~/.cct/relay/<svc>.sock` (0600) and dials only `127.0.0.1:<port>`, fixed at install (vpn 8888, model the filter's port, report 8192, ctl 8001 = gluetun's control server). It parses nothing, so a crafted request cannot change the target; a target outside 127.0.0.0/8 makes it exit 2 before binding. `print` and `status` touch and dial nothing; the other verbs are human-only.

## web-vpn upstream (`cct/vpnupstream.py`, S4)

A web-vpn broker's unit is `RestrictAddressFamilies=AF_UNIX` (no IP stack), and at start the broker proves it: if an `AF_INET`/`AF_INET6` socket can be created it refuses every web-vpn connection with 503 "broker not confined". `ensure()` never starts a detached broker for a web-vpn cell (it needs the unit). The only way out is `~/.cct/relay/vpn.sock` (the S3 relay to gluetun 127.0.0.1:8888): names are resolved by DoH (Cloudflare malware-filtering `security.cloudflare-dns.com`, pinned IP `1.1.1.2`, JSON, A records, TTL 30..300 s; the VPN provider's own resolver does not answer inside the tunnel) through that same tunnel, every answer must be public (one private answer refuses the name, judged again at every use), and gluetun is sent `CONNECT <checked IPv4 literal>:<port>`, never a name. The gluetun password is the secret `infra/gluetun_httpproxy_password`, read through the secret provider (`CCT_SECRET_CMD`) (override the name with `CCT_EGRESS_VPN_SECRET`, the user with `CCT_EGRESS_VPN_USER`, env only), is kept in memory as the header, re-read once on a 407 and forgotten on SIGHUP; it is never logged or sent to the cell. A CONNECT to the exact loopback `allow=` literal of the model filter (127.0.0.1:18793) or the cell report goes over that service's fixed-target relay (`model.sock`, `report.sock`), never the VPN; it is counted and logged, and no other local address opens. The plain-http request head is counted as upload. Every failure refuses and nothing falls back to a direct dial: relay down 503 `vpn-down`, auth failed 503 `vpn-auth`, any other gluetun answer or timeout 502 `vpn-<code>`/`vpn-io`. Switching a cell from web-vpn to another mode needs the unit re-installed (`cct org egress-unit ... install`): the old AF_UNIX unit cannot dial, so the other modes fail closed until then.

## Plain http and the TLS check (`cct/httpfwd.py`, S5)

A web-vpn cell's `http_proxy` client sends `GET http://host/path HTTP/1.1` (absolute-form) to the broker; the broker rewrites the head to origin form (`GET /path HTTP/1.1`) and sends it through the very same checked tunnel a CONNECT uses: the limits, the name rules, DoH, the public-only answers, the exit-guard freeze, gluetun's `CONNECT <IPv4 literal>:<port>`. Any method passes (GET, POST, PUT, ...). The rewrite replaces `Host` with the target's authority, drops every `Proxy-*` header (the cell's own `Proxy-Authorization` is never forwarded) and `Keep-Alive`, and sets `Connection: close`: one request head per connection, so each request is judged, counted and logged on its own. An `Upgrade` request (websocket) keeps `Connection: Upgrade`, but the broker forwards no client byte after the head until the origin answers `101` (any other answer is relayed once and the connection ends), so pipelined requests cannot hide behind an Upgrade header; after a `101` the bytes pass untouched. Headers are parsed strictly (RFC 9112): a CR, LF, NUL or other control character (HTAB aside), an obs-fold, a second `Host`, `Content-Length` together with `Transfer-Encoding`, a `Transfer-Encoding` other than exactly `chunked`, or a bad or conflicting `Content-Length` is refused 400, and every 400/431 refusal writes a `req.jsonl` row (verdict DENY). The target must be `http://` with a plain `host[:port]`: `https://`, origin-form, userinfo, a bad port, a folded or colon-less header or an over-long line is refused 400/431 before anything is dialled, and the log line carries no path.

Two port rules keep both doors honest: port 80 is plain http only (a `CONNECT host:80` is refused 403: the HTTP parser is its only way), and port 443 is CONNECT only (a plain `http://host:443/` is refused 403). On a CONNECT to 443 the broker answers 200, then peeks (consumes nothing) the first client bytes and requires a TLS record header (`0x16 0x03`) within 15 s; anything else, silence or a close is cut and logged `CUT <host>:443 non-TLS on 443`. That blocks plaintext ssh-over-443; a TLS-wrapped tunnel stays possible (nothing inside TLS is visible, by choice). Other cells (none, allowlist, full) still answer a non-CONNECT request 405.

## Exit guard (`cct/exitguard.py`, S6)

A web-vpn broker never trusts that gluetun's kill switch holds: every 60 s (and on demand when the last verdict is older than 120 s) it asks gluetun's own control server for the exit IP, `GET /v1/publicip/ip` on `127.0.0.1:8001` with the route-scoped, read-only `X-Api-Key` of the secret `infra/gluetun_control_publicip_apikey`, through the `ctl` relay (`cct org vpn-relay --service ctl install|enable`; the broker has no IP stack). The home IP is `CCT_EGRESS_HOME_IP` (env only, comma list, set by the human in the egress unit drop-in; it changes with the ISP, so update it then). While the exit is **verified** (a public address that is not the home IP) the guard hands both IPs to the web-vpn rules. It **freezes** the cell, every connection refused 503 `vpn-frozen` "vpn exit not verified: <why>", on: an error, a timeout or an unreachable relay, a 401/403, a missing key, a missing or invalid `CCT_EGRESS_HOME_IP`, an answer without a public exit IP, an exit IP equal to the home IP, a verdict older than 120 s that cannot be renewed, or any unexpected failure. It unfreezes only after the next verified pass. The decision log gets one `GUARD` row per change; `cct org egress-unit <org> status` prints `exit guard: verified exit <ip> <region> (Ns ago)`, `FROZEN ...: <why>` or `STALE`. The key is never logged, written to the state file or printed.
## Limits and the request log (`cct/netlimits.py`, S7)

gluetun has NO per-client limits, so these counters in the broker are the only protection of the shared exit IP. They run in `web-vpn` and `allowlist` mode (not `full`/`none`), per cell, with the values of the cell profile (`rate`, `hostrate`, `conns`, `down`, `up`; defaults 60/min, 20/min per registrable domain, 16, 2G, 200M per UTC day), read at every connection.

| Limit | At the limit |
|---|---|
| `rate` (cell) / `hostrate` (per registrable domain, e.g. `example.com`, `bbc.co.uk`) | new connection: `429` + `Retry-After: <s>`, decision log `DENY rate: ...` / `DENY hostrate: ...`, nothing queued |
| `conns` | `503` |
| `down` / `up` bytes per UTC day | new connections `429` until 00:00 UTC; live tunnels are cut when they cross it (`CUT down: ...`); counters persist in `~/.cct/egress/<cell>.budget.json` |
| per tunnel (fixed) | cut at 512 MiB, 1 h of life, 300 s idle |

The checks run before any DoH lookup or dial, so a loop of refused names costs the exit IP nothing. The registrable domain uses a small built-in list of two-level country suffixes (`co.uk`), not the public-suffix database. `cct org net [<org>] [--fleet F]` prints `down used/limit up used/limit`, the rates and `THROTTLED until 00:00 UTC`; `--json` adds `limits`, `used` and `throttled`.

`~/.cct/egress/<cell>.req.jsonl` (0600, rotated at 8 MiB to `.gz`, never deleted): one JSON line per connection when it ends: `ts_start, ts_end, cell, agent, kind, method, host, ip, port, bytes_up, bytes_down, verdict, why`. `method` is `TLS` (a CONNECT tunnel; what runs inside is invisible by design). `agent` is the cell: the broker sees the cell, not which agent in it. No URL paths, query strings, headers or bodies, ever.

## Permission profiles: the four knobs, and the web-lab experiment (S10)

One rule over everything below: **loosening is human-only** (measured and audited like `set-net`); an agent may only tighten. Every knob is cell-wide, so per-agent powers mean one agent per fleet cell (`--agent` rows are refused).

| Knob | Setting | What it does |
|---|---|---|
| root | `root=on` | root INSIDE the cell's own rootless container (container uid 0 = the cell's uid on the host, never the human's user, never real root); a few namespaced capabilities, a writable layer, still `--network=none`, `no-new-privileges`, no nested user namespace, the socket and `.git/hooks` mounts read-only. Needs `cct-enter` v13 and the container variant (S8), a deploy. Turning it off tightens (any caller; the container is recreated at the next launch). |
| tools | `tools=build,sqlite` | packages from a FIXED catalog (`build sqlite media` (python, jq, zip/unzip, ffmpeg and 7z are already in every cell image)) baked into the cell image; free text never reaches the build. Adding a tool is human-only and needs an image rebuild (S9: the `provision-runner` script prints the build line); `cct org isolation` says `image stale` until then. Runtime installs (`apt`, `pip`, `npm` as root) work only where the egress mode lets them out and vanish when the container is recreated. |
| network | `cct org set-net <org> --fleet F none\|allowlist\|web-vpn` | `web-vpn` = the open web, public hosts on `ports=` (default 80,443) only, through a VPN provider and nothing else. Human-only for every caller. ONE web-vpn cell at a time. Legacy `full` (any host from the home IP) is refused for cells once web-vpn ships. |
| limits | `rate hostrate conns down up` | the broker's caps on the SHARED exit IP: 60 new connections/min, 20/min per registrable domain, 16 concurrent tunnels, 2 GiB down and 200 MiB up per UTC day; `429` + `Retry-After`, `503` at the conns cap, live tunnels cut at the daily budget. Raising one is human-only. Counters and the request log are in `~/.cct/egress/<cell>.{budget.json,req.jsonl}`. |


### web-vpn: the data path and why it cannot leak

```
cell (--network=none) -> cct-fwd -> unix socket -> broker (AF_UNIX only) -> relay vpn.sock -> 127.0.0.1:8888 gluetun -> WireGuard -> VPN exit
```

The broker has no IP stack (`RestrictAddressFamilies=AF_UNIX` in its unit, proved again by a self-check at start), so "never the home IP" is a kernel fact, not an intention. Four layers, each with its own test:

| Layer | Enforces | Test |
|---|---|---|
| K1 gluetun's firewall | out only through the tunnel | the relay owner's stop/start window |
| K2 the broker's AF_UNIX unit + self-check | the broker cannot dial anything itself | gate: unit text, patched `socket`; live: `ss` shows no TCP socket of its pid |
| K3 fixed-target relay (`127.0.0.1:8888` only) | a hostile request can only reach gluetun's proxy port | gate: relay refuses a non-loopback target |
| K4 exit guard (S6) | a misconfigured gluetun is caught within 60 s | gate: stub answers; live: the same window |

Names are resolved by DoH (Cloudflare filtering, `security.cloudflare-dns.com`, pinned IP `1.1.1.2`; an unreachable resolver is 502 `vpn-dns`) through the tunnel; every answer must be public, judged again at every use; gluetun is only ever sent an IPv4 literal. Refused always: the install's private suffixes, `.local .lan .internal .home.arpa .ts.net`, `localhost`, single-label names, RFC1918, loopback, link-local, CGNAT/tailnet, the home IP and the exit IP, ports outside `ports=` (never 25/465/587), plain TCP/UDP. What a hostile cell agent can still do is bounded by the limits and written down in the design: any public http(s) request from the shared exit IP, TLS-wrapped tunnels, abuse of third parties (the legal and ToS exposure is the operator's), so the log (`req.jsonl`: host, ip, port, bytes, verdict, never a path) is the evidence trail and `cct org set-net <org> --fleet F none` (any caller may narrow) is the panic button.

### Exit guard and the human-set home IP

The guard compares the VPN's exit with the home IP and freezes the cell (503 `vpn-frozen`) on any doubt (see above). The home IP is **env only and set by hand** in the egress unit's drop-in (`CCT_EGRESS_HOME_IP`, a comma list; it changes with the ISP, so set it again then). No script and no cell ever learns it.

## Isolated means private

A fleet whose isolation is on counts as private (`cct/privacy.py`), whatever `set-private` says: its
text is hidden, it is not backed up unless the human turned its backup on, and `set-private off` is
refused. Turning isolation on that way, and moving a fleet or agent in or out, is the human's.
`~/.cct/private-fleets.json` names these fleets twice (`fleets` and `isolated`) for the dash.

Limits:

* An agent without a fleet in an isolated org is hidden by cct, but not by the dash (its row has no
  fleet), and its chats are still backed up (the backup flag knows fleet names only).
* A replica host's dash file changes with the next `cct org` verb on that host.
* A repair of a lost settings store recovers the isolated fleets as set private.
