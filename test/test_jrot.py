"""Identity journal rotation (#22, docs/IDENTITY-JOURNAL-ROTATION.md): seal-and-carry segments.

Every test is deterministic (no sleeps): crash windows are injected at the step boundary by
monkeypatching, the inode race is injected through the flock seam.
"""

import json
import os
import threading
import types

import pytest

from cct import ids, journal, mapping, verify
from cct.errors import EXIT_TAMPER, EXIT_USAGE
from cct.jsonio import append_jsonl_seq


def _cfg(tmp_path, **env):
    return types.SimpleNamespace(env=dict(env), journal_dir=str(tmp_path / "journal"))


def _fill(cfg, n, start=0):
    for i in range(start, start + n):
        journal.append_event(cfg, "spawn", f"u{i % 3}", {"name": f"n{i}", "v": i})


def _all_seqs(cfg):
    """Every seq in every segment (sealed, archived, active), in order."""
    out = []
    for seal in journal.read_seals(cfg):
        n = seal["segment"]
        for archived in (False, True):
            p = journal.segment_path(cfg, n, archived=archived)
            if os.path.exists(p):
                out += journal._seqs_at(p)
    return out + journal._seqs_at(journal.journal_path(cfg))


def test_jrot_01_rotation_preserves_replay(tmp_path):
    """A rotated journal (checkpoint + active) replays to the same records as an unrotated twin
    fed the same events, archived-record pop included (journal_seq differs by the header)."""
    a, b = _cfg(tmp_path / "a"), _cfg(tmp_path / "b")
    for cfg, rotate_at in ((a, (4, 8)), (b, ())):
        for i in range(10):
            if i in rotate_at:
                journal.rotate(cfg, force=True)
            journal.append_event(cfg, "spawn", f"u{i % 3}", {"name": f"n{i}", "v": i})
        journal.append_event(cfg, "archive", "u0", {"name": "n9", "archive": {"state": "archived"}})
        journal.append_event(cfg, "spawn", "u4", {"name": "late", "v": 99})
    assert len(journal.read_seals(a)) == 2

    def bare(replayed):
        return {k: {f: v for f, v in r.items() if f != "journal_seq"} for k, r in replayed.items()}

    assert bare(journal.replay(a)) == bare(journal.replay(b))
    assert "u0" not in journal.replay(a) and journal.replay(a)["u4"]["v"] == 99


def test_jrot_02_seq_continues_and_no_false_hard(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 5)
    tail_before = journal.tail_seq(cfg)
    assert journal.rotate(cfg, force=True)
    # the new active file holds ONLY its header, yet the tail is not lower than what was sealed
    assert journal.tail_seq(cfg) == tail_before + 1
    assert journal.sealed_tail(cfg) == tail_before
    seqs = _all_seqs(cfg)
    assert seqs == list(range(1, len(seqs) + 1))  # global, monotone, gap-free across segments
    assert (
        journal.classify_record({"journal_seq": tail_before}, journal.tail_seq(cfg), has_event=True)
        == "ok"
    )
    assert (
        journal.classify_record({"journal_seq": 999}, journal.tail_seq(cfg), has_event=True)
        == "HARD"
    )
    hdr = journal.active_generation(journal.journal_path(cfg))
    seal = journal.read_seals(cfg)[0]
    assert hdr["seq_base"] == seal["last_seq"] == tail_before
    assert hdr["prev_segment_sha256"] == seal["sha256"]
    assert journal.seq_gap(cfg) is None


def test_jrot_03_clean_rotation_verifies_default_and_deep(tmp_path):
    cfg = _cfg(tmp_path)
    for k in range(3):
        _fill(cfg, 4, start=k * 10)
        assert journal.rotate(cfg, force=True)
    _fill(cfg, 2, start=50)
    assert verify.seal_findings(cfg) == ([], 3)
    assert verify.seal_findings(cfg, deep=True) == ([], 3)
    p = journal.segment_path(cfg, 1)
    assert os.stat(p).st_mode & 0o777 == 0o444


def test_jrot_04_tamper_classes_are_each_caught(tmp_path):
    cfg = _cfg(tmp_path)
    for k in range(3):
        _fill(cfg, 4, start=k * 10)
        journal.rotate(cfg, force=True)
    _fill(cfg, 2, start=50)
    seg1 = journal.segment_path(cfg, 1)
    # (a) an edited sealed segment: only --deep opens it
    os.chmod(seg1, 0o644)
    with open(seg1, "ab") as fh:
        fh.write(b'{"seq": 999}\n')
    assert verify.seal_findings(cfg)[0] == []
    probs, _n = verify.seal_findings(cfg, deep=True)
    assert any("segment 1: sha256 MISMATCH" in p for p in probs)
    os.remove(seg1)
    probs, _n = verify.seal_findings(cfg, deep=True)  # (b) a deleted segment
    assert any("segment 1: MISSING" in p for p in probs)
    # (c) a deleted seal line (the middle one): the chain and the seq continuity both break
    sp = journal.seals_path(cfg)
    lines = open(sp, "rb").read().splitlines(keepends=True)
    with open(sp, "wb") as fh:
        fh.write(lines[0] + lines[2])
    probs, _n = verify.seal_findings(cfg)
    assert any("prev_seal_sha256 MISMATCH" in p for p in probs)
    assert any("first_seq" in p for p in probs)
    # (d) a rewritten active header no longer matches the last seal
    with open(sp, "wb") as fh:
        fh.write(b"".join(lines))
    act = journal.journal_path(cfg)
    body = open(act, "rb").read().replace(b'"seq_base": ', b'"seq_base": 7', 1)
    open(act, "wb").write(body)
    probs, _n = verify.seal_findings(cfg)
    assert any("seq_base does not match" in p for p in probs)


def test_jrot_05_truncating_the_active_tail_is_a_hard_finding(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    journal.rotate(cfg, force=True)
    _fill(cfg, 3, start=20)
    last_rec_seq = journal.tail_seq(cfg)
    act = journal.journal_path(cfg)
    first = open(act, "rb").read().splitlines(keepends=True)[0]
    open(act, "wb").write(first)  # cut every event after the header
    assert (
        journal.classify_record(
            {"journal_seq": last_rec_seq}, journal.tail_seq(cfg), has_event=True
        )
        == "HARD"
    )
    # the active file now starts where the seal says it should: the chain itself is still intact
    assert verify.seal_findings(cfg) == ([], 1)


def test_jrot_06_crash_after_the_seal_line_before_the_rename(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    real = journal._finish_seal

    def boom(*a, **k):
        raise RuntimeError("crash between the seal line and the rename")

    monkeypatch.setattr(journal, "_finish_seal", boom)
    with pytest.raises(RuntimeError):
        journal.rotate(cfg, force=True)
    monkeypatch.setattr(journal, "_finish_seal", real)
    assert len(journal.read_seals(cfg)) == 1 and not os.path.exists(journal.segment_path(cfg, 1))
    # the sealed bytes are still the active file: unfinished, not missing
    assert verify.seal_findings(cfg) == verify.seal_findings(cfg, deep=True) == ([], 1)
    assert verify.seal_findings(cfg) == ([], 1)  # not tamper
    journal.append_annotation(cfg, "kill", "u0")  # the next append finishes it, once
    assert len(journal.read_seals(cfg)) == 1
    assert os.path.exists(journal.segment_path(cfg, 1))
    assert verify.seal_findings(cfg, deep=True) == ([], 1)
    assert _all_seqs(cfg) == list(range(1, len(_all_seqs(cfg)) + 1))
    assert journal.rotate(cfg, force=True) is True and len(journal.read_seals(cfg)) == 2


def test_jrot_07_rotate_finishes_an_interrupted_seal_instead_of_resealing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    real = journal._finish_seal
    monkeypatch.setattr(
        journal, "_finish_seal", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError):
        journal.rotate(cfg, force=True)
    monkeypatch.setattr(journal, "_finish_seal", real)
    assert journal.rotate(cfg) is True  # even without force: a seal already stands
    assert len(journal.read_seals(cfg)) == 1 and os.path.exists(journal.segment_path(cfg, 1))
    assert verify.seal_findings(cfg, deep=True) == ([], 1)


def test_jrot_08_crash_after_the_rename_before_the_header(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    real = journal._open_segment
    monkeypatch.setattr(
        journal, "_open_segment", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError):
        journal.rotate(cfg, force=True)
    monkeypatch.setattr(journal, "_open_segment", real)
    assert (
        not os.path.exists(journal.journal_path(cfg))
        or os.path.getsize(journal.journal_path(cfg)) == 0
    )
    assert verify.seal_findings(cfg) == ([], 1)  # no active file is not tamper
    journal.append_annotation(cfg, "kill", "u0")  # _ensure_generation writes the CARRIED header
    hdr = journal.active_generation(journal.journal_path(cfg))
    assert hdr["seq_base"] == journal.read_seals(cfg)[0]["last_seq"]
    assert verify.seal_findings(cfg, deep=True) == ([], 1)


def test_jrot_09_torn_header_is_rewritten(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    journal.rotate(cfg, force=True)
    act = journal.journal_path(cfg)
    with open(act, "wb") as fh:
        fh.write(b'{"seq": 5, "op": "genera')  # the header tore mid-write
    assert verify.seal_findings(cfg) == ([], 1)  # a torn header is not tamper
    journal.append_annotation(cfg, "kill", "u0")
    hdr = journal.active_generation(act)
    assert hdr["seq_base"] == journal.read_seals(cfg)[0]["last_seq"]
    assert verify.seal_findings(cfg) == ([], 1)


def test_jrot_10_crash_before_the_seal_line_changes_nothing_but_the_checkpoint(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    seals = journal.seals_path(cfg)
    real = journal.append_jsonl_seq

    attempted = []

    def refuse_seals(path, rec, **k):
        attempted.append(path)
        raise OSError("crash before the seal line")

    monkeypatch.setattr(journal, "append_jsonl_seq", refuse_seals)
    before = open(journal.journal_path(cfg), "rb").read()
    with pytest.raises(OSError):
        journal.rotate(cfg, force=True)
    assert attempted == [seals]  # the seal line is the ONLY append tried before the crash
    monkeypatch.setattr(journal, "append_jsonl_seq", real)
    assert open(journal.journal_path(cfg), "rb").read() == before and not journal.read_seals(cfg)
    assert journal.rotate(cfg, force=True) is True  # a clean retry
    assert verify.seal_findings(cfg, deep=True) == ([], 1)


def test_jrot_11_a_torn_seal_line_is_repaired_by_the_next_seal(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 4)
    journal.rotate(cfg, force=True)
    with open(journal.seals_path(cfg), "ab") as fh:
        fh.write(b'{"segment": 2, "first_')  # torn tail after a crash mid seal-append
    _fill(cfg, 3, start=30)
    assert journal.rotate(cfg, force=True)
    assert [s["segment"] for s in journal.read_seals(cfg)] == [1, 2]
    assert verify.seal_findings(cfg, deep=True) == ([], 2)


def test_jrot_12_concurrent_appenders_across_rotations_lose_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 1)
    per, writers = 25, 3

    def writer(k):
        for i in range(per):
            journal.append_event(cfg, "spawn", f"w{k}", {"name": f"w{k}", "i": i})

    def rotator():
        for _ in range(4):
            journal.rotate(cfg, force=True)

    threads = [threading.Thread(target=writer, args=(k,)) for k in range(writers)]
    threads.append(threading.Thread(target=rotator))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = _all_seqs(cfg)
    assert seqs == list(range(1, len(seqs) + 1))  # no duplicate, no hole, across every segment
    events = 0
    for seal in journal.read_seals(cfg):
        events += sum(
            1 for r in _read(journal.segment_path(cfg, seal["segment"])) if r.get("op") == "spawn"
        )
    events += sum(1 for r in _read(journal.journal_path(cfg)) if r.get("op") == "spawn")
    assert events == 1 + per * writers
    assert verify.seal_findings(cfg, deep=True)[0] == []


def _read(path):
    return [json.loads(ln) for ln in open(path, "rb").read().splitlines() if ln.strip()]


def test_jrot_13_a_writer_on_the_renamed_inode_retries_on_the_new_file(tmp_path, monkeypatch):
    """The inode re-check: the lock we won is on the file that was renamed away (sealed). The line
    must land in the NEW file. Revert the re-check -> it lands in the sealed segment -> RED."""
    import fcntl

    from cct import jsonio

    path = str(tmp_path / "j.jsonl")
    append_jsonl_seq(path, {"op": "x"})
    state = {"done": False}
    real = fcntl.flock

    def rename_first(fh, op):
        if op == fcntl.LOCK_EX and not state["done"]:
            state["done"] = True
            os.replace(path, path + ".sealed")  # a rotation won the race, then...
            open(path, "ab").close()  # ...started the next segment
        return real(fh, op)

    monkeypatch.setattr(jsonio.fcntl, "flock", rename_first)
    seq, _prev = append_jsonl_seq(path, {"op": "y"}, seq_floor=7)
    assert seq == 8  # the new file is empty: seq continues from the floor
    assert b'"op": "y"' in open(path, "rb").read()
    assert b'"op": "y"' not in open(path + ".sealed", "rb").read()


def test_jrot_14_seq_floor_never_lowers_a_files_own_tail(tmp_path):
    path = str(tmp_path / "j.jsonl")
    for _ in range(3):
        append_jsonl_seq(path, {"op": "x"})
    assert append_jsonl_seq(path, {"op": "y"}, seq_floor=1)[0] == 4
    assert append_jsonl_seq(path, {"op": "z"}, seq_floor=50)[0] == 51


def test_jrot_15_append_rotates_over_the_cap_by_itself(tmp_path):
    cfg = _cfg(tmp_path, CCT_JOURNAL_MAX_BYTES="600")
    _fill(cfg, 12)
    assert len(journal.read_seals(cfg)) >= 2
    assert os.path.getsize(journal.journal_path(cfg)) <= 600 + 400
    seqs = _all_seqs(cfg)
    assert seqs == list(range(1, len(seqs) + 1))
    assert verify.seal_findings(cfg, deep=True)[0] == []
    bad = _cfg(tmp_path / "b", CCT_JOURNAL_MAX_BYTES="lots")
    assert journal._max_bytes(bad) == journal.DEFAULT_MAX_BYTES
    assert journal.rotate_if_big(_cfg(tmp_path / "none")) is False  # no journal yet


def test_jrot_16_rotate_refuses_an_empty_or_missing_journal(tmp_path):
    cfg = _cfg(tmp_path)
    assert journal.rotate(cfg, force=True) is False  # nothing there
    os.makedirs(cfg.journal_dir)
    open(journal.journal_path(cfg), "wb").close()
    assert journal.rotate(cfg, force=True) is False  # empty file
    _fill(cfg, 1)
    assert journal.rotate(cfg) is False  # under the cap, not forced


def test_jrot_17_default_verify_never_opens_a_sealed_segment(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    for k in range(2):
        _fill(cfg, 3, start=k * 10)
        journal.rotate(cfg, force=True)
    monkeypatch.setattr(
        verify, "_segment_findings", lambda *a: pytest.fail("default verify opened a segment")
    )
    assert verify.seal_findings(cfg) == ([], 2)


@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("gone", [1, 2, 3])
def test_jrot_17b_verify_reports_a_missing_segment_with_and_without_deep(tmp_path, gone, deep):
    """Oldest (pruned to archive/), middle or newest: plain verify said INTACT for each."""
    cfg = _cfg(tmp_path)
    for k in range(3):
        _fill(cfg, 3, start=k * 10)
        journal.rotate(cfg, force=True)
    assert journal.prune(cfg, keep=2) == ["identity.000001.jsonl"]
    assert verify.seal_findings(cfg, deep=deep) == ([], 3)
    os.remove(journal.segment_path(cfg, gone, archived=gone == 1))
    want = f"segment {gone}: MISSING (not in journal/ or journal/archive/)"
    assert verify.seal_findings(cfg, deep=deep) == ([want], 3)


@pytest.mark.parametrize("deep", [False, True])
def test_jrot_17c_a_rotation_that_completes_during_verify_is_not_tamper(
    tmp_path, monkeypatch, deep
):
    """The seals are read, a healthy rotation completes, then the active file is read."""
    cfg = _cfg(tmp_path)
    _fill(cfg, 3)
    journal.rotate(cfg, force=True)
    _fill(cfg, 1, start=10)
    real, passes = verify._active_findings, []

    def rotated_first(*args):
        passes.append(1)
        if len(passes) == 1:
            journal.rotate(cfg, force=True)
            _fill(cfg, 1, start=20)
        return real(*args)

    monkeypatch.setattr(verify, "_active_findings", rotated_first)
    assert verify.seal_findings(cfg, deep=deep) == ([], 2)
    assert len(passes) == 2  # the first pass saw a mix of old and new, and was thrown away


def test_jrot_17d_a_prune_during_deep_verify_starts_it_over(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    for k in range(2):
        _fill(cfg, 3, start=k * 10)
        journal.rotate(cfg, force=True)
    real, moved = verify._segment_findings, []

    def pruned_first(path, seal):
        moved.extend(journal.prune(cfg, keep=1))  # segment 1 leaves between the look and the open
        return real(path, seal)

    monkeypatch.setattr(verify, "_segment_findings", pruned_first)
    assert verify.seal_findings(cfg, deep=True) == ([], 2)
    assert moved == ["identity.000001.jsonl"]


def test_jrot_17e_a_write_during_verify_is_not_a_truncated_journal(iso, monkeypatch):
    """An ordinary append and record write land between verify's two reads of the store."""
    cfg = iso.cfg
    mapping.upsert(cfg, iso.name("a"), cwd=iso.agent_root)
    real, late = ids.iter_raw_records, []

    def written_meanwhile(cfg_):
        monkeypatch.setattr(ids, "iter_raw_records", real)  # once: the write itself reads records
        late.append(mapping.upsert(cfg, iso.name("b"), cwd=iso.agent_root)["cct_uuid"])
        return real(cfg_)

    monkeypatch.setattr(ids, "iter_raw_records", written_meanwhile)
    assert verify._record_findings(cfg) == ([], [])
    assert len(late) == 1 and late[0] in dict(real(cfg))


def test_jrot_17f_a_seq_range_used_twice_is_named_as_that(tmp_path):
    cfg = _cfg(tmp_path)
    for k in range(2):
        _fill(cfg, 3, start=k * 10)
        journal.rotate(cfg, force=True)
    sp = journal.seals_path(cfg)
    body = open(sp, "rb").read()
    with open(sp, "wb") as fh:
        fh.write(body.replace(b'"first_seq": 5', b'"first_seq": 3'))
    problems, _n = verify.seal_findings(cfg)
    assert problems[0] == "seal 2: first_seq 3 != 5 — seq numbers were used twice between seals"


def test_jrot_18_prune_archives_old_segments_and_verify_still_checks_them(tmp_path):
    cfg = _cfg(tmp_path)
    for k in range(5):
        _fill(cfg, 3, start=k * 10)
        journal.rotate(cfg, force=True)
    moved = journal.prune(cfg, keep=2)
    assert moved == ["identity.000001.jsonl", "identity.000002.jsonl", "identity.000003.jsonl"]
    assert not os.path.exists(journal.segment_path(cfg, 1))
    assert os.path.exists(journal.segment_path(cfg, 1, archived=True))
    assert verify.seal_findings(cfg, deep=True) == ([], 5)  # found in archive/
    assert journal.prune(cfg, keep=2) == []  # idempotent
    # a segment the checkpoint does NOT subsume is never moved
    _fill(cfg, 3, start=90)
    journal.rotate(cfg, force=True)
    os.remove(journal.checkpoint_path(cfg))
    assert journal.prune(cfg, keep=0) == []
    cfg2 = _cfg(tmp_path / "e", CCT_JOURNAL_KEEP="x")
    _fill(cfg2, 3)
    journal.rotate(cfg2, force=True)
    assert journal.prune(cfg2) == []  # a bad env value falls back to the default keep


def test_jrot_19_cli_rotate_prune_and_deep_verify(iso):
    r = iso.run("journal", "rotate", check=None)
    assert r.returncode == 0 and "nothing to seal" in r.stdout
    assert iso.run("journal", "rotate", "x", check=None).returncode == EXIT_USAGE
    assert iso.run("journal", "prune", "--keep", "x", check=None).returncode == EXIT_USAGE
    assert iso.run("journal", "prune", "--bogus", check=None).returncode == EXIT_USAGE
    r = iso.run("journal", "prune", "--keep", "2", check=None)
    assert r.returncode == 0 and "0 sealed" in r.stdout
    assert iso.run("journal", "prune", check=None).returncode == 0
    assert iso.run("journal", "nope", check=None).returncode == EXIT_USAGE
    assert iso.run("verify", "chain", "--deep", check=None).returncode == 0
    assert iso.run("verify", "chain", "--bogus", check=None).returncode == EXIT_USAGE
    name = iso.name("rot")
    iso.write_mapping(name, uuid="u-rot")
    assert iso.run("journal", "rotate", check=None).returncode == 0


def test_jrot_20_verify_reports_a_broken_seal_chain_as_tamper(iso):
    cfg = iso.cfg
    _fill(cfg, 3)
    journal.rotate(cfg, force=True)
    _fill(cfg, 3, start=10)
    journal.rotate(cfg, force=True)
    out = iso.run("verify", "chain", "--deep", check=None)
    assert out.returncode == 0 and "seals: INTACT (2 sealed segment(s)" in out.stdout
    os.chmod(journal.segment_path(cfg, 1), 0o644)
    with open(journal.segment_path(cfg, 1), "ab") as fh:
        fh.write(b"\n")
    out = iso.run("verify", "chain", "--deep", check=None)
    assert out.returncode == EXIT_TAMPER and "sha256 MISMATCH" in out.stdout
    assert iso.run("verify", "chain", check=None).returncode == 0  # default does not re-hash
    os.remove(journal.segment_path(cfg, 1))
    out = iso.run("verify", "chain", check=None)  # ... but it does see that one is gone
    assert out.returncode == EXIT_TAMPER and "segment 1: MISSING" in out.stdout


def test_jrot_21_finish_interrupted_with_no_active_file_is_a_noop(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 3)
    journal.rotate(cfg, force=True)
    os.remove(journal.journal_path(cfg))  # sealed, renamed, header not yet written
    journal._finish_interrupted(cfg)  # must not raise or create anything
    assert not os.path.exists(journal.journal_path(cfg))


def test_jrot_22_finish_interrupted_rechecks_under_the_lock(tmp_path, monkeypatch):
    """Two writers saw the interrupted state; the second finds it finished under the lock."""
    cfg = _cfg(tmp_path)
    _fill(cfg, 3)
    real = journal._finish_seal
    monkeypatch.setattr(
        journal, "_finish_seal", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    with pytest.raises(OSError):
        journal.rotate(cfg, force=True)
    monkeypatch.setattr(journal, "_finish_seal", real)
    answers = iter([True, False])  # the unlocked peek says "interrupted", the locked one "done"
    monkeypatch.setattr(journal, "_is_interrupted", lambda c, s: next(answers))
    journal._finish_interrupted(cfg)
    assert not os.path.exists(journal.segment_path(cfg, 1))  # nothing was finished twice


def test_jrot_23_active_segment_must_start_right_after_the_last_seal(tmp_path):
    cfg = _cfg(tmp_path)
    _fill(cfg, 3)
    journal.rotate(cfg, force=True)
    act = journal.journal_path(cfg)
    body = open(act, "rb").read()  # read BEFORE the truncating open
    open(act, "wb").write(body.replace(b'{"seq": 5,', b'{"seq": 9,', 1))
    probs, _n = verify.seal_findings(cfg)
    assert any("starts at seq 9, expected 5" in p for p in probs)


def test_jrot_24_a_path_that_vanishes_under_the_lock_is_retried(tmp_path, monkeypatch):
    from cct import jsonio

    path = str(tmp_path / "j.jsonl")
    append_jsonl_seq(path, {"op": "x"})
    real = os.stat
    calls = {"n": 0}

    def flaky(p, *a, **k):
        if p == path and calls["n"] == 0:
            calls["n"] += 1
            raise FileNotFoundError(p)
        return real(p, *a, **k)

    monkeypatch.setattr(jsonio.os, "stat", flaky)
    assert append_jsonl_seq(path, {"op": "y"})[0] == 2
    assert calls["n"] == 1


def test_jrot_25_tail_and_next_seq_survive_a_missing_active_file(tmp_path):
    """Between the rename and the header there is no active file: the tail is the sealed tail and a
    raw append continues from it. Revert either -> RED."""
    cfg = _cfg(tmp_path)
    _fill(cfg, 3)
    journal.rotate(cfg, force=True)
    sealed = journal.sealed_tail(cfg)
    os.remove(journal.journal_path(cfg))
    assert journal.tail_seq(cfg) == sealed
    assert journal._append(cfg, {"op": "kill", "cct_uuid": "u0"}) == sealed + 1
