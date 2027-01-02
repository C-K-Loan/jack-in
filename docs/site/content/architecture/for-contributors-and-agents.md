---
title: "For contributors and agents"
description: "The whole architecture as plain text, the code map, and the rule that keeps these pages current."
sidebar:
  order: 8
---

This page is the architecture for readers who cannot see the diagrams, and the contract for
anyone who changes the code. It is plain text on purpose.

## The rule

**Every pull request and every release keeps these pages true.**

1. `architecture/COMPONENTS.map` maps code paths to pages and diagrams.
2. If your pull request changes a mapped path, open the mapped page. If it is still true, write
   `architecture: no change` in the pull request. If not, fix the text and the diagram in the
   generator. Text and diagrams come from one source, so you edit one place.
3. The gate compares the changed paths with the map. A mapped path changed without its page
   gets the note "architecture docs owed" on the pull request. It does not block a normal merge.
4. A release is blocked while any owed page is still open since the last release.
5. At every release the generator is run and its output must match what is checked in.

## Invariants (do not break these without a decision)

- A send is written to disk before any key is typed, and it always ends with an exit code.
- After Enter, a sender never retypes without proof that the text was discarded.
- Exit code 5 means unconfirmed. Nothing retries on 5.
- Delivery is at most once per send id.
- Exactly one process writes into an agent's terminal.
- An agent's terminal always has two holders while the agent is healthy.
- Exactly one verb on one host writes the central database.
- A replica never moves backwards.
- A human's draft is never overwritten.
- Nothing answers a dialog or a card on the human's behalf. One exception: for some engines, cct accepts the "trust this folder" question when it starts an agent.
- The dashboard never writes a store directly. It calls the command line.
- An app reads only what a contract names.

## Code map

| If you touch | Layer | Read and update |
|---|---|---|
| `cct/cli.py`, `cct/commands.py`, `cct/mcp.py`, `dash/`, `contracts/`, `pyproject.toml` | surfaces, contracts | Structure |
| `cct/ptyhost.py`, `cct/ptyholder.py`, `cct/ptyentry.py`, `cct/tmuxctl.py`, `cct/reattach.py` | host substrate | Structure (the super terminal) |
| `cct/messaging.py`, `cct/outbox.py`, `cct/netoutbox.py`, `cct/sendledger.py`, `cct/sendkeys.py`, `cct/remote.py`, `cct/broadcast.py`, `cct/inbox.py` | services | Communication |
| `cct/engines.py`, `cct/state.py`, `cct/probes.py`, `cct/lifecycle.py`, `cct/drafts.py`, `cct/ptydraft.py`, `cct/items.py`, `cct/askledger.py` | services, adapters | State machines |
| `cct/db*.py`, `cct/schema.py`, `cct/mapping.py`, `cct/journal.py`, `cct/bus.py`, `cct/transcript*.py`, `cct/jsonio.py` | stores | Data |
| `cct/remote.py`, `cct/sshlink.py`, `cct/cluster.py`, `cct/machines.py`, `dash/srv/listen.py`, `dash/peeruid.py`, `cct/daemon.py` | substrate, surfaces | Network topology |
| `cct/recover.py`, `cct/autorevive.py`, `cct/monitor.py`, `cct/reaper.py`, `cct/ttl.py`, `cct/rollout.py`, `Makefile`, `_scripts/gate.sh`, `formal/` | services, process | Reliability |
| a new engine in `cct/engines.py` | adapters | Structure (tech stack count), State machines |
| any new table, column or index | stores | Data (database tables) |

## Reading order for a new contributor

1. Overview: goals and the nine decisions.
2. Structure: what runs and how the code is layered.
3. Communication: the send path. Most bugs that matter live here.
4. The page for the area you are about to change.

## Every view as text

Generated from the same source as the diagrams, so the two cannot disagree.

### System context

One human, many agents, several machines. jack-in sits between them and owns naming, delivery and supervision; it never calls a model itself.

- The human only meets surfaces; agents only meet the CLI and MCP tools.
- Engines are other vendors' CLIs. cct drives them through their terminal and reads their transcripts.
- Hosts are peers: there is no cct network server, ssh is the whole transport.

Relations:
- You (human operator) -> Human surfaces: reads and answers
- Human surfaces -> This is jack-in  (command: cct): CLI · HTTP API · SSE
- Apps on contracts -> This is jack-in  (command: cct): read contracts
- This is jack-in  (command: cct) <-> Agent engines: in: typed messages out: MCP tools + CLI
- This is jack-in  (command: cct) -> Operating system: panes, sockets, files
- This is jack-in  (command: cct) <-> Other hosts: plain ssh: cct <same args>
- Agent engines -> Model providers: HTTPS

### Containers

Every host runs the same small set of processes. Only one thing is special: one host holds the writable central database.

- No resident server is required: verbs are short-lived processes over files and locks.
- The dashboard imports a few small engine modules. It reads stores and calls the CLI to write.
- Queues decouple every cross-host write from the link being up.

Relations:
- Clients -> Dashboard server
- Dashboard server -> cct CLI
- MCP server -> cct CLI
- cct CLI -> Engine core (library)
- Monitor + timers -> cct daemon
- cct daemon -> Engine core (library)
- Engine core (library) -> tmux server: hosts
- Engine core (library) -> File stores
- Engine core (library) -> DB replica
- Engine core (library) -> Queues
- tmux server -> PTY host: pane
- PTY host -> Agent engine
- Agent engine -> Transcripts
- Queues -> cct db apply: ssh
- cct db apply -> Central DB
- Central DB -> DB replica: pull

The dashboard and the MCP server write by running the `cct` command, never by importing engine code.

### Component layers

Five layers and one published boundary. A surface never touches a store directly, and an app never reads anything a contract does not name.

- Surfaces are thin: the MCP server and the dashboard both shell out to the CLI for writes.
- Adapters hold every engine-specific fact, so a new engine is one table entry.
- Stores are plain files first; the central DB is an opt-in layer above them.

Relations:
- 1  Surfaces -> 2  Services
- 2  Services -> 3  Engine adapters
- 3  Engine adapters -> 4  Host substrate
- 4  Host substrate -> 5  Stores

### Super terminal (PTY host)

cct owns the agent's terminal. Two processes always hold it, so no single crash can close it, and exactly one process writes into it, so an injected message is atomic.

- The face is the complex part and is allowed to crash. The holder is about 150 lines and does almost nothing.
- A launch token stops a new launch from attaching to an old engine.
- A receipt proves bytes went in. Only the transcript proves a turn started.

Relations:
- tmux pane -> FACE: stdin / stdout
- cct send -> FACE: unix socket, JSON lines
- HOLDER -> FACE
- FACE -> inner PTY master: dup
- HOLDER -> inner PTY master: owns
- inner PTY master -> ENGINE: controlling tty
- HOLDER -> ENGINE: fork + wait

| What dies | What happens |
|---|---|
| Face | The engine lives, same process. The holder respawns the face and replays the buffer (at most 5 times in 60 s). |
| Holder | The engine lives through the face's copy. The face starts a new holder. |
| tmux | The holder keeps the engine as an orphan for 1 h. A new pane re-attaches, without a second resume. |
| Face and holder | The engine dies. The conversation is on disk and is resumed by id. |

### Send path

A send is journaled before a single key is typed and confirmed from the target's own transcript afterwards. The exit code says exactly which of the two happened.

- rc 5 means typed but unconfirmed: never resend, a retry would duplicate it.
- After Enter the sender only re-verifies. It retypes only after a proven discard.
- Three carriers in order of preference: PTY pen, engine socket, tmux keystrokes.

Participants: Sender / agent or human, cct send / messaging, Outbox + ledger / files, Carrier / PTY face or tmux, Target engine, Transcript / JSONL.

1. Sender / agent or human -> cct send / messaging: cct send name "msg"
2. cct send / messaging: gate body, resolve name, add [from] prefix
3. cct send / messaging -> Outbox + ledger / files: open row (fsync) + ledger record
4. cct send / messaging -> Carrier / PTY face or tmux: settle: classify pane state
   - note: dialog, cap, login, dead pane: refuse now (rc 2, 4, 3)
5. cct send / messaging: FIFO ticket; replay older rows first
6. cct send / messaging -> Carrier / PTY face or tmux: inject: paste the payload
   - note: human draft in the box: stash it (PTY) or refuse (rc 6)
7. Carrier / PTY face or tmux -> Target engine: bytes into the input box
8. cct send / messaging -> Outbox + ledger / files: mark entered
9. cct send / messaging -> Carrier / PTY face or tmux: check the input line, then Enter
10. Carrier / PTY face or tmux -> cct send / messaging: receipt: written, echo, submitted
11. Target engine -> Transcript / JSONL: turn starts: user row appended
12. cct send / messaging -> Transcript / JSONL: verify: did the payload run?
13. cct send / messaging -> Outbox + ledger / files: close row + bus row
14. cct send / messaging -> Sender / agent or human: rc 0 delivered · 5 unconfirmed · 3 not delivered

### Remote send and the net outbox

Across hosts the transport is one ssh command. A per-host queue on the sender makes a dead link a delay, not a loss, and ids make a retry safe.

- Order is first-in first-out per target, with one drainer per host.
- The guarantee is at most once per id plus an honest exit code, not exactly once.
- Only a connection failure keeps a row pending. A refusal is final and reported.

Participants: Sender / cct send, Net outbox / sender host, ssh link, Receiver / cct send, Claim + seen / receiver host, Target agent.

1. Sender / cct send: route: name to host (a local name always wins)
2. Sender / cct send -> Net outbox / sender host: queue row (fsync) with a send id
3. Sender / cct send -> Net outbox / sender host: drain older rows for this target first
4. Sender / cct send -> Receiver / cct send: ssh <host> cct send, carrying the send id
5. Receiver / cct send -> Claim + seen / receiver host: claim the id
6. Receiver / cct send -> Target agent: local send path (previous diagram)
7. Receiver / cct send -> Sender / cct send: exit code back over ssh
8. Sender / cct send -> Net outbox / sender host: close row

Branch: **link down**

9. Sender / cct send -> ssh link: ssh fails to connect
10. Sender / cct send -> Net outbox / sender host: row stays pending; caller gets rc 9 queued
11. Net outbox / sender host -> Receiver / cct send: retry with backoff; drain in order when the link is back
12. Claim + seen / receiver host -> Receiver / cct send: duplicate id: answered from seen, never retyped

Branch: **receiver died mid-delivery**

13. Receiver / cct send -> Sender / cct send: rc 5 unconfirmed; not retyped (at most once)
   - note: after 24 h a pending row fails and the sender is told

### Communication channels

Ten channels carry everything. Each has one carrier and one stated guarantee, so nobody has to guess whether something arrived.

- Agents never reach the human through terminal text. They use items, cards and the report.
- A long body travels as a file pointer, not as pasted text.
- Every channel ends in the same send path, so there is one place to make delivery right.

| Channel | From, to | Carrier | Guarantee |
|---|---|---|---|
| Message | agent to agent | cct send into the target's terminal | journaled, verified from the transcript, exit code |
| Remote message | agent to agent on another host | ssh + net outbox | queued, in order, at most once per id |
| Broadcast | manager to a fleet | one send per member | one outcome per member |
| Parked mail | anyone to a sleeping agent | on-wake inbox | delivered in order at the next wake |
| Status | agent to everyone | status record | one record per agent, flagged when stale |
| Ask, review, blocker | agent to human | inbox item | owner, state, answer routed back |
| Answer | human to agent | dashboard, then cct send | same as a message |
| Fleet report | manager to human | report record | rebuilt from live state at every publish |
| Voice | human to master and back | voice relay, words stored by index | verbatim, fetched by index, never paraphrased |
| Heartbeat | timer to manager | a tagged message | nudge when unanswered |

### Ping-pong review loop

A change bounces between its author and an independent reviewer until the reviewer says GO. Only then does the gate freeze the commit and decide.

- Author and reviewer are different agents with separate context, so a review is a real second read.
- Each round is one message that points at a file: the diff, the delta or the verdict.
- A GO names a commit. A push after it needs a new GO.

Participants: Master / or architect, Dev / own worktree, Reviewer / independent, Gate / frozen commit, Production / every host.

1. Master / or architect -> Dev / own worktree: brief: one unit, scope, who reviews
2. Dev / own worktree: build; pre-push check stamps the commit
3. Dev / own worktree -> Reviewer / independent: ping: review this (pointer to the diff)
4. Reviewer / independent -> Dev / own worktree: pong: findings, as a verdict file
5. Dev / own worktree -> Reviewer / independent: ping: fix + delta diff only
6. Reviewer / independent -> Dev / own worktree: pong: GO, bound to the head commit
   - note: rounds repeat until GO; one send per round, never a chat
7. Dev / own worktree -> Gate / frozen commit: queue the reviewed commit
8. Gate / frozen commit: freeze the commit, run the full check

Branch: **red**

9. Gate / frozen commit -> Dev / own worktree: verdict + log; back to the ping-pong

Branch: **green**

10. Gate / frozen commit -> Master / or architect: commit is ready to ship
11. Master / or architect -> Production / every host: deploy; reload idle panes one at a time
12. Master / or architect -> Dev / own worktree: train landed

### Human, voice relay, master, comms

The human speaks and presses yes or no. Everything between is relayed word for word downward and filtered upward, so the master is not the bottleneck.

- Downward nothing is paraphrased: an order carries an index, and the worker fetches the original words.
- Upward everything is filtered: routine lines stop at the comms assistant.
- A decision is always a typed item, never terminal text. No answer means nothing happens.

Participants: Human, Voice relay, Master, Comms assistant, Worker agent, Inbox / items.

1. Human -> Voice relay: speaks an order
2. Voice relay -> Master: verbatim relay, with its message index
3. Master -> Worker agent: brief: a pointer plus the index
4. Worker agent -> Voice relay: fetch the exact words by index
   - note: the worker reads the human's own words, not a summary of them
5. Worker agent -> Comms assistant: status lines: done, no action, FYI
6. Comms assistant -> Master: digest: only what needs a decision
7. Worker agent -> Master: direct: decisions, deploys, blockers, security

Branch: **a decision is needed**

8. Worker agent -> Inbox / items: item: what, why, what yes does, what no does
9. Human -> Inbox / items: one press: yes or no
10. Inbox / items -> Worker agent: answer, as a normal message

Branch: **result**

11. Worker agent -> Voice relay: one short line
12. Voice relay -> Human: speaks it and lists it

### Hill-climb loop

A change counts only after a fresh agent, who sees the diff and the logs but not the optimizer's reasoning, fails to prove it was gamed.

- The bench is frozen before optimizing starts; a bench edit during the climb is itself a finding.
- The adoption rule is written down before the confirmation run, so the result cannot bend it.
- The detector gets diffs and logs only, so it cannot inherit the optimizer's blind spots.

Participants: Owner, Sub-manager / runs the loop, Optimizer, Bench worker / frozen bench, Fresh detector / no shared context, Ledger / scoreboard.

1. Owner -> Sub-manager / runs the loop: schedule, budget, rulings
2. Sub-manager / runs the loop -> Ledger / scoreboard: baseline row; the bench is frozen from here
3. Sub-manager / runs the loop -> Optimizer: brief + ledger + charter
4. Optimizer -> Sub-manager / runs the loop: lettered changes, handoff file
5. Sub-manager / runs the loop -> Bench worker / frozen bench: screen run: one seed, base and candidate interleaved
6. Sub-manager / runs the loop -> Fresh detector / no shared context: diff ranges + logs only, never the optimizer's reasoning
7. Fresh detector / no shared context -> Sub-manager / runs the loop: one verdict per change: pass, keep with disclosure, revert
8. Bench worker / frozen bench -> Sub-manager / runs the loop: screen scorecard
9. Sub-manager / runs the loop -> Ledger / scoreboard: write the adoption rule before the confirmation run
10. Sub-manager / runs the loop -> Bench worker / frozen bench: confirmation run
11. Bench worker / frozen bench -> Sub-manager / runs the loop: pooled scorecard
12. Sub-manager / runs the loop -> Owner: summary: gate result, detector verdict, disclosures
13. Owner -> Sub-manager / runs the loop: ruling
   - note: optimizer and detector never talk to each other
14. Sub-manager / runs the loop -> Optimizer: next target, or undo with the detector's evidence

### Agent lifecycle

An agent is a name bound to a conversation id. The process may come and go; the name and the conversation stay.

- A send to a dormant agent wakes it, or parks the message for its next wake.
- Red states refuse sends with a specific exit code. cct answers no dialog for the human, with one exception: for some engines it accepts the "trust this folder" question when it starts an agent.
- Kill keeps the mapping. Restart resumes the same conversation.

Relations:
- dormant <-> archived: archive
- dormant -> booting: cct <name> · send · recover
- dead-pane -> booting: restart
- booting -> idle: prompt seen
- idle <-> input_busy
- idle <-> cooking: message in ↓ turn ends ↑
- idle -> dormant: kill · exit · reaper
- cooking -> dead-pane: crash
- cooking -> usage_capped: limit
- cooking <-> blocked: asks ↓ answered ↑
- cooking -> needs_login: auth lost
- blocked -> wedged: > 10 min

### Pane state from kernel truth

Busy or idle is decided from signals an engine cannot fake: its process, its sockets and its children. Screen text is only the tiebreaker.

- UNKNOWN is a real state. A missing probe never becomes a guess of READY.
- The graph is a pure function, so it is model-checked and table-tested edge by edge.
- Promotion to the live classifier is gated on the measured disagreement rate.

Relations:
- SPAWN -> BOOTING
- BOOTING -> READY: prompt
- READY <-> DRAFTING: draft
- SETTLING -> READY: quiet 1.5 s
- BOOTING -> THINKING: 2 busy ticks
- READY -> THINKING: net
- READY -> TOOLING: work only
- THINKING <-> TOOLING
- TOOLING -> SETTLING: 2 idle ticks

The probes, which an engine cannot fake:

- `alive`: the process exists
- `net`: an outbound connection is open
- `work`: a child is running or CPU time grew
- `out_quiet`: seconds since the last output
- `tail`: prompt, dialog, login or cap seen on screen
- `draft`: human text in the input box

The graph is a pure function `step(machine, observation, now)`: no I/O and no clock, so every edge is a table test.

### Send record and draft

A send record only moves forward and always ends with an exit code. A human's half-typed text is saved, moved aside and put back.

- A crashed sender leaves an open or entered row; the next send replays or re-verifies it.
- An entered row is never blindly retyped: the transcript is checked first.
- On tmux, text is cleared only when it is proven to be cct's own.

Relations:
- queued -> open
- open -> entered
- entered -> closed
- closed -> done
- entered -> confirmed
- entered -> queued 
- entered -> held: verify
- entered -> popped / unknown
- entered -> removed
- capture -> clearing
- clearing -> sending
- sending -> restoring
- restoring -> releasing
- clearing -> recover
- sending -> recover: failure
- recover -> restoring

### Card lifecycle

Agents reach the human through typed items, not terminal text. Each one has an owner, a state and a route back to the agent that asked.

- Only the human can write an answer; the poster can only close its own item.
- The agent that asked does the work after a yes. A card never needs a keyboard.
- Cards are archived, never deleted, so every decision stays auditable.

Relations:
- open -> answered: answer
- answered -> done: agent acts
- open -> done: withdrawn or obsolete
- open <-> snoozed
- open -> dismissed / gone: agent retired
- open -> pending: press
- pending -> answered: window ends
- pending -> open: undo
- open <-> held
- open -> withdrawn
- open -> replaced
- open -> stale: after 24 h the owner is asked once

### Data stores

Plain files are the source of truth on each host; one SQLite database is the source of truth for what the whole fleet must agree on.

- Every file write is lock, temp file, fsync, rename. A reader never sees half a record.
- A record from a newer schema is refused, not misread.
- cct never writes an engine's transcript. It reads it like any other tool.

| Store | Technology | Holds | Written by | Durability rule |
|---|---|---|---|---|
| Session mappings | JSON per name + per id | name, engine, conversation id, host | lifecycle verbs | write-ahead journal, then atomic replace |
| Message bus | append-only JSONL | one row per send, rotated | every send | append under a file lock |
| Send journal | JSONL per target | open and entered sends | the sender | open row is fsynced before typing |
| Send ledger | JSON per send id | state and exit code of a send | the sender | atomic write, 14-day archive |
| Net outbox | JSONL per host | sends waiting for a host | the sender | fsync, FIFO per target, 24 h expiry |
| Status + tasks | JSON per session | declared state, task, questions | the agent itself | local first, mirrored to the DB |
| Inbox items | JSON per item | asks, reviews, blockers, answers | agents and the human | atomic write; answer only by human |
| Central DB | SQLite (WAL) on one host | orgs, fleets, reports, status, bus, mappings | one apply verb | single writer, op ids, stream backup if Litestream is installed |
| DB replica | SQLite, read-only | full copy on every host | pull | installed only after hash + integrity check |
| DB write queue | JSONL per store | ops not yet applied | any verb that writes | open, sent, close; a redo log |
| Transcripts | engine's own JSONL | the conversation itself | the engine only | append-only backup, tail shipping |

### Central database

One writer, many readers. A write is either applied on your machine 1 or recorded as not applied; it is never unknown.

- Reads never touch the network. Staleness is a number that is shown, never a wait.
- Every op carries an id machine 1 remembers, so a retry asks instead of guessing.
- Status and bus rows are written locally first and never wait for machine 1.

Relations:
- A verb that writes -> DB write queue: journal the op
- Drainer -> DB write queue: ships pending rows
- Readers -> Replica: local read
- DB write queue <-> cct db apply: ssh: ops out, verdict back
- cct db apply -> ops log
- cct db apply -> Central DB
- Central DB -> Stream backup
- Central DB -> Replica: pull: changed rows or a snapshot

Guards on your machine 1:

- The sequence number must never go backwards.
- The validator and the database constraints decide, not the client.
- A second writable copy is flagged loudly.

### Database schema: log, registry, sessions

One SQLite schema, the same on machine 1 and on every replica. The ops table is the spine: every other row points at the operation that wrote it.

- An active name is unique across the fleet; an engine conversation id is unique per host.
- Constraints sit in the database, so a bad write is refused on machine 1 whatever the client thought.
- Messages (bus), mappings and status are written locally first and mirrored here through the queue.

- `ops`: PK seq  (autoincrement), UQ op_id, store, op, args  (JSON), writer, host, writer_t, applied_at, outcome, detail
- `mappings`: PK cct_uuid, UQ name  (when active), host, fleet, engine, UQ engine_uuid  (per host), archived, body  (JSON), FK seq, journal_op
- `agent_status`: PK ident, identifier, session_name, state, writer_host, writer_t, applied_at, deleted, body  (JSON), FK seq
- `bus`: PK seq  (FK ops), host, source, offset, sender, recipient, kind, project, body  (JSON)
- `transcripts`: PK host, PK engine, PK local_path, engine_uuid, owner, body  (JSON), FK seq
- `meta`: PK key, value
- `org_fleets`: PK fleet, FK org, pos, parent, kind
- `orgs`: PK org, UQ org_key, mission, folder, pos
- `org_agent_prefixes`: PK prefix, FK org, pos
- `hidden`: PK kind, PK pattern, pos

Relations:
- mappings -> ops: seq
- bus -> ops: seq
- org_fleets -> orgs: org
- org_agent_prefixes -> orgs: org

One pattern for every table:

- `ops` is the log: one row per accepted write, in order.
- Each data row carries the `seq` of the op that wrote it.
- `body` holds the full JSON record. The other columns are checked copies of its fields, kept for indexes.

### Database schema: reports, tasks, settings

The working data of a fleet. Whatever the table, one verb on one host applies the write, and every other reader opens a read-only copy.

- A table is used only when its store is switched on; until then the files are the truth.
- Document tables hold one whole JSON document, so a legacy file can move in before it is split into rows.
- The dashboard owns no tables. It reads the replica and the host's files, read-only.

- `fleet_reports`: PK fleet, manager, host, ts, body  (JSON), FK seq
- `tasks`: PK id, UQ project + num, org, fleet, body  (JSON), FK seq
- `projects`: PK name, org, fleet, body  (JSON), FK seq
- `fleet_report_history`: PK seq  (FK ops), fleet, manager, host, ts, body  (JSON)
- `task_documents`: PK project, next, body  (JSON), FK seq
- `projects_document`: PK singleton, body  (JSON), FK seq
- `settings`: PK scope_kind, PK scope, PK key, body  (JSON), FK seq
- `settings_document`: PK singleton, body  (JSON), FK seq
- `small_receipts`: PK seq  (FK ops), body  (JSON)

Relations:
- fleet_report_history -> fleet_reports: history of
- task_documents -> tasks: numbering for

### Deployment and network

Hosts are peers joined by ssh. Each one keeps working alone; when a link returns, the queues drain in order.

- Nothing binds to all interfaces. Local IPC is unix sockets with owner-only permissions and a peer check.
- A host is declared in one hosts file; an unknown host is refused before any ssh.
- Hosts that disagree on the contract version refuse to talk instead of guessing.

Relations:
- your machine 1 <-> your machine 2: ssh
- your machine 2 <-> your laptop: ssh
- your machine 1 <-> your laptop: ssh, shared connection kept 10 min
- Phone · tablet · browser -> your machine 2: private address only
- your laptop -> Model providers: HTTPS, from every host

### Network topology: every device

Every device joins one private network. The address of a host is the same at home, on public Wi-Fi and on mobile data, so nothing changes when you leave the house.

- No jack-in port faces the internet. Away from home, the only way in is the private network.
- Devices talk to a dashboard. Only hosts talk to agents, with cct send.
- Hosts reach each other with ssh over the same private network.

Relations:
- Phone -> Tailscale: your private network: HTTP
- Laptop -> Tailscale: your private network: HTTP + ssh
- Tablet or TV -> Tailscale: your private network: HTTP
- Desk screens -> Tailscale: your private network: HTTP
- Tailscale: your private network -> your machine 1
- Tailscale: your private network -> your machine 2
- your machine 1 <-> your machine 2: ssh
- your machine 1 -> Agents (named sessions): cct send
- your machine 2 -> Agents (named sessions): cct send

### Network topology: access by device

What each kind of device uses, at home and away. The human surfaces differ; the path to an agent always ends in the same verified send.

- Away from home a device needs only the private network client and its own login.
- There is no password and no pairing: whoever can open the dashboard page can drive your agents.
- If a host is asleep or unreachable, messages wait in the sender's queue and arrive in order.

| Device | At home | Away | Reaches the dashboard by | Reaches an agent by |
|---|---|---|---|---|
| Phone | home Wi-Fi + Tailscale | mobile data or public Wi-Fi + Tailscale | browser; the page carries the access token | dashboard chat and inbox; the dashboard runs cct send |
| Your laptop | home Wi-Fi + Tailscale | any network + Tailscale | browser | its own cct: ssh to the host, then cct send; or the dashboard |
| Tablet or TV | home Wi-Fi + Tailscale | stays at home | browser | dashboard chat and inbox |
| Desk screens | home network | stays at home | browser | terminal: cct directly; or the dashboard |
| Another host | ssh | ssh over Tailscale | not needed | cct send host:name, queued if the link is down |

### Network topology: ports and services

What listens where. The list is short on purpose: one web port per dashboard, ssh, and everything else is a local socket or a file.

- Nothing binds to all interfaces.
- The dashboard has no password. Locally it admits only its own user; on the private network, any device that reaches the port can use it.
- Agents have no port at all. The only way to tell an agent something is cct send.

| Service | Runs on | Listens on | Reached by |
|---|---|---|---|
| Dashboard | any host you choose | http, loopback, port 8765 by default; also the host's Tailscale address when you opt in | any browser that reaches the port |
| ssh | every host | the ssh port, private network only | cct on your other hosts |
| Central database | your machine 1 | no port: a file, written through ssh | the apply verb only |
| Daemon, PTY host | every host | unix sockets, owner only, peer checked | local cct only |
| Private names + proxy | your machine 1 (optional) | private network only | all your devices |
| Agent engines | every host | no listening port; outbound HTTPS to the model | nobody connects in |

### Fault tolerance and recovery

Every recovery is bounded, journaled and honest: when cct cannot prove an outcome it says unconfirmed instead of retrying blind.

- The design rule: two holders for anything that must not die, one writer for anything that must not fork.
- Recovery never invents state. It resumes a recorded conversation id from its transcript.
- Small state machines behind these rows are model-checked: send record, outbox, replica, pane state, reaper.

| Failure | Effect | Detected by | Recovery |
|---|---|---|---|
| Face process crashes | engine keeps running | holder sees the hang-up | respawn the pane, replay the buffer, repaint |
| Holder process crashes | engine alive through the face | face sees the hang-up | face starts a new holder and hands over |
| tmux server dies | engines kept as orphans for 1 h | daemon tick, every 5 s | paced revive: 3 at a time, 30 s apart, 3 tries |
| Host reboots | processes gone, conversations on disk | snapshot older than 10 min | no blind restart; recover resumes each by id |
| Sender killed mid-send | row left open or entered | next send, watcher | open: retype. entered: check transcript first |
| Link to a host down | send queued, caller gets rc 9 | ssh connect failure | ordered drain with backoff; expiry after 24 h |
| Database machine down | reads from replica, age shown | apply unreachable | writes queue, drain on return, op ids dedupe |
| Database restored from an old copy | a replica is newer than the database | sequence went backwards | pull refused; restore from the newest replica |
| Agent stuck on dialog or login | sends refused with rc 2 or 4 | classifier, each sweep | human alerted; cct does not answer for them |
| Human typing in the target | send would clobber the draft | draft probe | stash, send, restore (PTY) or refuse (tmux) |
| Leaked or idle agents | resources drain | TTL and idle reaper | asks first, dry by default, KEEP defers a day |
| Crash loop | revive storm | respawn and retry counters | bounded: give up loudly, leave the evidence |

### Gate and deploy

A change reaches production only as a frozen commit that passed the full check. The engine and the apps that read its contracts ship together.

- The merge queue refuses a head without a pre-push stamp.
- Rollout touches idle agents only and stops at the first failure.
- Publishing is a human-only step; no agent can run it.

Relations:
- Dev unit -> Pre-push
- Pre-push -> Review
- Review -> Gate
- Gate -> Deploy
- Deploy -> Rollout
- Gate -> red verdict: back to the owner, with the log
- red verdict: back to the owner, with the log -> Dev unit
- Rollout -> red verdict: back to the owner, with the log: first failure stops it

| Lane | What runs |
|---|---|
| The gate | lint and format, strict types, 100% branch coverage, contract tests, reproducible build, privacy scan |
| Deep lane (nightly) | formal models, property tests, all mutations, the suite 20 times, dashboard end to end |
| Public release | export one clean commit, private-word scan, tests in a sandbox, install + selfcheck + uninstall in a container, then a human publishes |

### Tech stack

Boring on purpose: one language, no runtime dependencies, files and ssh. The interesting parts are the guarantees, not the tools.

- The whole engine installs as one file.
- Eleven engines are supported through one adapter table.
- Plugins are opt-in and loaded only from allow-listed folders.

| Area | Choice | Why |
|---|---|---|
| Language | Python 3.10+, standard library only | one file to install, nothing to audit but cct |
| Runtime dependencies | none | no supply chain at runtime |
| Terminal substrate | tmux 3.2+ and cct's own PTY host | tmux for humans, PTY host for crash safety |
| Storage | JSON + JSONL files; SQLite (WAL) for the fleet | greppable, lock + rename atomicity, no server |
| Transport | ssh with a shared connection | no daemon, no new port, existing trust |
| Local IPC | unix sockets, JSON lines, fd passing | owner-only, peer checked, no network |
| Agent tools | MCP over stdio (JSON-RPC 2.0) | each tool runs the same CLI verb |
| Dashboard | stdlib HTTP server, vanilla JS, SSE | no build step, no framework |
| Dashboard clients | any browser; the page can be installed | nothing to install on a device |
| Services | systemd user units and timers | supervision the OS already has |
| Isolation | container cell per org + egress allowlist broker | opt-in boundary for untrusted work |
| Quality | ruff, mypy strict, pytest, hypothesis, mutation, model checks | 100% branch coverage is the gate |

### Key decisions

Nine choices explain most of the system. Each one trades convenience for a property that can be stated and tested.

- Each row is a short decision record: context, choice, consequence.
- Quality goals in order: no lost or duplicated instruction, no dead agent from a UI fault, works offline, auditable.

| Decision | Chosen | Instead of | Consequence |
|---|---|---|---|
| Transport between hosts | plain ssh, same CLI on both ends | a cct network daemon | no new attack surface; latency of one ssh call |
| Proof of delivery | the target's own transcript | trusting the keystrokes | honest rc 5 when unproven |
| Delivery semantics | at most once per id + explicit outcome | silent retries | never a duplicate instruction to an agent |
| Terminal ownership | two holders, one writer | engine directly in the pane | a UI crash never kills an agent |
| Fleet state | one writable SQLite, replicas everywhere | multi-writer sync | no merge conflicts; writes queue offline |
| Local state | files first, DB as a layer | DB as a hard dependency | every host works alone |
| Pane state | kernel probes, text as tiebreaker | reading glyphs | an engine cannot paint itself idle |
| Human contact | typed items and cards | text in a terminal | every ask has an owner, state and route back |
| App boundary | published contracts with fixtures | apps reading internals | engine can change without breaking apps |
