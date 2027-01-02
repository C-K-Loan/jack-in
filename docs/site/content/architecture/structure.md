---
title: "Structure"
description: "What surrounds jack-in, which processes and stores make it up, how the code is layered, the super terminal and the tech stack."
sidebar:
  order: 2
---

## System context

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 520" width="720" height="520" style="max-width:100%;height:auto" role="img" aria-label="System context"><title>System context</title><desc>One human, many agents, several machines. jack-in sits between them and owns naming, delivery and supervision; it never calls a model itself.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="context-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="context-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="context-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="context-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="519" class="fr"/><rect x="18" y="18" width="322" height="66" class="b k-human"/><text x="179" y="48" class="t" text-anchor="middle">You (human operator)</text><text x="179" y="64" class="s" text-anchor="middle">decides, reviews, answers</text><rect x="380" y="18" width="322" height="66" class="b k-ext"/><text x="541" y="40" class="t" text-anchor="middle">Apps on contracts</text><text x="541" y="56" class="s" text-anchor="middle">usage, boards, rosters</text><text x="541" y="71" class="s" text-anchor="middle">read published schemas only</text><rect x="18" y="124" width="322" height="51" class="b k-ext"/><text x="179" y="146" class="t" text-anchor="middle">Human surfaces</text><text x="179" y="162" class="s" text-anchor="middle">terminal · web dashboard in any browser</text><rect x="18" y="215" width="684" height="51" class="b k-key"/><text x="360" y="237" class="t" text-anchor="middle">This is jack-in  (command: cct)</text><text x="360" y="253" class="s" text-anchor="middle">names, hosts, messages and supervises coding agents</text><rect x="18" y="330" width="219" height="66" class="b k-ext"/><text x="127" y="352" class="t" text-anchor="middle">Agent engines</text><text x="127" y="368" class="s" text-anchor="middle">Claude Code, Codex, opencode</text><text x="127" y="383" class="s" text-anchor="middle">and eight more</text><rect x="251" y="330" width="219" height="66" class="b k-ext"/><text x="360" y="352" class="t" text-anchor="middle">Operating system</text><text x="360" y="368" class="s" text-anchor="middle">tmux · PTYs · systemd · ssh ·</text><text x="360" y="383" class="s" text-anchor="middle">files</text><rect x="483" y="330" width="219" height="66" class="b k-core"/><text x="593" y="360" class="t" text-anchor="middle">Other hosts</text><text x="593" y="376" class="s" text-anchor="middle">the same cct on each one</text><rect x="18" y="436" width="219" height="66" class="b k-ext"/><text x="127" y="458" class="t" text-anchor="middle">Model providers</text><text x="127" y="474" class="s" text-anchor="middle">called by the engines, never</text><text x="127" y="489" class="s" text-anchor="middle">by cct</text><path d="M179 84 L179 124" class="e" marker-end="url(#context-m)"/><path d="M179 175 L179 215" class="e" marker-end="url(#context-m)"/><path d="M541 84 L541 215" class="e da" marker-end="url(#context-m)"/><path d="M127 266 L127 330" class="e" marker-end="url(#context-m)" marker-start="url(#context-ms)"/><path d="M360 266 L360 330" class="e" marker-end="url(#context-m)"/><path d="M593 266 L593 330" class="e" marker-end="url(#context-m)" marker-start="url(#context-ms)"/><path d="M127 396 L127 436" class="e" marker-end="url(#context-m)"/><rect x="184" y="96" width="120" height="16" class="lb"/><text x="188" y="108" class="l" text-anchor="start">reads and answers</text><rect x="184" y="188" width="140" height="16" class="lb"/><text x="188" y="198" class="l" text-anchor="start">CLI · HTTP API · SSE</text><rect x="546" y="142" width="100" height="16" class="lb"/><text x="550" y="153" class="l" text-anchor="start">read contracts</text><rect x="132" y="284" width="140" height="29" class="lb"/><text x="136" y="295" class="l" text-anchor="start">in: typed messages</text><text x="136" y="308" class="l" text-anchor="start">out: MCP tools + CLI</text><rect x="365" y="290" width="147" height="16" class="lb"/><text x="369" y="302" class="l" text-anchor="start">panes, sockets, files</text><rect x="598" y="284" width="107" height="29" class="lb"/><text x="602" y="295" class="l" text-anchor="start">plain ssh:</text><text x="602" y="308" class="l" text-anchor="start">cct &lt;same args&gt;</text><rect x="132" y="408" width="41" height="16" class="lb"/><text x="136" y="420" class="l" text-anchor="start">HTTPS</text></svg>
</figure>

*One human, many agents, several machines. jack-in sits between them and owns naming, delivery and supervision; it never calls a model itself.*

- The human only meets surfaces; agents only meet the CLI and MCP tools.
- Engines are other vendors' CLIs. cct drives them through their terminal and reads their transcripts.
- Hosts are peers: there is no cct network server, ssh is the whole transport.

<details>
<summary>Text version of this diagram (source: <code>assets/context.mmd</code>)</summary>

Relations:
- You (human operator) -> Human surfaces: reads and answers
- Human surfaces -> This is jack-in  (command: cct): CLI · HTTP API · SSE
- Apps on contracts -> This is jack-in  (command: cct): read contracts
- This is jack-in  (command: cct) <-> Agent engines: in: typed messages out: MCP tools + CLI
- This is jack-in  (command: cct) -> Operating system: panes, sockets, files
- This is jack-in  (command: cct) <-> Other hosts: plain ssh: cct <same args>
- Agent engines -> Model providers: HTTPS

</details>

jack-in does three jobs: it **names** agents, it **delivers** messages to them, and it
**supervises** the processes that host them. It does not run a model and it does not replace the
agent engines. An engine is another vendor's command line agent. jack-in starts it in a terminal
it controls, types into that terminal, and reads the engine's own transcript to learn what
happened.

Agents talk back through the same door a human uses: the `cct` command and a small set of tools.
That keeps one code path for every sender.

## Containers

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 669" width="720" height="669" style="max-width:100%;height:auto" role="img" aria-label="Containers"><title>Containers</title><desc>Every host runs the same small set of processes. Only one thing is special: one host holds the writable central database.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="containers-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="containers-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="containers-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="containers-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="668" class="fr"/><rect x="18" y="18" width="684" height="512" class="grp"/><text x="28" y="35" class="g" text-anchor="start">EVERY HOST RUNS THIS SET</text><rect x="327" y="560" width="375" height="91" class="grp"/><text x="337" y="577" class="g" text-anchor="start">YOUR MACHINE 1</text><rect x="30" y="46" width="148" height="66" class="b k-ext"/><text x="104" y="76" class="t" text-anchor="middle">Clients</text><text x="104" y="92" class="s" text-anchor="middle">any browser</text><rect x="200" y="46" width="148" height="66" class="b k-core"/><text x="275" y="68" class="t" text-anchor="middle">Dashboard server</text><text x="275" y="84" class="s" text-anchor="middle">stdlib HTTP, API,</text><text x="275" y="99" class="s" text-anchor="middle">SSE</text><rect x="371" y="46" width="148" height="66" class="b k-key"/><text x="445" y="76" class="t" text-anchor="middle">cct CLI</text><text x="445" y="92" class="s" text-anchor="middle">Python, stdlib only</text><rect x="542" y="46" width="148" height="66" class="b k-core"/><text x="616" y="68" class="t" text-anchor="middle">MCP server</text><text x="616" y="84" class="s" text-anchor="middle">stdio, one per</text><text x="616" y="99" class="s" text-anchor="middle">agent</text><rect x="30" y="152" width="148" height="66" class="b k-core"/><text x="104" y="174" class="t" text-anchor="middle">Monitor + timers</text><text x="104" y="190" class="s" text-anchor="middle">30 s sweep, reaper,</text><text x="104" y="205" class="s" text-anchor="middle">backups</text><rect x="200" y="152" width="148" height="66" class="b k-core"/><text x="275" y="174" class="t" text-anchor="middle">cct daemon</text><text x="275" y="190" class="s" text-anchor="middle">unix socket, 5 s</text><text x="275" y="205" class="s" text-anchor="middle">revive pump</text><rect x="371" y="152" width="319" height="66" class="b k-core"/><text x="530" y="174" class="t" text-anchor="middle">Engine core (library)</text><text x="530" y="190" class="s" text-anchor="middle">messaging · lifecycle · resolve · status ·</text><text x="530" y="205" class="s" text-anchor="middle">items</text><rect x="30" y="270" width="148" height="66" class="b k-ext"/><text x="104" y="300" class="t" text-anchor="middle">tmux server</text><text x="104" y="316" class="s" text-anchor="middle">one pane per agent</text><rect x="200" y="270" width="148" height="66" class="b k-store"/><path d="M200 274h148" class="e" style="stroke:#35606a"/><text x="275" y="300" class="t" text-anchor="middle">File stores</text><text x="275" y="316" class="s" text-anchor="middle">JSON + JSONL</text><rect x="371" y="270" width="148" height="66" class="b k-store"/><path d="M371 274h148" class="e" style="stroke:#35606a"/><text x="445" y="300" class="t" text-anchor="middle">DB replica</text><text x="445" y="316" class="s" text-anchor="middle">SQLite, read-only</text><rect x="542" y="270" width="148" height="66" class="b k-store"/><path d="M542 274h148" class="e" style="stroke:#35606a"/><text x="616" y="292" class="t" text-anchor="middle">Queues</text><text x="616" y="308" class="s" text-anchor="middle">outbox, net outbox,</text><text x="616" y="323" class="s" text-anchor="middle">db queue</text><rect x="30" y="376" width="148" height="51" class="b k-core"/><text x="104" y="398" class="t" text-anchor="middle">PTY host</text><text x="104" y="414" class="s" text-anchor="middle">face + holder</text><rect x="200" y="376" width="148" height="51" class="b k-ext"/><text x="275" y="398" class="t" text-anchor="middle">Agent engine</text><text x="275" y="414" class="s" text-anchor="middle">claude, codex, ...</text><rect x="200" y="467" width="148" height="51" class="b k-store"/><path d="M200 471h148" class="e" style="stroke:#35606a"/><text x="275" y="489" class="t" text-anchor="middle">Transcripts</text><text x="275" y="505" class="s" text-anchor="middle">JSONL, engine-owned</text><rect x="371" y="588" width="148" height="51" class="b k-store"/><path d="M371 592h148" class="e" style="stroke:#35606a"/><text x="445" y="610" class="t" text-anchor="middle">Central DB</text><text x="445" y="626" class="s" text-anchor="middle">SQLite WAL + backup</text><rect x="542" y="588" width="148" height="51" class="b k-core"/><text x="616" y="610" class="t" text-anchor="middle">cct db apply</text><text x="616" y="626" class="s" text-anchor="middle">the only writer</text><path d="M178 79 L200 79" class="e" marker-end="url(#containers-m)"/><path d="M349 79 L371 79" class="e" marker-end="url(#containers-m)"/><path d="M542 79 L520 79" class="e" marker-end="url(#containers-m)"/><path d="M445 112 L445 152" class="e" marker-end="url(#containers-m)"/><path d="M178 185 L200 185" class="e" marker-end="url(#containers-m)"/><path d="M349 185 L371 185" class="e" marker-end="url(#containers-m)"/><path d="M435 218 L435 244 L104 244 L104 270" class="e" marker-end="url(#containers-m)"/><path d="M435 218 L435 244 L275 244 L275 270" class="e" marker-end="url(#containers-m)"/><path d="M451 218 L451 244 L445 244 L445 270" class="e" marker-end="url(#containers-m)"/><path d="M610 218 L610 244 L616 244 L616 270" class="e" marker-end="url(#containers-m)"/><path d="M104 336 L104 376" class="e" marker-end="url(#containers-m)"/><path d="M178 402 L200 402" class="e" marker-end="url(#containers-m)"/><path d="M275 427 L275 467" class="e" marker-end="url(#containers-m)"/><path d="M616 336 L616 588" class="e" marker-end="url(#containers-m)"/><path d="M542 614 L520 614" class="e" marker-end="url(#containers-m)"/><path d="M445 588 L445 336" class="e da" marker-end="url(#containers-m)"/><rect x="109" y="250" width="41" height="16" class="lb"/><text x="113" y="260" class="l" text-anchor="start">hosts</text><rect x="109" y="348" width="34" height="16" class="lb"/><text x="113" y="360" class="l" text-anchor="start">pane</text><rect x="621" y="454" width="28" height="16" class="lb"/><text x="625" y="466" class="l" text-anchor="start">ssh</text><rect x="450" y="454" width="34" height="16" class="lb"/><text x="454" y="466" class="l" text-anchor="start">pull</text></svg>
</figure>

*Every host runs the same small set of processes. Only one thing is special: one host holds the writable central database.*

- No resident server is required: verbs are short-lived processes over files and locks.
- The dashboard imports a few small engine modules. It reads stores and calls the CLI to write.
- Queues decouple every cross-host write from the link being up.

The dashboard and the MCP server write by running the `cct` command, never by importing engine code.

<details>
<summary>Text version of this diagram (source: <code>assets/containers.mmd</code>)</summary>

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

</details>

Three things are worth noticing.

- **There is no required server.** A verb such as `cct send` is a short process that takes file
  locks, does its work and exits. The daemon and the monitor are helpers: they speed things up and
  repair things in the background, but the system is correct without them.
- **The dashboard is a client.** It reads the stores directly, read-only, and calls the command
  line for every write. It shares no code with the engine, so a dashboard fault cannot corrupt
  engine state.
- **Exactly one host is special**, and only if you turn the central database on: it holds the one
  writable copy. Every other host reads a local replica and queues its writes.

## Component layers

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 554" width="720" height="554" style="max-width:100%;height:auto" role="img" aria-label="Component layers"><title>Component layers</title><desc>Five layers and one published boundary. A surface never touches a store directly, and an app never reads anything a contract does not name.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="layers-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="layers-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="layers-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="layers-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="553" class="fr"/><rect x="18" y="18" width="684" height="51" class="b k-core"/><text x="360" y="40" class="t" text-anchor="middle">1  Surfaces</text><text x="360" y="56" class="s" text-anchor="middle">cct CLI · MCP tools · dashboard + API · browser clients</text><rect x="18" y="95" width="684" height="51" class="b k-core"/><text x="360" y="117" class="t" text-anchor="middle">2  Services</text><text x="360" y="133" class="s" text-anchor="middle">messaging · lifecycle · resolve + routing · status, items, tasks · monitor, recover</text><rect x="18" y="172" width="684" height="51" class="b k-core"/><text x="360" y="194" class="t" text-anchor="middle">3  Engine adapters</text><text x="360" y="210" class="s" text-anchor="middle">engine table (11) · pane markers · HTTP channel · engine socket · transcript readers</text><rect x="18" y="249" width="684" height="51" class="b k-ext"/><text x="360" y="271" class="t" text-anchor="middle">4  Host substrate</text><text x="360" y="287" class="s" text-anchor="middle">tmux control · PTY face + holder · process probes · isolation cells · ssh remote</text><rect x="18" y="326" width="684" height="51" class="b k-store"/><path d="M18 330h684" class="e" style="stroke:#35606a"/><text x="360" y="348" class="t" text-anchor="middle">5  Stores</text><text x="360" y="364" class="s" text-anchor="middle">bus · mappings + journal · outbox + ledger · central DB + queue · atomic file I/O</text><path d="M360 69 L360 95" class="e" marker-end="url(#layers-m)"/><path d="M360 146 L360 172" class="e" marker-end="url(#layers-m)"/><path d="M360 223 L360 249" class="e" marker-end="url(#layers-m)"/><path d="M360 300 L360 326" class="e" marker-end="url(#layers-m)"/><rect x="18" y="409" width="684" height="81" class="b k-note"/><text x="360" y="431" class="t" text-anchor="middle">Published contracts</text><text x="360" y="447" class="s" text-anchor="middle">schemas + golden fixtures: top row, status record, bus row, fleet report, send exit codes, ls</text><text x="360" y="462" class="s" text-anchor="middle">json</text><text x="360" y="477" class="s" text-anchor="middle">apps read only what these name</text><text x="18" y="517" class="d" text-anchor="start">Dependencies point down. The layers are the intended reading order, enforced by review and contract</text><text x="18" y="532" class="d" text-anchor="start">tests.</text></svg>
</figure>

*Five layers and one published boundary. A surface never touches a store directly, and an app never reads anything a contract does not name.*

- Surfaces are thin: the MCP server and the dashboard both shell out to the CLI for writes.
- Adapters hold every engine-specific fact, so a new engine is one table entry.
- Stores are plain files first; the central DB is an opt-in layer above them.

<details>
<summary>Text version of this diagram (source: <code>assets/layers.mmd</code>)</summary>

Relations:
- 1  Surfaces -> 2  Services
- 2  Services -> 3  Engine adapters
- 3  Engine adapters -> 4  Host substrate
- 4  Host substrate -> 5  Stores

</details>

### The layers

| Layer | Responsibility | Knows about |
|---|---|---|
| 1 Surfaces | parse a request, print a result | services |
| 2 Services | the rules: how to send, start, resolve, report | adapters, substrate, stores |
| 3 Engine adapters | everything specific to one engine | substrate |
| 4 Host substrate | terminals, processes, isolation, ssh | the operating system |
| 5 Stores | durable records with locking and atomic writes | files and SQLite |

**Surfaces are thin.** The tool server that agents use and the dashboard that humans use both
run the same command line verbs. A rule therefore exists in one place.

**Adapters contain the differences.** Each engine has one entry in a table: how to start it, how
to resume a conversation, which markers its screen shows, and what it can do. The services above
ask the table and never test for an engine by name.

**Stores hide the format.** Callers ask for a mapping, a status or a bus row. Whether that came
from a file or from the database is decided below them.

### The contract boundary

Apps built on jack-in (dashboards, usage reports, boards) may read only what a **contract**
names. A contract is a schema plus golden fixtures. The engine's tests prove it still produces
each contract; each app's tests prove it still reads them. A field that is on disk but not in a
contract is not a promise.

The layering is the intended dependency direction. It is kept by review and by the contract
tests rather than by an import checker.

## The super terminal

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 484" width="720" height="484" style="max-width:100%;height:auto" role="img" aria-label="Super terminal (PTY host)"><title>Super terminal (PTY host)</title><desc>cct owns the agent&#x27;s terminal. Two processes always hold it, so no single crash can close it, and exactly one process writes into it, so an injected message is atomic.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="pty-host-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="pty-host-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="pty-host-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="pty-host-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="483" class="fr"/><rect x="18" y="18" width="684" height="417" class="grp"/><text x="28" y="35" class="g" text-anchor="start">THE SUPER TERMINAL: THREE PROCESSES, TWO PTYS, ONE WRITER</text><rect x="30" y="46" width="193" height="51" class="b k-ext"/><text x="127" y="68" class="t" text-anchor="middle">tmux pane</text><text x="127" y="84" class="s" text-anchor="middle">outer PTY, what you see</text><rect x="263" y="46" width="193" height="51" class="b k-core"/><text x="360" y="68" class="t" text-anchor="middle">cct send</text><text x="360" y="84" class="s" text-anchor="middle">inject + receipt</text><rect x="30" y="137" width="427" height="81" class="b k-key"/><text x="243" y="174" class="t" text-anchor="middle">FACE</text><text x="243" y="190" class="s" text-anchor="middle">byte proxy both ways · control socket · draft tracker</text><rect x="497" y="137" width="193" height="81" class="b k-key"/><text x="593" y="159" class="t" text-anchor="middle">HOLDER</text><text x="593" y="175" class="s" text-anchor="middle">detached, own session</text><text x="593" y="190" class="s" text-anchor="middle">keeps the PTY open</text><text x="593" y="205" class="s" text-anchor="middle">parent of the engine</text><rect x="263" y="266" width="193" height="51" class="b k-store"/><path d="M263 270h193" class="e" style="stroke:#35606a"/><text x="360" y="288" class="t" text-anchor="middle">inner PTY master</text><text x="360" y="304" class="s" text-anchor="middle">held by both</text><rect x="263" y="357" width="193" height="66" class="b k-ext"/><text x="360" y="379" class="t" text-anchor="middle">ENGINE</text><text x="360" y="395" class="s" text-anchor="middle">claude, codex, ...</text><text x="360" y="410" class="s" text-anchor="middle">unaware of all this</text><path d="M127 97 L127 137" class="e" marker-end="url(#pty-host-m)"/><path d="M360 97 L360 137" class="e" marker-end="url(#pty-host-m)"/><path d="M497 178 L457 178" class="e da" marker-end="url(#pty-host-m)"/><path d="M360 218 L360 266" class="e" marker-end="url(#pty-host-m)"/><path d="M555 218 L555 292 L457 292" class="e" marker-end="url(#pty-host-m)"/><path d="M360 317 L360 357" class="e" marker-end="url(#pty-host-m)"/><path d="M632 218 L632 390 L457 390" class="e" marker-end="url(#pty-host-m)"/><text x="18" y="462" class="d" text-anchor="start">Dashed: the holder passes the PTY master to a new face (file descriptor passing).</text><rect x="132" y="110" width="100" height="16" class="lb"/><text x="136" y="120" class="l" text-anchor="start">stdin / stdout</text><rect x="365" y="103" width="87" height="29" class="lb"/><text x="369" y="114" class="l" text-anchor="start">unix socket,</text><text x="369" y="127" class="l" text-anchor="start">JSON lines</text><rect x="365" y="234" width="28" height="16" class="lb"/><text x="369" y="246" class="l" text-anchor="start">dup</text><rect x="488" y="272" width="34" height="14" class="lb"/><text x="506" y="284" class="l" text-anchor="middle">owns</text><rect x="365" y="330" width="107" height="16" class="lb"/><text x="369" y="340" class="l" text-anchor="start">controlling tty</text><rect x="504" y="371" width="81" height="14" class="lb"/><text x="544" y="383" class="l" text-anchor="middle">fork + wait</text></svg>
</figure>

*cct owns the agent's terminal. Two processes always hold it, so no single crash can close it, and exactly one process writes into it, so an injected message is atomic.*

- The face is the complex part and is allowed to crash. The holder is about 150 lines and does almost nothing.
- A launch token stops a new launch from attaching to an old engine.
- A receipt proves bytes went in. Only the transcript proves a turn started.

| What dies | What happens |
|---|---|
| Face | The engine lives, same process. The holder respawns the face and replays the buffer (at most 5 times in 60 s). |
| Holder | The engine lives through the face's copy. The face starts a new holder. |
| tmux | The holder keeps the engine as an orphan for 1 h. A new pane re-attaches, without a second resume. |
| Face and holder | The engine dies. The conversation is on disk and is resumed by id. |

<details>
<summary>Text version of this diagram (source: <code>assets/pty-host.mmd</code>)</summary>

Relations:
- tmux pane -> FACE: stdin / stdout
- cct send -> FACE: unix socket, JSON lines
- HOLDER -> FACE
- FACE -> inner PTY master: dup
- HOLDER -> inner PTY master: owns
- inner PTY master -> ENGINE: controlling tty
- HOLDER -> ENGINE: fork + wait

</details>

### Why own the terminal

An agent engine is a terminal program. If the terminal closes, the engine dies. If two writers
type into it at once, their text interleaves. Both problems come from the same place, so jack-in
puts its own small host between the visible pane and the engine.

### The three processes

- **Face.** The process you see in the pane. It copies bytes both ways, tracks the window size,
  serves a control socket and watches the input box. It is the complex part, and it is allowed
  to crash.
- **Holder.** A detached process in its own session. It creates the inner terminal, starts the
  engine on it and keeps the terminal open for life. It does almost nothing else, which is why
  it almost never fails.
- **Engine.** Started with exactly the arguments it would get in a bare pane. It cannot tell the
  difference.

### Two rules

**Two holders.** The engine lives as long as some process holds its terminal. The face and the
holder both hold it, so no single death closes it.

**One writer.** Only the attached face writes into the inner terminal. Human keystrokes and
injected messages share one queue, so a message goes in as one piece and cannot collide with a
human who is typing.

### Receipts

When a message is injected through the face, the sender gets a receipt: bytes written, echo
seen, Enter sent. A receipt proves the bytes went in. It does not prove the agent started a
turn. That proof still comes from the transcript, as described in the send path.

### Bounds

A face that crashes is respawned at most five times in a minute. Past that the holder stops,
writes a loud record and leaves the dead pane on screen as evidence. A launch token stops a new
launch from attaching to an engine left over from an old one.

## Tech stack

*Boring on purpose: one language, no runtime dependencies, files and ssh. The interesting parts are the guarantees, not the tools.*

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

- The whole engine installs as one file.
- Eleven engines are supported through one adapter table.
- Plugins are opt-in and loaded only from allow-listed folders.
