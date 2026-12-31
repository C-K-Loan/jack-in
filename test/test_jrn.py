"""JRN (FED-E unit E) — identity journal. GIVEN/WHEN/THEN + tier tags + named fix-revert
pin per case. This file covers S1: the append_jsonl_seq primitive (in-lock monotonic seq,
torn-tail repair, skip+count) + the CCT_JOURNAL kill-switch. Later stages add the event
model, hooks, reconciler, rotation, doctor, and crash arms.
"""

import ast
import json
import os
import subprocess
import sys
import time

import pytest

from cct import ids, journal
from cct.jsonio import append_jsonl_seq

pytestmark = pytest.mark.integration

# write_record must be journaled-before (WAL). It is reachable ONLY via the _journal_write
# wrapper (which journals the post-image event first — the 3 mapping sites all delegate to it)
# and migrate (which journals `genesis` inline). A future write path can't silently bypass the
# hook. (Recovery/heal is added in S4 — it writes FROM the journal, never re-journals; extend
# this set with a documented reason.)
_WRITE_RECORD_ALLOWED = {"_journal_write", "migrate", "migrate_one", "_heal_record"}


def _seqs(path):
    """The seq of every PARSEABLE line, in file order (torn/garbage lines excluded)."""
    out = []
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                out.append(json.loads(raw)["seq"])
            except (ValueError, KeyError):
                pass
    return out


# ── JRN-01 in-lock monotonic seq ────────────────────────────────────────────
def test_jrn_01_seq_is_monotonic_from_one(tmp_path):
    # GIVEN a fresh journal WHEN events are appended THEN seq is 1,2,3… (tail is the
    # only truth) and seq is the FIRST key; the empty-file append returns prev b"".
    p = str(tmp_path / "identity.jsonl")
    s1, prev1 = append_jsonl_seq(p, {"op": "genesis", "cct_uuid": "u1"})
    s2, prev2 = append_jsonl_seq(p, {"op": "spawn", "cct_uuid": "u2"})
    assert (s1, s2) == (1, 2)
    assert prev1 == b"" and b'"seq": 1' in prev2  # prev-line bytes (F's hash forward-hook)
    first = json.loads(open(p, "rb").readlines()[0])
    assert next(iter(first)) == "seq"  # seq is the FIRST key (deterministic line order)


def test_jrn_01b_caller_seq_is_ignored(tmp_path):
    # a rec that (wrongly) carries its own seq never overrides the in-lock allocation.
    p = str(tmp_path / "identity.jsonl")
    seq, _ = append_jsonl_seq(p, {"seq": 999, "op": "genesis", "cct_uuid": "u1"})
    assert seq == 1 and _seqs(p) == [1]


# ── JRN-02 torn-tail repair (in-lock) ───────────────────────────────────────
def test_jrn_02_torn_tail_repaired_and_skipped(tmp_path):
    # GIVEN a prior crash left a partial last line (no trailing newline) WHEN the next
    # append runs THEN it terminates the torn line with a lone newline (prefix untouched),
    # skips it for seq, and continues. FIX-REVERT pin "torn-repair": drop the repair write
    # -> the torn line fuses with the new one -> both unparseable -> this RED.
    p = str(tmp_path / "identity.jsonl")
    append_jsonl_seq(p, {"op": "genesis", "cct_uuid": "u1"})  # seq 1
    with open(p, "ab") as fh:
        fh.write(b'{"seq": 2, "op": "tor')  # torn write — no newline
    before = open(p, "rb").read()
    seq, _ = append_jsonl_seq(p, {"op": "rename", "cct_uuid": "u2"})
    assert seq == 2  # torn line's seq is NOT allocated; last COMPLETE line was seq 1
    data = open(p, "rb").read()
    assert data.startswith(before)  # prefix byte-untouched (X-07b append-only invariant)
    assert data.count(b"\n") == 3  # genesis, torn+repaired, rename
    assert _seqs(p) == [1, 2]  # the torn line parses to nothing; the 2 real events remain


def test_jrn_03_unparseable_line_skipped_for_seq(tmp_path):
    # a complete-but-garbage line (not torn) is skipped when scanning for the last seq.
    p = str(tmp_path / "identity.jsonl")
    append_jsonl_seq(p, {"op": "genesis", "cct_uuid": "u1"})  # seq 1
    with open(p, "ab") as fh:
        fh.write(b"not json at all\n")  # complete line, unparseable
    seq, _ = append_jsonl_seq(p, {"op": "spawn", "cct_uuid": "u2"})
    assert seq == 2  # scan skipped the garbage, found seq 1


# ── JRN-04 [X] concurrent seq — no dup, no gap ──────────────────────────────
def _worker(args):
    path, n, go = args
    time.sleep(max(0.0, go - time.time()))  # start line: every writer begins at the same instant
    for _ in range(n):
        append_jsonl_seq(path, {"op": "spawn", "cct_uuid": "c"})


def test_jrn_04_concurrent_seq_contiguous(tmp_path):
    # X-TIER: GIVEN P processes each append M events to ONE journal WHEN they race THEN the
    # in-lock flock serializes allocation -> seqs are EXACTLY 1..P*M, each once (no dup, no
    # gap). FIX-REVERT pin "seq-lock": drop the LOCK_EX in append_jsonl_seq -> two processes
    # read the same tail -> duplicate seqs -> this RED.
    p = str(tmp_path / "identity.jsonl")
    _worker(
        (str(tmp_path / "warmup.jsonl"), 1, 0.0)
    )  # cover the worker body in-process (mp forks aren't traced)
    procs, each = 4, 25
    # FRESH interpreters, not a fork Pool: an xdist worker is multi-threaded, and fork() there
    # may deadlock the child on a lock a sibling thread held (CPython warns exactly that: this
    # test hit the 600 s hard timeout in a gate). A subprocess inherits no lock, and the wait
    # is bounded so a stuck writer fails in seconds with its stderr instead of eating 10 min.
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=repo + os.pathsep + os.environ.get("PYTHONPATH", ""))
    code = (
        "import sys;from test_jrn import _worker;"
        "_worker((sys.argv[1], int(sys.argv[2]), float(sys.argv[3])))"
    )
    go = time.time() + 1.5  # past every interpreter's start-up, even under load
    kids = [
        subprocess.Popen(
            [sys.executable, "-c", code, p, str(each), str(go)],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            env=env,
            stderr=subprocess.PIPE,
        )
        for _ in range(procs)
    ]
    try:
        for k in kids:
            _, err = k.communicate(timeout=120)
            assert k.returncode == 0, err.decode()
    finally:
        for k in kids:
            k.kill()  # no-op once exited; reaps nothing left behind on a timeout
    got = sorted(_seqs(p))
    assert got == list(range(1, procs * each + 1)), (got[:5], got[-5:], len(got))


def test_jrn_04b_tail_skips_seqless_line(tmp_path):
    # a parseable-but-seqless line (foreign/corrupt) is skipped by the tail scan; with NO
    # int-seq line found, allocation restarts at 1 (covers _tail's non-int + exhausted arms).
    p = str(tmp_path / "identity.jsonl")
    with open(p, "wb") as fh:
        fh.write(b'{"op": "x"}\n')  # parseable, no seq
    seq, _ = append_jsonl_seq(p, {"op": "genesis", "cct_uuid": "u1"})
    assert seq == 1


# ── JRN-09 write_record journal_seq rider (last, deterministic) ─────────────
def test_jrn_09_journal_seq_is_last_rider(iso):
    # journal_seq rides LAST regardless of source (kwarg or rec key order) so replay is
    # byte-identical. FIX-REVERT pin "js-last": append journal_seq via the normal rider loop
    # (rec key order) instead of last -> a rec with a trailing rider reorders it -> RED.
    rec = {"cct_uuid": "u1", "name": "a", "is_branch": True}  # is_branch is a rider
    out = ids.write_record(iso.cfg, rec, journal_seq=7)
    assert list(out)[-1] == "journal_seq" and out["journal_seq"] == 7  # LAST key
    # sourced from rec too (replay path): journal_seq in rec, no kwarg -> still last
    rec2 = {"cct_uuid": "u2", "name": "b", "journal_seq": 9, "topic": "t"}
    out2 = ids.write_record(iso.cfg, rec2)
    assert list(out2)[-1] == "journal_seq" and out2["journal_seq"] == 9


# ── JRN-10 write_record allowlist invariant (static) ────────────────────────
def _wr_offenders(source):
    """(count, un-allowlisted callers) of write_record in one source string. Catches BOTH
    `x.write_record` (Attribute) and bare `write_record` (Name — migrate's in-module call)."""
    seen, bad = 0, []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.FunctionDef):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            fn = sub.func
            called = (
                fn.attr
                if isinstance(fn, ast.Attribute)
                else fn.id
                if isinstance(fn, ast.Name)
                else None
            )
            if called == "write_record":
                seen += 1
                if node.name not in _WRITE_RECORD_ALLOWED:
                    bad.append(node.name)
    return seen, bad


def test_jrn_10_write_record_callers_allowlisted():
    # GIVEN the cct/ source WHEN we AST-scan every write_record(...) call THEN each is inside
    # a sanctioned function (so no new write path bypasses the WAL journal hook). FIX-REVERT:
    # add a write_record call in an un-allowlisted function -> this RED.
    import pathlib

    seen, offenders = 0, []
    for pyf in pathlib.Path(ids.__file__).parent.glob("*.py"):
        s, b = _wr_offenders(pyf.read_text())
        seen += s
        offenders += b
    assert seen >= 3, f"expected >=3 write_record calls, found {seen} (scan missed sites?)"
    assert not offenders, f"un-allowlisted write_record callers: {offenders}"
    # the detector FIRES on a real offender (covers the un-allowlisted branch positively).
    assert _wr_offenders("def sneaky():\n    x.write_record(1)\n") == (1, ["sneaky"])


# ── JRN-11/12/13 mapping WAL hooks (S3b) ────────────────────────────────────
def test_jrn_11_upsert_journals_spawn_and_stamps_record(iso):
    # WAL: upsert appends a spawn event (post-image = the record) BEFORE write_record; the
    # record's journal_seq == the event's seq; the mirror keeps cct_uuid LAST (positional).
    from cct import mapping

    m = mapping.upsert(iso.cfg, iso.name("a"), cwd="/w", journal_op="spawn")
    cid = m["cct_uuid"]
    evs = [e for e in journal.read_events(iso.cfg) if e.get("op") == "spawn"]
    assert len(evs) == 1 and evs[0]["cct_uuid"] == cid and "post_image" in evs[0]
    rec = ids.find_by_name(iso.cfg, iso.name("a"))
    assert rec is not None and rec["journal_seq"] == evs[0]["seq"]  # record seq == event seq
    assert list(m)[-1] == "cct_uuid"  # mirror positional contract intact after journaling


def test_jrn_12_rename_journals_rename_with_old_new(iso):
    from cct import mapping

    mapping.upsert(iso.cfg, iso.name("a"), cwd="/w")
    mapping.rename_mapping(iso.cfg, iso.name("a"), iso.name("b"))
    evs = [e for e in journal.read_events(iso.cfg) if e.get("op") == "rename"]
    assert len(evs) == 1
    assert evs[0]["old_name"] == iso.name("a") and evs[0]["new_name"] == iso.name("b")
    assert evs[0]["post_image"]["name"] == iso.name("b")  # post-image = the renamed record


def test_jrn_13_rename_same_name_does_not_hang(iso):
    # idv2 warning #2: a 2nd flock on ONE lock file from the same process self-deadlocks; the
    # old==new guard returns early to prevent it. FIX-REVERT "same-name-guard": remove the
    # guard -> rename("a","a") enters the 2-lock block on one file -> HANGS -> this RED.
    import threading

    from cct import mapping

    mapping.upsert(iso.cfg, iso.name("a"), cwd="/w")
    out: dict = {}
    t = threading.Thread(
        target=lambda: out.setdefault(
            "r", mapping.rename_mapping(iso.cfg, iso.name("a"), iso.name("a"))
        ),
        daemon=True,  # so a fix-revert deadlock can't block interpreter exit
    )
    t.start()
    t.join(timeout=8)
    assert not t.is_alive(), "rename to same name HUNG (self-deadlock)"
    assert out["r"] is not None  # returned the loaded mapping


# ── JRN-14/15 discriminator (S4a) ───────────────────────────────────────────
def test_jrn_14_tail_seq_and_gap_detection(tmp_path):
    cfg = _Cfg({}, journal_dir=str(tmp_path))
    journal.append_event(cfg, "genesis", "u1", {"name": "a"})  # header seq1, event seq2
    journal.append_event(cfg, "spawn", "u2", {"name": "b"})  # seq3
    assert journal.tail_seq(cfg) == 3
    assert journal.seq_gap(cfg) is None  # 1,2,3 contiguous
    # DELETE the middle line (seq 2) -> a hole = tamper. FIX-REVERT "gap-detect": make
    # seq_gap always return None -> this RED.
    p = journal.journal_path(cfg)
    lines = open(p, "rb").readlines()
    open(p, "wb").writelines([lines[0], lines[2]])  # drop the seq-2 line
    assert journal.seq_gap(cfg) == 2  # seq 2 is missing


def test_jrn_15_classify_record_hard_soft_ok():
    # HARD: record claims a seq beyond the journal tail (truncation/tamper).
    assert journal.classify_record({"journal_seq": 9}, tail=3, has_event=True) == "HARD"
    # SOFT: no journal_seq + no event names it (rollback gap / knob-off window).
    assert journal.classify_record({"name": "a"}, tail=3, has_event=False) == "SOFT"
    # ok: journal_seq within tail, or no journal_seq but an event exists.
    assert journal.classify_record({"journal_seq": 2}, tail=3, has_event=True) == "ok"
    assert journal.classify_record({"name": "a"}, tail=3, has_event=True) == "ok"


# ── JRN-16/17 mirror-ghost reconciler (S4b, SPN-15) ─────────────────────────
def test_jrn_16_reconciler_converges_double_uuid(iso):
    # idv2 warning #4: build a REAL double-uuid state (TWO mirrors holding ONE uuid — the
    # exact SPN-15 state the pre-lock rename produced), then assert the reconciler converges
    # to one. NOT just the clean path. FIX-REVERT "ghost-detect": make reconcile ignore the
    # name mismatch -> the ghost is never found -> this RED.
    from cct import mapping
    from cct.jsonio import write_json_atomic

    new = iso.name("new")
    m = mapping.upsert(iso.cfg, new, cwd="/w")
    cid = m["cct_uuid"]  # the record now lives under `new`
    old = iso.name("old")
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})  # ghost
    # DIAGNOSIS is read-only: finds the ghost but leaves it on disk (DOC-04).
    drifts = journal.reconcile(iso.cfg)
    assert [d["stale_name"] for d in drifts] == [old] and os.path.exists(mapping.path(iso.cfg, old))
    # APPLY converges: the ghost mirror is unlinked, `new` remains, a drift event is journaled.
    journal.reconcile(iso.cfg, apply=True)
    assert not os.path.exists(mapping.path(iso.cfg, old))  # ghost gone
    assert os.path.exists(mapping.path(iso.cfg, new))  # canonical mirror kept -> one name, one uuid
    assert any(
        e.get("op") == "reconcile-drift" and e.get("stale_name") == old
        for e in journal.read_events(iso.cfg)
    )
    assert "reconcile-drift" not in journal.STORE_OPS  # journal-only, never replays


def test_jrn_17_reconcile_apply_idempotent(iso):
    # re-run apply after healing -> nothing stale -> zero new journal bytes (the fix-revert
    # arm the spec names). Pin: the byte size of the journal is unchanged by the 2nd apply.
    from cct import mapping
    from cct.jsonio import write_json_atomic

    new, old = iso.name("new"), iso.name("old")
    cid = mapping.upsert(iso.cfg, new, cwd="/w")["cct_uuid"]
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})
    journal.reconcile(iso.cfg, apply=True)  # heals the ghost
    size = os.path.getsize(journal.journal_path(iso.cfg))
    assert journal.reconcile(iso.cfg, apply=True) == []  # nothing left to reconcile
    assert os.path.getsize(journal.journal_path(iso.cfg)) == size  # zero new bytes


# ── JRN-19 cct journal CLI (S5b) ────────────────────────────────────────────
def test_jrn_19_journal_cli_reconcile_and_flag_carrying(iso):
    from cct import mapping
    from cct.jsonio import write_json_atomic

    # ACTION-carrying: bare `cct journal` -> rc1 usage, NOT a spawned "journal" session.
    r = iso.run("journal", check=None)
    assert r.returncode != 0 and "usage" in r.stderr.lower()
    assert "journal" not in iso.live_sessions()
    # reconcile dry-run reports the ghost + leaves it; --apply unlinks it.
    new, old = iso.name("new"), iso.name("old")
    cid = mapping.upsert(iso.cfg, new, cwd="/w")["cct_uuid"]
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})
    assert "stale-mirror" in iso.run("journal", "reconcile", check=0).stdout
    assert os.path.exists(mapping.path(iso.cfg, old))  # dry-run left it on disk
    iso.run("journal", "reconcile", "--apply", check=0)
    assert not os.path.exists(mapping.path(iso.cfg, old))  # applied -> converged


def test_jrn_19b_journal_reconcile_skips_mapping_without_cct_uuid(iso):
    # A mapping with no cct_uuid is never a stale-mirror candidate: reconcile skips it
    # (no report, no unlink, no crash) while still finding a real ghost beside it.
    # FIX-REVERT 'skip-inverted' (skip mappings WITH a uuid) -> the real ghost is missed -> RED.
    # FIX-REVERT 'skip-removed' -> the empty uuid probes ids/.json, planted here under another
    # name -> the uuid-less mapping is reported (and --apply unlinks it) -> RED.
    # The plant is deliberate: cct's only writer, ids.write_record, refuses an empty cct_uuid,
    # so cct never creates ids/.json. write_json_atomic bypasses it to model a foreign or
    # direct writer, which is the case the skip guards against.
    from cct import ids, mapping
    from cct.jsonio import write_json_atomic

    new, old, bare = iso.name("new"), iso.name("old"), iso.name("bare")
    cid = mapping.upsert(iso.cfg, new, cwd="/w")["cct_uuid"]
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})
    write_json_atomic(mapping.path(iso.cfg, bare), {"tmux_name": bare})  # no cct_uuid
    write_json_atomic(ids.record_path(iso.cfg, ""), {"schema": 2, "cct_uuid": "", "name": new})
    with open(mapping.path(iso.cfg, bare), "rb") as fh:
        bare_bytes = fh.read()
    r = iso.run("journal", "reconcile", check=0)
    assert "1 stale mirror(s)" in r.stdout and old in r.stdout  # the real ghost is found
    assert bare not in r.stdout  # the uuid-less mapping is not
    assert "Traceback" not in r.stderr
    iso.run("journal", "reconcile", "--apply", check=0)
    assert not os.path.exists(mapping.path(iso.cfg, old))  # ghost healed
    with open(mapping.path(iso.cfg, bare), "rb") as fh:
        assert fh.read() == bare_bytes  # uuid-less mapping untouched


# ── JRN-20 WAL crash arms (S5c) ─────────────────────────────────────────────
def test_jrn_20_crash_arm_append_record_absent(iso):
    # X-TIER WAL: SIGKILL AFTER the journal append, BEFORE write_record. The recoverable
    # state = the event is journaled (WAL wrote it first) but the ids RECORD is ABSENT ->
    # replay could create it. FIX-REVERT "wal-order": move the append AFTER write_record ->
    # a crash here leaves the record with NO event (audit-log divergence) -> this RED.
    a = iso.name("cr-app")
    r = iso.run(a, "--detach", "--new", env={"CCT_TEST_JOURNAL_KILL_AFTER": "append"})
    assert r.returncode != 0  # SIGKILL'd mid-write
    evs = [e for e in journal.read_events(iso.cfg) if e.get("op") == "spawn"]
    assert evs, "the spawn event was journaled before the crash (WAL)"
    cid = evs[-1]["cct_uuid"]
    assert ids.load_record(iso.cfg, cid) is None  # record NOT written -> replay recovers it


def test_jrn_21_crash_arm_record_present_mirror_absent(iso):
    # KILL_AFTER=record: journal + record present, mirror NOT yet written -> mirror self-heals
    # on the next write (out of replay scope); the record carries journal_seq == event.seq.
    import os as _os

    from cct import mapping

    a = iso.name("cr-rec")
    r = iso.run(a, "--detach", "--new", env={"CCT_TEST_JOURNAL_KILL_AFTER": "record"})
    assert r.returncode != 0
    evs = [e for e in journal.read_events(iso.cfg) if e.get("op") == "spawn"]
    cid = evs[-1]["cct_uuid"]
    rec = ids.load_record(iso.cfg, cid)
    assert rec is not None and rec.get("journal_seq") == evs[-1]["seq"]  # record written + stamped
    assert not _os.path.exists(mapping.path(iso.cfg, a))  # mirror absent (crashed before it)


def test_jrn_22_crash_arm_mirror_all_consistent(iso):
    # KILL_AFTER=mirror: journal + record + mirror ALL written -> a crash at the very end
    # leaves a fully consistent state (nothing to recover).
    a = iso.name("cr-mir")
    r = iso.run(a, "--detach", "--new", env={"CCT_TEST_JOURNAL_KILL_AFTER": "mirror"})
    assert r.returncode != 0
    evs = [e for e in journal.read_events(iso.cfg) if e.get("op") == "spawn"]
    cid = evs[-1]["cct_uuid"]
    rec = ids.load_record(iso.cfg, cid)
    mirror = iso.read_mapping(a)
    assert rec is not None and rec["name"] == a  # record present
    assert mirror["cct_uuid"] == cid  # mirror present + consistent with the record


def test_jrn_23_crash_arm_rename_unlink_double_uuid_reconciles(iso):
    # KILL_AFTER=unlink (rename): new_mf written, old_mf NOT unlinked -> BOTH mirrors hold one
    # uuid (the SPN-15 double-uuid state) -> the S4 reconciler converges. FIX-REVERT would be
    # the same-name-guard / ghost-detect pins already RED.
    import os as _os

    from cct import mapping

    a, b = iso.name("ren-a"), iso.name("ren-b")
    mapping.upsert(iso.cfg, a, cwd="/w")
    r = iso.run("rename", a, b, env={"CCT_TEST_JOURNAL_KILL_AFTER": "unlink"})
    assert r.returncode != 0
    assert _os.path.exists(mapping.path(iso.cfg, a)) and _os.path.exists(mapping.path(iso.cfg, b))
    journal.reconcile(iso.cfg, apply=True)  # heals the double-uuid ghost
    exists = [n for n in (a, b) if _os.path.exists(mapping.path(iso.cfg, n))]
    assert len(exists) == 1  # converged to ONE name for the uuid


# ── JRN-24 rotation checkpoint (S5d) ────────────────────────────────────────
def test_jrn_24_compact_checkpoint_replays_in_fresh_dir(iso):
    import os as _os
    import shutil
    import tempfile

    from cct import mapping

    mapping.upsert(iso.cfg, iso.name("a"), cwd="/w")
    mapping.upsert(iso.cfg, iso.name("b"), cwd="/w")
    before = journal.replay(iso.cfg)
    n = journal.compact(iso.cfg)
    assert n == journal.tail_seq(iso.cfg) and _os.path.exists(journal.checkpoint_path(iso.cfg))
    assert journal.replay(iso.cfg) == before  # replay is UNCHANGED by compaction
    # FRESH dir holding ONLY the checkpoint reconstructs the same records (keystone fast-start).
    fresh = tempfile.mkdtemp()
    shutil.copy(journal.checkpoint_path(iso.cfg), _os.path.join(fresh, journal.CHECKPOINT_FILE))
    assert journal.replay(_Cfg({}, journal_dir=fresh)) == before  # checkpoint alone == state


# ── JRN-25 DETERMINISM KEYSTONE (S5e) ───────────────────────────────────────
def _record_bytes(cfg):
    """{cct_uuid: raw record file bytes} — the V2_FIELD_ORDER bytes write_record wrote."""
    return {
        cid: open(ids.record_path(cfg, cid), "rb").read() for cid, _ in ids.iter_raw_records(cfg)
    }


def test_jrn_25_determinism_keystone(iso):
    # THE keystone: a scripted op-sequence -> ids/ records + journal; compact -> checkpoint;
    # a FRESH-dir replay from ONLY the checkpoint, re-serialized through write_record, is
    # BYTE-identical per record to the originals. FIX-REVERT "keystone": drop journal_seq in
    # replay -> the re-written records lose the last rider -> byte mismatch -> RED.
    import os as _os
    import shutil
    import tempfile

    from cct import mapping
    from cct.config import Config

    a = iso.name("a")
    mapping.upsert(iso.cfg, a, cwd="/w1", journal_op="spawn")
    mapping.set_fields(iso.cfg, a, account="acct1", journal_op="account")
    mapping.upsert(iso.cfg, iso.name("b"), cwd="/w2", journal_op="spawn")
    mapping.rename_mapping(iso.cfg, a, iso.name("a2"))
    original = _record_bytes(iso.cfg)
    assert len(original) == 2  # two identities survived the op sequence

    journal.compact(iso.cfg)
    fresh_j = tempfile.mkdtemp()
    shutil.copy(journal.checkpoint_path(iso.cfg), _os.path.join(fresh_j, journal.CHECKPOINT_FILE))
    replayed = journal.replay(_Cfg({}, journal_dir=fresh_j))  # from the checkpoint ALONE

    fresh_map = tempfile.mkdtemp()
    env2 = dict(iso.cfg.env)
    env2["CCT_MAP_DIR"] = fresh_map
    fcfg = Config.from_env(env2)
    for rec in replayed.values():
        ids.write_record(fcfg, rec)  # re-serialize via the SAME V2_FIELD_ORDER path
    assert _record_bytes(fcfg) == original  # BYTE-identical per record -> deterministic replay


# ── JRN-26 CMP: mirror bytes unaffected by journaling ───────────────────────
def test_jrn_26_cmp_mirror_unaffected_by_journaling(iso):
    # journaling touches ONLY the record (journal_seq rides there); the legacy mirror never
    # gains journal_seq and keeps cct_uuid last. FIX-REVERT (add journal_seq to the mirror or
    # reorder) -> the mirror-positional/CMP contract breaks here.
    from cct import mapping

    a = iso.name("a")
    m = mapping.upsert(iso.cfg, a, cwd="/w")
    mirror_raw = open(mapping.path(iso.cfg, a), "rb").read()
    assert b"journal_seq" not in mirror_raw  # journaling never leaks into the mirror bytes
    assert list(m)[-1] == "cct_uuid"  # positional contract intact
    cid = m["cct_uuid"]
    rec_raw = open(ids.record_path(iso.cfg, cid), "rb").read()
    assert b"journal_seq" in rec_raw  # the record DOES carry it (record-only rider)


def test_jrn_27_ctier_record_without_journal_seq_is_soft(iso):
    # C-tier resilience: a record written by an OLD binary (no journal_seq) + no event for it
    # classifies SOFT (rollback gap), never HARD/crash — so a journal/ dir + old records coexist.
    rec = {"cct_uuid": "old1", "name": iso.name("old"), "cwd": "/w"}  # no journal_seq
    ids.write_record(iso.cfg, rec)
    assert journal.classify_record(rec, journal.tail_seq(iso.cfg), has_event=False) == "SOFT"


# ── JRN-28..32 coverage closers (knob-off / error / helper branches) ────────
class _KCfg:
    def __init__(self, phase):
        self._phase = phase

    def test_hook(self, name):
        return self._phase if name == "CCT_TEST_JOURNAL_KILL_AFTER" else None


def test_jrn_28_crash_helper_fires_only_on_matching_phase(monkeypatch):
    # cover mapping._crash's SIGKILL body without actually dying (os.kill mocked): fires for
    # the matching phase, no-ops otherwise (the real crash arms can't record it — the process
    # dies at os.kill before coverage flushes).
    import os as _os

    from cct import mapping

    hit = []
    monkeypatch.setattr(_os, "kill", lambda p, s: hit.append(s))
    mapping._crash(_KCfg("append"), "append")
    assert len(hit) == 1  # matched -> os.kill requested
    mapping._crash(_KCfg("append"), "record")  # non-matching phase -> no kill
    assert len(hit) == 1


def test_jrn_29_knob_off_no_journal(iso):
    # CCT_JOURNAL=off: the spawn takes _journal_write's ELSE (plain write_record, no journal)
    # Subprocess coverage records both branches.
    off = {"CCT_JOURNAL": "off"}
    iso.run(iso.name("off"), "--detach", "--new", env=off, check=0)
    assert not os.path.exists(journal.journal_path(iso.cfg))  # no journal appended


def test_jrn_30_journal_cli_compact_and_errors(iso):
    from cct import mapping

    mapping.upsert(iso.cfg, iso.name("a"), cwd="/w")
    assert "checkpoint written" in iso.run("journal", "compact", check=0).stdout
    assert iso.run("journal", "compact", "extra", check=None).returncode != 0  # bad args
    assert iso.run("journal", "reconcile", "junk", check=None).returncode != 0  # bad args
    assert iso.run("journal", "bogus", check=None).returncode != 0  # unknown action


def test_jrn_31_read_events_skips_garbage_and_no_cid(iso):
    # _parse_line skips a garbage line; replay skips a store event missing cct_uuid.
    from cct.jsonio import append_jsonl_seq

    p = journal.journal_path(iso.cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    append_jsonl_seq(p, {"op": "spawn", "cct_uuid": "u1", "post_image": {"name": "a"}})
    with open(p, "ab") as fh:
        fh.write(b"not json\n")  # garbage -> _parse_line ValueError arm
    append_jsonl_seq(p, {"op": "spawn", "post_image": {"name": "x"}})  # no cct_uuid -> skipped
    recs = journal.replay(iso.cfg)
    assert set(recs) == {"u1"}  # garbage + no-cid event both excluded


def test_jrn_32_migrate_journals_off(iso):
    # migrate with CCT_JOURNAL=off takes the no-journal else branch (ids.migrate).
    from cct import ids as ids_mod
    from cct import mapping
    from cct.jsonio import write_json_atomic
    from cct.resolve import World

    # a legacy-only mapping (no v2 record) so migrate creates one
    write_json_atomic(
        mapping.path(iso.cfg, iso.name("leg")),
        {"tmux_name": iso.name("leg"), "cwd": "/w", "uuid": "e-uuid"},
    )
    cfg_off = type(iso.cfg).from_env({**dict(iso.cfg.env), "CCT_JOURNAL": "off"})
    ids_mod.migrate(cfg_off, set(World(cfg_off).tmux.list_session_names()), apply=True)
    assert not os.path.exists(journal.journal_path(cfg_off))  # off -> no journal written


# ── JRN-F1 reconciler re-verifies under the lock (never deletes a live mapping) ─
def test_jrn_f1_apply_reverifies_under_lock_no_live_delete(iso):
    # F1 (idv2 pre-gate): --apply acts on a STALE read-pass diagnosis. Seed a ghost, capture
    # the diagnosis, then a NEW LIVE session takes the name (a DIFFERENT uuid) between passes.
    # _heal_ghost must re-read UNDER THE LOCK and SKIP -> the live mapping SURVIVES. FIX-REVERT
    # "f1-reverify": unlink without the re-check -> the live mapping is deleted -> RED.
    from cct import mapping
    from cct.jsonio import write_json_atomic

    new, old = iso.name("new"), iso.name("old")
    cid = mapping.upsert(iso.cfg, new, cwd="/w")["cct_uuid"]
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})  # ghost
    drifts = journal.reconcile(iso.cfg)  # STALE diagnosis flags `old`
    assert [d["stale_name"] for d in drifts] == [old]
    # between diagnosis and apply: a NEW live session takes `old` with a DIFFERENT uuid
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": "live-Y"})
    assert journal._heal_ghost(iso.cfg, drifts[0]) is False  # re-verify SKIPS the changed mirror
    assert os.path.exists(mapping.path(iso.cfg, old))  # the LIVE session's mapping SURVIVED
    # sanity (no over-skip): a still-valid ghost IS healed
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})
    assert journal._heal_ghost(iso.cfg, {"stale_name": old, "cct_uuid": cid}) is True
    assert not os.path.exists(mapping.path(iso.cfg, old))  # genuine ghost healed
    # and the record-renamed-BACK arm: mirror still points at cid but the record now lives here
    write_json_atomic(mapping.path(iso.cfg, old), {"tmux_name": old, "cct_uuid": cid})
    mapping.rename_mapping(iso.cfg, new, old)  # record's name becomes `old` -> not a ghost
    assert journal._heal_ghost(iso.cfg, {"stale_name": old, "cct_uuid": cid}) is False


def test_jrn_f1b_apply_skips_and_journals_nothing_when_heal_declines(iso, monkeypatch):
    # F1 companion — the concurrent-SKIP arm of reconcile(apply=True): when the mirror changes
    # under us so _heal_ghost declines (returns False), that drift is passed over and NO
    # reconcile-drift annotation is journaled (we never record a heal we didn't perform).
    from cct import mapping
    from cct.jsonio import write_json_atomic

    ghost, stale = iso.name("g"), iso.name("s")
    cid = mapping.upsert(iso.cfg, ghost, cwd="/w")["cct_uuid"]
    write_json_atomic(mapping.path(iso.cfg, stale), {"tmux_name": stale, "cct_uuid": cid})
    before = len(journal.read_events(iso.cfg))
    monkeypatch.setattr(journal, "_heal_ghost", lambda *a, **k: False)  # heal declines under us
    assert [d["stale_name"] for d in journal.reconcile(iso.cfg, apply=True)] == [stale]
    assert os.path.exists(mapping.path(iso.cfg, stale))  # untouched (heal declined)
    assert len(journal.read_events(iso.cfg)) == before  # and NOTHING annotated


# ── JRN-05 CCT_JOURNAL kill-switch ──────────────────────────────────────────
class _Cfg:
    def __init__(self, env, journal_dir="/tmp/j"):
        self.env = env
        self.journal_dir = journal_dir


def test_jrn_05_enabled_killswitch():
    # off (any case) = disabled; unset / any other value = enabled (ids.enabled pattern).
    assert journal.enabled(_Cfg({"CCT_JOURNAL": "off"})) is False
    assert journal.enabled(_Cfg({"CCT_JOURNAL": "OFF"})) is False
    assert journal.enabled(_Cfg({})) is True
    assert journal.enabled(_Cfg({"CCT_JOURNAL": "on"})) is True
    assert journal.journal_path(_Cfg({}, journal_dir="/tmp/j")) == os.path.join(
        "/tmp/j", "identity.jsonl"
    )


# ── JRN-06/07/08 event model + replay (S2) ──────────────────────────────────
def test_jrn_06_append_event_generation_header_and_replay(tmp_path):
    # GIVEN a fresh journal WHEN a store event is appended THEN a line-1 generation header
    # (journal_id) is minted first, the event follows, and replay reconstructs the record
    # with journal_seq DERIVED from the event's seq (NOT read from the post-image).
    cfg = _Cfg({}, journal_dir=str(tmp_path))
    seq = journal.append_event(cfg, "genesis", "u1", {"name": "a", "cwd": "/w"})
    lines = journal.read_events(cfg)
    assert lines[0]["op"] == "generation" and "journal_id" in lines[0]  # header is line 1
    assert lines[0]["seq"] == 1 and seq == 2  # header seq 1, event seq 2
    recs = journal.replay(cfg)
    assert recs == {"u1": {"name": "a", "cwd": "/w", "journal_seq": 2}}


def test_jrn_07_replay_last_post_image_wins(tmp_path):
    # two store events for the SAME cct_uuid -> replay converges on the LAST (seq order).
    cfg = _Cfg({}, journal_dir=str(tmp_path))
    journal.append_event(cfg, "genesis", "u1", {"name": "a", "cwd": "/w"})
    journal.append_event(
        cfg, "rename", "u1", {"name": "b", "cwd": "/w"}, old_name="a", new_name="b"
    )
    assert journal.replay(cfg)["u1"]["name"] == "b"  # last-post-image-wins


def test_jrn_08_annotation_and_generation_excluded_from_replay(tmp_path):
    # kill/reap annotation events + the generation header carry no post-image -> they never
    # affect the replayed store. FIX-REVERT pin "annotation-excluded": make replay treat
    # annotations as store events -> u2 leaks into the record set -> this RED.
    cfg = _Cfg({}, journal_dir=str(tmp_path))
    journal.append_event(cfg, "genesis", "u1", {"name": "a"})
    journal.append_annotation(cfg, "reap", "u1", idle_s=300)
    journal.append_annotation(cfg, "kill", "u2")
    recs = journal.replay(cfg)
    assert set(recs) == {"u1"}  # annotations (u1 reap, u2 kill) + header do not replay
    assert "journal_seq" in recs["u1"]
