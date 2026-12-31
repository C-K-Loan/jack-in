---
title: "cct CLI reference: every command"
description: "An index of every cct command, from spawn and send to database maintenance, each linked to its usage, flags and permissions."
---

`cct` is one command with a verb for each job; `cct --help` lists them and `cct <verb> --help` shows one. This index links every verb to its section.

## How to read this reference

- `cct <name>` with no verb spawns, resumes or attaches, see [Spawn and attach](/reference/spawn#spawn-or-attach).
- **Human only** means the [human gate](/model/human-gate) refuses agents. It is not containment against a process of the same user that sets out to get around it.
- `cct --version [--json]` prints the version, see [Versioning](/versioning).
- [Send exit codes](/reference/messaging#send-exit-codes): 0 and 5 both mean delivered.

Topic pages: [spawn](/reference/spawn), [messaging](/reference/messaging), [lifecycle](/reference/lifecycle), [inspect](/reference/inspect), [organize](/reference/organize), [maintenance](/reference/maintenance).

## All commands

| Command | What it does |
|---|---|
| [`cct account`](/reference/organize#cct-account) | Manages engine accounts |
| [`cct adopt`](/reference/spawn#cct-adopt) | Brings an engine conversation that cct does not manage under cct |
| [`cct agent-status`](/reference/inspect#cct-agent-status) | Records an agent's state |
| [`cct answer`](/reference/messaging#cct-answer) | Answers a waiting agent's prompt |
| [`cct archive`](/reference/lifecycle#cct-archive) | Moves stale mappings into a reversible archive |
| [`cct autorevive`](/reference/lifecycle#cct-autorevive) | Controls the daemon's automatic revival after an unexpected tmux server death |
| [`cct backup`](/reference/maintenance#cct-backup) | Snapshots the cct store |
| [`cct branch`](/reference/spawn#cct-branch) | Forks a child conversation off a parent, inheriting its account and fleet |
| [`cct broadcast`](/reference/messaging#cct-broadcast) | Sends one message to every member of a fleet, a tag, all live agents, or named agents |
| [`cct budget`](/reference/inspect#cct-budget) | Shows weekly quota use and agents over their daily cap |
| [`cct bus`](/reference/maintenance#cct-bus) | Backfills the database message bus from a bus file |
| [`cct compact`](/reference/messaging#cct-compact) | Types `/compact` into an idle Claude session |
| [`cct db`](/reference/maintenance#cct-db) | Operates the optional central DB |
| [`cct devices`](/reference/organize#cct-devices) | Gives a sandbox cell access to USB devices |
| [`cct digest`](/reference/messaging#cct-digest) | Writes a one-page summary of the day: done, in flight, and what needs you |
| [`cct dm`](/reference/messaging#cct-dm) | **Deprecated** since 1.1.0 and due for removal in 1.3.0 |
| [`cct doctor`](/reference/inspect#cct-doctor) | Runs read-only checks on the host |
| [`cct draft`](/reference/inspect#cct-draft) | Inspects the text sitting unsent on an agent's input line |
| [`cct engines`](/reference/spawn#cct-engines) | Says whether each engine is installed and signed in, and why a spawn would fail |
| [`cct errors`](/reference/inspect#cct-errors) | Reads this host's structured error log |
| [`cct fleet-report`](/reference/messaging#cct-fleet-report) | Writes or shows a fleet's board card |
| [`cct gate-route`](/reference/lifecycle#cct-gate-route) | Tells the agent that owns a pull request when the merge gate marks it failed |
| [`cct grid`](/reference/inspect#cct-grid) | Opens a tmux grid of a fleet's panes |
| [`cct handoff`](/reference/messaging#cct-handoff) | Hands a file or directory to you for review |
| [`cct heartbeat`](/reference/lifecycle#cct-heartbeat) | Sends the current session a message on a schedule |
| [`cct hosts`](/reference/inspect#cct-hosts) | Checks that each configured remote host is reachable |
| [`cct human-log`](/reference/inspect#cct-human-log) | Shows when the human typed to an agent on this host (metadata only, no text) |
| [`cct idle`](/reference/inspect#cct-idle) | Lists sessions idle for days and what the reaper plans for them |
| [`cct inbox`](/reference/messaging#cct-inbox) | Lists and manages typed items that wait for you |
| [`cct init`](/reference/spawn#cct-init) | First-run setup: checks the host and writes a profile |
| [`cct journal`](/reference/maintenance#cct-journal) | Maintains the identity journal |
| [`cct kill`](/reference/lifecycle#cct-kill) | Kills the agent's tmux session and keeps the mapping |
| [`cct log`](/reference/inspect#cct-log) | Shows recent fleet activity |
| [`cct ls`](/reference/inspect#cct-ls) | Lists live, dormant and adoptable sessions |
| [`cct mcp`](/reference/messaging#cct-mcp) | Runs an MCP server on stdio that exposes fleet verbs as typed tools |
| [`cct migrate-cwds`](/reference/maintenance#cct-migrate-cwds) | Finds stored working directories that no longer work and repoints the ones it can derive |
| [`cct migrate-ids`](/reference/maintenance#cct-migrate-ids) | Creates identity records for mappings made by older versions |
| [`cct model`](/reference/messaging#cct-model) | Switches the model of a live Claude session |
| [`cct monitor`](/reference/inspect#cct-monitor) | Watches live sessions, classifies their state and can act on idle ones |
| [`cct move`](/reference/lifecycle#cct-move) | Moves an agent or a fleet (working directory, transcript and mapping) to another host |
| [`cct org`](/reference/organize#cct-org) | Manages the org registry and each org's limits, network and isolation |
| [`cct outbox`](/reference/messaging#cct-outbox) | Shows sends still in flight and cross-host messages waiting in the queue |
| [`cct paste`](/reference/messaging#cct-paste) | Sends a clipboard image, or an image file, to a local or remote session |
| [`cct peek`](/reference/inspect#cct-peek) | Shows the tail of a session's transcript |
| [`cct plugins`](/reference/inspect#cct-plugins) | Lists plugins, or checks one plugin's requirements |
| [`cct widget`](/reference/organize#cct-widget) | Says which private web apps may show one agent's chat |
| [`cct pr`](/reference/organize#cct-pr) | Opens and checks the GitHub pull request of this worktree's branch, using `gh` |
| [`cct project`](/reference/organize#cct-project) | Registers and lists projects |
| [`cct prompts`](/reference/messaging#cct-prompts) | Lists the agents on any host that are waiting on input, with the screen tail, options and a screen hash |
| [`cct pty-host`](/reference/lifecycle#cct-pty-host) | **Internal.** Runs an engine under cct's PTY supervisor inside the pane |
| [`cct recover`](/reference/lifecycle#cct-recover) | After a crash, lists what was live and revives it |
| [`cct refresh-env`](/reference/lifecycle#cct-refresh-env) | Restarts idle, unattached Claude agents that carry a stale SSH environment |
| [`cct register`](/reference/organize#cct-register) | Records an agent's line in the fleet roster |
| [`cct relocate`](/reference/organize#cct-relocate) | Repairs sessions after you move a project directory |
| [`cct rename`](/reference/organize#cct-rename) | Renames a session and keeps its identity and conversation |
| [`cct rename-fleet`](/reference/organize#cct-rename-fleet) | Renames every member of a fleet |
| [`cct repoint`](/reference/maintenance#cct-repoint) | Points one session's recorded working directory somewhere else |
| [`cct restart`](/reference/lifecycle#cct-restart) | Stops an agent and resumes the same conversation |
| [`cct restore`](/reference/lifecycle#cct-restore) | Resumes every dormant member of a fleet or tag |
| [`cct role`](/reference/organize#cct-role) | Shows or changes an agent's role without restarting it |
| [`cct roles`](/reference/spawn#cct-roles) | Lists the spawn role profiles and their documents |
| [`cct rollback`](/reference/lifecycle#cct-rollback) | Cuts a Claude conversation back some turns into a new session |
| [`cct rollout`](/reference/lifecycle#cct-rollout) | Reloads PTY supervisor processes that still run code from before an upgrade |
| [`cct run`](/reference/spawn#cct-run) | Runs a headless engine command and registers it under a fleet |
| [`cct sandbox-model`](/reference/lifecycle#cct-sandbox-model) | Shows the model settings and budget of the sandbox orgs; some subverbs come from plugins |
| [`cct send`](/reference/messaging#cct-send) | Delivers a message to an agent and verifies it |
| [`cct send-human`](/reference/messaging#cct-send-human) | Sends a message to you, the human; it appears in the dashboard Inbox |
| [`cct set-fleet`](/reference/organize#cct-set-fleet) | Changes which fleet an agent belongs to |
| [`cct set-task`](/reference/inspect#cct-set-task) | Records what an agent is working on |
| [`cct settings`](/reference/organize#cct-settings) | Reads or writes settings at global, org, fleet or account scope |
| [`cct sweep`](/reference/maintenance#cct-sweep) | Reaps leaked `dmypy` daemons, test orphans and test tmux servers |
| [`cct switch`](/reference/lifecycle#cct-switch) | Moves a session, or a fleet, to another engine account while keeping the conversation |
| [`cct tag`](/reference/organize#cct-tag) | Adds or removes tags on a session |
| [`cct task`](/reference/organize#cct-task) | The task store, one file per project |
| [`cct top`](/reference/inspect#cct-top) | A live view of resource use by managed sessions |
| [`cct transcripts`](/reference/maintenance#cct-transcripts) | Backs up transcripts and keeps an index of where they are |
| [`cct unarchive`](/reference/lifecycle#cct-unarchive) | Brings archived mappings back without touching transcripts |
| [`cct up`](/reference/spawn#cct-up) | Spawns one detached agent per role for a project |
| [`cct verify`](/reference/inspect#cct-verify) | Checks that the journal and message ledger history is intact |
| [`cct wait`](/reference/lifecycle#cct-wait) | Blocks until agents you spawned report done, or a named agent goes idle |
| [`cct who`](/reference/inspect#cct-who) | Lists managed sessions with their state and warnings |
| [`cct yolo`](/reference/organize#cct-yolo) | Makes every future spawn skip the engine's permission prompts |

## Questions

### How do I see the help for one command?

```sh
cct send --help
```

### Which command starts an agent?

`cct <name>`, or `cct <project> <role>`. See [Spawn commands](/reference/spawn).

## Related

- [Quickstart](/quickstart)
- [Send](/send)
- [Config](/config)
- [Plugins](/plugins)
