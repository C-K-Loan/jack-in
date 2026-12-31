---
title: The central DB
description: "The central database that gives every host one registry for orgs and shared state, and the cct db and cct org commands that use it."
---

# One registry for every host (`cct db`, `cct org`)

Without it, every host keeps its own copy of shared state: `~/.cct/orgs.json` on each machine,
edited by hand, by the dash, and by `cct register --org`, with no copy authoritative. The central
DB makes ONE host the source of truth and every other host a reader of a local copy. It is dark by
default: with `CCT_DB` unset nothing here runs and the file store behaves byte-for-byte as before.

The org registry was the first store. DESIGN-DB.md in the repo is the contract; this page is
the operator's view.

## The shape

- **One primary.** A SQLite file on the always-on host (`~/.cct/db/primary.sqlite`, WAL,
  `synchronous=FULL`, 0600 in a 0700 dir). Only verbs write it, only on that host, only through
  `cct db apply`. Never edit a store by hand.
- **Every write is an op.** A JSON line (`op_id`, store, op, args, writer, host) shipped over plain
  ssh to the primary. The primary answers one line per op (`applied`, `noop`, `refused` with the fix
  named, or `found` for an op it already holds) plus a trailer. An op_id is applied once, forever.
- **Every other host reads a replica.** `cct db pull` fetches a snapshot (sha-verified,
  integrity-checked, refused if its sequence number goes backwards), installs it by atomic replace,
  and reads never touch the network again. A write refreshes the replica in the same hop while the
  primary is small, so `cct org ls` right after `cct org add-fleet` shows the change.
- **A journal between you and the hop.** Each write is recorded under `~/.cct/dbq/` before it
  leaves the host, marked `sent` before the hop and closed after. A process killed anywhere in
  between loses nothing and doubles nothing: the next drain re-sends and the primary answers `found`.

## Switching a host on

In the profile (`~/.cct/config`):

```
CCT_DB=on
CCT_DB_PRIMARY=primary-host  # the ssh alias of the primary; `local` ON the primary itself
```

On the primary host, once: `cct db init`, then the Litestream unit (below). On every other host the
first read pulls a replica by itself (the one read that may wait, 3 s), or run `cct db pull`.

`cct db status` on any host says its role, the replica's age and sequence, how many ops are queued
or were refused, and any HARD finding (rc 3): a `primary.sqlite` on a host that is not the primary,
or a Litestream replica that fell more than two minutes behind the primary (an idle DB with an old replica is fine), a stopped unit, or a recent `level=ERROR` in its journal.

## Writing

`cct org add <org> [--mission m]`, `rm`, `set-mission`, `add-fleet <org> <fleet>`,
`move-fleet <fleet> <org>`, `remove-fleet <fleet>`, `prefix add|rm <org> <prefix>`,
`hide|unhide fleet|agent-prefix <pattern>`. Every one waits for the primary's answer (rc 0 done,
rc 1 refused with the fix, rc 3 primary unreachable: nothing applied) unless you pass `--queue`,
which journals the op and returns at once; a detached drainer ships it, and the monitor sweep retries
until the primary is back.

With the central DB on, a fleet joins only an org that exists: `cct org add-fleet Nope my-fleet` is refused naming
`cct org add 'Nope'` (with the DB off, the default, the org is created); `--create-org` creates it in the same batch. Creating orgs
implicitly is how two spellings of one name come to exist. `cct register --org X` follows the same rule
and writes the membership BEFORE the roster row, so a refusal leaves nothing behind.

`cct org import <file> [--overlay <dash-assign.json>] [--dry-run] [--replace]` turns a v1
`orgs.json` into the ops that take the primary from what it holds to what the file says (a merge
by default; `--replace` removes what the file omits). The dry run prints every op and warns about
near-duplicate fleet names. `cct org export [--out f]` writes the current registry as the same v1
document.

## The mirror and the dash

With the DB on, `~/.cct/orgs.json` is a MIRROR: every pull and every write re-export it, so the
dash and anything else that reads the file keep working unchanged (one extra key, `_what`, says so).
A file edited by hand is never overwritten: the export goes to `orgs.json.db-export`, `cct db
status` says MIRROR DIVERGED, and `cct org import ~/.cct/orgs.json` adopts the edit or
`cct db pull --force-mirror` discards it.

## Reading

`cct org ls [--json]`, `cct org show <org> [--json]`, `cct org export` read the local replica (or
the primary, on the primary host). A replica older than `CCT_DB_TTL` (300 s) prints a stale note on
stderr naming `cct db pull`; the monitor sweep refreshes it on its own.

## Recovery

- **The primary host is down.** Reads keep working from the replicas. Through-writes return rc 3;
  `--queue` writes wait in the journal and ship when it is back.
- **The primary's disk is lost.** `cct db restore --from-litestream [--timestamp T]` on the primary
  host restores from the Litestream replica (point in time), or
  `cct db restore --from-replica <file>` installs the newest host replica as the primary.
- **The primary was restored from an OLDER copy.** Every host's pull refuses: "seq went BACKWARDS".
  Either restore the primary from the newest replica, or `cct db pull --accept-rewind` to take the
  older state knowingly. Queued ops whose op_ids the restored primary lacks re-apply on drain.

Litestream runs as a user unit on the primary: copy `etc/litestream/cct-litestream.yml.example` to
`~/.config/cct/litestream.yml` and `etc/systemd/cct-litestream.service` to
`~/.config/systemd/user/`, then `systemctl --user enable --now cct-litestream.service`. Point
`CCT_DB_LITESTREAM_DIR` at the replica path so `cct db status` can age it.

Every verb that replaces or rewrites `primary.sqlite` (`restore`, `init --wipe`, `compact --apply`)
stops the unit first, restarts it after, and waits up to 20 s for a fresh file in the replica dir
(it warns when none appears). A script that rewrites the file itself runs under
`cct db paused -- <command> [args]`: the same stop, run, restart and confirm, and the command's own
exit code comes back. A file that shrinks under a running Litestream kills the replica. A replica more than 120 s stale is a HARD finding of `cct db status`;
it also lands in `cct errors` and goes once per incident to `CCT_ALERT_TARGET` (from `cct db status`
and every monitor sweep), with one line when it is fresh again.

## Knobs

See [Config](/config): `CCT_DB`, `CCT_DB_PRIMARY`, `CCT_DB_DIR`, `CCT_DB_QUEUE_DIR`, `CCT_DB_TTL`,
`CCT_DB_DEADLINE`, `CCT_DB_LITESTREAM_DIR`.


## Fleet reports (schema 3)

Fleet reports centralize the manager cards the dashboard reads. After upgrading
readers and migrating the primary, opt in per host with `CCT_DB_STORES=orgs,fleet_reports`.
Preview retained files using `cct fleet-report import [<directory>|<file>] --dry-run`; the default
is also preview. `--apply` imports the complete validated batch atomically. Unknown top-level
keys are carried verbatim and listed as NOTEs; unknown row keys and malformed known fields refuse.

`set` merges against the current primary card and appends history on every set. `show` reads
this host's replica. The dashboard reads that same replica and derives transitions from history;
pulls export the existing report files as guarded mirrors for other readers. A hand edit produces
`.db-export`, a bus event and a status warning. Adopt it with `fleet-report import <file> --apply`
or discard it with `db pull --force-mirror`.

Remove `fleet_reports` from the list to restore file mode while leaving the org pilot enabled.
Import file-mode edits before re-enabling. The operator owns the live cutover; see `DESIGN-DB.md`.

Script-generated cards can publish a single staging `<fleet>.json` with
`cct fleet-report import <file> --apply`; an unchanged re-import is a noop. Full imports and
merge-mode `set` retain top-level extensions (for example `done_today` or `measured`), including
through mirrors and JSON show. A successful import refreshes the writing host's mirror even
when the snapshot needs a separate pull. `set --fresh` deliberately drops those extensions.
