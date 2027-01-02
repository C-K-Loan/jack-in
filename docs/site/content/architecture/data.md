---
title: "Data"
description: "Where state lives: files on each host, one optional central database, and the engines' own transcripts."
sidebar:
  order: 5
---

*Plain files are the source of truth on each host; one SQLite database is the source of truth for what the whole fleet must agree on.*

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

- Every file write is lock, temp file, fsync, rename. A reader never sees half a record.
- A record from a newer schema is refused, not misread.
- cct never writes an engine's transcript. It reads it like any other tool.

## File discipline

Every file write follows the same four steps: take a lock, write a temporary file, flush it to
disk, rename it into place. A reader sees the old record or the new one, never half of one.
Logs are append-only. A record written by a newer schema is refused rather than misread.

Session mappings get one more step: the change is written to a journal before the record is
replaced, so an interrupted rename can be finished or undone.

## The central database

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 516" width="720" height="516" style="max-width:100%;height:auto" role="img" aria-label="Central database"><title>Central database</title><desc>One writer, many readers. A write is either applied on your machine 1 or recorded as not applied; it is never unknown.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="central-db-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="central-db-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="central-db-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="central-db-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="515" class="fr"/><rect x="18" y="18" width="684" height="212" class="grp"/><text x="28" y="35" class="g" text-anchor="start">ANY HOST</text><rect x="18" y="286" width="684" height="212" class="grp"/><text x="28" y="303" class="g" text-anchor="start">YOUR MACHINE 1</text><rect x="30" y="46" width="200" height="66" class="b k-core"/><text x="130" y="68" class="t" text-anchor="middle">A verb that writes</text><text x="130" y="84" class="s" text-anchor="middle">checks on the replica</text><text x="130" y="99" class="s" text-anchor="middle">first</text><rect x="260" y="46" width="200" height="66" class="b k-core"/><text x="360" y="68" class="t" text-anchor="middle">Drainer</text><text x="360" y="84" class="s" text-anchor="middle">one per host, batches of</text><text x="360" y="99" class="s" text-anchor="middle">256</text><rect x="490" y="46" width="200" height="66" class="b k-ext"/><text x="590" y="76" class="t" text-anchor="middle">Readers</text><text x="590" y="92" class="s" text-anchor="middle">verbs and the dashboard</text><rect x="30" y="152" width="430" height="66" class="b k-store"/><path d="M30 156h430" class="e" style="stroke:#35606a"/><text x="245" y="182" class="t" text-anchor="middle">DB write queue</text><text x="245" y="198" class="s" text-anchor="middle">open (fsync), sent, close</text><rect x="490" y="152" width="200" height="66" class="b k-store"/><path d="M490 156h200" class="e" style="stroke:#35606a"/><text x="590" y="174" class="t" text-anchor="middle">Replica</text><text x="590" y="190" class="s" text-anchor="middle">read-only copy + exported</text><text x="590" y="205" class="s" text-anchor="middle">mirror files</text><rect x="30" y="314" width="200" height="66" class="b k-store"/><path d="M30 318h200" class="e" style="stroke:#35606a"/><text x="130" y="336" class="t" text-anchor="middle">ops log</text><text x="130" y="352" class="s" text-anchor="middle">unique op id, sequence</text><text x="130" y="367" class="s" text-anchor="middle">number</text><rect x="260" y="314" width="200" height="66" class="b k-key"/><text x="360" y="336" class="t" text-anchor="middle">cct db apply</text><text x="360" y="352" class="s" text-anchor="middle">writer guard, one</text><text x="360" y="367" class="s" text-anchor="middle">transaction per batch</text><rect x="30" y="420" width="200" height="66" class="b k-core"/><text x="130" y="442" class="t" text-anchor="middle">Stream backup</text><text x="130" y="458" class="s" text-anchor="middle">about 1 s behind, point in</text><text x="130" y="473" class="s" text-anchor="middle">time restore</text><rect x="260" y="420" width="200" height="66" class="b k-store"/><path d="M260 424h200" class="e" style="stroke:#35606a"/><text x="360" y="450" class="t" text-anchor="middle">Central DB</text><text x="360" y="466" class="s" text-anchor="middle">WAL, full sync</text><path d="M130 112 L130 152" class="e" marker-end="url(#central-db-m)"/><path d="M360 112 L360 152" class="e" marker-end="url(#central-db-m)"/><path d="M590 112 L590 152" class="e" marker-end="url(#central-db-m)"/><path d="M357 218 L357 266 L360 266 L360 314" class="e" marker-end="url(#central-db-m)" marker-start="url(#central-db-ms)"/><path d="M260 347 L230 347" class="e" marker-end="url(#central-db-m)"/><path d="M360 380 L360 420" class="e" marker-end="url(#central-db-m)"/><path d="M260 453 L230 453" class="e" marker-end="url(#central-db-m)"/><path d="M460 453 L590 453 L590 218" class="e da" marker-end="url(#central-db-m)"/><rect x="135" y="124" width="100" height="16" class="lb"/><text x="139" y="136" class="l" text-anchor="start">journal the op</text><rect x="365" y="124" width="127" height="16" class="lb"/><text x="369" y="136" class="l" text-anchor="start">ships pending rows</text><rect x="595" y="124" width="74" height="16" class="lb"/><text x="599" y="136" class="l" text-anchor="start">local read</text><rect x="365" y="276" width="94" height="29" class="lb"/><text x="369" y="287" class="l" text-anchor="start">ssh: ops out,</text><text x="369" y="300" class="l" text-anchor="start">verdict back</text><rect x="454" y="251" width="127" height="29" class="lb"/><text x="458" y="262" class="l" text-anchor="start">pull: changed rows</text><text x="458" y="275" class="l" text-anchor="start">or a snapshot</text></svg>
</figure>

*One writer, many readers. A write is either applied on your machine 1 or recorded as not applied; it is never unknown.*

- Reads never touch the network. Staleness is a number that is shown, never a wait.
- Every op carries an id machine 1 remembers, so a retry asks instead of guessing.
- Status and bus rows are written locally first and never wait for machine 1.

Guards on your machine 1:

- The sequence number must never go backwards.
- The validator and the database constraints decide, not the client.
- A second writable copy is flagged loudly.

<details>
<summary>Text version of this diagram (source: <code>assets/central-db.mmd</code>)</summary>

Relations:
- A verb that writes -> DB write queue: journal the op
- Drainer -> DB write queue: ships pending rows
- Readers -> Replica: local read
- DB write queue <-> cct db apply: ssh: ops out, verdict back
- cct db apply -> ops log
- cct db apply -> Central DB
- Central DB -> Stream backup
- Central DB -> Replica: pull: changed rows or a snapshot

</details>

The central database is optional and is switched on per store. With it off, the files are the
whole truth on each host. With it on, the facts the whole fleet must agree on live in one SQLite
database on one machine, called your machine 1 here.

- **One writer.** A single verb on a single host opens the file for writing. Everything else
  opens a read-only copy.
- **Reads are local.** A verb or the dashboard reads the replica on its own host. The age of the
  replica is shown; nothing waits for the network.
- **Writes are journaled.** A write is first recorded in a queue on the calling host, then sent
  to your machine 1. Each operation carries an id that machine 1 remembers, so a retry asks
  "did you get this?" instead of applying it twice.
- **Machine 1 decides.** Constraints and a validator on machine 1 accept or refuse each
  operation. The caller runs the same check early only to give a better error.
- **The sequence number is the watermark.** A replica knows how far behind it is, and a pull
  that would move it backwards is refused.

## Database schema

jack-in runs one database: the central SQLite database above, with the same schema on the
one writable copy and on every replica. Everything else is files, whose record shapes are published as
contracts. Engines keep their own stores; jack-in reads them and never defines them.

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 716" width="720" height="716" style="max-width:100%;height:auto" role="img" aria-label="Database schema: log, registry, sessions"><title>Database schema: log, registry, sessions</title><desc>One SQLite schema, the same on machine 1 and on every replica. The ops table is the spine: every other row points at the operation that wrote it.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="schema-core-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="schema-core-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="schema-core-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="schema-core-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="715" class="fr"/><rect x="18" y="18" width="205" height="199" class="b"/><rect x="18" y="18" width="205" height="24" class="b k-key"/><text x="121" y="35" class="t" text-anchor="middle">ops</text><text x="27" y="59" class="l hot" text-anchor="start">PK</text><text x="50" y="59" class="s" text-anchor="start">seq  (autoincrement)</text><text x="27" y="74" class="l warn" text-anchor="start">UQ</text><text x="50" y="74" class="s" text-anchor="start">op_id</text><text x="50" y="89" class="l" text-anchor="start">store</text><text x="50" y="104" class="l" text-anchor="start">op</text><text x="50" y="119" class="l" text-anchor="start">args  (JSON)</text><text x="50" y="134" class="l" text-anchor="start">writer</text><text x="50" y="149" class="l" text-anchor="start">host</text><text x="50" y="164" class="l" text-anchor="start">writer_t</text><text x="50" y="179" class="l" text-anchor="start">applied_at</text><text x="50" y="194" class="l" text-anchor="start">outcome</text><text x="50" y="209" class="l" text-anchor="start">detail</text><rect x="257" y="18" width="205" height="184" class="b"/><rect x="257" y="18" width="205" height="24" class="b k-store"/><text x="360" y="35" class="t" text-anchor="middle">mappings</text><text x="266" y="59" class="l hot" text-anchor="start">PK</text><text x="289" y="59" class="s" text-anchor="start">cct_uuid</text><text x="266" y="74" class="l warn" text-anchor="start">UQ</text><text x="289" y="74" class="s" text-anchor="start">name  (when active)</text><text x="289" y="89" class="l" text-anchor="start">host</text><text x="289" y="104" class="l" text-anchor="start">fleet</text><text x="289" y="119" class="l" text-anchor="start">engine</text><text x="266" y="134" class="l warn" text-anchor="start">UQ</text><text x="289" y="134" class="s" text-anchor="start">engine_uuid  (per host)</text><text x="289" y="149" class="l" text-anchor="start">archived</text><text x="289" y="164" class="l" text-anchor="start">body  (JSON)</text><text x="266" y="179" class="l acc" text-anchor="start">FK</text><text x="289" y="179" class="s" text-anchor="start">seq</text><text x="289" y="194" class="l" text-anchor="start">journal_op</text><rect x="497" y="18" width="205" height="184" class="b"/><rect x="497" y="18" width="205" height="24" class="b k-store"/><text x="599" y="35" class="t" text-anchor="middle">agent_status</text><text x="506" y="59" class="l hot" text-anchor="start">PK</text><text x="529" y="59" class="s" text-anchor="start">ident</text><text x="529" y="74" class="l" text-anchor="start">identifier</text><text x="529" y="89" class="l" text-anchor="start">session_name</text><text x="529" y="104" class="l" text-anchor="start">state</text><text x="529" y="119" class="l" text-anchor="start">writer_host</text><text x="529" y="134" class="l" text-anchor="start">writer_t</text><text x="529" y="149" class="l" text-anchor="start">applied_at</text><text x="529" y="164" class="l" text-anchor="start">deleted</text><text x="529" y="179" class="l" text-anchor="start">body  (JSON)</text><text x="506" y="194" class="l acc" text-anchor="start">FK</text><text x="529" y="194" class="s" text-anchor="start">seq</text><rect x="18" y="243" width="205" height="169" class="b"/><rect x="18" y="243" width="205" height="24" class="b k-store"/><text x="121" y="260" class="t" text-anchor="middle">bus</text><text x="27" y="284" class="l hot" text-anchor="start">PK</text><text x="50" y="284" class="s" text-anchor="start">seq  (FK ops)</text><text x="50" y="299" class="l" text-anchor="start">host</text><text x="50" y="314" class="l" text-anchor="start">source</text><text x="50" y="329" class="l" text-anchor="start">offset</text><text x="50" y="344" class="l" text-anchor="start">sender</text><text x="50" y="359" class="l" text-anchor="start">recipient</text><text x="50" y="374" class="l" text-anchor="start">kind</text><text x="50" y="389" class="l" text-anchor="start">project</text><text x="50" y="404" class="l" text-anchor="start">body  (JSON)</text><rect x="257" y="243" width="205" height="139" class="b"/><rect x="257" y="243" width="205" height="24" class="b k-store"/><text x="360" y="260" class="t" text-anchor="middle">transcripts</text><text x="266" y="284" class="l hot" text-anchor="start">PK</text><text x="289" y="284" class="s" text-anchor="start">host</text><text x="266" y="299" class="l hot" text-anchor="start">PK</text><text x="289" y="299" class="s" text-anchor="start">engine</text><text x="266" y="314" class="l hot" text-anchor="start">PK</text><text x="289" y="314" class="s" text-anchor="start">local_path</text><text x="289" y="329" class="l" text-anchor="start">engine_uuid</text><text x="289" y="344" class="l" text-anchor="start">owner</text><text x="289" y="359" class="l" text-anchor="start">body  (JSON)</text><text x="266" y="374" class="l acc" text-anchor="start">FK</text><text x="289" y="374" class="s" text-anchor="start">seq</text><rect x="497" y="243" width="205" height="64" class="b"/><rect x="497" y="243" width="205" height="24" class="b k-core"/><text x="599" y="260" class="t" text-anchor="middle">meta</text><text x="506" y="284" class="l hot" text-anchor="start">PK</text><text x="529" y="284" class="s" text-anchor="start">key</text><text x="529" y="299" class="l" text-anchor="start">value</text><rect x="18" y="438" width="205" height="109" class="b"/><rect x="18" y="438" width="205" height="24" class="b k-store"/><text x="121" y="455" class="t" text-anchor="middle">org_fleets</text><text x="27" y="479" class="l hot" text-anchor="start">PK</text><text x="50" y="479" class="s" text-anchor="start">fleet</text><text x="27" y="494" class="l acc" text-anchor="start">FK</text><text x="50" y="494" class="s" text-anchor="start">org</text><text x="50" y="509" class="l" text-anchor="start">pos</text><text x="50" y="524" class="l" text-anchor="start">parent</text><text x="50" y="539" class="l" text-anchor="start">kind</text><rect x="257" y="438" width="205" height="109" class="b"/><rect x="257" y="438" width="205" height="24" class="b k-store"/><text x="360" y="455" class="t" text-anchor="middle">orgs</text><text x="266" y="479" class="l hot" text-anchor="start">PK</text><text x="289" y="479" class="s" text-anchor="start">org</text><text x="266" y="494" class="l warn" text-anchor="start">UQ</text><text x="289" y="494" class="s" text-anchor="start">org_key</text><text x="289" y="509" class="l" text-anchor="start">mission</text><text x="289" y="524" class="l" text-anchor="start">folder</text><text x="289" y="539" class="l" text-anchor="start">pos</text><rect x="497" y="438" width="205" height="79" class="b"/><rect x="497" y="438" width="205" height="24" class="b k-store"/><text x="599" y="455" class="t" text-anchor="middle">org_agent_prefixes</text><text x="506" y="479" class="l hot" text-anchor="start">PK</text><text x="529" y="479" class="s" text-anchor="start">prefix</text><text x="506" y="494" class="l acc" text-anchor="start">FK</text><text x="529" y="494" class="s" text-anchor="start">org</text><text x="529" y="509" class="l" text-anchor="start">pos</text><rect x="18" y="573" width="205" height="79" class="b"/><rect x="18" y="573" width="205" height="24" class="b k-store"/><text x="121" y="590" class="t" text-anchor="middle">hidden</text><text x="27" y="614" class="l hot" text-anchor="start">PK</text><text x="50" y="614" class="s" text-anchor="start">kind</text><text x="27" y="629" class="l hot" text-anchor="start">PK</text><text x="50" y="629" class="s" text-anchor="start">pattern</text><text x="50" y="644" class="l" text-anchor="start">pos</text><path d="M257 55 L223 55" class="e" marker-end="url(#schema-core-m)"/><path d="M121 243 L121 217" class="e" marker-end="url(#schema-core-m)"/><path d="M223 492 L257 492" class="e" marker-end="url(#schema-core-m)"/><path d="M497 478 L463 478" class="e" marker-end="url(#schema-core-m)"/><text x="18" y="679" class="d" text-anchor="start">PK primary key · FK foreign key · UQ unique. agent_status and transcripts point at ops(seq) the same</text><text x="18" y="694" class="d" text-anchor="start">way.</text><rect x="226" y="36" width="28" height="14" class="lb"/><text x="240" y="48" class="l" text-anchor="middle">seq</text><rect x="126" y="222" width="28" height="16" class="lb"/><text x="130" y="234" class="l" text-anchor="start">seq</text><rect x="226" y="474" width="28" height="14" class="lb"/><text x="240" y="486" class="l" text-anchor="middle">org</text><rect x="466" y="458" width="28" height="14" class="lb"/><text x="480" y="470" class="l" text-anchor="middle">org</text></svg>
</figure>

*One SQLite schema, the same on machine 1 and on every replica. The ops table is the spine: every other row points at the operation that wrote it.*

- An active name is unique across the fleet; an engine conversation id is unique per host.
- Constraints sit in the database, so a bad write is refused on machine 1 whatever the client thought.
- Messages (bus), mappings and status are written locally first and mirrored here through the queue.

One pattern for every table:

- `ops` is the log: one row per accepted write, in order.
- Each data row carries the `seq` of the op that wrote it.
- `body` holds the full JSON record. The other columns are checked copies of its fields, kept for indexes.

<details>
<summary>Text version of this diagram (source: <code>assets/schema-core.mmd</code>)</summary>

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

</details>

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 494" width="720" height="494" style="max-width:100%;height:auto" role="img" aria-label="Database schema: reports, tasks, settings"><title>Database schema: reports, tasks, settings</title><desc>The working data of a fleet. Whatever the table, one verb on one host applies the write, and every other reader opens a read-only copy.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="schema-work-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="schema-work-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="schema-work-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="schema-work-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="493" class="fr"/><rect x="18" y="18" width="205" height="124" class="b"/><rect x="18" y="18" width="205" height="24" class="b k-store"/><text x="121" y="35" class="t" text-anchor="middle">fleet_reports</text><text x="27" y="59" class="l hot" text-anchor="start">PK</text><text x="50" y="59" class="s" text-anchor="start">fleet</text><text x="50" y="74" class="l" text-anchor="start">manager</text><text x="50" y="89" class="l" text-anchor="start">host</text><text x="50" y="104" class="l" text-anchor="start">ts</text><text x="50" y="119" class="l" text-anchor="start">body  (JSON)</text><text x="27" y="134" class="l acc" text-anchor="start">FK</text><text x="50" y="134" class="s" text-anchor="start">seq</text><rect x="257" y="18" width="205" height="124" class="b"/><rect x="257" y="18" width="205" height="24" class="b k-store"/><text x="360" y="35" class="t" text-anchor="middle">tasks</text><text x="266" y="59" class="l hot" text-anchor="start">PK</text><text x="289" y="59" class="s" text-anchor="start">id</text><text x="266" y="74" class="l warn" text-anchor="start">UQ</text><text x="289" y="74" class="s" text-anchor="start">project + num</text><text x="289" y="89" class="l" text-anchor="start">org</text><text x="289" y="104" class="l" text-anchor="start">fleet</text><text x="289" y="119" class="l" text-anchor="start">body  (JSON)</text><text x="266" y="134" class="l acc" text-anchor="start">FK</text><text x="289" y="134" class="s" text-anchor="start">seq</text><rect x="497" y="18" width="205" height="109" class="b"/><rect x="497" y="18" width="205" height="24" class="b k-store"/><text x="599" y="35" class="t" text-anchor="middle">projects</text><text x="506" y="59" class="l hot" text-anchor="start">PK</text><text x="529" y="59" class="s" text-anchor="start">name</text><text x="529" y="74" class="l" text-anchor="start">org</text><text x="529" y="89" class="l" text-anchor="start">fleet</text><text x="529" y="104" class="l" text-anchor="start">body  (JSON)</text><text x="506" y="119" class="l acc" text-anchor="start">FK</text><text x="529" y="119" class="s" text-anchor="start">seq</text><rect x="18" y="186" width="205" height="124" class="b"/><rect x="18" y="186" width="205" height="24" class="b k-store"/><text x="121" y="203" class="t" text-anchor="middle">fleet_report_history</text><text x="27" y="227" class="l hot" text-anchor="start">PK</text><text x="50" y="227" class="s" text-anchor="start">seq  (FK ops)</text><text x="50" y="242" class="l" text-anchor="start">fleet</text><text x="50" y="257" class="l" text-anchor="start">manager</text><text x="50" y="272" class="l" text-anchor="start">host</text><text x="50" y="287" class="l" text-anchor="start">ts</text><text x="50" y="302" class="l" text-anchor="start">body  (JSON)</text><rect x="257" y="186" width="205" height="94" class="b"/><rect x="257" y="186" width="205" height="24" class="b k-store"/><text x="360" y="203" class="t" text-anchor="middle">task_documents</text><text x="266" y="227" class="l hot" text-anchor="start">PK</text><text x="289" y="227" class="s" text-anchor="start">project</text><text x="289" y="242" class="l" text-anchor="start">next</text><text x="289" y="257" class="l" text-anchor="start">body  (JSON)</text><text x="266" y="272" class="l acc" text-anchor="start">FK</text><text x="289" y="272" class="s" text-anchor="start">seq</text><rect x="497" y="186" width="205" height="79" class="b"/><rect x="497" y="186" width="205" height="24" class="b k-store"/><text x="599" y="203" class="t" text-anchor="middle">projects_document</text><text x="506" y="227" class="l hot" text-anchor="start">PK</text><text x="529" y="227" class="s" text-anchor="start">singleton</text><text x="529" y="242" class="l" text-anchor="start">body  (JSON)</text><text x="506" y="257" class="l acc" text-anchor="start">FK</text><text x="529" y="257" class="s" text-anchor="start">seq</text><rect x="18" y="336" width="205" height="109" class="b"/><rect x="18" y="336" width="205" height="24" class="b k-store"/><text x="121" y="353" class="t" text-anchor="middle">settings</text><text x="27" y="377" class="l hot" text-anchor="start">PK</text><text x="50" y="377" class="s" text-anchor="start">scope_kind</text><text x="27" y="392" class="l hot" text-anchor="start">PK</text><text x="50" y="392" class="s" text-anchor="start">scope</text><text x="27" y="407" class="l hot" text-anchor="start">PK</text><text x="50" y="407" class="s" text-anchor="start">key</text><text x="50" y="422" class="l" text-anchor="start">body  (JSON)</text><text x="27" y="437" class="l acc" text-anchor="start">FK</text><text x="50" y="437" class="s" text-anchor="start">seq</text><rect x="257" y="336" width="205" height="79" class="b"/><rect x="257" y="336" width="205" height="24" class="b k-store"/><text x="360" y="353" class="t" text-anchor="middle">settings_document</text><text x="266" y="377" class="l hot" text-anchor="start">PK</text><text x="289" y="377" class="s" text-anchor="start">singleton</text><text x="289" y="392" class="l" text-anchor="start">body  (JSON)</text><text x="266" y="407" class="l acc" text-anchor="start">FK</text><text x="289" y="407" class="s" text-anchor="start">seq</text><rect x="497" y="336" width="205" height="64" class="b"/><rect x="497" y="336" width="205" height="24" class="b k-store"/><text x="599" y="353" class="t" text-anchor="middle">small_receipts</text><text x="506" y="377" class="l hot" text-anchor="start">PK</text><text x="529" y="377" class="s" text-anchor="start">seq  (FK ops)</text><text x="529" y="392" class="l" text-anchor="start">body  (JSON)</text><path d="M121 186 L121 142" class="e" marker-end="url(#schema-work-m)"/><path d="M360 186 L360 142" class="e" marker-end="url(#schema-work-m)"/><text x="18" y="472" class="d" text-anchor="start">Every seq column points at ops(seq) in the previous figure.</text><rect x="126" y="156" width="74" height="16" class="lb"/><text x="130" y="168" class="l" text-anchor="start">history of</text><rect x="365" y="156" width="94" height="16" class="lb"/><text x="369" y="168" class="l" text-anchor="start">numbering for</text></svg>
</figure>

*The working data of a fleet. Whatever the table, one verb on one host applies the write, and every other reader opens a read-only copy.*

- A table is used only when its store is switched on; until then the files are the truth.
- Document tables hold one whole JSON document, so a legacy file can move in before it is split into rows.
- The dashboard owns no tables. It reads the replica and the host's files, read-only.

<details>
<summary>Text version of this diagram (source: <code>assets/schema-work.mmd</code>)</summary>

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

</details>

| Tables | Written through | Read by |
|---|---|---|
| `meta`, `ops` | the apply verb itself | status and audit |
| `orgs`, `org_fleets`, `org_agent_prefixes`, `hidden` | org and fleet verbs | every verb, the dashboard |
| `fleet_reports`, `fleet_report_history` | the fleet report verb | dashboard fleet panels |
| `mappings` | lifecycle verbs | listing and routing |
| `agent_status` | each agent's own status verb | who, top, the dashboard |
| `bus` | every send | log views, the dashboard |
| `transcripts` | transcript backup (pointers only) | find and restore |
| `tasks`, `task_documents`, `projects`, `projects_document` | task verbs | verbs, the dashboard |
| `settings`, `settings_document`, `small_receipts` | settings verbs | verbs |

Three rules hold for every table. Each data row carries the sequence number of the operation
that wrote it. The `body` column holds the full JSON record, and the other columns are checked
copies of its fields, kept for indexes. Constraints live in the database, so machine 1 refuses
a bad write whatever the caller believed.

## Transcripts

The conversation itself belongs to the engine. jack-in never writes it. It locates it from the
mapping, reads it to verify deliveries, and can back it up to an append-only store on another
host by shipping only the new tail. A transcript that has rolled over into a new file is
followed through its chain.
