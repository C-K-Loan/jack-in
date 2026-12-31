"""BKP section — backup (add-only hardlink snapshots) (TEST_SPEC §18)."""

import os

import pytest

pytestmark = pytest.mark.integration


def run_backup(iso, stamp, dest=None):
    args = ["backup"] + (["--dest", dest] if dest else [])
    return iso.run(*args, env={"CCT_TEST_BACKUP_STAMP": stamp}, check=None)


def seed_state(iso):
    # a mapping + a bus line so there's something to snapshot
    iso.write_mapping(iso.name("s1"), uuid="11111111-1111-4111-8111-111111111111")
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "messages.jsonl"), "a") as fh:
        fh.write(
            '{"ts":"t","from":"a","to":"b","project":"p",'
            '"priority":"normal","kind":"send","text":"hi"}\n'
        )


def test_bkp_01_hardlink_unchanged_copy_changed(iso):
    seed_state(iso)
    dest = os.path.join(iso.cct_dir, "backups")
    assert run_backup(iso, "20260101-000000").returncode == 0
    m1 = os.path.join(dest, "snap-20260101-000000", "sessions", iso.name("s1") + ".json")
    assert os.path.isfile(m1)
    ino1 = os.stat(m1).st_ino
    # run 2: unchanged mapping -> SAME inode (hardlink); change the bus -> copied
    with open(os.path.join(iso.cct_dir, "messages.jsonl"), "a") as fh:
        fh.write(
            '{"ts":"t2","from":"c","to":"d","project":"p",'
            '"priority":"normal","kind":"send","text":"more"}\n'
        )
    assert run_backup(iso, "20260102-000000").returncode == 0
    m2 = os.path.join(dest, "snap-20260102-000000", "sessions", iso.name("s1") + ".json")
    assert os.stat(m2).st_ino == ino1  # unchanged -> hardlinked


def test_bkp_02_add_only_never_deletes(iso):
    seed_state(iso)
    run_backup(iso, "20260101-000000")
    # delete a source file, snapshot again -> older snapshot still has it
    os.unlink(iso.mapping_path(iso.name("s1")))
    run_backup(iso, "20260102-000000")
    old = os.path.join(
        iso.cct_dir, "backups", "snap-20260101-000000", "sessions", iso.name("s1") + ".json"
    )
    assert os.path.isfile(old)  # never deleted from history


def test_bkp_03_missing_dest_refuses_loudly(iso):
    seed_state(iso)
    r = run_backup(iso, "20260101-000000", dest="/nonexistent-mount/backups/x")
    assert r.returncode != 0
    assert "does not exist" in r.stderr and "Refusing" in r.stderr


def test_bkp_04_interrupted_quarantined(iso):
    seed_state(iso)
    dest = os.path.join(iso.cct_dir, "backups")
    os.makedirs(dest, exist_ok=True)
    # a leftover .partial from a killed run must not be mistaken for complete;
    # a fresh run under the SAME stamp refuses (add-only), next stamp completes
    os.makedirs(os.path.join(dest, "snap-20260101-000000.partial"))
    r = run_backup(iso, "20260101-000000")
    assert r.returncode != 0 and "already exists" in r.stderr
    # a partial is never a valid snapshot (no plain snap- dir)
    assert not os.path.isdir(os.path.join(dest, "snap-20260101-000000"))
    assert run_backup(iso, "20260102-000000").returncode == 0  # next run fine


def test_bkp_05_scope(iso):
    seed_state(iso)
    run_backup(iso, "20260101-000000")
    snap = os.path.join(iso.cct_dir, "backups", "snap-20260101-000000")
    assert os.path.isdir(os.path.join(snap, "sessions"))  # mappings
    assert os.path.isfile(os.path.join(snap, "messages.jsonl"))  # bus


# ── DESLOP-9a0: parity pins for the cct/backup.py header ────────────────────
def _snap(iso, stamp, dest=None):
    return os.path.join(dest or os.path.join(iso.cct_dir, "backups"), f"snap-{stamp}")


def _put(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _ino(path):
    return os.stat(path).st_ino


def _direct(cfg, stamp, dest):
    import io

    from cct import backup

    out = io.StringIO()
    snap = backup.backup(cfg, None, stamp=stamp, dest=dest, out=out)
    return snap, out.getvalue()


def test_bkp_07_changed_file_is_copied_not_linked(iso):
    # bkp_01 pins the hardlink half only; this pins the copy half. Fix-revert:
    # hardlink whenever a previous file exists (skip _same) and the second
    # snapshot shares the first one's stale bus inode.
    seed_state(iso)
    bus = os.path.join(iso.cct_dir, "messages.jsonl")
    assert run_backup(iso, "20260101-000000").returncode == 0
    with open(bus, "a") as fh:
        fh.write('{"ts":"t2"}\n')
    assert run_backup(iso, "20260102-000000").returncode == 0
    b1 = os.path.join(_snap(iso, "20260101-000000"), "messages.jsonl")
    b2 = os.path.join(_snap(iso, "20260102-000000"), "messages.jsonl")
    assert _ino(b1) != _ino(b2)
    with open(b2) as f2, open(bus) as fs:
        assert f2.read() == fs.read()
    with open(b1) as f1:
        assert len(f1.read().splitlines()) == 1  # the older snapshot is untouched


def test_bkp_08_scope_is_exactly_five_sources(iso):
    # Sources: map_dir, hb_dir, status_dir, mon_dir (directories) and the bus
    # (a file). Keys, tokens, the account map and the backups dir itself are
    # NOT snapshotted; an empty source dir is still recreated.
    seed_state(iso)
    _put(os.path.join(iso.cct_dir, "heartbeats", "hb.json"), "{}")
    os.makedirs(os.path.join(iso.cct_dir, "status"), exist_ok=True)  # empty
    _put(os.path.join(iso.cct_dir, "monitor", "m.log"), "x")
    _put(os.path.join(iso.cct_dir, "keys", "k"), "secret")
    _put(os.path.join(iso.cct_dir, "tokens", "t"), "secret")
    _put(os.path.join(iso.cct_dir, "fleet-accounts.json"), "{}")
    assert run_backup(iso, "20260101-000000").returncode == 0
    snap = _snap(iso, "20260101-000000")
    assert sorted(os.listdir(snap)) == [
        "heartbeats",
        "messages.jsonl",
        "monitor",
        "sessions",
        "status",
    ]
    assert os.listdir(os.path.join(snap, "status")) == []
    assert os.path.isfile(os.path.join(snap, "heartbeats", "hb.json"))
    assert os.path.isfile(os.path.join(snap, "monitor", "m.log"))


def test_bkp_08b_the_pane_less_inboxes_and_the_send_ledger_are_taken(iso):
    files = ["headless/call.jsonl", "headless/archive/call.jsonl", "sends/aa.json"]
    files += ["sends/spool/u.json", "sends/archive/bb/bb.json", "sends/archive/bb/bb.json.1"]
    for name in files:
        _put(os.path.join(iso.cct_dir, name), name)
    _put(os.path.join(iso.cct_dir, "headless", "call.jsonl.lock"), "")
    assert run_backup(iso, "20260101-000000").returncode == 0
    snap = _snap(iso, "20260101-000000")
    for name in files:
        with open(os.path.join(snap, name)) as fh:
            assert fh.read() == name
    assert not os.path.exists(os.path.join(snap, "headless", "call.jsonl.lock"))


@pytest.mark.parametrize("store", ["inbox", "headless", "sends"])
def test_bkp_08c_what_is_archived_during_the_snapshot_is_in_it(iso, monkeypatch, store):
    from cct import backup, config

    cfg = config.Config.from_env(dict(iso.env))
    root = os.path.join(cfg.cct_dir, store)
    live, kept = os.path.join(root, "x.jsonl"), os.path.join(root, "archive", "x.jsonl")
    _put(live, "the row")
    _put(os.path.join(root, "archive", "older.jsonl"), "older")
    listdir, copy = os.listdir, backup._snapshot_path

    def archive_first(path):  # the worst order a file system may list them in
        return sorted(listdir(path), key="archive".__ne__)

    def moves_meanwhile(src, *rest):
        copy(src, *rest)
        if os.path.dirname(src) == root and os.path.exists(live):  # after its first entry
            os.rename(live, kept)

    monkeypatch.setattr(os, "listdir", archive_first)
    monkeypatch.setattr(backup, "_snapshot_path", moves_meanwhile)
    snap, _ = _direct(cfg, "20260101-000000", os.path.join(iso.cct_dir, "backups"))
    found = [os.path.join(d, f) for d, _, fs in os.walk(os.path.join(snap, store)) for f in fs]
    assert any(open(p).read() == "the row" for p in found)


def test_bkp_09_source_kind_must_match(iso):
    # The four dir sources count only when they are directories, the bus only
    # when it is a regular file: a directory at the bus path and a file at a
    # dir-source path are both skipped.
    from cct import config

    bus_dir = os.path.join(iso.state_dir, "busdir")
    _put(os.path.join(bus_dir, "inner.jsonl"), "{}")
    hb_file = os.path.join(iso.state_dir, "hbfile")
    _put(hb_file, "not a dir")
    cfg = config.Config.from_env(dict(iso.env, CCT_BUS=bus_dir, CCT_HB_DIR=hb_file))
    _put(os.path.join(cfg.map_dir, "m.json"), "{}")
    snap, _ = _direct(cfg, "20260101-000000", os.path.join(iso.cct_dir, "backups"))
    assert sorted(os.listdir(snap)) == ["sessions"]


def test_bkp_10_placement_relative_to_cct_dir_else_basename(iso):
    # Under CCT_DIR a source keeps its path relative to CCT_DIR (nested dirs
    # and a nested bus file included); anything else, including a sibling that
    # merely shares CCT_DIR as a string prefix, lands under its basename (a
    # trailing "/" in the env value is stripped first) and nothing is written
    # outside the snapshot.
    from cct import config

    hb = os.path.join(iso.cct_dir, "state", "hb")
    bus = os.path.join(iso.cct_dir, "sub", "bus.jsonl")
    mon = iso.cct_dir + "-ext" + os.sep + "mon" + os.sep
    _put(os.path.join(hb, "h.json"), "{}")
    _put(bus, "{}\n")
    _put(os.path.join(mon, "m.log"), "x")
    cfg = config.Config.from_env(dict(iso.env, CCT_HB_DIR=hb, CCT_BUS=bus, CCT_MON_DIR=mon))
    dest = os.path.join(iso.cct_dir, "backups")
    snap, _ = _direct(cfg, "20260101-000000", dest)
    assert os.path.isfile(os.path.join(snap, "state", "hb", "h.json"))
    assert os.path.isfile(os.path.join(snap, "sub", "bus.jsonl"))
    assert os.path.isfile(os.path.join(snap, "mon", "m.log"))
    assert sorted(os.listdir(dest)) == ["snap-20260101-000000"]


def test_bkp_11_prev_is_greatest_complete_snap_name(iso):
    # The hardlink source is the lexicographically greatest dest entry named
    # snap-* that does not end in .partial. A newer-sorting .partial and a
    # non-snap entry, each holding an identical copy, are never used.
    import shutil

    from cct import config

    cfg = config.Config.from_env(iso.env)
    dest = os.path.join(iso.cct_dir, "backups")
    src = os.path.join(cfg.map_dir, "f.json")
    _put(src, "v1")
    _direct(cfg, "20260101-000000", dest)
    _put(src, "v2-longer")
    s2, _ = _direct(cfg, "20260102-000000", dest)
    for decoy in ("snap-20260109-000000.partial", "zzz"):
        os.makedirs(os.path.join(dest, decoy, "sessions"))
        shutil.copy2(src, os.path.join(dest, decoy, "sessions", "f.json"))
    s3, out3 = _direct(cfg, "20260103-000000", dest)
    assert _ino(os.path.join(s3, "sessions", "f.json")) == _ino(
        os.path.join(s2, "sessions", "f.json")
    )
    assert out3 == f"cct backup: snapshot {s3} (hardlinked unchanged from snap-20260102-000000)\n"


def test_bkp_12_unchanged_means_same_size_and_mtime_ns(iso):
    # _same compares st_size and st_mtime_ns (COR: it was int(st_mtime), which hardlinked
    # STALE bytes for a same-size edit inside one second): any mtime move or a size change
    # is changed, and a same-size edit with the mtime restored is NOT detected (content is
    # never read), so the new snapshot links the stale bytes. This is a CHANGE-DETECTOR,
    # not a contract: it pins a heuristic limit, and strengthening _same (ctime, ino or a
    # content hash) is expected to change this expectation on purpose.
    from cct import config

    cfg = config.Config.from_env(iso.env)
    dest = os.path.join(iso.cct_dir, "backups")
    n = 1_700_000_000
    d = cfg.map_dir
    _put(os.path.join(d, "frac"), "aa", n + 0.1)
    _put(os.path.join(d, "sec"), "aa", n)
    _put(os.path.join(d, "size"), "aa", n)
    _put(os.path.join(d, "content"), "aa", n)
    s1, _ = _direct(cfg, "20260101-000000", dest)
    _put(os.path.join(d, "frac"), "aa", n + 0.9)
    _put(os.path.join(d, "sec"), "aa", n + 1)
    _put(os.path.join(d, "size"), "aaa", n)
    _put(os.path.join(d, "content"), "bb", n)
    s2, _ = _direct(cfg, "20260102-000000", dest)

    def linked(name):
        return _ino(os.path.join(s1, "sessions", name)) == _ino(os.path.join(s2, "sessions", name))

    assert not linked("frac")  # a sub-second move is a change now (COR)
    assert not linked("sec")
    assert not linked("size")
    assert linked("content")
    with open(os.path.join(s2, "sessions", "content")) as fh:
        assert fh.read() == "aa"


def test_bkp_13_only_a_regular_prev_file_is_a_link_candidate(iso):
    # A path that was a directory in the previous snapshot and is a file now is
    # copied, even when the file's size and mtime equal the old directory's.
    from cct import config

    cfg = config.Config.from_env(iso.env)
    dest = os.path.join(iso.cct_dir, "backups")
    x = os.path.join(cfg.map_dir, "x")
    _put(os.path.join(x, "inner"), "i")
    s1, _ = _direct(cfg, "20260101-000000", dest)
    old = os.path.join(s1, "sessions", "x")
    st = os.stat(old)
    os.unlink(os.path.join(x, "inner"))
    os.rmdir(x)
    _put(x, "y" * st.st_size, st.st_mtime)
    s2, _ = _direct(cfg, "20260102-000000", dest)
    new = os.path.join(s2, "sessions", "x")
    assert os.path.isfile(new)
    assert os.path.getsize(new) == st.st_size


def test_bkp_14_dest_resolution(iso):
    # dest = --dest, else CCT_BACKUP_DIR. Only the PARENT must exist: dest is
    # created. A trailing slash is ignored, and a bare relative --dest has the
    # parent "/" and resolves against the cwd.
    seed_state(iso)
    os.makedirs(os.path.join(iso.state_dir, "vol"))
    custom = os.path.join(iso.state_dir, "vol", "bk")
    r = iso.run(
        "backup", env={"CCT_TEST_BACKUP_STAMP": "20260101-000000", "CCT_BACKUP_DIR": custom}
    )
    assert r.returncode == 0, r.stderr
    assert os.path.isdir(_snap(iso, "20260101-000000", custom))
    slashed = os.path.join(iso.state_dir, "vol", "bk2") + "/"
    assert run_backup(iso, "20260102-000000", dest=slashed).returncode == 0
    assert os.path.isdir(_snap(iso, "20260102-000000", slashed))
    r = iso.run(
        "backup",
        "--dest",
        "relbk",
        cwd=iso.state_dir,
        env={"CCT_TEST_BACKUP_STAMP": "20260103-000000"},
    )
    assert r.returncode == 0, r.stderr
    assert os.path.isdir(os.path.join(iso.state_dir, "relbk", "snap-20260103-000000"))


def test_bkp_15_missing_parent_refuses_rc3_writes_nothing(iso):
    seed_state(iso)
    parent = os.path.join(iso.state_dir, "unmounted")
    r = run_backup(iso, "20260101-000000", dest=os.path.join(parent, "bk"))
    assert r.returncode == 3
    assert r.stdout == ""
    assert r.stderr == (
        f"cct backup: destination parent '{parent}' does not exist "
        "(is the backup volume mounted?). Refusing — nothing written.\n"
    )
    assert not os.path.exists(parent)


def test_bkp_16_same_stamp_complete_snapshot_refuses(iso):
    # rc 3 is DEFECTS D6 (a permanent refusal on the retryable code). This pins
    # today's code so the D6 behavior unit changes it on purpose.
    seed_state(iso)
    assert run_backup(iso, "20260101-000000").returncode == 0
    snap = _snap(iso, "20260101-000000")
    before = sorted(os.listdir(os.path.join(snap, "sessions")))
    iso.write_mapping(iso.name("s2"), uuid="22222222-2222-4222-8222-222222222222")
    r = run_backup(iso, "20260101-000000")
    assert r.returncode == 3
    assert r.stderr == (
        "cct backup: snapshot '20260101-000000' already exists — refusing "
        "to overwrite (backup is add-only)\n"
    )
    assert sorted(os.listdir(os.path.join(snap, "sessions"))) == before
    assert not os.path.exists(snap + ".partial")


def test_bkp_17_failed_run_stays_partial(iso):
    # A run that dies mid-walk (an I/O error on one file, injected through the
    # CCT_TEST_BACKUP_FAIL_ON hook; cli maps OSError to rc 3) leaves snap-<stamp>.partial,
    # never snap-<stamp>; the next run ignores it as a hardlink source. A dangling
    # symlink, which used to be the injector here, is now SKIPPED and named (COR): a stale
    # link would otherwise have failed every backup until someone found it.
    seed_state(iso)
    dangling = os.path.join(iso.cct_dir, "sessions", "dangling.json")
    os.symlink(os.path.join(iso.state_dir, "no-such-target"), dangling)
    with open(os.path.join(iso.cct_dir, "sessions", "doomed.json"), "w") as fh:
        fh.write("{}")
    r = iso.run(
        "backup",
        env={"CCT_TEST_BACKUP_STAMP": "20260101-000000", "CCT_TEST_BACKUP_FAIL_ON": "doomed.json"},
        check=None,
    )
    assert r.returncode == 3
    assert "filesystem error" in r.stderr
    snap = _snap(iso, "20260101-000000")
    assert os.path.isdir(snap + ".partial")
    assert not os.path.exists(snap)
    os.unlink(os.path.join(iso.cct_dir, "sessions", "doomed.json"))
    r = run_backup(iso, "20260102-000000")
    assert r.returncode == 0
    assert "skipped" in r.stderr and "dangling.json" in r.stderr
    assert r.stderr.endswith(f"cct backup: snapshot {_snap(iso, '20260102-000000')}\n")
    assert not os.path.lexists(
        os.path.join(_snap(iso, "20260102-000000"), "sessions", "dangling.json")
    )


def test_bkp_18_cli_output_and_utc_stamp(iso):
    # Without the test hook the stamp is the UTC time, %Y%m%d-%H%M%S, so name
    # order is time order. The one result line goes to stderr; stdout is empty.
    import re
    import time

    seed_state(iso)
    lo = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    r = iso.run("backup")
    hi = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    dest = os.path.join(iso.cct_dir, "backups")
    (name,) = os.listdir(dest)
    assert re.fullmatch(r"snap-\d{8}-\d{6}", name)
    assert lo <= name[len("snap-") :] <= hi
    assert r.stderr == f"cct backup: snapshot {os.path.join(dest, name)}\n"
