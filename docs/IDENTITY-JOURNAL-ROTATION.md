# Identity journal rotation (design note, #22)

Status: IMPLEMENTED as designed (cct/journal.py `rotate`/`prune`, cct/verify.py `seal_findings`, `jsonio.append_jsonl_seq` `seq_floor` + inode re-check). One detail the implementation added: `SEALS.jsonl` lines carry their own `seq` (written with `append_jsonl_seq`, which also repairs a torn tail), and a seal records the segment's `bytes` so an interrupted seal is recognised without re-hashing in the common case.
Follow-up to the GRW work on #22, which bounded everything else (status records, bus, control buffers, spawns, dash caches) and left this one open on purpose.

## What grows, and what does not

`~/.cct/.../journal/identity.jsonl` is append-only, one line per store-affecting event, each
carrying the FULL post-image of the record it wrote. Measured costs of that growth:

| operation | cost today | why |
|---|---|---|
| append (`append_jsonl_seq`) | O(1) | `_tail` reads only the last 64 KiB |
| `verify` seq-gap, tail seq | O(file) | `physical_lines` / `_seqs_at` read the whole file |
| `replay`, `read_events` | O(file) | every line parsed, last post-image wins |
| `compact()` | O(file), **truncates nothing** | writes `checkpoint.json` (`as_of`, `ops`, `records`; a checkpoint whose `ops` lacks a store op replay knows today is folded again from the segments on disk, back to the first missing one; the next compact stores that result as complete, so a segment restored later is not folded); `replay` skips `seq <= as_of` but still reads the lines |

So appends are fine; `verify`, `replay`, `reconcile` and the dbmappingmirror reader degrade
linearly forever. The checkpoint already exists and is correct; it just never lets us drop lines.

## What must stay true (the constraints that make this non-trivial)

1. **seq is global and monotone.** Every ids/ record carries `journal_seq`. `classify_record`
   calls a record HARD (truncation/tamper) when `journal_seq > tail_seq`. If a rotated segment
   restarted seq at 1, every live record would read as HARD. So **seq continues across
   segments**; it never restarts.
2. **A gap is tamper.** `seq_gap_at` treats a missing seq inside a file as a deleted line. After
   rotation the active file legitimately starts at `seq = N+1`, not 1, so "contiguous" must mean
   "contiguous from this segment's declared base", and the base must itself be verifiable.
3. **The hash chain is per-GENERATION and lives in the comm ledger (`comm.jsonl`), not in
   identity.jsonl.** `verify.chain_findings` walks `prev_sha256 == sha256(previous physical line)`
   from each `op:"generation"` header and skips unchained (schema < 2) generations. The identity
   journal is seq-only today. Rotation must not weaken the ledger chain, and should leave room to
   chain the identity journal later without another format change.
4. **Torn-tail repair and the physical-line rule** (a torn fragment is the next line's
   predecessor) stay exactly as they are; rotation only ever cuts at a line boundary.
5. **Replay determinism keystone:** a fresh dir holding only checkpoint + active segment must
   replay to the same records as the full history.
6. **Lock order** is mapping-lock then journal-lock (S3b). Rotation takes only the journal lock.
   The journal lock is `identity.jsonl.lock`, held by every append, rotation and compact from its
   first read of the seals to its last write. The flock on the active segment is taken inside it.
   That one alone is not enough: the rename leaves a new file at the path which it does not cover.

## Proposed design: seal-and-carry segments

Rotate by SEALING the active segment and starting a new one whose first line carries what the old
one proved. Chain continuity is carried by value, not by keeping old bytes reachable.

### Layout

```
journal/
  identity.jsonl                 active segment (what append_jsonl_seq writes)
  identity.000001.jsonl          sealed segments, oldest first, immutable (0444)
  checkpoint.json               {"as_of": seq, "ops": [...], "records": {...}, "sealed_through": <segment n>}
  SEALS.jsonl                   one line per sealed segment (see below), itself seq-less, append-only
```

### The seal

When the active segment exceeds `CCT_JOURNAL_MAX_BYTES` (default 16 MiB) or `cct journal rotate`
is run, under the journal flock (the same one `append_jsonl_seq` takes):

1. `compact()` first, so `checkpoint.as_of == tail_seq` and the checkpoint holds every record.
2. Compute the segment digest: `sha256` over the segment's raw bytes (the physical lines exactly as
   stored, torn fragments included, same normalisation as `physical_lines`).
3. Append one line to `SEALS.jsonl`:
   `{"segment": n, "first_seq": a, "last_seq": b, "lines": k, "sha256": <digest>, "prev_seal_sha256": <sha256 of the previous SEALS line>}`.
   `SEALS.jsonl` is therefore itself a hash chain, and it is tiny (one line per ~16 MiB).
4. `rename(identity.jsonl, identity.<n>.jsonl)`; `chmod 0444`.
5. Start the new active segment with a generation header carrying
   `{"op": "generation", "journal_id": <fresh>, "seq_base": b, "prev_segment_sha256": <digest>, "prev_seal_sha256": ...}`
   and `seq = b + 1` for that header line (`append_jsonl_seq` takes `last_seq` from the checkpoint
   when the file is empty, so the allocator needs one small change: seed `last_seq` from
   `max(checkpoint.as_of, file tail)`).

Steps 3-5 are crash-ordered so each leaves a state `verify` can classify (below); step 4 is the
commit point.

### Why this keeps the chain verifiable

- **Active segment** verifies exactly as today, from its own generation header. The header's
  `prev_segment_sha256` ties it to the sealed segment before it.
- **Sealed segments** are verified by one digest each against `SEALS.jsonl`: O(bytes) once, and
  only on `cct verify --deep`. The default `verify` checks the seal chain (a handful of lines) +
  the active segment, and that every sealed segment file is there (never opened), so default cost
  is bounded by the segment cap, not by history.
- **A deleted sealed segment** is reported MISSING by the default `verify` and by `--deep`; an
  edited one fails its digest (`--deep` only); a deleted `SEALS` line breaks
  `prev_seal_sha256`; a dropped segment between two seals shows as a `seq` discontinuity
  (`first_seq != previous last_seq + 1`). All three are TAMPER (rc 7), none can be produced by a
  crash.
- **Truncating the tail** is still caught by `classify_record` HARD: tail seq is
  `max(active tail, last seal's last_seq)`, which a truncation cannot lower without also
  rewriting SEALS.
- **Seq gap rule** becomes: within a segment, contiguous from `seq_base + 1` (or from 1 for
  segment 0); across segments, `first_seq == previous last_seq + 1` from SEALS.

### Retention

Sealed segments older than the checkpoint are no longer needed for `replay` (the checkpoint
subsumes them) or for the keystone (checkpoint + active). They are kept for tamper evidence for
`CCT_JOURNAL_KEEP` segments (default 4), then moved by `cct journal prune` to `journal/archive/`
(never deleted by cct; the SEALS line stays, so the chain through them remains checkable by anyone
who restores the files; until then `verify` reports a segment moved out of `archive/` as MISSING). Pruning is explicit and logged, not automatic.

### What changes in code (estimate, for the implementer)

- `jsonio.append_jsonl_seq`: seed seq from a caller-supplied floor when the file is empty
  (one parameter; default None = unchanged bytes for every other caller, so the comm ledger and
  CMP goldens are untouched).
- `journal`: `rotate(cfg)`, `sealed_segments(cfg)`, `tail_seq` = max over active + SEALS,
  `seq_gap` per-segment with `seq_base`; `replay` unchanged except it already skips
  `seq <= checkpoint.as_of`.
- `read_events` / `physical_lines`: keep reading the ACTIVE segment only (this is the whole
  performance win); a `read_events(all_segments=True)` for `verify --deep`.
- `verify`: seal-chain check + active-segment checks; `--deep` re-hashes sealed segments.
- Mapping mirror reader (`dbmappingmirror`) already walks `read_events` newest-first: unchanged.

### Failure windows (each must have a test)

| crash after | state | recovery |
|---|---|---|
| step 1 | checkpoint ahead of nothing | harmless; idempotent |
| step 3, before 4 | SEALS has a line for a segment still named `identity.jsonl` | next rotate sees `SEALS.last.last_seq == active tail` and finishes steps 4-5 instead of re-sealing |
| step 4, before 5 | no active file | `append_jsonl_seq` creates it; the missing header is written by `_ensure_generation`, which reads `seq_base` from SEALS |
| mid step 5 | torn header | torn-tail repair, then header rewritten (header is not chained and replay ignores it) |
| any time | `checkpoint.json` there but unreadable | `rotate` and `prune` stop and name the file; appends go on in the active segment. `cct journal compact` rebuilds the records from the sealed segments (archived ones too, each checked against its seal), moves the old file to `checkpoint.json.corrupt-<time>`, then writes the new one. A missing or altered segment refuses the rebuild |
| any time | `checkpoint.json` missing, or older than the last seal | `replay` reads the segments it does not cover; the next rotation writes a complete one |

### Non-goals

- Chaining the identity journal's lines (FED-F style `prev_sha256`). The design leaves room: the
  header already carries the previous segment's digest, so adding per-line chaining later starts a
  new generation and needs no further rotation change.
- Rotating `comm.jsonl`. It has the same growth shape and the same header; it can reuse `rotate`
  once identity is proven, because `ensure_generation_at` and `_seqs_at` were already made
  path-parameterised for exactly that.
- Any change to the DB-backed mappings path (`CCT_DB`), which has its own store.

## Tests the implementation PR must carry

1. Rotation preserves `replay` byte-for-byte (checkpoint + active == full history), including an
   archived-record pop.
2. `journal_seq` of every live record is `<= tail_seq` after rotation (no false HARD).
3. Fix-revert RED for each tamper class: edit a sealed segment, delete one, delete a SEALS line,
   drop the middle segment, truncate the active tail.
4. The four crash windows above, injected deterministically (monkeypatch the step boundary; no
   sleeps).
5. Concurrent appenders across a rotation: no lost line, no duplicate seq (the flock is held for
   the whole seal).
6. `verify` default runs in O(active segment): assert it does not open any sealed segment.

## Decision requested

Approve seal-and-carry as written, or say if the identity journal should stay one unbounded file
with only `read_events` made windowed (cheaper, but verify keeps its O(history) cost and the
"truncate the head" attack stays invisible). The recommendation is seal-and-carry.
