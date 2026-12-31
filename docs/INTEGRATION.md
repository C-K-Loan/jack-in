# cct integration contract v1 — RATIFIED (3/3 signatures, 2026-07-11)

Status: RATIFIED 2026-07-11 (architect + reviewer + acme-co-manager).
Once signed, this is THE document acme-side refactors code against. Versioning rule:
**additive-only within v1**; any breaking change lands here as v2 FIRST, then both sides
migrate. Fixture evidence: `test/fixtures/cmp/` (byte goldens + vendored readers,
provenance in its README); certified at gate-7 (sha 87a021b) + gate-8 (152b72c).

## C1. Message bus — append-only JSONL

One JSON object per line, `fcntl`-flock-guarded appends, lines NEVER rewritten or reordered.
Additive v1 clarification: an append to a bus past `CCT_BUS_MAX_BYTES` (32 MiB) may first move it to
`<bus>.1`; the generation that was `<bus>.1` first becomes the next numbered segment beside it
(`messages.000001.jsonl`, `messages.000002.jsonl`, ...). No generation is ever deleted: the whole
history is the segments in number order, then `<bus>.1`, then the bus. A consumer that holds a byte
offset and finds it past EOF reads the rest from `<bus>.1`, then restarts at 0. Fields, exact order:
`ts` (UTC `%Y-%m-%dT%H:%M:%SZ`), `from`, `to`, `project`, `priority` (`normal|high`),
`kind`, `text`. Serialization: `json.dumps` default separators, `ensure_ascii=True`.
- `to` semantics (ruling D4): SESSION NAME for `send`/`reap`-class kinds; CHANNEL label
  only for `dm`. Bridge routes on `to ∈ {<human>,projects}` (profile-mapped labels; `<human>` is `CCT_HUMAN`).
- `text` carries the RAW message — the `[from <sender>]` attribution prefix is
  pane-injection only, never on the bus.
  - RMT-11 cross-host: a `host:name` send attributes the ORIGIN as `[from <session>@<host>]`
    (host = the `CCT_HOST` display label, gethostname default). This is passed to the remote via a
    `--from` flag and stays PANE-ONLY — the remote's bus record still logs the RAW text (this C1
    guarantee is unchanged). Two distinct mechanisms: `send` origin is pane-only `--from` (C1-clean,
    new-peer only — an old-cct bridge peer that can't parse `--from` degrades to its local tag); the
    `dm`-relay origin rides the message TEXT (`[relay-origin: <host>]`, intentional — the frozen
    old-cct remote writes that record and it is the via:cct2 cap-marker). ASYMMETRY: addressing
    `host:name` names the DESTINATION host; attribution `@host` names the SOURCE host — same `@`/`:`
    syntax, opposite direction.
- New `kind` values: allowed (consumers ignore unknown kinds). New FIELDS: additive only,
  appended after `text` (e.g. `via:"cct2"` during shadow ops); consumers must ignore
  unknown fields.
- No bus record is written on any failed delivery. ADDITIVE CLARIFICATION (v1, LOG-03
  ruling 2026-07-11): the implication is ONE-WAY — record ⇒ delivery succeeded; a
  successful delivery does NOT guarantee a record under bus I/O failure (unwritable/
  disk-full), in which case cct warns loudly and still exits 0. Consumers must treat
  the bus as an at-most-once log of successes, not an exhaustive one.

## C2. Mappings — `<MAP_DIR>/<name>.json`

Filename IS the session name (naming invariant). Single line JSON, field order:
`tmux_name, cwd, uuid, engine, model, resume_status, project, fleet, account, started_at`
(+ additive: `tags`; branch sessions: `is_branch, parent, topic`; a FULL-HISTORY fork also
`forked_from` = the conversation whose FILE was copied and `fork_rows` = the fork ROW INDEX, a
prefix of the clone — never `history`, which is the ROLL lineage). `uuid` is `""` when
unknown, never null/absent. `started_at` int epoch. Writes are read-merge-write (empty
never clobbers) + tmp+`os.replace` atomic. LEGACY branch-shape mappings (no uuid/engine/
model) remain parseable forever.

## C3. Registry — `<root>/*/<registry-file>` (default `cct-agents.json`, set by `CCT_REGISTRY_FILE`)

`{version:4, project, agents:{<uuid-or-name>: {name, session_id, role, fleet, engine,
model, cwd, tmux, working_on, updated_at}}}`. Key = session uuid, name-fallback.
`indent=2`, flock on `<file>.lock`, tmp+rename. `fleet` tag drives dashboard grouping.
- Ruling RSM-16: on conflict, the MAPPING is authoritative for uuid; registry self-heals
  from mapping; a registry-only uuid is never auto-resumed.

## C4. tmux naming

One agent per tmux session; session name == in-TUI title == mapping filename ==
registry name. `-grid` suffix = viewer, excluded from monitoring/reaping.
`list-sessions -F '#{session_name}\t#{pane_pid}\t#{pane_current_path}\t#{session_created}'`
remains scrape-stable.

## C5. Agent status — `<STATUS_DIR>/<uuid-or-name>.json`

`{session_name, identifier, state, reason, updated_at}` — tmp+rename. Ruling D2 (final):
`updated_at` is canonical; the observer's `set_at` freshness gate was an acme-side dead
ingest path (fix filed there); cct will not invent fields to satisfy a buggy reader.

VOC/STK amendment (additive, 2026-10-11) — those five keys stay the FROZEN PREFIX in that
order, followed by a NAMED additive tail, each key present only while it holds a value. A
record written by `agent-status` alone is therefore byte-identical to the five-key shape above
(C2's never-minted discipline), and CMP-06's exact-key golden still holds unchanged.

- `on` — `human|agent|machine|other`: what a wait is ON. Written only when `--on` is passed,
  except `waiting`, which defaults to `other`. `blocked` + `human` is the "needs the human" signal;
  a target-less `blocked` has NO `on` key rather than a guessed one.
- `task`, `ref_type`, `ref`, `started_at`, `title_cache`, `title_cache_at` — the current task.
  `ref_type` is one of `REF_TYPES` in `cct/status.py` (`task`, `file`, `url`, ...); an unknown type is `other` with
  the WHOLE `<type>:<id>` string kept as `ref`. `title_cache` is a READ-CACHE for a text-less
  ref to an outside task tracker, never editable and never required to match.
- `tasks` — closed-task history, newest LAST, capped at 50. Entry keys in order
  `task, ref_type, ref, started_at, ended_at, outcome`, empties dropped; NO `outcome` key
  means the task was SUPERSEDED by the next one rather than closed with `--done`.
- `state` is VALIDATED ON WRITE against `working|waiting|blocked|idle|done` and TOLERATED ON
  READ: a reader MUST render an out-of-vocabulary state unchanged (live agents still publish
  words that predate the enum) and MUST NOT rewrite it. `active` reads as `working`;
  `ready_for_review` is acme's TASK status enum leaking into the AGENT state field and maps
  to `waiting --on agent` where the fleet has a reviewer, else `waiting --on human`.
- EVERY time field here is the C5 ISO stamp (`%Y-%m-%dT%H:%M:%SZ`), so one parser reads the
  whole record — deliberately unlike C2's epoch-int `started_at`.
- `updated_at` is the STATE's freshness: `set-task` stamps it only when MINTING the record and
  never bumps it afterwards, so a task change cannot make a stale state look just-published.
  Task age reads `started_at`.
- `ls --json` live rows and `who --json` live rows carry `state, on, task, ref_type, ref,
  started_at, title_cache` on the same only-when-set rule. DORMANT rows never do: a stopped
  session's last published state is a claim from before it stopped.

### `ls --json --groups` (versioned, opt-in)

`cct ls --json --groups` prints the plain schema-1 envelope plus three additive keys (no existing key changes, `schema` stays 1):
`groups_schema` (now 1; bumps only when a group is renamed or its meaning changes), `groups` (every group name present, each a list of live
agent names) and a `group` on each live row. The four groups, derived from the declared `state` / `on` only (no pane read):

| group | declared state |
|---|---|
| `needs-input` | `blocked`, or `waiting` with `on` = `human` |
| `ready-for-review` | `done` |
| `working` | `working` |
| `idle` | everything else (idle, waiting on a peer, nothing declared) |

The dash serves the same four names, with a richer rule (an open dialog on the pane or an open REVIEW item also counts), at `GET /api/groups`
(dash session) and `GET /api/v1/groups` (bearer): `{"schema": 1, "generated", "groups": {name: [{name, title, host, fleet, state, state_text, task, ask?}]}, "counts": {name: n}}`.
Agents that are asleep or dead are in no group. The dash's "by state" checkbox in the header shows them; it is off by default and stays as set after a reload.

## C6. acme API client — REMOVED 2026-11-04 (#64; the text below is history)

Header `X-Cct-Session: <tmux name>` on every call (server attributes from it). Status
mapping frozen: `ready-for-review→ready_to_review`, `wip→in_progress`. `POST /api/tasks/
import` 409 body remains parseable. Unset API ⇒ clear standalone refusal, no network.
Note: the cct CLI additionally accepts input alias spellings (`review`, `in-progress`)
that normalize to the SAME two enums — cct-side conveniences, not contract surface; the
server only ever receives the two frozen values.
- TASK SCOPE (TSK-01/04, additive): every MUTATING task call (`PATCH /api/tasks/<id>`) carries a
  `project` field — the caller's own project scope (its self-session mapping's project, else the
  inferred `$PWD` project), overridable with `--project <p>`. cct never emits an unscoped task
  mutation (the promoted cross-fleet-identifier ownership invariant: a bare numeric id must not PATCH
  the wrong fleet's task, e.g. alpha-781 vs demo-781). Servers MAY enforce the scope; acme will.
  The cross-project REFUSE response shape (a GET-guard vs a scoped-PATCH + mismatch body) is a
  co-manager decision still being ratified — see TEST_SPEC TSK-02.

## C7. Auxiliary contracts

- Heartbeats `<HB_DIR>/<name>.json`: `{pid, message, interval_s, duration_s, started_at}`.
- **Send throttle: both builds MUST flock the EXACT same lock file** (acme profile:
  `~/.claude/.cct-send.lock`) — the interlock is bidirectionally proven (CMP-09); a build
  that locks a different path silently breaks global serialization (found + killed at
  gate-7).
  The stamp `.cct-send.last` is integer epoch seconds: the legacy bash build does integer
  shell arithmetic on it and a float makes it error. Hazard: that build has no future-stamp
  guard, so a stamp in the future makes it sleep while HOLDING the shared lock.
- Transcript path encoding `[/._] → -` — property-verified against the acme decoder
  (1000-path agreement, CMP-08). Ambiguous decodes REFUSE (never newest-wins).
- opencode per-session isolation dirs live under `$CCT_DIR/opencode-xdg/<name>/` —
  cct-internal, zero external consumers (C7 relocation note, architect-ratified).
- Accounts: `~/.claude-<x>` with `projects/` symlinked to the shared store.

## C7a. agy engine (Google Antigravity) — v1 single-account (⚠ KNOWN LIMITATION)

- Readiness markers ghost/classify read: ready = `? for shortcuts` (idle footer),
  busy = `esc to cancel` (inline spinner `Generating...`). Distinct from claude/codex
  (`esc to interrupt`) so a shared tail never cross-classifies.
- Launch is bare-idle (option A): `agy [--model M] [--dangerously-skip-permissions]` —
  no injected prompt, same shape as every other engine. First launch in a NEW cwd shows
  a `Do you trust the contents of this project?` modal; cct's spawn ready-poll
  auto-accepts it (default `Yes, I trust this folder` + Enter) BEFORE classifying ready.
- Resume: `agy --continue` (most-recent conversation). `supports_session_id=False`; no
  per-session id is captured in v1, so a bare `cct <name>` on a uuid-less agy mapping
  starts FRESH — resume rides forced-resume paths.
- ⚠ **KNOWN LIMITATION (v1): `--continue` is GLOBALLY newest.** Two or more LIVE agy
  agents resumed concurrently (send-auto-wake→resume, or a future idle-reap→resume) can
  CROSS-WIRE — agent B's `--continue` may grab agent A's conversation. **ghost MUST NOT
  fan out multiple concurrent RESUMABLE agy agents until (B) lands.** Same class as codex
  `resume --last`. v1 mitigation: `reapable=False` (the idle reaper never kills agy
  sessions) shrinks — but does not close — the window (send-auto-wake still resumes a
  dead session via `--continue`).
- **(B) HARDEN-LATER — the FIRST post-v1 agy task, a hard gate before ghost concurrency:**
  lazy cwd-matched conversation-id capture (newest `~/.gemini/antigravity-cli/
  conversations/<UUID>.db` by mtime where `workspace_uris==cwd`) → resume via
  `agy --conversation <UUID>` for precise, concurrency-safe resume.


## C7b. gemini engine (Google Gemini CLI): v1

Measured on Gemini CLI 0.70.0 (captures: `test/fixtures/gemini-*.txt`).

- Markers: ready = the empty-composer placeholder `Type your message or @path/to/file`;
  busy = `esc to cancel` on the turn row, which sits ABOVE the composer and is indented
  (`turn_near_prompt`). A live pane with no placeholder (sign-in chooser, an approval that
  replaced the composer, a half-typed draft) classifies `blocked`, never `idle`
  (`ready_is_placeholder`).
- Launch: `gemini --skip-trust --session-id <uuid> [-m M] [--approval-mode yolo]`. The id is
  minted by cct and recorded at t0 (`pin_session_id`). `--skip-trust` keeps the per-folder trust
  modal from parking a detached spawn; it is scoped to that process.
- Resume: `gemini --skip-trust --resume <uuid>`, by id only. Before resuming, cct checks that
  the engine's own store holds the session (`~/.gemini/tmp/*/chats/session-*-<id8>.jsonl`, id
  confirmed on the first row). Gemini deletes a session that never got a message, so a revive of
  such an agent starts fresh with a NEW pinned id (`resume_status=fresh-fallback`).
- Not claude-shaped: `supports_session_id=False`, so no `cct branch` fork and no account
  switching in v1. Auth is the CLI's own (Google sign-in, `GEMINI_API_KEY`, or Vertex); cct
  never reads or writes it.
- Known limits: Gemini CLI updates itself at launch unless its settings turn that off (cct does
  not write engine settings); the turn row is the 6th non-blank row from the bottom, exactly
  the tail cct classifies, so a layout that adds a row below it needs a new capture.


## C7c. pi engine (pi coding agent): v1

Measured on pi 1.6.0 (captures: `test/fixtures/pi-*.txt`).

- Markers: pi has no prompt glyph. Ready = the footer's context meter (`%/`, as in
  `0.0%/128k (auto)`), the bottom row idle and busy. Busy = the editor's top rule carrying a
  spinner frame (`── ⠧ Working ───`), matched on rule plus frame for all ten frames, not on the
  label, and looked for in the rows nearest above the footer (`turn_near_prompt`).
- Launch: `pi --session-id <uuid> [--model M]`. No yolo flag: pi has no approval mode, tools
  run without asking.
- Resume: `pi --session <uuid>` (not `--resume`, which opens a picker), after the same store
  preflight as gemini (`~/.pi/agent/sessions/*/*_<id>.jsonl`).
- Auth is pi's own (`pi auth login <provider>` or `/login`, keys in `~/.pi/agent/auth.json`,
  custom endpoints in `models.json`); cct never reads or writes it.
- Known limits: a half-typed draft in the editor is not detected (no prompt row to read, same
  as agy and qwen); compaction is assumed to paint the same rule-plus-frame row and has not
  been captured; pi reports OSC 7501 status, which cct captures as a hint and does not use yet.

## C7d. qwen engine (Qwen Code): v1

Measured on Qwen Code 0.28.4 (captures: `test/fixtures/qwen-*.txt`), a Gemini CLI fork.

- Markers: the empty composer shows a placeholder (`Type your message or @path/to/file`, a hint
  only, `ready_is_placeholder`). Busy = the turn row `  ⠏ <phrase> (6s · ↓ 1 tokens · esc to
  cancel)`, the 6th non-blank row from the bottom, exactly the tail cct classifies (a layout
  that adds a row below needs a new capture). A tool approval replaces the composer and reads
  `blocked` through the generic dialog ladder (`1. Yes, allow once`); its bottom row
  `Waiting for user confirmation...` carries no busy marker and must not get one.
- Launch: `qwen --session-id <uuid> [-m M] [--approval-mode yolo]`. Resume: `qwen --resume <uuid>`
  after the store preflight (`~/.qwen/projects/*/chats/<id>.jsonl`).
- Auth is qwen's own (OAuth or an OpenAI-style key); cct never reads or writes it.
- Known limits: not verified that `--session-id <uuid>` names the file `<uuid>.jsonl` (the
  captured file used an id qwen generated); qwen has no `--skip-trust`, and its trust-folder
  dialog was not captured (if it appears the pane has no composer and reads `blocked`, which
  parks the spawn); the tool rows in the dash parser are synthetic; no `Connect a Provider`
  fixture.

## C7e. crush engine (Charm's Crush): v1, no precise resume

Measured on Crush 0.102.0 (captures: `test/fixtures/crush-*.txt`, 120x40 pane, loopback model).

- Markers: the composer placeholder follows the state (`> Ready?` fresh, `> Ready!` after a turn,
  `> Prrrr...` while busy), so `> Ready` is the ready hint (`ready_is_placeholder`). Busy = the
  footer row starting `esc cancel`, the last row of the pane; the idle footer has no such word.
  The spinner row is random glyphs and is not used. The UI has a sidebar that shares rows with the
  chat column.
- Launch: `crush [-y]`. There is no model flag (`--model` is refused) and no way to pass a session
  id: crush mints its own uuid into the per-project sqlite store `<cwd>/.crush/crush.db`.
- Resume: none. `crush --session <id>` exists, but cct cannot know the id, and `--continue` is the
  newest session of the project (the codex `--last` class). A revive starts fresh, like opencode.
  Next step: a shared "read the id from the engine's store after spawn" mechanism (also needed
  for Goose), then `resume_flag="--session"`.
- Known limits: the tool-permission dialog was not captured; the dash has no chat reader (needs
  the id and a sqlite reader); a revive leaves the old uuid in the mapping.

## C7h. vibe engine (Mistral Vibe): pinned id, resume by id

Measured on Vibe 3.2.3 (captures: `test/fixtures/vibe-*.txt`, 120x40 pane, loopback model, no key).

- Install: a user-level venv, `python3 -m venv ~/.local/lib/cct-engines/vibe/venv && .../pip install
  mistral-vibe`, then `CCT_ENGINE_CMD_VIBE=<that>/bin/vibe` (never a system pip).
- Markers: idle is a bare `>` row between two rules (same column-0 rule as aider); the turn row
  `Generating... (3s Esc/Ctrl+C to interrupt)` is the busy marker, `Running command...` covers a
  running tool; the permission dialog (`1. Allow once` ... `Enter select  Esc reject`) and the
  first-run sign-in chooser have no `>` row and read `blocked`.
- Launch: `vibe --session-id <uuid> [--model <alias>] [--auto-approve]` behind an `env` prefix that
  turns the update check and self-update off. Resume: `vibe --resume <id>` after the store
  preflight (`~/.vibe/logs/session/unified/<id>/meta.json`); a session open in another process is
  refused, so a revive needs the first one dead.
- Auth is vibe's own: `MISTRAL_API_KEY` in the environment or `~/.vibe/.env`. The Vibe budget only
  counts for a VIBE key (made in the Mistral console), not the plain API key. cct only reports that
  a key is found, never reads it.
- Known limits: a live Mistral reply, the model catalog aliases and the Vibe budget are not
  measured (no Vibe key yet); the transcript is not read by cct, so a send is confirmed from the
  pane like the other storeless engines.

## C7f. Engine session templates

`Engine.pin_args` (fresh launch) and `Engine.resume_args` (resume) are argv templates filled with
`{id}` (the id cct minted and stored in the mapping) and `{home}`; they sit after `launch_flags`
and before the model and yolo flags. Use them when the engine names a session some other way than
`--session-id <uuid>` / `<resume_flag> <id>`: goose `session --name {id}` and `session --resume
--name {id}`, aider `--chat-history-file {home}/.cct/aider/{id}.md` (plus `--restore-chat-history`
on resume). The resume preflight needs a store cct can read: `session_glob` for a file per
session, or `session_db=(glob, query)` for one sqlite file (the query takes the id as `?` and
returns a row when the session exists; opened read-only). No store, no resume: a fresh start.

## C7g. Streaming without a marker (`silent_stream`)

goose 1.60.2 and aider 0.86.2 draw a spinner row only until the first token; while the reply
streams the pane is plain text with no busy word and no composer row, so the marker ladder reads
`blocked` (goose) or `input_busy` (aider, the echoed `> prompt` row) for the whole stream.
`cct/streaming.py` promotes such a pane to `cooking` when tmux's `window_activity` (the reaper's
clock) is younger than `STREAM_WINDOW_S` = 6 s. How it was measured: both CLIs on a loopback
model that streams a word every ~4 s, `tmux display -p '#{window_activity}'` sampled every 4 s:
age 0-3 s throughout a stream, 14 s then 18 s while idle. Aider's history file and goose's sqlite
WAL change only at the END of the turn (mtime ~25 s into a 25 s reply), so a store-growth signal
was measured and rejected. Limits: whole-second resolution; a model that thinks silently for
more than 6 s without any spinner reads `blocked`/`input_busy` again (cct then refuses to type,
never types into it); typing in the pane also counts as activity.

## C7h. goose engine (Block's goose): v1

Measured on goose 1.60.2 (captures: `test/fixtures/goose-*.txt`, 120x40 pane, loopback model).

- Markers: the empty composer is `> Enter to send . Ctrl+J newline` (a placeholder, a hint only).
  The spinner row `<glyph>  <phrase>...  (Ctrl+C to interrupt)` exists only until the first
  token; then the reply streams as plain text (see C7g). After the turn: `<secs>`, a context
  bar, the placeholder row again. The first-run chooser (`Share anonymous usage data...`) has no
  composer and reads `blocked`; the launch env `GOOSE_TELEMETRY_OFF=1` (verified) avoids it.
- Launch: `env GOOSE_TELEMETRY_OFF=1 goose session --name <uuid> [--model M]`. `--model` needs a
  provider from goose's config or env (`GOOSE_PROVIDER`); cct never writes it. There is no yolo
  flag (`GOOSE_MODE` in goose's config), so `--yolo` adds nothing.
- Resume: `... goose session --resume --name <uuid>`, only when the name is in
  `~/.local/share/goose/sessions/sessions.db` (`session_db`, read-only): `--resume` of an unknown
  name prints "No session found" and exits. The row exists as soon as the session starts.
- Known limits: the tool-permission dialog was not captured; no dash chat reader (needs a sqlite
  reader); the data dir is `$XDG_DATA_HOME/goose` (cct assumes the default `~/.local/share`).

## C7i. aider engine (aider-chat): v1

Measured on aider 0.86.2 (captures: `test/fixtures/aider-*.txt`, 120x40 pane, loopback model).

- Markers: a line REPL, not a full-screen TUI. Idle is a bare `>` row between two rules under the
  banner (`ready_marker=">"`, `prompt_is_input`). `<block>   Waiting for <model>` exists only until
  the first token; the reply then streams as plain text with the echoed `> prompt` row still above
  it (reads `input_busy`; see C7g). A `(Y)es/(N)o` question (first run, add file, run command,
  apply edit) has NO `>` row; `ready_is_placeholder` makes it `blocked`, because the ladder's last
  resort for "no prompt row" is `idle` and a message typed there would answer the question.
- Launch: `aider --no-check-update --no-analytics --no-show-release-notes --no-gitignore
  --no-show-model-warnings --chat-history-file ~/.cct/aider/<id>.md --input-history-file
  ~/.cct/aider/<id>.input [--model M] [--yes-always]`. `--no-gitignore` means aider does not add
  `.aider*` to the repo's `.gitignore` (its prompt would park a detached spawn). The model and its
  key come from aider's own env or config (`OPENAI_API_KEY`, `--model`); cct writes neither.
- Resume: same flags plus `--restore-chat-history` ("Restored previous conversation history."),
  only when `~/.cct/aider/<id>.md` exists (it is created at launch). The file holds the chat
  transcript only; aider's repo map and added files are not restored.
- Known limits: file-edit confirmation prompts and a real edit were not captured; aider is in
  maintenance mode upstream; no dash chat reader (the history file is markdown, `#### user`
  headings); aider needs a git repo or `--no-git` (cct does not add it).

## C7j. Dashboard chat views for goose, crush, aider

`dash/engview.py` renders a store that is not a JSONL file to a dash-owned view
(`~/.cct/dash-engview/<engine>-<hash>.jsonl`, one `{uuid, type, timestamp, model, text}` per message) and
`engtx.find` returns that file, so the chat pipeline (stat token, tail read, `chat.parse_view`,
`last_ts_line`, `last_model`) is unchanged. goose: session found by NAME in `sessions.db` (`userVisible`
false rows, the injected turn context, are skipped); crush: `<cwd>/.crush/crush.db`, the newest session
(no id is known); aider: `~/.cct/aider/<id>.md` (`#### ` lines = user, `> ` lines = aider's notices,
the rest = reply; one timestamp per block). Sources open read-only (`mode=ro`); the token covers `-wal`.
Not rendered: tool calls and results (shapes not captured), thinking.

## C7k. Tool-permission dialogs (measured 2026-12-08)

Each engine was run against a loopback model that asks for ONE shell tool call (`touch` in an empty
cwd, chosen because crush and gemini auto-allow `echo`); captures: `test/fixtures/*approval*.txt`.

| engine | what the dialog looks like | read before | marker now |
|---|---|---|---|
| gemini 0.70.0 | `? Shell <cmd>` box, `Allow execution of [Shell]?`, `1. Allow once / 2. Allow for this session / 3. No, suggest changes` | blocked (no composer) | `dialog_marks` "allow execution of" |
| qwen 0.28.4 | `1. Yes, allow once`, `Waiting for user confirmation...` | blocked | generic ladder (test_qwen.py) |
| crush 0.102.0 | centred modal `Permission Required` ... `Allow  Allow for Session  Deny`, `←/→ choose • enter confirm • esc exit`; busy footer `esc cancel` stays | **cooking** | `dialog_marks` "choose • enter confirm" |
| goose 1.60.2 (`GOOSE_MODE=approve`) | `◆ Goose would like to call the above tool, do you allow?` + Allow / Always Allow / Deny / Cancel; `◇` once answered | blocked (no composer) | `dialog_marks` the open-diamond sentence |
| aider 0.86.2 (diff format) | `Run shell command? (Y)es/(N)o/(D)on't ask again [Yes]:` on the bottom row; the prompt is `diff>` in this format | **input_busy** | `dialog_bottom` "(y)es/(n)o" |
| opencode 1.19.6 (`permission.bash=ask`) | `△ Permission required`, `Allow once  Allow always  Reject`, `enter confirm`; footer ready row stays | **idle** (a send would type into it) | `dialog_marks` "allow once allow always reject" |
| pi 1.6.0 | none: the shell tool ran with no prompt (pi has no approval mode) | n/a | n/a |

Known limits: a crush pane about 120 columns wide draws a sidebar that fills the last 6 rows, so cct's
tail does not contain the modal (the dash scans the whole pane); use `--yolo` (`-y`) for unattended
crush. Gemini and Qwen also try to update themselves at launch (gemini: `Automatic update failed ...
npm install -g`), pi shows an update banner. opencode: a plain `Enter` sent with `tmux send-keys` did not
submit a prompt in the TUI, `C-j` did (not investigated). `aider` shows `diff>`, `ask>` ... as its prompt
depending on the edit format: the marker `>` covers all. The fake that asks for the tool call is in
`reviews/harness-research-2026-12-08/captures/fakellm2.py` (the old `fakellm.py` never served Gemini's
`streamGenerateContent`: its path test was case-sensitive).

## C7k2. The composer: a human's half-typed draft, per engine

`cct send` may never C-u or type over text a human is composing. `prompt_is_input` says where that
text lives; an engine without it read as "nothing to protect", so a send cleared and typed into a
live draft. Where the read cannot decide, the send REFUSES and the message is parked in the outbox
(rc 3/5, `cct outbox --name <n>`), never typed and never cleared.

| engine | where the draft is | how it is read |
|---|---|---|
| claude, aider, vibe, dummy | the row after the prompt glyph, plus any in-box continuation rows | `ready_marker`/`prompt_row` + cursor + dim (`#15`), `_continuation_rows` for the wrapped case |
| codex | the `›` prompt row plus the composer rows BELOW it, up to the status block (S4, 2026-12-20) | A picker is told from a draft by the FRAME, never by the number or the count: a dialog REPLACES the composer, so no composer status row is painted under its options (`composer_below`), while a draft — `1. fix the parser`, or a 2-3 line numbered list — sits right above that block. `prompt_footer_below` marks the block (`← for agents · ? for shortcuts`) and `prompt_footer_rows` says how many rows it is (the model/effort/cwd row above it has no fixed wording), so the read region ends there. The DIM placeholder `Ask Codex to do anything` is EMPTY (`input_hint`, matched in FULL). |
| opencode | LEFT-ALIGNED text on the `┃` editor rows above the box's status line (S4, 2026-12-20) | the box closes on its `╹▀` border; the LAST in-box row (`┃  Build · <model>`) and right-aligned badges (`┃      /path/to/project`) are furniture (`input_box_border`, `input_box_pad`); the new-session placeholder `Ask anything… "<sample>"` is EMPTY (`input_hint`, matched on the stable prefix — its tail rotates) |
| agy, gemini, qwen, goose, pi, crush | not read: the engine paints no composer region cct can attribute | `ready_is_placeholder` makes a text-less composer `blocked`; a draft on it still classifies `idle` |

The generic numbered-list detector (`prompts.detect`, the uncatalogued "choice" layer) takes the
same frame test (`engines.composer_below`): a numbered list under the engine's own composer status
block is what a human is typing, not a menu. The option COUNT is deliberately still not part of that
rule, so claude and aider detect exactly what they did before (a one-option `❯ 1.` screen is still a
generic choice, pinned by `test_dd_34`).

Captures: `test/fixtures/codex-{draft,hint}.{txt,ansi}` and `test/fixtures/opencode-draft.{txt,ansi}`
are SYNTHETIC (layout copied from the real ones named in their headers, no real pane opened);
`dash/tests/fixtures/{codex-idle,opencode-idle,opencode-cell-idle,opencode-home}.txt` are the REAL
captures the reads were measured against. A new codex/opencode release that moves the composer is a
new capture plus a fixture table entry, not a code change.

## C7l. `cct engines` and engines that never update themselves

`cct engines [name] [--json]` answers "would a spawn of this engine work, and if not why" before
anyone spawns: `installed` (the override's first token, else the default binary, found on PATH),
`version` (`<binary> --version`, 4 s cap, first line), `login` (an env NAME or a file under $HOME
from `enginecheck.AUTH`: `found`, `none`, or `unknown` for an engine cct has no table row for, and for
claude when only `~/.claude.json` is there, which is its settings file and no proof of a login) and `why`.
A found login is not proof it is valid: the probe never reads the file and never calls the network.
Probe wall time per engine is in the `ms` column and in `<cct_dir>/engine-probe.jsonl`.
Measured on one host under load 50: 0 ms (missing binary) to 1.4 s (`gemini --version` starts node).

Self-update: gemini 0.70.0 runs `npm install -g @google/gemini-cli` at launch and qwen 0.28.4 checks
for updates too; an `npm -g` run can rewrite shared global packages. Both read a SYSTEM settings file
that outranks the user's: `GEMINI_CLI_SYSTEM_SETTINGS_PATH` and `QWEN_CODE_SYSTEM_SETTINGS_PATH`
(found in their bundles; `general.enableAutoUpdate`). cct sets them on the builtin launch to
`etc/engines/{gemini,qwen}-settings.json`. `launch_env` entries may use `{root}` (where cct runs
from) and `{home}`.

## C8. acme-invoked CLI surface (the reverse direction — added on co-manager review)

acme shells out to exactly ONE cct subcommand (verified: reviewer_trigger/agent.py +
bridges/telegram_cct.py; no other invocations exist). Frozen facts:
1. `cct send <name> "<msg>"` — positional arg order, name-addressed.
2. `cct send --high <name> "<msg>"` — `--high` flag: urgent (priority `high`, no idle wait). It
   never interrupts the running turn (it sent Escape first until 2026-12-27).
3. Failure contract: success ⇔ exit 0; a send that does not land returns NON-ZERO with a
   human-readable stderr line (the Telegram bridge clips + surfaces it to the human verbatim).
   Exit codes beyond 0/non-0 (2 blocked / 4 needs_login) are additive detail, not relied on.
`cct dm` is NOT acme-invoked (it appears only in instruction text relayed to agents) —
listed for completeness, not frozen here.
C2 clarification (co-manager minor note): consumers derive `name` from the mapping FILENAME
(`jf.stem`), per the C4 invariant — there is no `name` JSON field in mappings and none may
be required.

## C9. Artifact schema versioning (additive within v1; VER-02/03)

Every state artifact (C1 bus record, C2 mapping, heartbeat state) MAY carry an OPTIONAL,
additive `schema` integer. **An ABSENT `schema` field means BASELINE (v1)** — every artifact
written by cert-cct, old bash cct, and cct2 this shadow week is schema-less and stays valid
forever. **Consumers (including the acme side) MUST treat a missing `schema` field as
baseline/v1 and MUST NOT reject a schema-less artifact** — missing is baseline, never
"unknown/newer". A reader meeting a `schema` STRICTLY GREATER than it understands should
REFUSE that artifact (not silently parse or rewrite it — a downgrade could corrupt); an equal
or lower schema is read normally. The field is written only when a class is bumped past
baseline (v1.2+), so v1 artifacts remain byte-frozen (C1/C2/C3 goldens unchanged).

## Env surface (frozen names + additive discipline)

Honored: `CCT_SEND_FAST, CCT_SEND_THROTTLE, CCT_SEND_SETTLE_TIMEOUT, CCT_SEND_TOTAL_TIMEOUT,
CCT_SEND_MAX_ATTEMPTS, CCT_REAP(dry|on|off), CCT_REAP_AFTER, CCT_REAP_PROTECT`.
Additive (clean build): `CCT_ROOT, CCT_CLAUDE_DIR, CCT_KEY_DIR, CCT_PROFILE, CCT_ENGINE_CMD_<ENGINE> (documented override, loud notice+doctor),
CCT_SHADOW_MARK (shadow ops only), CCT_HOST (cross-host attribution display label, RMT-11;
gethostname default)`.
Precedence: CLI > env > profile > default, with ONE ruled exception: `CCT_REAP=off` beats
the `--reap` flag (kill-switch semantics, RP-08b). Test-only hooks are namespaced
`CCT_TEST_*` and inert unless `CCT_TEST_MODE=1` (CFG-06): they warn and are IGNORED in
production environments.

## Sign-off

- [x] acme-co-manager: SIGNED. (2026-07-11 — cross-checked C1-C8 against the live acme
      consumer code / my dependency map: message bus, mappings, registry, tmux-naming,
      agent-status (incl. the D2 set_at→updated_at observer bug, fix filed acme-side),
      API client, exact-lock-path, transcript encoding, AND the acme→cct CLI surface.
      Caught the missing reverse-direction contract on review → C8 added + verified in code.
      With C8, acme consumers own no contract facts beyond this document; acme-side
      refactors now proceed against THIS document alone. — acme-co-manager)
- [x] cct-reviewer: document matches the certified fixture suite. (vetted 2026-07-11
      vs test/fixtures/cmp/ — C1/C2/C3/C5/C7 field orders byte-match the goldens,
      C6 header+status-map+409 match c6-api-contract, C2 legacy-branch shape parses,
      all build rulings represented; CMP-09 exact-lock-path interlock empirically
      re-proven both directions at gate-7/8. — cct-reviewer)
- [x] design-master: v1 FROZEN. (2026-07-11 — verified against COMPAT_MAP + every build ruling: D2, D4, RSM-16, RP-08b, CFG-06/07, exact-lock-path, XDG relocation. Additive-only within v1; v2 lands here first. — design-master)

### Queued agent status (SQLite schema 5)

With `CCT_DB=on` and `agent_status` in `CCT_DB_STORES`, `agent-status` and `set-task` queue
whole status records under the stable session identity. Readers use the local DB plus pending
local updates. `CCT_STATUS_DIR/<legacy-identifier>.json` remains the host-local mirror with
its frozen five-key prefix; opaque extensions survive imports and later status/task changes.
The dash reads replica records grouped by writer host, including its inbox and nudge paths.

Upgrade all DB readers before migrating the primary to schema 5. Preview with a command-scoped
`CCT_DB_STORES=...,agent_status` override while the persistent gate stays OFF:
`cct agent-status import --dry-run`. A single file or directory may be supplied. Preview notes
unknown fields as carried verbatim; malformed known fields, duplicate keys and non-finite
numbers refuse before queueing the batch. `--apply` queues the records; the primary must also
allow the store before `cct db drain agent_status` can apply them. If an active source changes
while import is preparing, that record is refused under its lock; retry the import. Earlier
records may already be queued. Compare mirrors after pulling on both hosts.

Only the operator coordinates migration, import, drain and enablement on both hosts. Removing
the store from the allowlist restores file mode without changing any other DB store. Before
re-enabling after file-mode changes, import the files again. Hand edits are adopted by import;
ordinary pulls leave divergent files and put the candidate beside them as `.db-export`
(`cct db pull --force-mirror`, on a replica or the primary, replaces them after copying each
edited file to `<file>.aside-<time>`).

A valid status command never waits for the primary and backend failures do not fail the agent's
command. While the primary is unreachable, queued writes and a durable latest-op marker keep
the hot local view. The monitor, detached drainer or `cct db drain agent_status` retries them.
The marker survives queue compaction until a refreshed replica acknowledges it. Local storage
failures warn on stderr: durability cannot be guaranteed when every local sink fails. Heartbeat
PID/token files remain local process controls and are outside this store.
