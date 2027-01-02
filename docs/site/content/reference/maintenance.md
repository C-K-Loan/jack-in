---
title: "CLI reference: maintenance, backup and database"
description: "Usage for sweep, migrate-ids, migrate-cwds, repoint, journal, backup, db, transcripts and bus, the commands that keep a cct store healthy."
---

Maintenance verbs repair and back up cct's own records; most preview first and change nothing until `--apply`. This page lists them.

## cct sweep

Reaps leaked `dmypy` daemons, test orphans and test tmux servers.

```
cct sweep [--apply] [--json]
```

Dry run by default; actions are logged. It only touches your own processes and skips protected ones. Who: anyone. Guide: [Kill guard](/model/killguard).

## cct migrate-ids

Creates identity records for mappings made by older versions.

```
cct migrate-ids [--apply]
```

Refused when `CCT_IDV2=off`. Who: anyone. Guide: [Resume and identity](/resume-identity).

## cct migrate-cwds

Finds stored working directories that no longer work and repoints the ones it can derive.

```
cct migrate-cwds [--apply] [--out <file>]
```

Who: anyone. Guide: [Resume and identity](/resume-identity).

## cct repoint

Points one session's recorded working directory somewhere else.

```
cct repoint <name> <dir> [--apply]
```

It changes records only. If you moved a whole tree use [`cct relocate`](/reference/organize#cct-relocate). Who: anyone. Guide: [Resume and identity](/resume-identity).

## cct journal

Maintains the identity journal.

```
cct journal reconcile [--apply]
cct journal compact
cct journal rotate
cct journal prune [--keep N]
```

| Subverb | Does |
|---|---|
| `reconcile` | find stale mirrors; `--apply` removes them |
| `compact` | write a checkpoint |
| `rotate` | seal the active segment |
| `prune` | move old sealed segments to the archive folder; nothing is deleted |

Who: anyone. Check integrity with [`cct verify chain`](/reference/inspect#cct-verify). Guide: [Verified delivery](/model/verified-delivery).

## cct backup

Snapshots the cct store.

```
cct backup [--dest <path>]
```

Who: anyone.

```sh
cct backup --dest /mnt/backups/cct
```

Guide: [Branching and backup](/branch-backup#backup).

## cct db

Operates the optional [central DB](/db). One host is the primary; the others keep replicas.

```
cct db status [--json] [--prune-refused]
cct db pull [--accept-rewind] [--force-mirror] [--full]
cct db drain [<store>]
```

| Subverb | Does |
|---|---|
| `status` | role, replica age, queued and refused writes; exit 3 on a serious finding |
| `pull` | refresh this host's replica |
| `drain [<store>]` | ship queued writes |
| `init [--wipe]`, `migrate` | create or upgrade the primary |
| `import <store> [<file>\|<dir>] [--dry-run\|--apply] [--reconcile]` | load files into a store |
| `import-mappings [<dir>] [--host h] [--dry-run\|--apply]`, `export-mappings [--force-mirror]` | session mappings to and from the DB |
| `where <name> --json` | every host's active mapping of a name |
| `doctor --env [--json]`, `doctor --refs` | check the environment, or transcript pointers |
| `restore --from-replica <file>`, `restore --from-litestream [--timestamp t]` | restore the primary |
| `ops-archive [--days N] [--dry-run]`, `ops-archive verify` | move old write operations to an archive |
| `compact [--dry-run\|--apply] [--backup-dir d]` | shrink stored operations |
| `paused -- <command>` | stop Litestream, run the command, restart it (primary) |
| `apply --stdin [--snapshot] [--atomic]`, `snapshot --stdout`, `rows-since <seq>`, `edit <store> --stdin` | plumbing that other hosts call over ssh |

Who: anyone with access to the host. `init`, `apply` and the restore commands belong on the primary.

```sh
cct db status
cct db pull
```

Guide: [Central DB](/db).

## cct transcripts

Backs up transcripts and keeps an index of where they are. It needs the opt-in `transcripts` DB store.

```
cct transcripts backup [--dry-run] [--host h]
cct transcripts find <name|uuid>
cct transcripts restore <uuid> --to <path> [--dry-run]
cct transcripts purge --fleet <org>/<fleet> [--apply]
cct transcripts backfill-tags [--apply]
```

`restore` here restores a backup file; it is not [`cct restore`](/reference/lifecycle#cct-restore). `backfill-tags` fills in the owner tag on older index rows. `purge` is a dry run: it lists the existing backup copies of a fleet whose backup is off. `--apply` is switched off in this version, so the command removes nothing.

Guide: [Branching and backup](/branch-backup#backup), [Privacy](/privacy).

## cct bus

Backfills the database message bus from a bus file.

```
cct bus import [<file>] [--dry-run|--apply] [--skip-invalid]
```

`import` is the only subverb. Who: anyone. Guide: [Central DB](/db).

## Questions

### How do I back up cct?

Run `cct backup`. For transcript files, use `cct transcripts backup`.

### How do I fix sessions after moving a folder?

Use `cct relocate <old-dir> <new-dir> --dry-run` for a whole tree, or `cct repoint` for one session.

### How do I check that the replica is current?

```sh
cct db status
```

## Related

- [Central DB](/db)
- [Branching and backup](/branch-backup)
- [Doctor](/doctor)
- [CLI index](/reference/cli)
