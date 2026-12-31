---
title: Resume & identity
description: "How kill and restart keep the same conversation, and how the identity chain follows a rolled transcript and a rename."
---

# Lossless resume and the identity chain

## Resume the same conversation

When you `cct kill <name>`, cct terminates the tmux host but **keeps the mapping**, including the
conversation uuid. A later `cct <name>` (or `cct restart <name>`) resumes that exact conversation
under the same name, in the same working directory. Nothing is lost.

- **claude** resumes with `--resume <uuid>`: full continuity.
- **codex** resumes by the conversation id cct captured, and refuses without one (`--last` takes
  codex's newest conversation instead, which can cross sessions).
- **opencode** resumes by session id; when it cannot, it starts **fresh in the same directory**
  and says so: a warning in `cct who` and a record on the message log.
- Other engines differ: see [Engines](/engines).

cct refuses to *guess* a uuid: a mapping with no recorded uuid will not be auto-resumed (that would
risk forking a stranger's conversation). Open it once so the uuid is captured, then resume.

## When a conversation moves files

A long conversation does not stay in one transcript. Claude Code rolls it into a **new** file and
marks the old one's last row `continued-in`, so the uuid cct recorded can name the file the
conversation *started* in rather than the one it *is* in, and this happens while the session is
live. cct therefore follows that chain on **every** lookup instead of trusting the stored id: a
resume, restart, fork or adopt always lands on the file the conversation is in now, and says so
(`followed 1 continued-in hop to <uuid>`).

Two consequences worth knowing:

- **A rolled conversation that is live elsewhere is REFUSED, not opened.** Opening it would make a
  second writer on a file another session is still writing. cct names the safe route instead:
  `cct branch --from <owner> <topic> --no-brief`.
- **The corrected pointer is only written back when the name is dormant.** While a tmux host holds
  it, publishing the hot id is what invites that second writer. Correctness never depends on the
  stored value, since the chain is re-walked each time.

`cct peek <name>` prints the lineage for a session that has rolled:
`context lineage: b0000001 → b0000002 (current)`, and `cct ls --json` carries it as an additive
`chain` list, oldest first, last entry current.

Two fields, and the difference matters if you consume them:

- **`chain`** is DERIVED on every read. It is the full set of files the conversation has lived
  in, and it appears even for a session that rolled while it was running, which is the common
  case, since the pointer is not written back while a host holds the name.
- **`history`** is the PERSISTED log: `{uuid, rolled_at, size_hint}` per hop, oldest first, each
  entry describing the file rolled *out of*, written only when the corrected pointer is. A
  session whose roll has not settled yet has a `chain` but no `history`.

Neither key appears for a session that has never rolled, and the envelope stays `schema: 1`.

## The four-surface identity chain

One agent's identity is the same string across four surfaces:

- the **tmux session** name,
- the in-**TUI title** (Claude custom-title),
- the **mapping** filename on disk,
- the **registry** entry (fleet dashboard).

cct keeps them reconciled. A bare in-TUI `/rename` is healed back into the mapping after two stable
passes; a collision is skipped with a warning rather than clobbering. `cct doctor` does not audit
this: it runs host checks only (see [doctor](/doctor)).

## Rename

```
cct rename <old> <new>          rename a session everywhere at once
cct rename-fleet <old> <new>    rename a whole fleet's tag
```

`cct rename-fleet` takes the fleet's box, runner, limits, egress, sandbox, private and backup settings
along, before any member is renamed. It is refused, with nothing changed, when they cannot follow: the
new name has other settings of its own, it would be in another org, the fleet's own box is already
set up on this host (its Linux user and folders carry the old name), or a box of an earlier fleet with
the new name is. `--dry-run` shows both. The old name stays in the org while an agent still carries it.

On conflict the **mapping is authoritative** for a uuid; the registry self-heals from it, and a
registry-only uuid is never auto-resumed.

`cct rename` **verifies** the in-TUI half. After typing `/rename` into the pane it polls the
transcript for a matching custom-title record (up to `CCT_RENAME_VERIFY_TIMEOUT`, default 10s),
retries once onto a pane it re-checks as idle, and then **exits 3** rather than reporting a success
it cannot prove. A busy pane defers the title to the rename-when-ready titler as before.

The rename is also recorded: the mapping keeps a `former_name`, and the drift healer uses it to tell
the two directions apart. A title drifting toward a session's *former* name means the **title** is
stale (a swallowed `/rename`, or a respawn restoring an old title), so the healer re-issues
`/rename` and keeps the mapping; any other title is a genuine bare rename and still moves the
mapping. Only the immediately previous name is protected: to make an old name real again, rename
back to it with `cct rename`.

A renamed session stays reachable: `cct send <new-name>` delivers straight away, and anything
attached to the session by identity rather than by name (its heartbeat, its pending brief) follows
the rename rather than addressing the name it started under.

## Abandoned names are not free names

A name a session was renamed away from will not be silently reused. `cct <former-name>` refuses
(exit 2) and points at the session holding the history, and a name that is the in-TUI title of a
**live** session refuses too (exit 3) rather than resuming: `--resume` on a running conversation
forks it. `cct <name> --new` overrides both when you really do want a new, empty session there.
