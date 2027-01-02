# cct reference and design notes

Detailed behaviour, for people who already run cct. Start with the [README](../README.md) and the
[install guide](INSTALL.md). Some passages describe features that are only used in the lab cct was
developed in.

## Fleet messages in Claude bypass sessions

When cct launches Claude in bypass mode, it sets `crossSessionInbound` to `accept`
in the launched account's `settings.json` and prints the path if it changed the file.
This applies to spawn, resume, restart, switch, branch and up. Claude then delivers
unattested peer messages to the bypass session, including fleet briefs and nudges.

Use `--no-accept-inbound` on a spawn to skip the update for that launch, or set
`CCT_INBOUND_ACCEPT=off` in the cct profile to skip it on every launch. The user
setting applies to other Claude sessions that share that account. Remove the key
to restore Claude's per-message default, or choose `hold` in Claude's `/config`
to hold every inbound message.

The update preserves the rest of the account file byte for byte. If local policy
or a malformed file prevents the update from taking effect, cct reports the
blocker and proceeds with the launch. Claude settings use strict JSON, so a file
with JSON comments is preserved for manual correction.

`cct who` and `cct peek` also flag a **live Claude bypass footer** whose observed
`crossSessionInbound` file policy is not `accept` (`WARN INBOUND POLICY`). JSON
who/peek/top add `warnings` and `inbound_policy` only for flagged sessions; the
dashboard uses its existing WARN flags locally and for remote top rows. The
warning leaves engine state and command exit codes unchanged. It says inbound
**may** be held/refused; actual hold notices remain the separate #129 diagnostic.

The reader uses the live engine's config home (including detached PTY engines),
then the recorded account when process inspection is unavailable. It does not use
the inspecting shell's `CLAUDE_CONFIG_DIR`. It reads user `settings.json`, the
primary cwd's `.claude/settings.json`, and local settings (including the safely
owned main checkout's local file for git subdirectories/worktrees). Project/local
values can tighten `accept` → `hold` → `refuse`; they cannot loosen user policy or
turn the per-message default into blanket accept. Invalid values force a hold
(or refusal in managed files); unreadable/malformed files produce an explicit
`unknown` warning. Local `managed-settings.json` and its drop-ins, recovered
`--settings` overrides, and `--setting-sources`/`--bare` are included. The check
is limited to local files and recoverable launch arguments. Claude enforces
server/MDM-delivered policy and in-memory settings independently.

See [Claude's policy precedence](https://code.claude.com/docs/en/settings-reference#crosssessioninbound).
An operator can review the reported source; the warning check **never writes these settings**,
auto-enables `accept`, or changes the target's permission mode (the launch-time write above is separate). Missing or hidden
bypass evidence is not a claim that a session's inbound policy is safe.

## Send transports

The per-engine table is in [ENGINES.md](ENGINES.md).

**IPC transport (claude).** Claude Code ≥ 2.1.224 binds a per-session Unix socket
(`/tmp/cc-socks[-<uid>]/<pid>.sock`) that accepts one stream-json user line and reads it
between tool calls. With `CCT_SEND_TRANSPORT=auto` (the default) `cct send` writes the message
there when the target's pane exposes a socket and never touches the pane: no settle wait, no
paste, no Enter, and a human's parked draft is left byte-intact where the keystroke path had to
refuse. Verification is unchanged (the engine records the message in its transcript like a typed
one; a mid-turn target queues it itself). `ipc` requires the socket (rc 3 without), `control` /
`scrape` never use it, `CCT_IPC_SOCK_DIR` overrides the directory. A `--dangerously-skip-permissions`
session HOLDS peer messages for the human unless its settings carry
`"crossSessionInbound": "accept"` — cct sets that per account on bypass launches (`cct send` says so:
rc 8 `held-by-inbound-gate`). Engines without a socket capability (codex, opencode) keep the
keystroke path exactly as before.

**PTY carrier (the default for new agents, #112).** A session cct spawned under its own PTY
supervisor has a FACE in the pane with a control socket; `cct send` types the message through it,
exactly as a human would (so it is never held by the inbound gate and works for every engine),
and gets a byte-level RECEIPT back (`written=N echo=observed`, on the bus row as `receipt`,
`target_state: pty`). For an attached human, the face holds incoming keys, verifies its tracked UTF-8 draft
against the same screen sensor as `cct draft`, saves it, clears the line and submits the
message. Once the input has been accepted, it restores the draft, verifies it, then releases
held keys in order. Terminal focus/mouse/status reports add no draft bytes. Kitty CSI-u, xterm modifyOtherKeys
and keypad Enter/clear encodings update the compose state; release events are neutral.
A proven empty prompt supersedes stale counts, reconciled under the hold after two fresh reads. An unverifiable
capture (including hidden paste chips or editing the tracker cannot reconstruct) refuses
before clearing or sending, naming the buffers, counts and capped hex. A detached remnant
keeps the existing clear-and-send behavior (`cleared=1`). Under `auto` the order is **pen > socket > keystrokes** (DESIGN.md §12 ruling 4,
measured on the dummy: `_scripts/pty_vs_ipc_bench.py`); `CCT_SEND_TRANSPORT=pty` requires the pen
(rc 3 on a session that is not one). A pty-mapped session whose face is not answering is REFUSED
after a 2 s wait, never typed blind — there is no keystroke fallback for it. The on-wake inbox
drain and the outbox replay ride the same carrier as the payload.

Engine markers live in ONE table (`cct/engines.py`) — the single place to patch
when a vendor changes its TUI. "best-effort verify" means the
send still refuses to report sent-when-blocked, but the positive confirmation is
weaker than claude's transcript-backed check.

An idle session with an open question modal can strand queued messages (#146). `peek`
(text and `--json`), `who`, monitor/top and the dashboard's WARN flags identify **WEDGED**
sessions when pending inbound is older than `CCT_WEDGE_MINUTES` (profile/env, default 10).
Evidence comes from the transcript queue, parked inbox, or in-flight send journal; a quiet
pane alone does not qualify. Dismissed modals and consumed/removed queue entries do not count.
Detection is read-only, including with an attached tmux client; automatic recovery is OFF
and no auto-recovery option is introduced. Inspect the pane before manually running **both**
`cct draft <name> --recover` and then `cct restart <name>` (the same conversation resumes).
`--recover` still refuses an attached human's draft. An interrupted PTY stash is separate:
`cct draft <name>` reports its private cache and held-byte count; `cct draft <name> --restore`
retries restoration without sending again or clearing an unrelated line. An ambiguous
partial restore/release is retained for manual inspection, never replayed blindly. Input stays
held until recovery is verified. A message that may already have entered remains rc 5 on a
lost transaction reply or incomplete restoration; do not resend it blind. Existing face
processes need a face respawn to load the new tracker/transaction operations; older faces
refuse the new operation without falling back to keystrokes.
Existing `CCT_AUTO_RESUME` handling still answers recognized resume pickers, including
ones with stale parked mail; WEDGED warnings never suppress that established revival path.

## Saying what you are doing (`agent-status` + `set-task`)

Two verbs write ONE record per agent (`$CCT_STATUS_DIR/<uuid-or-name>.json`), never a second
file. `cct agent-status <state> ["why"] [--on human|agent|machine|other]` publishes the STATE
from a fixed vocabulary — `working | waiting | blocked | idle | done` — and refuses anything
else with the list, because a field that accepted any string had already collected a 118-char
sentence no dashboard can group by. `blocked --on human` is the "needs the human" signal.
`cct set-task "<text>" [--ref <type>:<id>]` publishes the TASK, `--done "<outcome>"` closes it
into a 50-entry history, `--clear` abandons it, and bare `cct set-task` prints the current one
with its ref and age. Each verb keeps the other's fields (so a status update at the end of a
turn never drops the task), `--ref` splits on the FIRST colon so a URL keeps its own, and a
legacy tracker ref may still stand alone (records that cached a title keep showing it; nothing
resolves at display time any more, #64).
Task text and outcomes are capped at 80 chars and REFUSED above it; a status reason takes up to 1500, never truncated
behind your back. Both verbs need to know WHOSE record they are writing, and an inherited
`CCT_SEND_ORIGIN` does not answer that: a shared engine daemon freezes its first caller's
environment and hands it to every later worker, so the name may belong to a different agent that is
very much alive. A write verb therefore needs a pane of its own in its process tree, or an explicit
`--name <session>` per call; `cct send` still labels from the origin, where a wrong answer is a
mislabel rather than a write into someone else's record. Readers are deliberately more tolerant than writers: `ls --json`, `who --json`
and `cct who` render whatever state an agent published, including words that predate the
vocabulary, and never rewrite them.

## Tool calls (`cct mcp`)

Agents call cct as tools instead of shelling out. One registration per engine:

```bash
claude mcp add --scope user cct -- cct mcp      # Claude Code by hand: per CONFIG HOME (~/.claude, ~/.claude-b, …)
cct mcp install                                  # prints the lines for engines started by hand (never writes them; codex: --require-identity + --no-daemon)
cct <project> <name> --mcp                       # force the tools on for one spawn
```

Fresh claude, codex and opencode spawns get the tools by default (`CCT_MCP_DEFAULT=off` opts out).
Claude is given `--mcp-config <CCT_DIR>/mcp/cct.json`; codex is launched with
`--no-daemon -c mcp_servers.cct.*` (`~/.codex/config.toml` is never written; a codex without
`--no-daemon` launches without the tools, with a warning). The choice is remembered in the session's
mapping and replays on resume, restart and switch. Existing sessions are never auto-registered, and
opencode gets its registration through `OPENCODE_CONFIG`; `--mcp` is refused (not dropped) on other engines. A message a codex agent
sends through the tool carries the agent's own name, proven from the process tree.

New agents run under cct's PTY supervisor by default (`--no-pty` opts out): the pane runs `cct pty-host`
(a byte-transparent face with a control socket) and a detached holder parents the engine, so a
face crash is healed with the same engine. Remembered in the mapping; replays on resume, restart
and switch. Any engine. `CCT_PTY_DEFAULT=on|off` (profile/env, default `on`)
controls fresh spawns, forks, and legacy revives without a recorded `pty` key.
Explicit `--pty` / `--no-pty` wins; otherwise a recorded boolean is replayed.
`--no-pty` stores `pty: false`, a durable opt-out; absence follows the host default.
Plain resume, restart, revive-by-send (including after reaping), fleet restore, account
switch, and `up` on existing members all use this rule. Remote revives use the peer's default.
`up` resumes a dormant member's conversation and recorded engine instead of replacing it.
Convert an idle live agent without changing
its conversation with `cct restart <name> --pty` (or `--no-pty` to revert); explicit
conversions require a ready pane (also refusing a dead face whose engine may still be busy),
including after delegation to a detached restarter.
`cct who` and `cct peek` show a tiny `pty` marker for supervised mappings.

The surface is `CLI-AND-TOOL-SURFACE.md` §C, one tool per verb an agent uses while working:
`send`, `broadcast` · the human channel `ask`, `review`, `blocker`, `fyi` (each with
`artifacts[]`), `inbox_items`, `inbox_done` · its own record `agent_status`, `set_task`,
`register`, `heartbeat`/`heartbeat_stop`/`heartbeat_list` · the board `fleet_report` (managers)
· lifecycle `spawn`, `branch`, `restart`, `kill`, `tag`, `rename` · inspection `peek`, `log`,
`who`, `ls`, `top`, `draft`, `hosts`. Identity is the process: no tool takes a `--from`;
`rename`/`tag` default to the caller's own session. Every call is the real verb run as a
subprocess of the calling session, so attribution, the rc contract and every refusal are exactly
the CLI's; every reply is JSON `{rc, result|stdout, stderr}` (also as `structuredContent`), and
`isError` is set only when the verb refused (rc 5 is an outcome, not an error).

## Tasks and projects (`cct task`, `cct project`, #65)

The task store is cct's own: one file per project under `~/.cct/tasks/<project>.json`
(contract `task`), projects in `~/.cct/projects.json` (contract `project`). Ids are
`<project>-<num>`, counted per project; a task that an earlier cct imported keeps its id.

```bash
cct task add "add CSV export" --priority high --assign dev1                 # -> webapp-12
cct task status 12 in-progress --note "branch pushed"     # a bare number is YOUR project
cct task status backend-7 done --project backend                # another project's id needs the flag
cct task ls --open            cct task ls --all --status review --json      cct task show 12
cct project register --project webapp --fleet web --tier tier2_dev
```

Statuses: `todo claimed in_progress blocked review done archived` (the old client's words
`wip`, `in-progress`, `ready-for-review` still map). `cct set-task --ref task:<id>` may stand
alone: the title comes from the store at display time. Human tasks are typed Inbox items (#61). Tools: `task_add`,
`task_status`, `task_ls`, `task_show`, `project_register`, `project_ls` under `cct mcp`.
The dashboard's Open tasks view uses fleet report roadmaps.

## Settings and small DB stores

`cct settings get|set|ls` stores JSON values by scope and key. Get and set default to
global; pass `--fleet NAME`, `--org NAME`, `--account NAME`, or `--global` to choose a
scope. List shows all scopes unless filtered. Values are strings unless you pass
`--json` to set. Some rows in this store change how agents run: the per-org and per-fleet isolation,
limits and private rows, for example. Their own `cct org` verbs write them, and `cct settings set`
refuses the sandbox cell keys.

```bash
cct settings set notification_window 10 --fleet web --json
cct settings get notification_window --fleet web
cct settings ls --fleet web
```

A `settings.json` this version did not write: a row of an unknown scope kind is skipped with one
line and kept by later writes, and a newer `v` is read but never written. Anything else that
cannot be read (also an empty file, or a security key such as `isolation` in an unknown scope kind)
makes every reader (limits, sandbox, isolation, privacy, ...) refuse and name the file.
`cct settings set`, run by the human, repairs it, unless a newer cct wrote it: a copy is kept as
`settings.json.corrupt-<time>`, then a file with the readable rows replaces it. `cct doctor` names a
settings file that is missing although it once existed, and lists every
state file that cannot be read, with its repair: `cct journal compact` for the journal checkpoint,
`cct journal reconcile --apply` for an identity record.

With `CCT_DB=on`, add individual stores to `CCT_DB_STORES`: `tasks`, `projects`,
`settings`, `fleet_repos`, `account_ownership`, `dash_org_assign`, `dash_favorites`,
or `dash_archive` (the dashboard's Needs archive). Enabled writes go through the
primary and fail if it is unreachable. The dashboard keeps reading its JSON files;
pulls and writes refresh those mirrors. Disabled stores retain their file behavior.

After upgrading DB readers and migrating the primary to schema 6, preview retained
files with `cct db import <store> [<file>|<directory>] --dry-run`. The path defaults
to the configured legacy location. Explicit `--apply` imports the batch. Imports
retain unknown JSON fields. If a pull finds a hand edit, it preserves the file and
writes a `.db-export` candidate beside it; `cct db status` reports the conflict.
Import the edit to adopt it, or use `cct db pull --force-mirror` (replica or
primary) to accept the database copy; the edited file is first copied aside. See [DESIGN-DB.md](../DESIGN-DB.md) for the cutover and mirror rules.

## Headless runs (`cct run`, #55)

A `claude -p` batch, a CLI task or a bench lane has no tmux session, so the dashboard showed it as an
unnamed uuid row. `cct run --fleet <f> --name <lane> [--project p] [--engine e] -- <cmd...>` mints
the run's uuid, writes `~/.cct/runs/<uuid>.json` (contract `run`) before the command starts,
hands the uuid to claude as `--session-id` (so the transcript carries it), runs the command with
your stdio and `CCT_SEND_ORIGIN=<lane>`, and closes the record with the exit code, which becomes
cct's. `cct run ls [--fleet f] [--open] [--json]` lists them; `cct ls --all --json` carries the
join keys under `runs`. Tool: `run(fleet, name, argv)` under `cct mcp`.

The lane name is the caller's own or a free one: another session (on this or another host), a roster
row, another caller's open lane or a reserved sender (`human-cli`, the human label) is refused,
because the lane sends under it. An agent may file runs under its own fleet only; a human at a terminal, or a
job with no session at all (cron), may name any fleet. An inherited `CCT_SEND_ORIGIN` never
outranks the process tree, so a renamed agent sends under its new name without a restart.

## Validated origin (#54)

`CCT_SEND_ORIGIN=<name>` is a claim. It labels a message; it never says whose record a command may
write. Self-identity (`agent-status`, `set-task`, `register`, `heartbeat`, `handoff`, the
"is this me" checks) comes only from the process tree: a cct pane above the process, or the
session's verified engine. A process outside every pane, such as a shared codex daemon's worker,
passes `--name <session>` or uses the `mcp__cct__*` tools. `TMUX_PANE` is a claim too.

A pane proves a name only on a tmux server cct trusts for that session: this user's default server
(`/tmp/tmux-<uid>/default`), or the socket recorded as `tmux_socket` in the session's mapping when
it was spawned on another one. `CCT_TMUX_SOCKET`, `TMUX`, `TMUX_TMPDIR`, `CCT_TMUX_BIN` and `PATH`
still choose the server cct works with, but a name that server reports is no identity. The
proof is asked with the system's own `tmux` and `ps`, never with those first in `PATH`, and the
process itself must be in the pane. The recorded socket counts only in a store that is all one
(every folder where `CCT_DIR` alone puts it); in any other store a spawn never changes the server
recorded for an existing agent. A spawn is refused while the recorded server still runs that agent
(or does not answer): a second start from another tmux server would end the real one.

On the bus the claim is compared with this host's store: made from the folder the named session
recorded it is stamped `provenance: validated`, from anywhere else `claimed`. `validated` means
"same folder", which anyone can `cd` into; it is not proof of the sender.

`provenance: bridged` (and the label `unknown-agent@<host>`) needs a real ssh hop: the system's sshd
above the process, itself under root's sshd, and a connection that came in on a port root listens on.

## Verified short-lived workers

A local worker still descended from a live mapped parent can send without creating a session:

```bash
cct send --as-worker-of <parent> <manager> "finished this shard"
```

Cct verifies the process chain; the flag, an origin env value and sharing a directory are
insufficient by themselves. The bus records the parent with `provenance: worker-verified`, and
the pane says `[from worker of <parent> (verified)]`. Fully reparented workers cannot earn this
proof. Remote routes, human feeds, on-wake parking, `--from` and disabled attribution refuse with
this flag. Existing unknown-sender alerts remain enabled.

Mapped PTY forks also retain structural identity after a face crash/recovery even when tool
execution loses its inherited identity environment. The detached engine must be a real ancestor,
and its live face is authenticated against the tmux pane using kernel peer PID/start data.
That extra PTY proof currently requires Linux; elsewhere ordinary pane ancestry and existing
origin handling remain, and unavailable proof never becomes verified attribution.
See [the design and trust boundary](EPHEMERAL-IDENTITY.md).

## Moving a project directory

Move the workspace first, then repair recorded cwds and Claude transcript storage:

```bash
cct relocate /old/project /new/org/project --dry-run
cct relocate /old/project /new/org/project
cct relocate /old/project /new/org/project --restart-live
```

The new directory must exist outside the old path prefix; the old one must be absent or a
symlink. Exact cwd and subdirectory mappings update through the canonical writer. Transcript
directories move whole or merge recursively, refusing any differing same-name file. No symlinks are created. Live
writers and mappings sharing their directory are skipped by default. `--restart-live` refuses
attached clients, stops every writer of a shared directory, moves it, updates mappings, and
launches every original conversation before verifying any pane. Launch and verification
failures are reported per session with a peek hint; other members are still attempted and the
command returns nonzero at the end. Run it from another shell if your own session is affected. Repeated completed runs are no-ops.

Before moving a project directory, any root `*.jsonl` modified in the last 120 seconds whose
uuid does not belong to a mapped writer stopped by this command causes a refusal naming the
file. This also applies to recent dormant mappings: stop unmanaged writers and wait for their
files to become quiet. `--recent-seconds N` sets a positive quiet window (default 120). The
check runs during preflight, after mapped writers stop, and immediately before each move. An
unmapped writer idle longer than the window cannot be detected by this mtime heuristic.

Every action is recorded **before execution** in `<CCT_DIR>/relocate.jsonl`, one JSON line per
action. This is an intent log, not a transaction: a failure can leave earlier actions completed.
After an interrupted directory move, repeat the command to finish mapping repair. If a resume
fails after its mapping was updated, inspect `cct peek <name>` and resume with `cct <name>`.
A vanished recorded cwd now refuses with recovery instructions; an explicit `--cwd <dir>`
overrides that recorded cwd and is saved on resume.

## Clickable links in a pane (OSC 8)

Claude Code prints markdown links as OSC 8 terminal hyperlinks. tmux drops them unless its `hyperlinks`
terminal feature is on (tmux 3.4 or newer). When cct creates a session it appends
`set-option -as terminal-features ',*:hyperlinks'` to ITS OWN tmux server (once; a user's own
terminal-features stay; the human's `~/.tmux.conf` is never touched). With tmux older than 3.4 it skips
this and logs one `no OSC 8 links` line (see `cct errors`).

tmux only passes the link on: the OUTER terminal must draw it. Terminals known to support OSC 8 are
kitty, WezTerm, iTerm2, Ghostty, Alacritty (0.11+), foot, GNOME Terminal / VTE-based ones, Windows
Terminal and recent Konsole; Apple Terminal does not. cct cannot check this: look at your own terminal
on each of your machines by running `printf '\e]8;;https://example.com\e\\link\e]8;;\e\\\n'`
inside a cct pane; the word is underlined and clickable (usually Ctrl/Cmd+click) when it works.

## Environment / config reference (selected)

- `CCT_ENGINE_CMD_<ENGINE>` (CFG-07) — override the launch binary for an engine
  (`CCT_ENGINE_CMD_CLAUDE=/opt/claude-canary`). The value is **shlex-split and
  exec'd without a shell** (arbitrary argv, never a shell string). It is living
  config: re-read on every launch (incl. resume), **never recorded in the
  mapping**, and each launch prints a loud `engine cmd overridden: …` notice.
  Only the launch prints the notice; `cct doctor` does not list overrides. Unset ⇒ byte-identical builtin launch.
- `CCT_INBOX_ITEMS_DIR` / `CCT_FLEET_REPORT_DIR` — where `cct inbox post` items and
  `cct fleet-report` cards live (default `<cct_dir>/inbox-items`, `<cct_dir>/fleet-reports`;
  the dash reads the same directories). `CCT_NOTIFY_CMD` and `CCT_DM_RELAY` are gone: the
  dash Inbox is the one human channel (#61).
- `CCT_REAP` (`dry`|`on`|`off`) — reaper mode. `off` is the SOLE override that
  beats an explicit `--reap` (env kill-switch always wins; every other var is
  strict CLI > env > profile > default).
- `CCT_FORK_FULL_HISTORY` (`off` disables) — `cct branch` hands the fork a COPY of the parent's
  whole transcript, re-keyed, so scrolling the clone to the top shows what the parent shows;
  `--fork-session` alone gives it only the parent's current context window (measured 268 lines
  against a 16,258-line parent). `off` restores that older behaviour and nothing else: it stops cct
  COPYING, it never makes cct blind to a clone already on disk. The switch exists because one
  acceptance criterion is still unmeasured — whether resuming a full copy of a COMPACTED parent
  reconstructs the parent's context rather than replaying the file.
- `CCT_TEST_*` — harness-only hooks; honored ONLY under `CCT_TEST_MODE=1`,
  ignored (with a warning naming them) otherwise. Never set in production.

## Development

See [CONTRIBUTING.md](../CONTRIBUTING.md).

## Rules
- Never break a frozen contract (see `test/test_cmp.py`). Never rewrite lines in the message bus file (its only change
  besides appends is the size rotation to `<bus>.1`, then to `messages.NNNNNN.jsonl` segments), and never delete one:
  all segments are kept.

## Archiving stale saved agents

`cct archive <name>... --why "finished work"` moves saved mappings into
`<map_dir>/archive/`, including their `ids/` records. `cct unarchive <name>...`
restores the same conversation identity. Transcripts are never moved or deleted.
The mapping carries the actor, host, timestamp and reason; subsequent operations
retain earlier audit entries in `archive_history`.

Selection helpers **preview by default**; add `--apply` to move the selected mappings:

```bash
cct archive --broken                         # the broken rows of ls --all
cct archive --unplaced                       # migrate-cwds: at-root/undecidable
cct archive --older-than 30                  # last transcript activity, or saved start
cct archive --broken --older-than 30 --apply --why "old missing transcripts"
cct ls --archived                           # also supports --json
cct unarchive old-agent --why "needed again"
```

Multiple selectors intersect. Explicit names act immediately; `--dry-run` previews
those too. Unknown age is never selected. Live tmux hosts and surviving PTY holders
or engines refuse before the batch moves, and liveness is rechecked under the writer's
lock. A later failure can leave earlier names moved; repeat the command to finish an
interrupted dual-store move.

Archived agents vanish from normal lists and cannot wake on send (rc 2, with an
unarchive hint). Their names and conversation UUIDs remain reserved. `cct <name> --new`
explicitly creates another conversation while retaining the old archive. If both
identities exist, archive/unarchive refuses to overwrite either: rename the active
agent before restoring the old one. Finish an interrupted move before reusing its name.

Legacy mapping names are archived and restored **exactly as stored**, including
`--help`, `--version` and `spawn---help`; archive selectors also accept these rows.
Explicit raw names must already have a saved record. Use `--` to name a record that
matches an archive option, for example `cct archive --dry-run -- --broken` or
`cct unarchive -- --help`. Option-shaped stored names require `--` on these
explicit commands. `cct archive --help` and `cct unarchive --help` always show
help, even when a record named `--help` exists. Spawn, rename and other name
validators are unchanged.

### Cross-host message history

After the primary is migrated to schema 7, add `bus` to `CCT_DB_STORES` on the primary and
participating hosts (`CCT_DB=on`). `cct log` and the dashboard then read the local DB copy plus
fresh messages from this host. Sends keep appending to the existing `CCT_BUS` file and queue
replication; a primary outage does not prevent delivery.

Preview each host's existing bus with `cct bus import --dry-run`, then use `--apply` to queue
the checked records. The import reads every kept generation of the bus, oldest first, so `cct log`
shows the same history before and after the cutover. Repeating the import does not duplicate history. The importer reports
malformed lines and requires explicit `--skip-invalid` to omit complete invalid lines.
See [the cutover and replay rules](../DESIGN-DB.md#18-phase-2-addendum--queued-message-bus).
