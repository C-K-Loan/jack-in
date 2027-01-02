---
title: "Reliability"
description: "What happens when something breaks, and how a change reaches production."
sidebar:
  order: 7
---

## Fault tolerance and recovery

*Every recovery is bounded, journaled and honest: when cct cannot prove an outcome it says unconfirmed instead of retrying blind.*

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

- The design rule: two holders for anything that must not die, one writer for anything that must not fork.
- Recovery never invents state. It resumes a recorded conversation id from its transcript.
- Small state machines behind these rows are model-checked: send record, outbox, replica, pane state, reaper.

### The four rules

**Two holders for what must not die.** The agent's terminal is held by two processes. The
central database has a full replica on every host, and a streamed backup if you install Litestream.

**One writer for what must not fork.** One process writes into a terminal. One verb writes the
database. One drainer per host empties a queue.

**Journal before acting.** A send, a database write and a mapping change are each on disk before
the action starts, so an interrupted action can be completed or reported.

**Bounded and honest.** Every retry has a limit and a backoff. When the limit is reached the
system stops, says so and leaves the evidence. When an outcome cannot be proven it is reported
as unconfirmed.

### Recovery after a reboot

After a reboot no agent process exists, but every conversation is on disk and every name still
maps to its conversation id. Nothing restarts blindly: a host that was down is treated
differently from a terminal server that crashed, because restarting dozens of agents at once is
itself a fault. `cct recover` lists what was running and resumes each agent on its own
conversation, a few at a time.

Guards make sure a conversation never gets two writers: a lock per name while starting, a check
for a surviving engine before a resume, and a refusal when two names point at one conversation.

### What is checked by model

The small state machines that carry these guarantees are checked with bounded models as part of
the deep test lane.

| Model | Property |
|---|---|
| send record | every send ends with an exit code and never moves backwards |
| local outbox | at most once, and no message overtakes an earlier one |
| net outbox | at most once and first in, first out per target |
| database replica | a replica never claims more than it has and never moves backwards |
| database queue | writer order is kept; a write reported as failed was not applied |
| pane state | never guess ready; never miss a turn |
| identity | a live session always matches an active mapping |
| reaper | an answer to keep an agent is always honoured |
| lock order | no cycle between locks |

## Gate and deploy

<figure class="arch-dia not-content" style="margin:1.5rem 0">
<svg xmlns="http://www.w3.org/2000/svg" class="ad" viewBox="0 0 720 247" width="720" height="247" style="max-width:100%;height:auto" role="img" aria-label="Gate and deploy"><title>Gate and deploy</title><desc>A change reaches production only as a frozen commit that passed the full check. The engine and the apps that read its contracts ship together.</desc><style>.ad text{font-family:var(--brand-font-body,'JetBrains Mono',Consolas,Menlo,monospace)}.ad .t{font-size:13px;font-weight:600;fill:var(--sl-color-white,#fff)}.ad .s{font-size:11.5px;fill:var(--sl-color-text,#cfe3e8)}.ad .l{font-size:11px;fill:var(--sl-color-gray-3,#a3bcc2)}.ad .d{font-size:11px;fill:var(--sl-color-gray-4,#6f8f96)}.ad .g{font-size:10.5px;font-weight:600;letter-spacing:.12em;fill:var(--sl-color-text-accent,#00e5f0)}.ad .hot{fill:#ff7ee8}.ad .acc{fill:var(--sl-color-text-accent,#00e5f0)}.ad .warn{fill:#ffb454}.ad .fr{fill:var(--brand-panel,#080c16);stroke:#00e5f04d}.ad .lb{fill:var(--brand-panel,#080c16)}.ad .b{fill:var(--sl-color-gray-6,#0b111d);stroke:#35606a;stroke-width:1}.ad .k-core{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-accent,#00a9b3)}.ad .k-key{fill:var(--sl-color-accent-low,#072a30);stroke:var(--sl-color-text-accent,#00e5f0);stroke-width:1.6}.ad .k-human{fill:#1d0a1b;stroke:#ff2bd6}.ad .k-risk{fill:#1f0a12;stroke:#ff5c7a}.ad .k-note{fill:none;stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 3}.ad .e{fill:none;stroke:var(--sl-color-gray-4,#6f8f96);stroke-width:1.2}.ad .e.red{stroke:#ff5c7a}.ad .e.da{stroke-dasharray:5 4}.ad .ll{stroke:var(--sl-color-hairline-light,#1c4a52);stroke-dasharray:3 4}.ad .grp{fill:none;stroke:#35606a;stroke-dasharray:4 4}.ad .m{fill:var(--sl-color-gray-4,#6f8f96)}.ad .m.red{fill:#ff5c7a}</style><defs><marker id="gate-m" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m"/></marker><marker id="gate-ms" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m"/></marker><marker id="gate-mr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" class="m red"/></marker><marker id="gate-mrs" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M10 0L0 5L10 10z" class="m red"/></marker></defs><rect x="0.5" y="0.5" width="719" height="246" class="fr"/><rect x="18" y="18" width="97" height="96" class="b k-core"/><text x="67" y="48" class="t" text-anchor="middle">Dev unit</text><text x="67" y="64" class="s" text-anchor="middle">own</text><text x="67" y="78" class="s" text-anchor="middle">worktree,</text><text x="67" y="94" class="s" text-anchor="middle">one branch</text><rect x="135" y="18" width="97" height="96" class="b k-core"/><text x="184" y="40" class="t" text-anchor="middle">Pre-push</text><text x="184" y="56" class="s" text-anchor="middle">lint, types,</text><text x="184" y="71" class="s" text-anchor="middle">privacy;</text><text x="184" y="86" class="s" text-anchor="middle">stamps the</text><text x="184" y="101" class="s" text-anchor="middle">commit</text><rect x="253" y="18" width="97" height="96" class="b k-human"/><text x="301" y="40" class="t" text-anchor="middle">Review</text><text x="301" y="56" class="s" text-anchor="middle">independent</text><text x="301" y="71" class="s" text-anchor="middle">reader,</text><text x="301" y="86" class="s" text-anchor="middle">coverage,</text><text x="301" y="101" class="s" text-anchor="middle">mutation</text><rect x="370" y="18" width="97" height="96" class="b k-key"/><text x="419" y="48" class="t" text-anchor="middle">Gate</text><text x="419" y="64" class="s" text-anchor="middle">frozen</text><text x="419" y="78" class="s" text-anchor="middle">commit, full</text><text x="419" y="94" class="s" text-anchor="middle">check</text><rect x="487" y="18" width="97" height="96" class="b k-core"/><text x="536" y="48" class="t" text-anchor="middle">Deploy</text><text x="536" y="64" class="s" text-anchor="middle">fast-forward</text><text x="536" y="78" class="s" text-anchor="middle">prod, bundle</text><text x="536" y="94" class="s" text-anchor="middle">to hosts</text><rect x="605" y="18" width="97" height="96" class="b k-core"/><text x="653" y="48" class="t" text-anchor="middle">Rollout</text><text x="653" y="64" class="s" text-anchor="middle">reload idle</text><text x="653" y="78" class="s" text-anchor="middle">panes one at</text><text x="653" y="94" class="s" text-anchor="middle">a time</text><path d="M115 66 L135 66" class="e" marker-end="url(#gate-m)"/><path d="M233 66 L253 66" class="e" marker-end="url(#gate-m)"/><path d="M350 66 L370 66" class="e" marker-end="url(#gate-m)"/><path d="M467 66 L487 66" class="e" marker-end="url(#gate-m)"/><path d="M585 66 L605 66" class="e" marker-end="url(#gate-m)"/><rect x="18" y="162" width="449" height="36" class="b k-risk"/><text x="243" y="184" class="t" text-anchor="middle">red verdict: back to the owner, with the log</text><path d="M419 114 L419 162" class="e red da" marker-end="url(#gate-mr)"/><path d="M67 162 L67 114" class="e red da" marker-end="url(#gate-mr)"/><path d="M653 114 L653 180 L467 180" class="e red da" marker-end="url(#gate-mr)"/><text x="18" y="225" class="d" text-anchor="start">The gated commit is what ships. Anything pushed later is the next train.</text><rect x="484" y="161" width="153" height="14" class="lb"/><text x="560" y="173" class="l" text-anchor="middle">first failure stops it</text></svg>
</figure>

*A change reaches production only as a frozen commit that passed the full check. The engine and the apps that read its contracts ship together.*

- The merge queue refuses a head without a pre-push stamp.
- Rollout touches idle agents only and stops at the first failure.
- Publishing is a human-only step; no agent can run it.

| Lane | What runs |
|---|---|
| The gate | lint and format, strict types, 100% branch coverage, contract tests, reproducible build, privacy scan |
| Deep lane (nightly) | formal models, property tests, all mutations, the suite 20 times, dashboard end to end |
| Public release | export one clean commit, private-word scan, tests in a sandbox, install + selfcheck + uninstall in a container, then a human publishes |

<details>
<summary>Text version of this diagram (source: <code>assets/gate.mmd</code>)</summary>

Relations:
- Dev unit -> Pre-push
- Pre-push -> Review
- Review -> Gate
- Gate -> Deploy
- Deploy -> Rollout
- Gate -> red verdict: back to the owner, with the log
- red verdict: back to the owner, with the log -> Dev unit
- Rollout -> red verdict: back to the owner, with the log: first failure stops it

</details>

### The path of a change

1. **Dev unit.** One change, one branch, its own working tree.
2. **Pre-push.** Lint, types, source scans, the touched tests and the privacy check. Passing
   stamps the commit; the merge queue refuses a commit without a stamp.
3. **Independent review.** A second reader, plus a lane that adds coverage, mutation testing and
   a flake check.
4. **Gate.** The full check on a frozen commit. The gated commit is exactly what ships.
5. **Deploy.** The production branch is fast-forwarded and bundled to the other hosts.
6. **Rollout.** Idle agent panes are reloaded one at a time. The first failure stops the rollout.

The engine and the apps that read its contracts ship together. A red app contract test does not
make the engine wrong, but it holds the release.

### Public release

A public build is produced from one clean exported commit. It is scanned for private words,
tested inside a sandbox, then installed, self-checked and uninstalled in a fresh container, with
a check that nothing is left behind. The final publish step is run by a human.
