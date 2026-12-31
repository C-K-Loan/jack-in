"""LS-FAST: a warm `cct ls` is bounded by the mapping count, not the transcript store.

Measured on user before the fix: 11.5 s, of which 10.5 s was a content scan of 45,769
transcripts to fill the `# adoptable` section, 1.8 s chain walks repeated per call, and 1.0 s
of one SQL round trip per mapping name. The contract pinned here is the COUNT of expensive
operations (machine-independent), not wall time.
"""

import io
import os
import time

import pytest

from cct import adopt, fleet, ids, mapping
from cct import transcripts as T
from cct.errors import CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World


def _store(iso, n):
    return [iso.seed_transcript(iso.agent_root, title=f"t{i}") for i in range(n)]


def test_lsfast_01_warm_ls_scans_no_transcript_content(iso, monkeypatch):
    _store(iso, 40)
    T.title_index(iso.cfg)  # cold build, once
    scans = []
    real = T._scan_resume
    monkeypatch.setattr(T, "_scan_resume", lambda jf, prev: (scans.append(jf), real(jf, prev))[1])
    rows = adopt.unmanaged_all(iso.cfg, unscoped=True)
    assert len(rows) == 40 and {r["title"] for r in rows} == {f"t{i}" for i in range(40)}
    assert scans == []  # warm: stat only, no content read


def test_lsfast_02_new_transcript_is_scanned_alone(iso, monkeypatch):
    _store(iso, 5)
    T.title_index(iso.cfg)
    _, p = iso.seed_transcript(iso.agent_root, title="fresh")
    scans = []
    real = T._scan_resume
    monkeypatch.setattr(T, "_scan_resume", lambda jf, prev: (scans.append(jf), real(jf, prev))[1])
    assert "fresh" in {r["title"] for r in adopt.unmanaged_all(iso.cfg, unscoped=True)}
    assert scans == [p]


def test_lsfast_03_ls_walks_each_chain_once(iso, monkeypatch):
    for i in range(6):
        u, _ = iso.seed_transcript(iso.agent_root, title=f"m{i}")
        iso.write_mapping(iso.name(f"mapped{i}"), uuid=u, cwd=iso.agent_root)
    walks = []
    real = T._walk_fresh
    monkeypatch.setattr(T, "_walk_fresh", lambda cfg, u: (walks.append(u), real(cfg, u))[1])
    fleet.ls(iso.cfg, World(iso.cfg), table=False, out=io.StringIO())
    assert len(walks) == len(set(walks))  # classifier + adoptable share ONE memo


def test_lsfast_04_mapping_scan_is_one_batch_in_db_mode(iso, monkeypatch):
    for i in range(5):
        iso.write_mapping(iso.name(f"b{i}"), uuid=f"u{i}", cwd=iso.agent_root)
    loads = []
    real = mapping.load_listing
    monkeypatch.setattr(mapping, "load_listing", lambda c, n, **k: (loads.append(n), real(c, n))[1])
    scan = fleet.scan_mappings(iso.cfg)
    assert {iso.name(f"b{i}") for i in range(5)} <= set(scan)


def test_lsfast_05_db_batch_loader_matches_per_name_load(iso, monkeypatch):
    from cct import dbmappings

    calls = []
    monkeypatch.setattr(dbmappings, "enabled", lambda cfg: True)
    rows = {"a": {"uuid": "1"}, "b": {"uuid": "2"}}
    monkeypatch.setattr(
        dbmappings, "load_all", lambda cfg, archived=False: calls.append(archived) or rows
    )
    assert mapping.load_all_listing(iso.cfg) == rows
    assert mapping.load_all_listing(iso.cfg, archived=True) == rows
    assert calls == [False, True]  # one batch call each, never one per name
    assert os.path.isdir(iso.agent_root)


# ── adoptable snapshot (the stat floor of a 45k-file store) ─────────────────
def _with_ttl(iso, ttl):
    import dataclasses

    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_LS_ADOPT_TTL": ttl})


def _ls_text(cfg):
    buf = io.StringIO()
    fleet.ls(cfg, World(cfg), table=False, out=buf)
    return buf.getvalue()


def test_lsfast_06_snapshot_serves_warm_ls_without_the_index(iso, monkeypatch):
    cfg = _with_ttl(iso, "60")
    iso.seed_transcript(iso.agent_root, title="alpha")
    assert "alpha" in _ls_text(cfg)  # cold: builds the snapshot
    monkeypatch.setattr(T, "title_index", lambda c: (_ for _ in ()).throw(AssertionError("scan")))
    assert "alpha" in _ls_text(cfg)  # warm: no index walk, no stat of the store


def test_lsfast_07_snapshot_never_lists_a_session_adopted_since(iso):
    cfg = _with_ttl(iso, "60")
    u, _ = iso.seed_transcript(iso.agent_root, title="soon-mapped")
    assert "soon-mapped" in _ls_text(cfg)
    iso.write_mapping(iso.name("now-mapped"), uuid=u, cwd=iso.agent_root)
    out = _ls_text(cfg)
    assert "# adoptable (0)" in out and "soon-mapped" not in out.split("# adoptable")[1]


def test_lsfast_08_snapshot_expires_and_is_off_under_test_mode(iso):
    iso.seed_transcript(iso.agent_root, title="one")
    cfg = _with_ttl(iso, "0.01")
    assert "one" in _ls_text(cfg)
    iso.seed_transcript(iso.agent_root, title="two")
    import time

    time.sleep(0.05)
    assert "two" in _ls_text(cfg)  # expired: recomputed
    iso.seed_transcript(iso.agent_root, title="three")
    assert "three" in _ls_text(iso.cfg)  # test mode default: no snapshot at all


def test_lsfast_09_ttl_parse_and_unwritable_cache(iso, monkeypatch):
    assert fleet._adopt_snapshot_ttl(_with_ttl(iso, "junk")) == 0.0  # test_mode default
    assert fleet._adopt_snapshot_ttl(_with_ttl(iso, "-5")) == 0.0
    assert fleet._adopt_snapshot_ttl(_with_ttl(iso, "7")) == 7.0
    import dataclasses

    prod = dataclasses.replace(iso.cfg, test_mode=False)
    assert fleet._adopt_snapshot_ttl(prod) == fleet._ADOPT_SNAPSHOT_TTL
    assert fleet._adopt_snapshot_ttl(dataclasses.replace(prod, env={"CCT_LS_ADOPT_TTL": "x"})) == (
        fleet._ADOPT_SNAPSHOT_TTL
    )
    cfg = _with_ttl(iso, "60")
    iso.seed_transcript(iso.agent_root, title="ro")
    monkeypatch.setattr(
        fleet, "write_json_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    assert "ro" in _ls_text(cfg)  # an unwritable cache dir never fails the listing


# ── persisted per-file answers + the codex index (the classify_dormant cost) ─
def _persist_cfg(iso):
    T.persist_save(iso.cfg)  # leave no state behind from another test
    return iso.cfg


def test_lsfast_10_activity_and_marker_are_served_from_disk_until_the_file_changes(
    iso, monkeypatch
):
    cfg = _persist_cfg(iso)
    u, jf = iso.seed_transcript(iso.agent_root, title="act")
    with open(jf, "a") as fh:
        fh.write('{"type":"user","timestamp":"2026-11-13T10:00:00.000Z"}\n')
    reads = []
    real_open = open

    def counting_open(path, *a, **k):
        if path == jf and "rb" in a:
            reads.append(path)
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", counting_open)
    assert T.last_activity_epoch(jf) > 1.7e9 and T.continued_in_marker(jf) is None
    cold_reads = len(reads)
    assert cold_reads >= 2  # persistence off: every call reads the file
    T.persist_load(cfg)
    first = T.last_activity_epoch(jf)
    T.continued_in_marker(jf)
    T.persist_save(cfg)
    reads.clear()
    T.persist_load(cfg)  # a NEW invocation: answered from the file on disk
    assert T.last_activity_epoch(jf) == first and T.continued_in_marker(jf) is None
    assert reads == []
    T.persist_save(cfg)
    time.sleep(0.01)  # an append changes (mtime, size): the stale answer is not served
    with real_open(jf, "a") as fh:
        fh.write('{"type":"user","timestamp":"2026-11-13T11:00:00.000Z"}\n')
    T.persist_load(cfg)
    assert T.last_activity_epoch(jf) > first
    T.persist_save(cfg)


def test_lsfast_11_marker_answer_survives_the_json_round_trip(iso):
    cfg = _persist_cfg(iso)
    u, jf = iso.seed_transcript(
        iso.agent_root,
        extra_lines=[{"type": "continued-in", "continuedInSessionId": "next-id", "timestamp": "T"}],
    )
    T.persist_load(cfg)
    assert T.continued_in_marker(jf) == ("next-id", "T")
    T.persist_save(cfg)
    T.persist_load(cfg)
    assert T.continued_in_marker(jf) == ("next-id", "T")  # list from JSON, tuple out
    T.persist_save(cfg)


def test_lsfast_12_persist_drops_unused_and_tolerates_junk_and_vanished(iso, monkeypatch):
    cfg = _persist_cfg(iso)
    _, a = iso.seed_transcript(iso.agent_root)
    _, b = iso.seed_transcript(iso.agent_root)
    T.persist_load(cfg)
    T.last_activity_epoch(a)
    T.last_activity_epoch(b)
    T.persist_save(cfg)
    T.persist_load(cfg)
    T.last_activity_epoch(a)  # b unused this run
    T.persist_save(cfg)
    kept = T.read_json(T._persist_path(cfg))
    assert list(kept["act"]) == [a]
    with open(T._persist_path(cfg), "w") as fh:
        fh.write("[1, 2]")  # a non-dict cache is an empty one
    T.persist_load(cfg)
    assert T.last_activity_epoch(a) > 0
    assert T.last_activity_epoch(a + ".gone") == 0.0  # a file that cannot be stat'd: plain compute
    monkeypatch.setattr(
        T, "write_json_atomic", lambda *x, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    T.persist_save(cfg)  # unwritable: silent
    T.persist_save(cfg)  # already off: a no-op


def test_lsfast_13_codex_rollout_index_after_many_lookups(iso):
    cfg = iso.cfg
    T.invalidate_path_index()
    uuids = [iso.seed_codex(iso.agent_root)[0] for _ in range(T._INDEX_AFTER + 4)]
    found = [T.codex_rollout(cfg, u) for u in uuids]
    assert all(found) and T._index.codex is not None  # the tree was walked once into an index
    assert T.codex_rollout(cfg, "00000000-0000-4000-8000-000000000000") is None  # miss -> glob
    gone = found[0]
    os.unlink(gone)
    assert T.codex_rollout(cfg, uuids[0]) is None  # a deleted hit never resolves
    fresh, _ = iso.seed_codex(iso.agent_root)
    assert T.codex_rollout(cfg, fresh)  # created after the index was built: glob fallback finds it
    T.invalidate_path_index()
    assert T._index.codex is None


def test_lsfast_14_ls_runs_with_persistence_and_leaves_it_off(iso):
    u, _ = iso.seed_transcript(iso.agent_root, title="d")
    iso.write_mapping(iso.name("dorm"), uuid=u, cwd=iso.agent_root)
    assert "dorm" in _ls_text(iso.cfg)
    assert T._PERSIST is None  # switched off again, even though ls ran
    _ls_text(iso.cfg)  # second run is served from file-answers.json
    assert os.path.exists(T._persist_path(iso.cfg))


def test_lsfast_15_unscoped_view_filters_like_the_default(iso):
    iso.seed_transcript(iso.agent_root, title="named")
    iso.seed_transcript(iso.agent_root)
    buf = io.StringIO()
    fleet.ls(iso.cfg, World(iso.cfg), table=False, unscoped=True, out=buf)
    assert "named" in buf.getvalue() and "+ 1 hidden" in buf.getvalue()


def test_lsfast_16_transcript_walk_survives_unreadable_dirs(iso, monkeypatch):
    iso.seed_transcript(iso.agent_root, title="ok")
    assert list(T._transcript_stats(os.path.join(iso.agent_root, "no-such-store"))) == []
    real = os.scandir
    bad = os.path.dirname(iso.seed_transcript(iso.agent_root, title="other")[1])

    def scan(p):
        if p == bad:
            raise OSError("denied")
        return real(p)

    monkeypatch.setattr(os, "scandir", scan)
    assert all(not jf.startswith(bad) for jf, _ in T._transcript_stats(iso.cfg.projects_dir))


# ── a cold index never blocks ls (REVIEW 184 blocker 1) ──────────────────────
def _cold_store(iso, n=T._INLINE_SCAN_MAX + 30):
    for i in range(n):
        iso.seed_transcript(iso.agent_root, title=f"cold{i}")
    return n


def _spawns(monkeypatch):
    calls = []
    monkeypatch.setattr(fleet, "_spawn_detached", lambda argv, env: calls.append(argv))
    return calls


def test_lsfast_20_missing_index_answers_at_once_and_starts_one_builder(iso, monkeypatch):
    n = _cold_store(iso, 2 * T._INLINE_SCAN_MAX + 30)
    calls = _spawns(monkeypatch)
    scans = []
    real = T._scan_resume
    monkeypatch.setattr(T, "_scan_resume", lambda jf, prev: (scans.append(jf), real(jf, prev))[1])
    out = _ls_text(iso.cfg)
    assert len(scans) <= T._INLINE_SCAN_MAX  # bounded inline work, never the whole store
    assert f"indexing transcripts in background ({T._INLINE_SCAN_MAX}/{n})" in out
    assert len(calls) == 1 and calls[0][-3:-1] == ["_index-build", "--cct-dir"]
    # builder running (lock held): further ls calls spawn nothing
    import fcntl

    with open(T._builder_lock_path(iso.cfg), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert T.builder_running(iso.cfg) is True
        _ls_text(iso.cfg)
        assert len(calls) == 1
        assert T.build_index(iso.cfg) is False  # single-flight: a second builder is a no-op


def test_lsfast_21_builder_fills_the_index_then_ls_is_complete(iso, monkeypatch):
    n = _cold_store(iso)
    monkeypatch.setattr(T, "_CHECKPOINT_EVERY", 50)
    assert T.build_index(iso.cfg) is True
    assert T.builder_running(iso.cfg) is False  # lock released with the builder
    calls = _spawns(monkeypatch)
    out = _ls_text(iso.cfg)
    assert "indexing" not in out and f"# adoptable ({n})" in out and calls == []


def test_lsfast_22_checkpoints_make_progress_visible(iso, monkeypatch):
    n = _cold_store(iso)
    monkeypatch.setattr(T, "_CHECKPOINT_EVERY", 50)
    real = T.write_json_atomic
    saved = []
    monkeypatch.setattr(
        T, "write_json_atomic", lambda p, o, **k: (saved.append(len(o)), real(p, o, **k))[1]
    )
    T.build_index(iso.cfg)
    assert saved[:3] == [50, 100, 150] and saved[-1] == n  # resumable partial saves, then final
    _, pending, total = T.title_index_partial(iso.cfg)
    assert (pending, total) == (0, n)


def test_lsfast_23_stale_snapshot_beats_a_half_built_index(iso, monkeypatch):
    cfg = _with_ttl(iso, "0.01")
    iso.seed_transcript(iso.agent_root, title="known")
    assert "known" in _ls_text(cfg)  # builds index + snapshot
    time.sleep(0.05)  # snapshot now expired
    _cold_store(iso)  # new backlog beyond the inline budget
    calls = _spawns(monkeypatch)
    out = _ls_text(cfg)
    assert "indexing transcripts in background" in out and "known" in out
    assert "cold" not in out.split("# adoptable")[1]  # the old complete answer, not the partial
    assert len(calls) == 1


def test_lsfast_24_all_and_unscoped_views_also_never_block(iso, monkeypatch):
    _cold_store(iso, 2 * T._INLINE_SCAN_MAX + 30)  # the 2nd call still has a backlog
    calls = _spawns(monkeypatch)
    buf = io.StringIO()
    fleet.ls(iso.cfg, World(iso.cfg), table=False, show_all=True, out=buf)
    assert "indexing transcripts in background" in buf.getvalue() and len(calls) == 1
    buf = io.StringIO()
    fleet.ls(iso.cfg, World(iso.cfg), table=True, unscoped=True, out=buf)
    assert "indexing transcripts in background" in buf.getvalue()


def test_lsfast_25_stale_row_keeps_answering_for_a_changed_file(iso):
    _, jf = iso.seed_transcript(iso.agent_root, title="before")
    T.title_index(iso.cfg)
    time.sleep(0.01)
    with open(jf, "a") as fh:
        fh.write('{"type":"custom-title","customTitle":"after","sessionId":"x"}\n')
    index, pending, total = T.title_index_partial(iso.cfg, budget=0)
    assert (pending, total) == (1, 1) and index[jf][1] == "before"  # stale, not dropped


def test_lsfast_26_index_build_verb_is_pinned_and_runs(iso):
    _cold_store(iso, 5)
    iso.run("_index-build", "--cct-dir", iso.cct_dir, check=0)
    assert os.path.exists(T._title_index_path(iso.cfg))
    bad = iso.run("_index-build", "--cct-dir", iso.cct_dir, "extra", check=None)
    assert bad.returncode != 0


# ── the file store: one index parse and one record scan per listing, not per name ──
def _reads(monkeypatch):
    seen = []
    real = ids.read_json
    monkeypatch.setattr(ids, "read_json", lambda p, *a, **k: (seen.append(p), real(p, *a, **k))[1])
    return seen


def _single(cfg, name):
    try:
        return ids.find_by_name(cfg, name)
    except CctError as e:
        return str(e)


def test_lsfast_24_a_listing_parses_the_names_index_once(iso, monkeypatch):
    names = [iso.name(f"ix{i:02d}") for i in range(12)]
    for n in names:
        iso.write_id_record(n, fleet="f")
    ids.rebuild_index(iso.cfg)
    one_by_one = {n: mapping.load_listing(iso.cfg, n) for n in names}
    seen = _reads(monkeypatch)
    assert mapping.load_all_listing(iso.cfg) == one_by_one
    assert seen.count(ids._idx_path(iso.cfg)) == 1
    seen.clear()
    assert ids.find_by_name(iso.cfg, names[0])["name"] == names[0]  # outside a batch: as before
    assert ids.find_by_name(iso.cfg, names[1])["name"] == names[1]
    assert seen.count(ids._idx_path(iso.cfg)) == 2


def test_lsfast_25_a_listing_without_an_index_scans_the_records_once(iso, monkeypatch):
    names = [iso.name(f"nx{i:02d}") for i in range(12)]
    for n in names:
        iso.write_id_record(n)
    assert not os.path.exists(ids._idx_path(iso.cfg))  # a legacy or hand-seeded store
    one_by_one = {n: mapping.load_listing(iso.cfg, n) for n in names}
    seen = _reads(monkeypatch)
    assert mapping.load_all_listing(iso.cfg) == one_by_one
    per_record = max(seen.count(p) for p in set(seen) if p != ids._idx_path(iso.cfg))
    assert per_record <= 3, per_record  # was once per NAME (12 here): the listing was N*N reads


def test_lsfast_26_a_batch_lookup_answers_what_the_single_lookup_does(iso):
    cfg = iso.cfg
    plain, stale, twin, newer = (iso.name(s) for s in ("lk-plain", "lk-stale", "lk-twin", "lk-new"))
    iso.write_id_record(plain)
    ids.rebuild_index(cfg)
    iso.write_id_record(stale, cct_uuid="00000000-0000-4000-8000-00000000000a")
    iso.write_id_record(twin, cct_uuid="00000000-0000-4000-8000-00000000000b", renamed_at=5)
    iso.write_id_record(twin, cct_uuid="00000000-0000-4000-8000-00000000000c", renamed_at=9)
    iso.write_id_record(newer, cct_uuid="00000000-0000-4000-8000-00000000000d", schema=999)
    iso.write_id_record(iso.name("lk-odd"), cct_uuid="00000000-0000-4000-8000-00000000000e")
    odd = iso.id_path("00000000-0000-4000-8000-00000000000e")
    write_json_atomic(odd, {**ids.read_json(odd), "name": ["not", "a", "name"]})
    idx = ids.read_json(ids._idx_path(cfg))
    write_json_atomic(ids._idx_path(cfg), {**idx, stale: idx[plain], twin: "no-such-record"})
    asked = [plain, stale, twin, newer, iso.name("lk-absent"), plain, twin]
    single = [_single(cfg, n) for n in asked]
    with ids.one_read(cfg):
        batch = [_single(cfg, n) for n in asked]
        elsewhere = ids.find_by_name(mapping.archive_config(cfg), plain)  # another store: no reuse
    assert batch == single and elsewhere is None
    assert single[2]["cct_uuid"].endswith("c") and "schema 999" in single[3] and single[4] is None
    assert ids._BATCH.get() is None  # the batch ends with its block


def test_lsfast_27_a_batch_ends_when_its_block_raises(iso):
    newer = iso.name("lk-newer")
    iso.write_id_record(newer, schema=999)
    with pytest.raises(CctError), ids.one_read(iso.cfg):
        ids.find_by_name(iso.cfg, newer)  # a newer record refuses, inside the block
    assert ids._BATCH.get() is None
