# contracts changelog

Every bump here is a message from the architect to each consumer's master. Additive = ships in
the next train, consumers unaffected. Break = version bump, consumers adapt before the train lands.

## 1 - 2026-12-24 (peek is prose by default)
- `cct peek` and `peek --json` show the agent's messages, not its screen: `lines` holds prose, `recent` is empty, `view: "prose"` with `source` or `note` is added. A consumer that reads the screen (markers, a typed-but-unsent box, `recent`) passes `--full` (`--code`), which answers exactly as before.


## 1 - 2026-12-30 (additive, fleet-report recommendation)
- `fleet-report`: optional `needs_human[].recommendation` (string): what the manager advises for the ask. `cct fleet-report set` gains `--needs-recommendation` (`item|#id=text`) and names every needs row without one on stderr. Absent = no recommendation; VERSION stays 1. Consumers: dash, voice-master.

## 1 - 2026-12-29 (additive, rc 12 `EXIT_IN_PROGRESS`, --dedup-key)
- `send-exit-codes` gains rc 12 `EXIT_IN_PROGRESS`: a `cct send --dedup-key` whose first send with that key has no verdict yet; nothing was typed by this call; ask again with the SAME key. `cct broadcast` returns it when nothing failed but a member is still running. retry is false. The dash labels it IN PROGRESS.

## 1 - 2026-12-28 (additive, rc 11 `EXIT_PROFILE`)
- `send-exit-codes` gains rc 11: the host profile (`~/.cct/config`) exists but cannot be read; nothing was done. `retry: false`. Consumers with a per-rc label table add 11 (dash does).

## 1 - 2026-12-23 (additive: who closed an inbox item)
- `inbox-item.id`: the random part is 16 hex digits on new items (6 on older ones; readers accept 6 to 32) and an id is never reused.
- `inbox-item.closed_by` (optional string): `human`, or the poster's session name. `answer` and `status: answered` are written by the human's close only; a poster's closing words are in `note` (optional string) with `status: done`.
- `inbox-item.claimed` (optional string): the name a `send-human` asked to post under when it was not its own; `from` is the real poster.

## 1 - 2026-12-23 (fixture values only, no schema change)
- Golden fixtures carry synthetic project, fleet, org, agent, host and path values (`demo-app`, `host-a`, `/home/user`), so the contracts can ship publicly. A consumer test that asserted on an old value updates the value, nothing else.

## 1 - 2026-12-09 (clarification, W3: a deadline is not a refusal)
- `send-exit-codes`: post-submit deadlines are rc 5 (never rc 3, which means "nothing delivered, retry"); a kept cross-host row (sender-side hop deadline, row stays queued and replays with the same id) is rc 9; a lost DB write answer is rc 9 ("queued, do not repeat"). No new code and no schema change: consumers that already treat 5 as never-retried and 9 as queued are unaffected.

## 1 - 2026-11-13 (additive, rc 9 `EXIT_QUEUED`, cct-15)
- `send-exit-codes` gains rc 9 `EXIT_QUEUED`: a cross-host `cct send` whose ssh link is down is journaled durably on the SENDER (`<outbox_dir>/net/<host>.jsonl`, fsync before the hop) and delivered when the host is reachable again (next send to it, `cct monitor`, `cct outbox --flush`), in order per host, exactly once (the id crosses the hop as `CCT_SEND_ID`, the receiver records Entered ids in `send-seen.jsonl`). A send code, `retry: false`. Consumers with a per-rc label table add 9 (dash does); anything reading "not 0/5 = not delivered" is right: it is not delivered YET.

## 1 - 2026-11-11 (PTY draft transactions)

- Attached PTY sends replace the human-draft refusal with verified stash/send/restore.
  Unverifiable captures remain rc 3; possible delivery or incomplete restoration
  remains rc 5. Bare-pane protection and the existing send verdict ladder are retained.
- Private face control adds draft-send/draft-restore and additive compose/cache probe
  diagnostics. Draft --restore retries recovery only. Older faces refuse unsupported
  operations; upgrading their process is required, with no keystroke fallback.

## 1 - 2026-11-11 (dashboard device display)

- Browser pane attribution can append ` via <device>` to `user@<host>`. Parked inbox
  rows may include `from_display` for the pane stamp on wake. Bus `from`, provenance,
  and human reply routing retain their existing contracts.

## 1 - 2026-11-10 (transcript backup pointers)
- Add `transcript-index` v1: host-owned metadata, committed prefix checksum and backup pointer.
  Transcript bodies remain outside the DB; existing contracts are unchanged.
## 1 - 2026-11-10 (small DB stores)
- SQLite schema 6 adds class-A tasks, projects, settings, fleet repos, account
  ownership, and dashboard org assignments, favorites, and Needs archive. Each store
  is independently opt-in. Existing task, project, account and overlay JSON shapes
  and versions stay the same; imports and primary-side edits retain extension keys.
- The new settings file uses `{v:1,settings:[{scope_kind,scope,key,value}]}`.
  Global scope uses the empty string; fleet, org and account use their names.
  `cct settings get|set|ls` is the only application consumer.

## 1 - 2026-11-10 (queued message bus; SQLite schema v7)
- Opt-in `bus` mirrors exact C1 records by primary audit sequence, with stable source-event
  replay IDs. Existing local JSONL fields, bytes and byte offsets stay intact; the DB never
  exports over this file. Older DB readers must be upgraded before the schema migration.
- DB-backed `log --json` adds `bus_host` and, when acknowledged, `bus_seq`; dashboard history
  adds event host/seq and a local DB read status. Store OFF keeps the previous views and bytes.
- `bus import [<file>]` previews by default; `--apply` queues a validated snapshot.
  Malformed complete lines are refused unless the operator explicitly passes `--skip-invalid`.

## 1 - 2026-11-10 (read-only inbound policy warning, #130 detection only)
- Live bypass Claude sessions whose observed file policy is not `accept` gain
  optional `inbound_policy` metadata and `warnings` in who/peek/top JSON. Text
  who/peek display `WARN INBOUND POLICY`; dashboard local and remote rows reuse
  existing warning flags. Existing states, healthy row shapes and exit codes stay
  unchanged. This warning is separate from confirmed held-message evidence (#129).
- Settings are read only. No spawn policy, settings writes or permission changes
  are introduced. File precedence and source diagnostics are documented in README.

## 1 - 2026-11-10 (verified local workers and recovered fork identity, #145)
- The existing bus `provenance` string gains `worker-verified`. `from` names the live mapped
  parent; pane attribution says `[from worker of <parent> (verified)]`. Direct mapped forks
  retain their own name and established provenance when the process proof succeeds.
- Local `send --as-worker-of <parent>` requires kernel-observed ancestry. Plain claims, env,
  shared cwd and holder JSON alone cannot mint the grade. No mapping or bus schema version
  changes. Remote/human/on-wake/--from/no-attribution combinations explicitly refuse.
- Extra PTY ancestry requires Linux peer PID/start evidence. Elsewhere existing paths remain;
  unprovable lineage never earns this grade. The unknown sentinel and alerts are unchanged.

## 1 - 2026-11-10 (queued agent-status telemetry)
- Opt-in `agent_status` uses dbq and SQLite schema 5. Status-record JSON stays v1/open: the
  frozen prefix and legacy filenames remain, unknown fields survive import and updates.
- Host-local mirrors preserve direct readers. Who/top, inbox, dash declared status and nudge
  readers use the replica plus queued local values; the dash routes records by writer host.
- `agent-status import [directory|file] --dry-run|--apply` previews or queues whole records.
  Valid status commands remain successful while the primary or telemetry backend is unavailable.
- DB readers must be upgraded before schema 5. Heartbeats remain local; the operator owns cutover.

## 1 - 2026-11-10 (archive raw legacy names)
- Archive selectors and explicit archive/unarchive targets preserve existing raw
  mapping names, including `--help` and `spawn---help`, across legacy and v2 stores.
  `--` is required for explicit option-shaped names; `archive --help` and
  `unarchive --help` always show help, including when that raw record exists.
  Other command name rules, output schemas and exit codes are unchanged;
  missing records and paths still refuse.

## 1 - 2026-11-10 (preserve fleet-report top-level extensions)
- DB-backed fleet reports now carry unknown top-level fields through import, merge-mode set,
  mirrors and JSON show, matching file mode and the existing open v1 contract. Import reports
  them as carried-verbatim NOTEs; fresh still replaces the card and drops them. Unknown row
  fields and malformed known values remain refusals. No JSON or SQLite schema version change.
- Script-generated cards publish through `fleet-report import <file> --apply`; unchanged
  re-imports are noops. This carries the live `done_today` and `measured` extension shapes.
  Imports refresh the local mirror after a large snapshot, preserving script read-after-write.

## 1 - 2026-11-10 (additive saved-agent archive)
- `archive` / `unarchive` move mapping artifacts (legacy and ids) through mapping.py
  into `<map_dir>/archive`, retaining conversation UUIDs and all transcript files.
  Optional `archive` / `archive_history` riders record actor, host, time and reason.
- Existing who/ls/top/dash views omit archived identities. Send and implicit spawn
  refuse archived names with existing rc 2 and an unarchive hint; `--new` permits
  explicit name reuse without overwriting the archive. Existing output envelopes
  and exit codes are unchanged. `ls --archived --json` is a separate additive
  envelope `{schema: 1, archived: [{name, ...mapping}]}`.
- Journal gains archive/unarchive post-images. Replay excludes archived records and
  includes restored records; upgrade replay readers before replaying these new ops.

## 1 - 2026-11-10 (restart preflight and placeholder classification, #154 / #155)
- Restart, detached relaunch, relocation restarts and account switching validate launch inputs
  before replacing a host; preflight refusals preserve the live agent and existing mappings.
  Existing cwd repair hints and no-id refusal classes remain; no file format changes.
- Monitor/peek/who state uses the same cursor/escape input sensor as draft inspection.
  Claude's dim suggestions are ready input, while real drafts retain input_busy protection.
  State vocabulary and send return codes are unchanged.

## 1 - 2026-11-10 (fleet reports; SQLite schema v3)
- Fleet report v1 records now have opt-in primary storage and per-set history; JSON fixtures,
  dbq format and integration contract remain unchanged. Upgrade DB readers before pulling v3.
- `CCT_DB_STORES` defaults to `orgs`; add `fleet_reports` on each participating host to opt in.
  The new `fleet-report import` defaults to dry-run; `--apply` imports atomically and unknown
  keys refuse. Legacy report files remain guarded exports and become writable stores on rollback.
- The dashboard reads the local replica and derives its transition journal from stored report
  history when opted in. Existing file/remote reading remains in effect while reports are off.

## 1 - 2026-11-09 (PTY default for fresh agents)
- Fresh agents use the existing optional mapping `pty: true` rider by default, including
  forks/fleet spawns. `CCT_PTY_DEFAULT=off` restores bare fresh launches; explicit `--pty`
  / `--no-pty` wins. Plain resumes retain the rider and never convert a legacy mapping.
- `restart <name> --pty|--no-pty` forwards the override through detached restarts, keeping
  the same conversation and refusing a cooking conversion before any kill.
- Who/peek text gains a tiny `pty` marker; their JSON gains `pty: true` only when set.
  No existing mapping keys or send return codes change. MCP spawn/branch/restart gain
  optional boolean `pty` (omitted inherits, false opts out).

## 1 - 2026-11-10 (PTY default for legacy revives; supersedes #152)
- Mapping `pty` is an optional boolean: true selects supervision, false records a
  durable opt-out, and absence follows `CCT_PTY_DEFAULT` (default on). False is now
  preserved by mapping merge-writes and the canonical identity/mirror projection.
- Every revive uses flag > recorded boolean > host default: plain resume, restart,
  send/after reap, restore, in-place switch and `up` of existing members. Launches
  persist the resolved boolean; no migration infers opt-outs from absent old keys.
- Remote host:name revives use the peer's policy; explicit PTY flags survive the hop.
  Who/peek retain their small positive-only marker and JSON shape; send rc is unchanged.
- `up` resolves existing members as resumes (including the recorded engine and UUID),
  refusing a broken claimed conversation instead of silently starting another one.

## 1 - 2026-11-09 (additive org `folder`; SQLite schema v2)
- `orgs.orgs[]` gains optional string `folder`, the on-disk directory name under Agent.
  Legacy rows without a value keep their previous JSON shape. SQLite user_version 1 → 2
  migrates transactionally on the primary without changing op history or seq. Upgrade the
  primary and DB clients before cutover; older DB readers forward-refuse v2 snapshots.
- The org op vocabulary gains `set-folder`. The JSON document stays v1 and the dbq line
  format stays v1. Org imports list unsupported keys (top-level, org entries and hidden),
  refusing real import unless `--allow-unknown-keys`; `_what` remains ignored commentary.

## 1 - 2026-11-09 (additive, WEDGED observation, #146)
- `top-row.state` can read `wedged`: no running turn, a visible open modal, and positively
  pending inbound older than `CCT_WEDGE_MINUTES` (default 10). The schema already allows
  arbitrary state strings; fixture `top-row-wedged` pins the new value. Consumers: dash's
  remote bridge maps it to a blocked badge plus WARN flag; other readers may show the string.
- `peek --json` gains `wedged` (boolean, always present), plus `warning` and `pending_age_s`
  when true. `who --json` gains the same fields only on affected live rows. The pane's existing
  `peek.state` and send rc semantics keep their meaning. Monitor never reaps/replays a WEDGED
  session as if it were ready. No persistent store schema or status-record state is changed.
- Detection only; no automatic recovery or attached-client mutation. The operator hint is
  `draft <name> --recover` THEN `restart <name>`; both steps are needed.
  The existing MON-11 resume-picker answerer still runs for a `wedged` picker and honors
  `CCT_AUTO_RESUME`; the new warning does not change that established control flow.

## 1 - 2026-11-09 (CLI bare-form near-verb exception, #147)
- A1 smart resolve now refuses unknown first words within edit distance 2 of registered verbs,
  and words starting with `unstick/recover/resume/restart/draft`, before creating a session.
  Live/mapped/title names remain reachable; `--new` / `--fresh` bypass the guard. Ordinary
  bare names and project/role pairs retain their fallback. No C1-C7 file schema or send rc
  changes; CLI callers intentionally using a near-verb new name must pass `--new`.

## 1 - 2026-11-09 (additive command, relocate; mapping shapes unchanged)
- `cct relocate` rewrites only mapping `cwd` through the existing dual writer (canonical `ids/` and listing mirrors), retaining identity and other metadata. It moves Claude project directories after live writers stop; the new internal `CCT_DIR/relocate.jsonl` intent journal records each action. Resume with a vanished cwd now refuses rc 1 (all engines) and names relocate or explicit `--cwd`; an explicit override is persisted through the same writer. Restart reports per-session launch/verification failures and returns rc 3 after attempting the whole group. `--recent-seconds N` (default 120) refuses recent root transcripts outside the stopped writers before moving any project directory. Existing mapping and bus schemas are unchanged.

## 1 - 2026-11-09 (additive, bus-row `receipt` + `target_state: pty`, #112 PR-3)
- `bus-row.target_state` can now read `pty` (beside `ipc` and the pane states): the pty-host pen typed the line through the face's control socket (a session spawned with `--pty`). `bus-row` gains the optional `receipt` string on exactly those rows: `written=<bytes the kernel accepted> echo=<observed|none|placeholder> [echo_ms=<ms to the echo>] [cleared=<Ctrl-U count>] [queued=<bytes the kernel did not take>]` -- what the face saw, NOT a verdict (`confirm` stays the verdict; a receipt is not a turn). Readers that enumerate `target_state` values add `pty`; readers of rows ignore `receipt` unless they want the pen's view. Consumers: dash logs/send-status, swarm-board timeline, `cct peek` bus views.

## 1 - 2026-11-09 (additive, rc 8 `EXIT_HELD`, #129)
- `send-exit-codes` gains rc 8 `EXIT_HELD` (#129): `cct send`'s verdict when the target's harness HELD the line (a bypass-permissions session holds cross-session inbound whose sender did not attest a permission mode; the line reached its harness over the socket and Claude never saw it). A send code, `retry: false`: a re-send is held the same way, so it is neither a delivery nor a duplicate; the receiver's human reviews it in that pane. The bus row carries `status: held-by-inbound-gate`, `confirm: held` (additive values of the existing fields). Consumers: dash `_deliver` (labels rc 8 NOT delivered / held), broadcast (lists the target under failed), a2a, relays: anything that read "not 0/5 = not delivered" is already right; anything with a per-rc label table adds 8.

## 1 - 2026-11-09 (additive, db-op + the orgs mirror's `_what`, #122)
- NEW `db-op` (`contracts/schemas/db-op.json`, fixture `contracts/fixtures/db-op.json`): the ONE line every DB write is — `{dbq: 1, contract: "v1", op_id: <32 hex>, store, op, args: {...}, writer: "name@host", host, t}`, shipped as JSON lines on `cct db apply --stdin` and answered one result line per op (`op_id`, `outcome` applied|noop|refused|found, `seq`, optional `detail`/`first_outcome`) plus one trailer (`trailer: 1`, `seq`, `now`, `user_version`, optional `snapshot_b64`). A `contract` other than the primary's is a hard stop (VER-05, rc 3); a `dbq` above the known format is forward-refused (VER-02). Consumers: cct hosts only (writer + primary); the dash reads none of it.
- `orgs`: the mirror the DB exports (`~/.cct/orgs.json` with `CCT_DB=on`) carries ONE additive top-level key, `_what` (a string saying the file is a mirror and which verb writes it); every other key, its order and `json.dumps(indent=2)` bytes are unchanged, and `agent_prefixes` is always present (possibly `[]`). The dash's loader ignores unknown top-level keys, VERSION stays 1. Consumer: dash.

## 1 - 2026-11-08 (additive, fleet-report row owners, #101)
- `fleet-report`: optional `roadmap[].agent|answer_type` and `needs_human[].agent|answer_type` (`answer_type` is `""` or `"yn"`), the fields the dash already read (owner the REPLY / YES-NO / MORE-CONTEXT clicks route to; `yn` renders the buttons). `cct fleet-report set` gains `--roadmap-agent`/`--needs-agent` (`item=session`), `--roadmap-yn`/`--needs-yn` (`item[=off]`), `--roadmap-since`/`--needs-since`/`--lane-since` (`item=ISO`), `--fresh` (replace instead of merge), `--roadmap-drop`, `--lane-done`; a needs_human row written without an agent carries the writing manager. The writer now refuses what the parser would truncate: cooking > 160 (was 140), > 20 roadmap / 12 lanes / 20 needs_human rows. Absent fields = the dash's existing fallbacks; VERSION stays 1. Consumer: dash.

## 1 - 2026-11-07 (additive, fleet-report table columns)
- `fleet-report`: optional `roadmap[].why|task|since`, `lanes[].since`, `needs_human[].blocks|task` (the dash renders them as WHAT'S BLOCKED / WHY / TASK / AGE columns). `cct fleet-report set` gains `--roadmap-why`, `--roadmap-task`, `--needs-blocks`, `--needs-task` (`item=text`). Absent = the dash falls back (`-`, or derives the age); VERSION stays 1. Consumer: dash.

## 1 - 2026-11-07 (additive)
- `orgs`: the v1 organization-to-fleet file (`~/.cct/orgs.json`), including the architect-owned `hidden` block. Consumer: dash.

## 1 — 2026-11-04 (additive follow-ups #56 #57 #59)
- `top-row` gains `uuid` (#57): the mapping uuid, `""` for unmanaged rows and for rows merged from a host that predates it. burn's transcript join can read it straight from `cct top --json`.
- `top-row.kind` now says `broken` for a mapping whose transcript cannot be located (#56), the same row `ls-json` lists under `broken`; the value was already in the enum, it was just never produced (such rows read `dormant`). A consumer joining the two feeds sees one verdict.
- `send-exit-codes` gains rc 7 `EXIT_TAMPER` (#59): `cct verify chain`'s verdict when the comm ledger or identity journal is broken. Not a send code; listed because the table is the whole of `cct/errors.py`. `retry: false`.

## 1 — 2026-11-04 (additive: `run` + the `runs` list of `ls-json`, #55)
- `run`: `<cct_dir>/runs/<uuid>.json` for a headless engine run registered with `cct run --fleet <f> --name <lane> -- <cmd...>`; cct mints the uuid and hands it to claude as `--session-id`, so a transcript uuid joins to a lane and a fleet. `ended_at` empty / `rc` null = still running.
- `run.pid_start` (optional string, additive): `ps -o lstart=` of `pid` at start, the portable pid-reuse guard for "is this run still live"; `run.pid_ticks` (optional string, additive): its /proc start ticks where /proc exists. Both absent/empty on old rows.
- `ls-json` gains `runs` (additive, optional for old producers, always present from this train): the join keys `name, fleet, uuid, engine, started_at, ended_at, rc`. Consumers that attribute transcripts (a usage dashboard, the dash, acme `cct_roster.py`) read it beside `live`/`dormant`.
- `bus-row.provenance` can now read `validated` (#54): a claimed sender name the host corroborated against the session's recorded working directory. Readers that enumerate provenance values add it beside `established`.

## 1 — 2026-11-04 (additive: `task` and `project`, the cct-native store of #65)
- `task`: one task of `<cct_dir>/tasks/<project>.json` (`{v, project, next, tasks[]}`); id `<project>-<num>` keeps acme's per-project number; `status` todo|claimed|in_progress|blocked|review|done|archived; `source` names who created it (`cct`, `file`, or the outside tracker of the import); append-only `history`. Producers: `cct task add|status`, `cct task import <the tracker's sqlite file>` (one-time). Consumers: the dash Tasks view , `cct set-task --ref task:<id>`.
- `project`: one row of `<cct_dir>/projects.json` (`{v, projects:{name: row}}`); `tier` is acme's four-tier word, `fleet` the board's grouping key. Producers: `cct project register`, the import. Consumer: the dash Tasks view.
- acme's `human_tasks` rows become `inbox-item` records on import (blocked → q, notification/reminder → fyi; pending → open, resolved with a response → answered, else done); no separate human-task contract.

## 1 — 2026-11-04 (notice for acme: the engine no longer calls you, #64)
cct removed its API client (`cct task`, `cct project`, and the setting with its address). acme is a CONSUMER of the schemas above and nothing else: its bus-row writer (telegram bridge) and status-record writer (MCP set_status) are deprecated — a status change goes through `cct agent-status`, a human message through the Inbox (`inbox-item`). Store-name flip, one train out: the fleet profile drops its own `CCT_BUS` / `CCT_REGISTRY_FILE` values in favour of the engine defaults `messages.jsonl` / `cct-agents.json`; the rename step is in cct's README ("Store names"). Adapt your readers to the new names before that train; the shapes do not change.

## 1 — 2026-11-04 (additive: one new schema, nothing moved)
- `inbox-item`: `<cct_dir>/inbox-items/<id>.json`, the typed human-facing items of #61 (q / review / hard / fyi, `artifacts[]` of absolute paths, `status` open→answered|done). Producers: `cct inbox post`, `cct send-human` (fyi), `cct inbox done`. Consumers: the dash Inbox (reads the directory, closes with `cct inbox done`), `cct inbox`, `cct mcp` `inbox_items`/`inbox_done`. The reason-segment items (`Q:`/`REVIEW:`/`HARD:` in `status-record`) stay readable; new items go here.
- `inbox-item.high` (optional boolean, additive): present and true only when posted by `cct send-human --high`; absent on a plain item. Readers must treat absent as false.
- `inbox-item.hostname` (optional string, additive): the posting machine's OS hostname alongside `host` (`CCT_HOST`), so a prior custom host label still resolves to that machine. Readers may ignore it.

## 1 — 2026-11-03 (initial publication)
Freezes what the apps already read on this date; nothing changed in the engine.
- `top-row`: the 13 keys of `cct top --json` rows (`host` is `""` locally, the alias for merged remote rows). Consumers: dash remote bridge, usagemeter `build_fleets.py`, swarm-board `build_fleet_index.py`.
- `status-record`: the frozen C5 prefix + additive set-task keys. Consumers: dash declared/inbox, `cct inbox`.
- `bus-row`: the seven leading keys + additive status/target_state/confirm. Consumers: dash logs/send-status, swarm-board timeline.
- `fleet-report`: FLEET-REPORT-SPEC v1. Consumer: dash fleet panels.
- `send-exit-codes`: the rc ladder 0..6. Consumers: dash `_deliver`, broadcast, a2a, relays.
- `ls-json`: the `cct ls --all --json` object (schema + live/dormant/adoptable/broken rows). Consumer: acme `cct_roster.py` (/api/sessions, fleet page).
- `registry-agent`: one entry of a repo's registry file (`CCT_REGISTRY_FILE`, file v4). Consumers: acme `tmux_sessions.py` + `db.py`, `cct who`, the dash registry column.
- `heartbeat`: `<hb_dir>/<name>.json` written by `cct heartbeat`. Consumers: acme /api/heartbeats, the dash HB column.
- `dash-sessions-row`: one row of the dash's `/api/sessions` (the dash is a PROVIDER here; producer test dash/tests/test_dash_contract_provider.py runs the real collect()). Consumer: swarm-board reduce_to_cards.py / build_timeline_hierarchy.py. Consumer rule: account = acct if non-empty else account; unknown = "", never null. Owner: cct-dashboard-dev.
- Named external consumer (not bundled in the release, keeps its tests in its own repo): **acme** reads bus-row, status-record, ls-json, registry-agent, heartbeat and WRITES bus rows (telegram bridge) and status records (MCP set_status); its writes must validate against the same schemas.
