---
title: "Communication"
description: "How a message is delivered, locally and across hosts, and the patterns built from messages: review loop, human relay, hill-climb loop."
sidebar:
  order: 3
---

## Send path

### A local send

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 652" width="720" height="652" style="max-width:100%;height:auto" role="img" aria-label="Send path"><title>Send path</title><desc>A send is journaled before a single key is typed and confirmed from the target&#x27;s own transcript afterwards. The exit code says exactly which of the two happened.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="seq-send-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="seq-send-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="seq-send-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="seq-send-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="651" class="fr"/><path d="M71 86V634" class="ll"/><path d="M187 86V634" class="ll"/><path d="M302 86V634" class="ll"/><path d="M418 86V634" class="ll"/><path d="M534 86V634" class="ll"/><path d="M649 86V634" class="ll"/><rect x="18" y="18" width="106" height="68" class="b k-human"/><text x="71" y="40" class="t" text-anchor="middle">Sender</text><text x="71" y="56" class="t" text-anchor="middle">agent or</text><text x="71" y="72" class="t" text-anchor="middle">human</text><rect x="134" y="18" width="106" height="68" class="b k-core"/><text x="187" y="48" class="t" text-anchor="middle">cct send</text><text x="187" y="64" class="t" text-anchor="middle">messaging</text><rect x="249" y="18" width="106" height="68" class="b k-store"/><path d="M249 22h106" class="e" style="stroke:#35606a"/><text x="302" y="40" class="t" text-anchor="middle">Outbox +</text><text x="302" y="56" class="t" text-anchor="middle">ledger</text><text x="302" y="72" class="t" text-anchor="middle">files</text><rect x="365" y="18" width="106" height="68" class="b k-core"/><text x="418" y="40" class="t" text-anchor="middle">Carrier</text><text x="418" y="56" class="t" text-anchor="middle">PTY face or</text><text x="418" y="72" class="t" text-anchor="middle">tmux</text><rect x="481" y="18" width="106" height="68" class="b k-ext"/><text x="534" y="48" class="t" text-anchor="middle">Target</text><text x="534" y="64" class="t" text-anchor="middle">engine</text><rect x="596" y="18" width="106" height="68" class="b k-store"/><path d="M596 22h106" class="e" style="stroke:#35606a"/><text x="649" y="48" class="t" text-anchor="middle">Transcript</text><text x="649" y="64" class="t" text-anchor="middle">JSONL</text><path d="M71 120H187" class="e" marker-end="url(#seq-send-m)"/><path d="M187 144h16 v14 h-11" class="e" marker-end="url(#seq-send-m)"/><path d="M187 184H302" class="e" marker-end="url(#seq-send-m)"/><path d="M187 218H418" class="e" marker-end="url(#seq-send-m)"/><path d="M187 272h16 v14 h-11" class="e" marker-end="url(#seq-send-m)"/><path d="M187 312H418" class="e" marker-end="url(#seq-send-m)"/><path d="M418 376H534" class="e" marker-end="url(#seq-send-m)"/><path d="M187 410H302" class="e" marker-end="url(#seq-send-m)"/><path d="M187 444H418" class="e" marker-end="url(#seq-send-m)"/><path d="M418 478H187" class="e da" marker-end="url(#seq-send-m)"/><path d="M534 512H649" class="e" marker-end="url(#seq-send-m)"/><path d="M187 546H649" class="e" marker-end="url(#seq-send-m)"/><path d="M187 580H302" class="e" marker-end="url(#seq-send-m)"/><path d="M187 614H71" class="e da" marker-end="url(#seq-send-m)"/><rect x="53" y="102" width="151" height="14" class="lb"/><text x="129" y="113" class="l" text-anchor="middle">1. cct send name &quot;msg&quot;</text><rect x="209" y="143" width="301" height="15" class="lb"/><text x="211" y="155" class="l" text-anchor="start">2. gate body, resolve name, add [from] prefix</text><rect x="126" y="166" width="237" height="14" class="lb"/><text x="244" y="177" class="l" text-anchor="middle">3. open row (fsync) + ledger record</text><rect x="200" y="200" width="204" height="14" class="lb"/><text x="302" y="211" class="l" text-anchor="middle">4. settle: classify pane state</text><rect x="116" y="234" width="372" height="22" class="b"/><text x="302" y="249" class="l" text-anchor="middle">dialog, cap, login, dead pane: refuse now (rc 2, 4, 3)</text><rect x="209" y="271" width="261" height="15" class="lb"/><text x="211" y="283" class="l" text-anchor="start">5. FIFO ticket; replay older rows first</text><rect x="207" y="294" width="191" height="14" class="lb"/><text x="302" y="305" class="l" text-anchor="middle">6. inject: paste the payload</text><rect x="286" y="328" width="379" height="22" class="b"/><text x="476" y="343" class="l" text-anchor="middle">human draft in the box: stash it (PTY) or refuse (rc 6)</text><rect x="384" y="358" width="184" height="14" class="lb"/><text x="476" y="369" class="l" text-anchor="middle">7. bytes into the input box</text><rect x="192" y="392" width="105" height="14" class="lb"/><text x="244" y="403" class="l" text-anchor="middle">8. mark entered</text><rect x="184" y="426" width="237" height="14" class="lb"/><text x="302" y="437" class="l" text-anchor="middle">9. check the input line, then Enter</text><rect x="177" y="460" width="250" height="14" class="lb"/><text x="302" y="471" class="l" text-anchor="middle">10. receipt: written, echo, submitted</text><rect x="471" y="494" width="230" height="14" class="lb"/><text x="586" y="505" class="l" text-anchor="middle">11. turn starts: user row appended</text><rect x="309" y="528" width="217" height="14" class="lb"/><text x="418" y="539" class="l" text-anchor="middle">12. verify: did the payload run?</text><rect x="165" y="562" width="158" height="14" class="lb"/><text x="244" y="573" class="l" text-anchor="middle">13. close row + bus row</text><rect x="19" y="596" width="349" height="14" class="lb"/><text x="194" y="607" class="l" text-anchor="middle">14. rc 0 delivered · 5 unconfirmed · 3 not delivered</text></svg>
</figure>

*A send is journaled before a single key is typed and confirmed from the target's own transcript afterwards. The exit code says exactly which of the two happened.*

- rc 5 means typed but unconfirmed: never resend, a retry would duplicate it.
- After Enter the sender only re-verifies. It retypes only after a proven discard.
- Three carriers in order of preference: PTY pen, engine socket, tmux keystrokes.

<details>
<summary>Text version of this diagram (source: <code>assets/seq-send.mmd</code>)</summary>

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

</details>

The order of the steps is the design.

1. **Journal first.** The send is written to disk before any key is typed. If the sender is
   killed, the next send finds the row and finishes the job.
2. **Look before typing.** The target's state is classified. A dialog, a usage cap, a login
   prompt or a dead pane is refused immediately with its own exit code.
3. **Keep the order.** Sends to one target run first in, first out. Older rows are replayed
   before a new one.
4. **Protect the human.** If someone is typing in the target, their draft is saved, moved aside
   and restored, or the send is refused. It is never overwritten.
5. **Verify from the transcript.** After Enter, the sender reads the target's own transcript to
   see whether the message ran.

### Exit codes

| Code | Meaning | What the caller does |
|---|---|---|
| 0 | delivered and confirmed, or parked on purpose | nothing |
| 2 | blocked by a dialog, form or limit | stop |
| 3 | nothing was delivered | may retry once, after a look |
| 4 | the target needs a login | stop |
| 5 | typed, but not confirmed | **do not resend** |
| 6 | a human was typing | stop |
| 8 | held by the target's inbound gate | tell its owner |
| 9 | queued, the target's host is unreachable | nothing, it will arrive |

Code 5 is the important one. It says: the text may be in the target, and a retry could deliver
it twice. An agent that receives an instruction twice may act twice, so jack-in prefers an
honest "unconfirmed" to a second attempt.

### A remote send

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 676" width="720" height="676" style="max-width:100%;height:auto" role="img" aria-label="Remote send and the net outbox"><title>Remote send and the net outbox</title><desc>Across hosts the transport is one ssh command. A per-host queue on the sender makes a dead link a delay, not a loss, and ids make a retry safe.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="seq-remote-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="seq-remote-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="seq-remote-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="seq-remote-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="675" class="fr"/><path d="M71 102V658" class="ll"/><path d="M187 102V658" class="ll"/><path d="M302 102V658" class="ll"/><path d="M418 102V658" class="ll"/><path d="M534 102V658" class="ll"/><path d="M649 102V658" class="ll"/><rect x="18" y="18" width="106" height="84" class="b k-core"/><text x="71" y="56" class="t" text-anchor="middle">Sender</text><text x="71" y="72" class="t" text-anchor="middle">cct send</text><rect x="134" y="18" width="106" height="84" class="b k-store"/><path d="M134 22h106" class="e" style="stroke:#35606a"/><text x="187" y="56" class="t" text-anchor="middle">Net outbox</text><text x="187" y="72" class="t" text-anchor="middle">sender host</text><rect x="249" y="18" width="106" height="84" class="b k-ext"/><text x="302" y="64" class="t" text-anchor="middle">ssh link</text><rect x="365" y="18" width="106" height="84" class="b k-core"/><text x="418" y="56" class="t" text-anchor="middle">Receiver</text><text x="418" y="72" class="t" text-anchor="middle">cct send</text><rect x="481" y="18" width="106" height="84" class="b k-store"/><path d="M481 22h106" class="e" style="stroke:#35606a"/><text x="534" y="40" class="t" text-anchor="middle">Claim +</text><text x="534" y="56" class="t" text-anchor="middle">seen</text><text x="534" y="72" class="t" text-anchor="middle">receiver</text><text x="534" y="88" class="t" text-anchor="middle">host</text><rect x="596" y="18" width="106" height="84" class="b k-ext"/><text x="649" y="56" class="t" text-anchor="middle">Target</text><text x="649" y="72" class="t" text-anchor="middle">agent</text><path d="M71 126h16 v14 h-11" class="e" marker-end="url(#seq-remote-m)"/><path d="M71 166H187" class="e" marker-end="url(#seq-remote-m)"/><path d="M71 200H187" class="e" marker-end="url(#seq-remote-m)"/><path d="M71 234H418" class="e" marker-end="url(#seq-remote-m)"/><path d="M418 268H534" class="e" marker-end="url(#seq-remote-m)"/><path d="M418 302H649" class="e" marker-end="url(#seq-remote-m)"/><path d="M418 336H71" class="e da" marker-end="url(#seq-remote-m)"/><path d="M71 370H187" class="e" marker-end="url(#seq-remote-m)"/><path d="M71 438H302" class="e" marker-end="url(#seq-remote-m)"/><path d="M71 472H187" class="e" marker-end="url(#seq-remote-m)"/><path d="M187 506H418" class="e" marker-end="url(#seq-remote-m)"/><path d="M534 540H418" class="e da" marker-end="url(#seq-remote-m)"/><path d="M418 608H71" class="e da" marker-end="url(#seq-remote-m)"/><rect x="93" y="125" width="327" height="15" class="lb"/><text x="95" y="137" class="l" text-anchor="start">1. route: name to host (a local name always wins)</text><rect x="19" y="148" width="237" height="14" class="lb"/><text x="138" y="159" class="l" text-anchor="middle">2. queue row (fsync) with a send id</text><rect x="19" y="182" width="277" height="14" class="lb"/><text x="157" y="193" class="l" text-anchor="middle">3. drain older rows for this target first</text><rect x="96" y="216" width="296" height="14" class="lb"/><text x="244" y="227" class="l" text-anchor="middle">4. ssh &lt;host&gt; cct send, carrying the send id</text><rect x="423" y="250" width="105" height="14" class="lb"/><text x="476" y="261" class="l" text-anchor="middle">5. claim the id</text><rect x="408" y="284" width="250" height="14" class="lb"/><text x="534" y="295" class="l" text-anchor="middle">6. local send path (previous diagram)</text><rect x="156" y="318" width="178" height="14" class="lb"/><text x="244" y="329" class="l" text-anchor="middle">7. exit code back over ssh</text><rect x="86" y="352" width="85" height="14" class="lb"/><text x="129" y="363" class="l" text-anchor="middle">8. close row</text><path d="M18 390H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="406" class="g hot" text-anchor="start">LINK DOWN</text><rect x="108" y="420" width="158" height="14" class="lb"/><text x="186" y="431" class="l" text-anchor="middle">9. ssh fails to connect</text><rect x="19" y="454" width="310" height="14" class="lb"/><text x="174" y="465" class="l" text-anchor="middle">10. row stays pending; caller gets rc 9 queued</text><rect x="101" y="488" width="402" height="14" class="lb"/><text x="302" y="499" class="l" text-anchor="middle">11. retry with backoff; drain in order when the link is back</text><rect x="304" y="522" width="343" height="14" class="lb"/><text x="476" y="533" class="l" text-anchor="middle">12. duplicate id: answered from seen, never retyped</text><path d="M18 560H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="576" class="g hot" text-anchor="start">RECEIVER DIED MID-DELIVERY</text><rect x="83" y="590" width="323" height="14" class="lb"/><text x="244" y="601" class="l" text-anchor="middle">13. rc 5 unconfirmed; not retyped (at most once)</text><rect x="22" y="624" width="366" height="22" class="b"/><text x="205" y="639" class="l" text-anchor="middle">after 24 h a pending row fails and the sender is told</text></svg>
</figure>

*Across hosts the transport is one ssh command. A per-host queue on the sender makes a dead link a delay, not a loss, and ids make a retry safe.*

- Order is first-in first-out per target, with one drainer per host.
- The guarantee is at most once per id plus an honest exit code, not exactly once.
- Only a connection failure keeps a row pending. A refusal is final and reported.

<details>
<summary>Text version of this diagram (source: <code>assets/seq-remote.mmd</code>)</summary>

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

</details>

The transport is one ssh command that runs the same `cct send` on the other host. In front of
it sits a queue on the sender, one file per host.

- **Link up:** the row is queued, sent and closed in one go.
- **Link down:** the row stays queued and the caller gets code 9. Retries back off from a fraction of
  a second to a minute. The next send, the monitor and a timer also drain the queue.
- **Order:** first in, first out per target, with one drainer per host.
- **Duplicates:** each send carries an id. The receiver remembers the ids it has seen, so a
  repeated id is answered from memory and not typed again.

The guarantee is **at most once per id, with an explicit outcome**. If the receiver dies in the
middle of a delivery, the answer is "unconfirmed" and the message is not retyped.

### Variants

| Option | Effect |
|---|---|
| fast | skip the wait for an idle prompt; never skips a blocked state or a human draft |
| on wake | park the message for a sleeping agent instead of waking it |
| dedup key | make a caller's own retry idempotent for 24 hours |
| broadcast | one send per member of a fleet, each with its own outcome |

## Who talks to whom

*Ten channels carry everything. Each has one carrier and one stated guarantee, so nobody has to guess whether something arrived.*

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

- Agents never reach the human through terminal text. They use items, cards and the report.
- A long body travels as a file pointer, not as pasted text.
- Every channel ends in the same send path, so there is one place to make delivery right.

The send path explains how one message is delivered. This part shows the patterns built from
messages: who sends what to whom, in which order, and why.

The three loops below are ways of working, not features you install. Every role in them
(reviewer, gate, master, comms assistant, voice relay, optimizer, detector) is an ordinary agent
session using the channels in the table.

### Ping-pong review loop

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 606" width="720" height="606" style="max-width:100%;height:auto" role="img" aria-label="Ping-pong review loop"><title>Ping-pong review loop</title><desc>A change bounces between its author and an independent reviewer until the reviewer says GO. Only then does the gate freeze the commit and decide.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="seq-review-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="seq-review-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="seq-review-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="seq-review-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="605" class="fr"/><path d="M82 70V588" class="ll"/><path d="M221 70V588" class="ll"/><path d="M360 70V588" class="ll"/><path d="M499 70V588" class="ll"/><path d="M638 70V588" class="ll"/><rect x="18" y="18" width="129" height="52" class="b k-core"/><text x="82" y="40" class="t" text-anchor="middle">Master</text><text x="82" y="56" class="t" text-anchor="middle">or architect</text><rect x="157" y="18" width="129" height="52" class="b k-core"/><text x="221" y="40" class="t" text-anchor="middle">Dev</text><text x="221" y="56" class="t" text-anchor="middle">own worktree</text><rect x="296" y="18" width="129" height="52" class="b k-human"/><text x="360" y="40" class="t" text-anchor="middle">Reviewer</text><text x="360" y="56" class="t" text-anchor="middle">independent</text><rect x="434" y="18" width="129" height="52" class="b k-core"/><text x="499" y="40" class="t" text-anchor="middle">Gate</text><text x="499" y="56" class="t" text-anchor="middle">frozen commit</text><rect x="573" y="18" width="129" height="52" class="b k-ext"/><text x="638" y="40" class="t" text-anchor="middle">Production</text><text x="638" y="56" class="t" text-anchor="middle">every host</text><path d="M82 104H221" class="e" marker-end="url(#seq-review-m)"/><path d="M221 128h16 v14 h-11" class="e" marker-end="url(#seq-review-m)"/><path d="M221 168H360" class="e" marker-end="url(#seq-review-m)"/><path d="M360 202H221" class="e da" marker-end="url(#seq-review-m)"/><path d="M221 236H360" class="e" marker-end="url(#seq-review-m)"/><path d="M360 270H221" class="e da" marker-end="url(#seq-review-m)"/><path d="M221 334H499" class="e" marker-end="url(#seq-review-m)"/><path d="M499 358h-16 v14 h11" class="e" marker-end="url(#seq-review-m)"/><path d="M499 432H221" class="e da" marker-end="url(#seq-review-m)"/><path d="M499 500H82" class="e da" marker-end="url(#seq-review-m)"/><path d="M82 534H638" class="e" marker-end="url(#seq-review-m)"/><path d="M82 568H221" class="e" marker-end="url(#seq-review-m)"/><rect x="23" y="86" width="257" height="14" class="lb"/><text x="152" y="97" class="l" text-anchor="middle">1. brief: one unit, scope, who reviews</text><rect x="243" y="127" width="281" height="15" class="lb"/><text x="245" y="139" class="l" text-anchor="start">2. build; pre-push check stamps the commit</text><rect x="149" y="150" width="283" height="14" class="lb"/><text x="291" y="161" class="l" text-anchor="middle">3. ping: review this (pointer to the diff)</text><rect x="169" y="184" width="244" height="14" class="lb"/><text x="291" y="195" class="l" text-anchor="middle">4. pong: findings, as a verdict file</text><rect x="189" y="218" width="204" height="14" class="lb"/><text x="291" y="229" class="l" text-anchor="middle">5. ping: fix + delta diff only</text><rect x="166" y="252" width="250" height="14" class="lb"/><text x="291" y="263" class="l" text-anchor="middle">6. pong: GO, bound to the head commit</text><rect x="98" y="286" width="386" height="22" class="b"/><text x="291" y="301" class="l" text-anchor="middle">rounds repeat until GO; one send per round, never a chat</text><rect x="265" y="316" width="191" height="14" class="lb"/><text x="360" y="327" class="l" text-anchor="middle">7. queue the reviewed commit</text><rect x="211" y="357" width="268" height="15" class="lb"/><text x="475" y="369" class="l" text-anchor="end">8. freeze the commit, run the full check</text><path d="M18 384H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="400" class="g hot" text-anchor="start">RED</text><rect x="228" y="414" width="263" height="14" class="lb"/><text x="360" y="425" class="l" text-anchor="middle">9. verdict + log; back to the ping-pong</text><path d="M18 452H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="468" class="g hot" text-anchor="start">GREEN</text><rect x="199" y="482" width="184" height="14" class="lb"/><text x="291" y="493" class="l" text-anchor="middle">10. commit is ready to ship</text><rect x="215" y="516" width="290" height="14" class="lb"/><text x="360" y="527" class="l" text-anchor="middle">11. deploy; reload idle panes one at a time</text><rect x="96" y="550" width="112" height="14" class="lb"/><text x="152" y="561" class="l" text-anchor="middle">12. train landed</text></svg>
</figure>

*A change bounces between its author and an independent reviewer until the reviewer says GO. Only then does the gate freeze the commit and decide.*

- Author and reviewer are different agents with separate context, so a review is a real second read.
- Each round is one message that points at a file: the diff, the delta or the verdict.
- A GO names a commit. A push after it needs a new GO.

<details>
<summary>Text version of this diagram (source: <code>assets/seq-review.mmd</code>)</summary>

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

</details>

Rules of the loop:

- **Two agents, two contexts.** The reviewer did not write the change and does not share the
  author's conversation.
- **One message per round.** A round is a pointer to a file. The first ping carries the diff,
  later pings carry only the delta, each pong carries a verdict.
- **A GO names a commit.** The gate checks exactly that commit. Anything pushed later needs a new
  GO.
- **Red goes back to the author**, with the log, and the ping-pong starts again.

### The human, the voice relay, the master and the comms assistant

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 614" width="720" height="614" style="max-width:100%;height:auto" role="img" aria-label="Human, voice relay, master, comms"><title>Human, voice relay, master, comms</title><desc>The human speaks and presses yes or no. Everything between is relayed word for word downward and filtered upward, so the master is not the bottleneck.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="seq-relay-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="seq-relay-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="seq-relay-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="seq-relay-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="613" class="fr"/><path d="M71 70V596" class="ll"/><path d="M187 70V596" class="ll"/><path d="M302 70V596" class="ll"/><path d="M418 70V596" class="ll"/><path d="M534 70V596" class="ll"/><path d="M649 70V596" class="ll"/><rect x="18" y="18" width="106" height="52" class="b k-human"/><text x="71" y="48" class="t" text-anchor="middle">Human</text><rect x="134" y="18" width="106" height="52" class="b k-core"/><text x="187" y="48" class="t" text-anchor="middle">Voice relay</text><rect x="249" y="18" width="106" height="52" class="b k-core"/><text x="302" y="48" class="t" text-anchor="middle">Master</text><rect x="365" y="18" width="106" height="52" class="b k-core"/><text x="418" y="40" class="t" text-anchor="middle">Comms</text><text x="418" y="56" class="t" text-anchor="middle">assistant</text><rect x="481" y="18" width="106" height="52" class="b k-core"/><text x="534" y="40" class="t" text-anchor="middle">Worker</text><text x="534" y="56" class="t" text-anchor="middle">agent</text><rect x="596" y="18" width="106" height="52" class="b k-store"/><path d="M596 22h106" class="e" style="stroke:#35606a"/><text x="649" y="40" class="t" text-anchor="middle">Inbox</text><text x="649" y="56" class="t" text-anchor="middle">items</text><path d="M71 104H187" class="e" marker-end="url(#seq-relay-m)"/><path d="M187 138H302" class="e" marker-end="url(#seq-relay-m)"/><path d="M302 172H534" class="e" marker-end="url(#seq-relay-m)"/><path d="M534 206H187" class="e" marker-end="url(#seq-relay-m)"/><path d="M534 270H418" class="e" marker-end="url(#seq-relay-m)"/><path d="M418 304H302" class="e da" marker-end="url(#seq-relay-m)"/><path d="M534 338H302" class="e" marker-end="url(#seq-relay-m)"/><path d="M534 406H649" class="e" marker-end="url(#seq-relay-m)"/><path d="M71 440H649" class="e" marker-end="url(#seq-relay-m)"/><path d="M649 474H534" class="e da" marker-end="url(#seq-relay-m)"/><path d="M534 542H187" class="e" marker-end="url(#seq-relay-m)"/><path d="M187 576H71" class="e da" marker-end="url(#seq-relay-m)"/><rect x="66" y="86" width="125" height="14" class="lb"/><text x="129" y="97" class="l" text-anchor="middle">1. speaks an order</text><rect x="106" y="120" width="277" height="14" class="lb"/><text x="244" y="131" class="l" text-anchor="middle">2. verbatim relay, with its message index</text><rect x="303" y="154" width="230" height="14" class="lb"/><text x="418" y="165" class="l" text-anchor="middle">3. brief: a pointer plus the index</text><rect x="248" y="188" width="224" height="14" class="lb"/><text x="360" y="199" class="l" text-anchor="middle">4. fetch the exact words by index</text><rect x="209" y="222" width="419" height="22" class="b"/><text x="418" y="237" class="l" text-anchor="middle">the worker reads the human&#x27;s own words, not a summary of them</text><rect x="351" y="252" width="250" height="14" class="lb"/><text x="476" y="263" class="l" text-anchor="middle">5. status lines: done, no action, FYI</text><rect x="235" y="286" width="250" height="14" class="lb"/><text x="360" y="297" class="l" text-anchor="middle">6. digest: only what needs a decision</text><rect x="253" y="320" width="329" height="14" class="lb"/><text x="418" y="331" class="l" text-anchor="middle">7. direct: decisions, deploys, blockers, security</text><path d="M18 358H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="374" class="g hot" text-anchor="start">A DECISION IS NEEDED</text><rect x="385" y="388" width="316" height="14" class="lb"/><text x="543" y="399" class="l" text-anchor="middle">8. item: what, why, what yes does, what no does</text><rect x="281" y="422" width="158" height="14" class="lb"/><text x="360" y="433" class="l" text-anchor="middle">9. one press: yes or no</text><rect x="486" y="456" width="211" height="14" class="lb"/><text x="591" y="467" class="l" text-anchor="middle">10. answer, as a normal message</text><path d="M18 494H702" class="e" style="stroke:#ff2bd6;stroke-dasharray:2 4"/><text x="20" y="510" class="g hot" text-anchor="start">RESULT</text><rect x="298" y="524" width="125" height="14" class="lb"/><text x="360" y="535" class="l" text-anchor="middle">11. one short line</text><rect x="40" y="558" width="178" height="14" class="lb"/><text x="129" y="569" class="l" text-anchor="middle">12. speaks it and lists it</text></svg>
</figure>

*The human speaks and presses yes or no. Everything between is relayed word for word downward and filtered upward, so the master is not the bottleneck.*

- Downward nothing is paraphrased: an order carries an index, and the worker fetches the original words.
- Upward everything is filtered: routine lines stop at the comms assistant.
- A decision is always a typed item, never terminal text. No answer means nothing happens.

<details>
<summary>Text version of this diagram (source: <code>assets/seq-relay.mmd</code>)</summary>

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

</details>

A large fleet produces far more messages than one master agent can read. The pattern splits the
two directions.

- **Down: verbatim.** What the human says is stored with an index. The master passes on a
  pointer and the index; the worker fetches the original words. Nothing is paraphrased on the way
  down.
- **Up: filtered.** Routine lines (done, no action, for your information) go to a comms
  assistant, which condenses them. Only decisions, deploys, blockers and security matters go to
  the master directly.
- **Decisions: typed items.** When a worker needs the human, it files an item that says what it
  is, why it matters, what yes does and what no does. The human answers it, and the worker then
  does the work itself.

### Hill-climb loop

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 646" width="720" height="646" style="max-width:100%;height:auto" role="img" aria-label="Hill-climb loop"><title>Hill-climb loop</title><desc>A change counts only after a fresh agent, who sees the diff and the logs but not the optimizer&#x27;s reasoning, fails to prove it was gamed.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="seq-hillclimb-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="seq-hillclimb-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="seq-hillclimb-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="seq-hillclimb-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="645" class="fr"/><path d="M71 102V628" class="ll"/><path d="M187 102V628" class="ll"/><path d="M302 102V628" class="ll"/><path d="M418 102V628" class="ll"/><path d="M534 102V628" class="ll"/><path d="M649 102V628" class="ll"/><rect x="18" y="18" width="106" height="84" class="b k-human"/><text x="71" y="64" class="t" text-anchor="middle">Owner</text><rect x="134" y="18" width="106" height="84" class="b k-core"/><text x="187" y="48" class="t" text-anchor="middle">Sub-manager</text><text x="187" y="64" class="t" text-anchor="middle">runs the</text><text x="187" y="80" class="t" text-anchor="middle">loop</text><rect x="249" y="18" width="106" height="84" class="b k-core"/><text x="302" y="64" class="t" text-anchor="middle">Optimizer</text><rect x="365" y="18" width="106" height="84" class="b k-store"/><path d="M365 22h106" class="e" style="stroke:#35606a"/><text x="418" y="40" class="t" text-anchor="middle">Bench</text><text x="418" y="56" class="t" text-anchor="middle">worker</text><text x="418" y="72" class="t" text-anchor="middle">frozen</text><text x="418" y="88" class="t" text-anchor="middle">bench</text><rect x="481" y="18" width="106" height="84" class="b k-ext"/><text x="534" y="40" class="t" text-anchor="middle">Fresh</text><text x="534" y="56" class="t" text-anchor="middle">detector</text><text x="534" y="72" class="t" text-anchor="middle">no shared</text><text x="534" y="88" class="t" text-anchor="middle">context</text><rect x="596" y="18" width="106" height="84" class="b k-store"/><path d="M596 22h106" class="e" style="stroke:#35606a"/><text x="649" y="56" class="t" text-anchor="middle">Ledger</text><text x="649" y="72" class="t" text-anchor="middle">scoreboard</text><path d="M71 136H187" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M187 170H649" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M187 204H302" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M302 238H187" class="e da" marker-end="url(#seq-hillclimb-m)"/><path d="M187 272H418" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M187 306H534" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M534 340H187" class="e da" marker-end="url(#seq-hillclimb-m)"/><path d="M418 374H187" class="e da" marker-end="url(#seq-hillclimb-m)"/><path d="M187 408H649" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M187 442H418" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M418 476H187" class="e da" marker-end="url(#seq-hillclimb-m)"/><path d="M187 510H71" class="e" marker-end="url(#seq-hillclimb-m)"/><path d="M71 544H187" class="e da" marker-end="url(#seq-hillclimb-m)"/><path d="M187 608H302" class="e" marker-end="url(#seq-hillclimb-m)"/><rect x="33" y="118" width="191" height="14" class="lb"/><text x="129" y="129" class="l" text-anchor="middle">1. schedule, budget, rulings</text><rect x="263" y="152" width="310" height="14" class="lb"/><text x="418" y="163" class="l" text-anchor="middle">2. baseline row; the bench is frozen from here</text><rect x="152" y="186" width="184" height="14" class="lb"/><text x="244" y="197" class="l" text-anchor="middle">3. brief + ledger + charter</text><rect x="132" y="220" width="224" height="14" class="lb"/><text x="244" y="231" class="l" text-anchor="middle">4. lettered changes, handoff file</text><rect x="118" y="254" width="369" height="14" class="lb"/><text x="302" y="265" class="l" text-anchor="middle">5. screen run: one seed, base and candidate interleaved</text><rect x="162" y="288" width="395" height="14" class="lb"/><text x="360" y="299" class="l" text-anchor="middle">6. diff ranges + logs only, never the optimizer&#x27;s reasoning</text><rect x="156" y="322" width="409" height="14" class="lb"/><text x="360" y="333" class="l" text-anchor="middle">7. one verdict per change: pass, keep with disclosure, revert</text><rect x="236" y="356" width="131" height="14" class="lb"/><text x="302" y="367" class="l" text-anchor="middle">8. screen scorecard</text><rect x="237" y="390" width="362" height="14" class="lb"/><text x="418" y="401" class="l" text-anchor="middle">9. write the adoption rule before the confirmation run</text><rect x="233" y="424" width="138" height="14" class="lb"/><text x="302" y="435" class="l" text-anchor="middle">10. confirmation run</text><rect x="233" y="458" width="138" height="14" class="lb"/><text x="302" y="469" class="l" text-anchor="middle">11. pooled scorecard</text><rect x="19" y="492" width="369" height="14" class="lb"/><text x="204" y="503" class="l" text-anchor="middle">12. summary: gate result, detector verdict, disclosures</text><rect x="93" y="526" width="72" height="14" class="lb"/><text x="129" y="537" class="l" text-anchor="middle">13. ruling</text><rect x="255" y="560" width="326" height="22" class="b"/><text x="418" y="575" class="l" text-anchor="middle">optimizer and detector never talk to each other</text><rect x="66" y="590" width="356" height="14" class="lb"/><text x="244" y="601" class="l" text-anchor="middle">14. next target, or undo with the detector&#x27;s evidence</text></svg>
</figure>

*A change counts only after a fresh agent, who sees the diff and the logs but not the optimizer's reasoning, fails to prove it was gamed.*

- The bench is frozen before optimizing starts; a bench edit during the climb is itself a finding.
- The adoption rule is written down before the confirmation run, so the result cannot bend it.
- The detector gets diffs and logs only, so it cannot inherit the optimizer's blind spots.

<details>
<summary>Text version of this diagram (source: <code>assets/seq-hillclimb.mmd</code>)</summary>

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

</details>

Optimizing against a benchmark invites accidental cheating: a cache that only helps the fixture,
a skipped case, a cost moved into a process nobody measures. The loop therefore separates three
roles.

| Role | Does | Must not |
|---|---|---|
| Owner | sets schedule and budget, rules on the summary | run the loop |
| Sub-manager | runs the loop, keeps the ledger, writes the adoption rule first | change the rule after a run |
| Optimizer | proposes lettered changes | judge its own result, talk to the detector |
| Bench worker | runs base and candidate interleaved on a frozen bench | change the bench during a climb |
| Fresh detector | gives one verdict per change from diffs and logs | see the optimizer's reasoning |

A verdict is one of three: pass, keep with disclosure, or revert.
