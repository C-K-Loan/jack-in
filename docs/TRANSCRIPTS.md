# Transcript backups

Bodies remain files. The opt-in `transcripts` store holds only pointers and checksums.
On the primary, upgrade cct, run `cct db migrate`, then add `transcripts` to `CCT_DB_STORES`.
Enable `CCT_DB=on`, configure `CCT_DB_PRIMARY` and enable the store on each source host too.
Removing the store from the allowlist stops application reads/writes and queue draining.

```
cct transcripts backup --dry-run
cct transcripts backup
cct transcripts backup --host host-a
cct db pull
cct transcripts find agent-name
cct transcripts find 00000000-0000-0000-0000-000000000001
cct transcripts restore 00000000-0000-0000-0000-000000000001 --to /tmp/recovered.jsonl --dry-run
cct transcripts restore prompt-history --host host-a --path /home/user/prompt-history.jsonl --to /tmp/h.jsonl
```

There is no default destination: set `CCT_TRANSCRIPTS_DEST` (SSH alias plus absolute directory, or
an absolute local directory); unset, `cct transcripts backup` refuses. Files land under `<destination>/<source-host>/<engine>/…`. Both ends need the updated cct; SSH uses the normal CCT_SSH
configuration. The destination worker needs the transcripts store enabled. Run the command
on each source host or delegate with `--host`; the source host is the only writer of its keys.

Claude account trees, Codex `sessions` and `archived_sessions`
are scanned, including subagents and `.jsonl.zst` files. Compressed files are backed up as-is;
a restored `.zst` file still needs decompression. Discovery and dry-run read names/stat only.
Codex can materialize compressed rollouts for append, move archived rollouts and atomically
replace a rollout during migration; matching UUID or growing
size alone therefore cannot prove append-only behavior. See the upstream
[compression code](https://github.com/openai/codex/blob/main/codex-rs/rollout/src/compression.rs)
and [rollout migration code](https://github.com/openai/codex/blob/main/codex-rs/thread-store/src/local/rollout_migration.rs).

opencode's `tool-output` folders (cells, per-agent data dirs and the host's shared one) are
copied on every run: opencode deletes files there after 7 days, and the full text of a large tool
result exists nowhere else. The files do not say which session wrote them, so the host's shared
folder is left out whole while any backup-off agent is mapped outside a cell on that host. Once
none is, only files written after that point are copied (`tool-output-skipped.json` in
CCT_DB_QUEUE_DIR). An agent's own folder follows the same rule, also for an earlier, archived
agent of that name; a data dir that is a link is not copied.
Every backup run then prints one warning line, and `cct doctor` shows the same line.

No link is followed below a transcript root: a boxed agent writes its own `/state`, and a link
there could name any host file. Links are named on stderr and counted in the summary (rc stays
0). A host root itself (`~/.claude/projects`, `~/.codex/sessions`) may be a link to another disk;
a single transcript that is a link is not backed up through it.

A checkpoint under CCT_DB_QUEUE_DIR/transcript-state records the active generation and the
last queued index record. Actual destination length/hash makes interrupted transfers resumable;
only the missing tail crosses SSH. Changed prefixes start a new generation; previous generations
remain. Size/mtime-identical committed files use a stat-only fast path. Changed files require
prefix reads on both hosts; CPU/IO priorities are lowered, not a byte-rate cap. One SSH connection
serves the scan. No source or backup file is deleted, including moved/vanished sources. Those
index records become `missing` and retain their committed backup. A failed/incomplete copy is
never advertised as synced. DB writes queue durably; `find` sees them after draining/pulling.

A sqlite database is not append-only, so a changed `opencode.db` usually starts a new generation
and uploads it whole. Every generation is kept: a run never deletes chat archives, and there is no
retention limit. Content that is byte-identical to a generation already there is stored once (by
content hash) and the index points to it. A run that dies while sending a database keeps that
snapshot and finishes it next time, so a large database does complete. Plan destination space for
the growth.

When the copies of one session UUID differ, restore reads them and takes the one that holds the
most of the conversation: a copy that is the beginning of another is out, the rest go by their
last entry's time (by file time when there is none). It lists every copy and says which it took
and why; `--host`/`--path` take another. It verifies exactly the committed prefix,
so a later unfinished append cannot leak into a restore. An id that is not a UUID (`prompt-history`, `opencode.db@<user>`) can
name different files; restore then lists them and wants `--host`/`--path`. Existing targets,
including dangling symlinks, refuse. A failed restore may leave a partial target for inspection; choose a new target
when retrying. Old backup generations remain on disk even after the current index pointer changes.
The durable dbq/DB ops audit also retains earlier committed pointer records.

## What is not backed up

- opencode run directly on the host (`opencode.db` under the opencode dir), vibe, and engines
  without a store. Only contained (org) opencode is covered.
- Claude's side files next to a transcript (`<uuid>/tool-results/*`, `subagents/*.meta.json`):
  only `*.jsonl` and `*.jsonl.zst` are copied, so a restored transcript may point at tool output
  that is gone.
- Fleets with backup off.
- A tree that cannot be read is reported (rc 1) and left as it was. But a root that is absent
  altogether (an unmounted account home, a contained folder whose parent is unreadable) looks
  like deleted files: they are indexed `missing` until the next run sees them. Nothing is deleted.

## Private and backup-off fleets

A file is judged by everyone with a claim to its conversation: every agent that names the session
(rolled files included), the fleets its index row was tagged with, and what this host has seen as a
private fleet's before. Only a session nobody names is judged by its place: the agent folder it is
in (or the nearest one above it), the cwd in a codex rollout's header, or the cell home. While a
fleet is backup-off, a file it has any claim to is skipped, and so is a codex rollout whose folder
cannot be read. The summary line counts them.

Privacy follows the conversation, not the agent's fleet of today. `~/.cct/transcripts-private.jsonl`
holds the session ids, folders and cell homes that were a private fleet's (never any text); each
backup run and each change of a private agent's fleet or folder adds to it. An org-wide home a
private agent has lived in is therefore not backed up as a whole again (its opencode files cannot
be split); sessions other agents name in it are. Not covered: a child session started outside every
agent folder, which no mapping can place.

The index `owner` names the agents and then the fleets, as the source host knew them: `fleet:<id>`,
`fleet:` alone = nobody's, `fleet:?` = also some fleet it could not tell. The id is the fleet's name,
and `<name>@<time>` for a later fleet of a name that was given up (`cct rename-fleet`, or removed
from its org). A renamed fleet keeps its ids. A file keeps every tag an earlier version had.

A row from before the tags proves nothing, whatever agent it names: while any fleet is private,
agents do not see it (the human does) and purge lists it. So `find` and `restore` hide old rows of
ordinary fleets from agents too. A new version of such a file says `fleet:?` and stays hidden.

`cct transcripts backfill-tags [--apply]` (on EVERY source host, after the deploy; a dry run without
`--apply`) gives this host's old rows of ordinary fleets their tag, so agents find them again. It
needs proof from this host's identity journal: every agent that ever held the session has its whole
life in the journal, from a fresh spawn on, began the session itself, never moved to another host or
came back from the archive, was always in a fleet that is in an org today, and never in one that was
ever private or whose name was given up. All other rows (also branches, sessions taken over with
`--id`, files a conversation rolled into, children known by their folder only and opencode files of
a whole cell home) stay hidden; it prints how many and
why. It changes only the owner value, as a normal index write, so the op history keeps the old one;
it pauses Litestream on the primary, writes each change to `~/.cct/transcripts-backfill.jsonl` and
does nothing the second time. It makes nothing deletable: its tags also say "no known fleet", so a
purge lists such a row and leaves it.

Two fleets of one name are told apart by `cct rename-fleet` or `remove-fleet`. A fleet emptied agent
by agent and filled again is the same fleet to cct: made private later, its old tagged copies become
purgeable.

**`cct transcripts purge ... --apply` is switched off: nothing is purged or deleted.** It refuses for
everyone. The dry run (without `--apply`) still lists what belongs to a private fleet.

What the code behind `--apply` did: it worked for a private fleet only, run by the
human. It lists, and with `--apply` removed, the copies whose tag is that fleet's id and that
nobody else has a claim to, on every host the index names (over the same ssh worker the backup
uses, which needs this version of cct there too). A row or checkpoint goes only when its copies are
proven gone. What stays is printed as `left:` with the reason, and `--apply` exits 3: an untagged
row, a conversation two fleets claim (two private ones too), a copy in the fleet's cell home that no
tagged row names, a host that did not answer, rows when this host is not the primary, and the
checkpoints of other source hosts. Run it on the primary and on each source host.

Not seen: a name given up by editing orgs.json by hand, and one reused before these ids existed.

`find` and `restore` refuse a private fleet's conversation (rc 10) to everyone but the human; both
answers are in `isolation-audit.jsonl`.

The service and timer examples in `etc/systemd/` run at low priority about every 15 minutes.
Adjust ExecStart to the installed cct path. Install and enable them explicitly after rollout;
this change installs nothing and changes no live configuration.
