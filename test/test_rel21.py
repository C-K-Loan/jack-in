"""#21: the read-modify-write races that still lost updates (review B13, remaining items).

adopt's check-then-create, the opencode db snapshot, and the unlinked mapping lock file.
"""

import contextlib
import fcntl
import os
import sqlite3
import types

import pytest

pytestmark = pytest.mark.integration


def _lock_is_held(path: str) -> bool:
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def _stub_adopt_world(monkeypatch, adopt, uuid="u-1", live=False):
    from cct import resolve

    monkeypatch.setattr(adopt, "_resolve_target", lambda cfg, t: (uuid, "/x/jf", "claude", "/w"))
    monkeypatch.setattr(resolve, "live_owner_of_uuid", lambda world, u: None)
    monkeypatch.setattr(adopt, "_managed_uuids", lambda cfg, **k: {})
    monkeypatch.setattr(adopt, "_transcript_holder", lambda jf, proc: None)
    monkeypatch.setattr(adopt.transcripts, "scan_transcript", lambda jf: (None, None, "/w"))
    monkeypatch.setattr(adopt.transcripts, "derive_resume_cwd", lambda c, j, f: "/w")
    return types.SimpleNamespace(has_live=lambda n: live, mapping=lambda n: None)


def test_rel21_01_adopt_holds_one_lock_across_check_and_create(iso, monkeypatch):
    """The has_live/mapping checks and create_session are ONE critical section: two adopts
    (one uuid, or one --as name) both passed the checks and double-hosted. Revert the lock
    -> the probe inside create_session finds it free -> RED."""
    from cct import adopt

    world = _stub_adopt_world(monkeypatch, adopt)
    lock = os.path.join(iso.cfg.mon_dir, "adopt.lock")
    seen: list[bool] = []
    monkeypatch.setattr(adopt, "create_session", lambda *a, **k: seen.append(_lock_is_held(lock)))
    assert adopt.adopt(iso.cfg, world, "u-1", iso.name("a")) == 0
    assert seen == [True]
    assert not _lock_is_held(lock)  # released afterwards


def test_rel21_02_adopt_lock_released_on_refusal(iso, monkeypatch):
    from cct import adopt
    from cct.errors import CctError

    world = _stub_adopt_world(monkeypatch, adopt, live=True)
    with pytest.raises(CctError, match=r"a live session '.*' already exists"):
        adopt.adopt(iso.cfg, world, "u-1", iso.name("a"))
    assert not _lock_is_held(os.path.join(iso.cfg.mon_dir, "adopt.lock"))


def test_rel21_03_opencode_listing_reads_one_snapshot_of_the_live_db(iso, monkeypatch):
    """The LIVE db is read once, in one transaction (`safedb`), never db/-wal/-shm copied at
    three moments. A row living ONLY in the wal is still seen."""
    from cct import adopt, safedb

    d = iso.env["CCT_OPENCODE_DIR"]
    os.makedirs(d, exist_ok=True)
    db = os.path.join(d, "opencode.db")
    writer = sqlite3.connect(db)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT, slug TEXT, "
            "parent_id TEXT, time_archived INTEGER, time_updated INTEGER)"
        )
        writer.execute("INSERT INTO session VALUES ('s1', '/w', 'In WAL', '', NULL, NULL, 1000)")
        writer.commit()
        assert os.path.getsize(db + "-wal") > 0  # the row is not in the main db file yet
        opened: list[str] = []
        real = safedb.read

        def spy(target, *a, **k):
            opened.append(target)
            return real(target, *a, **k)

        monkeypatch.setattr(safedb, "read", spy)
        rows = adopt._opencode_adoptable(iso.cfg)
    finally:
        writer.close()
    assert [r["title"] for r in rows] == ["In WAL"]
    assert opened == [db]  # the LIVE db, once; no copy path


def test_rel21_04_rename_leaves_the_old_mapping_lock_file(iso):
    """Unlinking a flock file lets a waiter on the old inode and a new locker on a fresh file
    both hold 'the' lock. The sweep must not unlink `<old>.json.lock`."""
    from cct import mapping as mapping_mod
    from cct import rename

    old, new = iso.name("old"), iso.name("new")
    lock = mapping_mod.path(iso.cfg, old) + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a"):
        pass
    with contextlib.suppress(OSError):
        rename._sweep_satellites(iso.cfg, old, new)
    assert os.path.exists(lock)
