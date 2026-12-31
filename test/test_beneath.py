"""P0: a link a boxed agent plants in its own /state never makes the host read another file.

Fakes only: every "key", "private transcript" and org home here is a file this test wrote under
its own temp dir. Nothing under the real /home, ~/.cct or ~/.claude is looked at.
"""

import json
import os
import sqlite3
from pathlib import Path
from types import ModuleType

import pytest

from cct import beneath, db, dbq, lifecycle, opencodeid
from cct import transcriptbackup as tb
from cct import transcriptstore as ts
from cct.config import Config


def _sqlite_with(connect):
    """beneath's own `sqlite3` with only `connect` replaced: patching the shared module would also
    hand the stand-in to coverage, whose data file is sqlite too (the gate's workers crashed)."""
    fake = ModuleType("sqlite3")
    fake.__dict__.update(vars(sqlite3))
    fake.connect = connect
    return fake


HOST_TEXT = "FAKE-HOST-TEXT"
ID = "00000000-0000-0000-0000-0000000000d4"


@pytest.fixture
def cell(iso, tmp_path, monkeypatch):
    """(cfg, the state dir of one fake cell with a codex rollout, a folder outside it)."""
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
        CCT_ORG_STATE_GLOB=str(tmp_path / "home" / "cct-org-*" / "state"),
    )
    cfg = Config.from_env(iso.env)
    db.init(cfg)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    state = tmp_path / "home" / "cct-org-acme" / "state"
    (state / ".codex/sessions/2026").mkdir(parents=True)
    (state / ".codex/sessions/2026" / f"rollout-{ID}.jsonl").write_text("own words\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    assert tb.org_states(cfg) == [str(state)]  # the only cell looked at is the fake one
    return cfg, state, outside


def _run(cfg):
    """(rc, {backed-up path: bytes}) of one backup; no copy anywhere may hold the secret."""
    rc = tb.backup(cfg)
    dbq.drain(cfg, tb.STORE)
    for path in Path(cfg.transcripts_dest).rglob("*"):
        assert path.is_dir() or HOST_TEXT.encode() not in path.read_bytes()
    recs = [r for r in tb.records(cfg) if r["state"] == "present"]
    return rc, {r["local_path"]: Path(r["backup_path"]).read_bytes() for r in recs}


def _own(state):
    return {str(state / ".codex/sessions/2026" / f"rollout-{ID}.jsonl"): b"own words\n"}


def test_bnt_01_a_link_to_a_host_file_is_not_backed_up(cell, capsys):
    cfg, state, outside = cell
    key = outside / "id_fake"
    key.write_text(HOST_TEXT)
    link = state / ".codex/sessions/x.jsonl"
    link.symlink_to(key)
    assert tb.backup(cfg, dry_run=True) == 0
    assert "1 transcripts" in capsys.readouterr().out
    assert _run(cfg) == (0, _own(state))
    got = capsys.readouterr()
    assert "1 link(s) not followed" in got.out and str(link) in got.err
    assert str(key) not in got.out + got.err  # its target is never named
    assert key.read_text() == HOST_TEXT


def _off(cfg):
    """The claude session `ID` is an agent's of a backup-off fleet."""
    off = tb.backupflag.Exclusion(cfg, {("claude", ID): ["priv"]}, {"hid"})
    off.whose.agents[cfg.host_label, "priv"] = "hid"
    return off


def test_bnt_14_a_link_is_judged_by_its_name_and_never_opened(cell, monkeypatch):
    """One named after a backup-off agent's session is not listed; nor is one nobody can place."""
    from cct import adopt

    cfg, state, outside = cell
    root, codex = Path(cfg.projects_dir) / "p", Path(cfg.codex_dir) / "sessions"
    root.mkdir(parents=True)
    codex.mkdir(parents=True)
    (outside / "x.jsonl").write_text(HOST_TEXT)
    (root / f"{ID}.jsonl").symlink_to(outside / "x.jsonl")
    (codex / "rollout-plain.jsonl").symlink_to(outside / "x.jsonl")
    monkeypatch.setattr(adopt, "_codex_head", lambda path: pytest.fail(f"opened {path}"))
    off, links = _off(cfg), []
    rows = tb.discover(cfg, off=off, links=links)
    assert [r["local_path"] for r in rows] == list(_own(state))
    assert links == [] and off.skipped == 2 and not off.whose.seen


def test_bnt_02_a_link_to_a_private_fleets_transcript_is_not_backed_up(cell):
    cfg, state, _outside = cell
    private = Path(cfg.projects_dir) / "p" / f"{ID}.jsonl"
    private.parent.mkdir(parents=True)
    private.write_text(HOST_TEXT)

    off = _off(cfg)
    (state / ".codex/sessions" / f"rollout-{ID[:-1]}5.jsonl").symlink_to(private)
    links = []
    rows = tb.discover(cfg, off=off, links=links)
    assert [r["local_path"] for r in rows] == list(_own(state)) and len(links) == 1


@pytest.mark.parametrize("where", [".claude-x/projects", ".claude-x", ".codex/archived_sessions"])
def test_bnt_03_a_linked_folder_does_not_walk_the_host(cell, where, capsys):
    cfg, state, outside = cell
    (outside / "projects").mkdir()
    for folder in (outside, outside / "projects"):
        (folder / "a.jsonl").write_text(HOST_TEXT)
    (state / where).parent.mkdir(exist_ok=True)
    (state / where).symlink_to(outside)
    (state / ".codex/sessions/deep").symlink_to(outside)  # and one inside a real tree
    assert _run(cfg) == (0, _own(state))
    assert "1 link(s) not followed" in capsys.readouterr().out
    assert [r["local_path"] for r in tb.discover(cfg)] == list(_own(state))


def _swap_file(own, outside):
    own.unlink()
    own.symlink_to(outside / own.name)


def _swap_parent(own, outside):
    own.parent.rename(own.parent.with_name("moved"))
    own.parent.symlink_to(outside)


def _swap_for_other_file(own, outside):
    (outside / own.name).rename(own)


def _swap_for_fifo(own, outside):
    own.unlink()
    os.mkfifo(own)


@pytest.mark.parametrize("swap", [_swap_file, _swap_parent, _swap_for_other_file, _swap_for_fifo])
def test_bnt_04_a_swap_after_the_scan_does_not_win(cell, monkeypatch, capsys, swap):
    cfg, state, outside = cell
    own = Path(next(iter(_own(state))))
    (outside / own.name).write_text(HOST_TEXT)
    kept = Path(cfg.codex_dir) / "sessions" / "host.jsonl"
    kept.parent.mkdir(parents=True)
    kept.write_text("host words\n")
    real = tb.discover

    def scan_then_swap(*a, **kw):
        files = real(*a, **kw)
        swap(own, outside)
        return files

    monkeypatch.setattr(tb, "discover", scan_then_swap)
    assert _run(cfg) == (1, {str(kept): b"host words\n"})  # skipped, named, the rest goes on
    assert f"skipped {own}" in capsys.readouterr().err


def test_bnt_05_the_operators_own_root_may_be_a_link_but_a_file_link_is_named(cell, capsys):
    cfg, state, outside = cell
    (outside / "sessions").mkdir()
    (outside / "sessions" / "r.jsonl").write_text("moved disk\n")
    (outside / "elsewhere.jsonl").write_text(HOST_TEXT)
    (outside / "sessions" / "l.jsonl").symlink_to(outside / "elsewhere.jsonl")
    Path(cfg.codex_dir).mkdir(parents=True, exist_ok=True)
    (Path(cfg.codex_dir) / "sessions").symlink_to(outside / "sessions")
    want = {**_own(state), str(outside / "sessions" / "r.jsonl"): b"moved disk\n"}
    assert _run(cfg) == (0, want)
    assert str(outside / "sessions" / "l.jsonl") in capsys.readouterr().err


def _store(folder, text):
    """A fake opencode.db holding one session of folder /w and one message with `text`."""
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(folder / "opencode.db")
    con.executescript(
        "CREATE TABLE session (id, directory, parent_id, time_updated, time_archived);"
        "CREATE TABLE message (id, session_id, time_created, data);"
        "CREATE TABLE part (id, message_id, time_updated, data);"
        "INSERT INTO session VALUES ('ses_aaaaaaaaaa', '/w', NULL, 1, NULL);"
    )
    con.execute(
        "INSERT INTO message VALUES ('m1', 'ses_aaaaaaaaaa', 1, ?)", (json.dumps({"t": text}),)
    )
    con.commit()
    con.close()
    return folder / "opencode.db"


@pytest.mark.parametrize("suffix", ["", "-wal"])
def test_bnt_06_a_linked_opencode_db_is_not_snapshotted_or_named(cell, capsys, suffix):
    cfg, state, outside = cell
    folder = state / ".local/share/opencode"
    folder.mkdir(parents=True)
    other = _store(outside, HOST_TEXT)
    if suffix:
        _store(folder, "mine")
    Path(str(folder / "opencode.db") + suffix).symlink_to(other)
    assert _run(cfg) == (0, _own(state))
    assert "not snapshotted" in capsys.readouterr().err
    assert not Path(cfg.db_queue_dir, "transcript-snap").exists()


def test_bnt_07_find_does_not_list_a_linked_store(cell, monkeypatch):
    cfg, state, outside = cell
    _store(outside, HOST_TEXT)
    (state / ".local/share/opencode").mkdir(parents=True)
    (state / ".local/share/opencode/opencode.db").symlink_to(outside / "opencode.db")
    (state / ".local/state/opencode").mkdir(parents=True)
    monkeypatch.setattr(tb, "container_agents", lambda c: {"cct-org-acme": ["one"]})
    rows = tb.contained_paths(cfg, "one")
    assert [r["local_path"] for r in rows] == [str(state / ".local/state/opencode")]


def test_bnt_08_sqlite_itself_following_a_swapped_link_is_caught(cell, monkeypatch):
    """The link is there only while sqlite opens the db: a name check before or after misses it."""
    _cfg, state, outside = cell
    live = _store(state / ".local/share/opencode", "mine")
    other = _store(outside, HOST_TEXT)
    rel = os.path.relpath(live, state)
    con = beneath.connect_ro(str(state), rel)
    assert "mine" in con.execute("SELECT data FROM message").fetchone()[0]
    con.close()
    real = sqlite3.connect
    opened = []

    def swapped(*a, **kw):
        aside = live.with_name("aside")
        live.rename(aside)
        live.symlink_to(other)
        opened.append(real(*a, **kw))
        opened[-1].execute("SELECT count(*) FROM sqlite_master")
        live.unlink()
        aside.rename(live)
        return opened[-1]

    monkeypatch.setattr(beneath, "sqlite3", _sqlite_with(swapped))
    with pytest.raises(beneath.EscapeError, match="outside the state dir"):
        beneath.connect_ro(str(state), rel)
    assert len(opened) == beneath.TRIES  # each try is checked, and closed when refused
    for con in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            con.execute("SELECT 1")


def test_bnt_11_another_thread_with_the_db_open_only_delays_the_reader(cell, monkeypatch):
    _cfg, state, _outside = cell
    live = _store(state / ".local/share/opencode", "mine")
    busy = sqlite3.connect(live)  # its lock makes sqlite keep the next reader's descriptor
    busy.execute("PRAGMA journal_mode=WAL")
    busy.execute("INSERT INTO session VALUES ('b', '/w', NULL, 1, NULL)")
    busy.commit()
    rel = os.path.relpath(live, state)
    beneath.connect_ro(str(state), rel).close()
    waits = []

    def wait(s):
        waits.append(s)
        busy.close()

    monkeypatch.setattr(beneath.time, "sleep", wait)
    con = beneath.connect_ro(str(state), rel)
    assert con.execute("SELECT count(*) FROM session").fetchone() == (2,) and len(waits) == 1
    con.close()


def test_bnt_09_the_opencode_readers_follow_no_link_in_a_cell(cell, tmp_path):
    _cfg, state, outside = cell
    live = _store(state / ".local/share/opencode", "mine")
    marker = tmp_path / "marker"
    marker.write_text(json.dumps({"db": str(live), "session": "ses_aaaaaaaaaa"}))
    assert opencodeid.latest_in(str(live), ("/w",)) == "ses_aaaaaaaaaa"
    assert [m["data"] for m in opencodeid._messages(str(marker))] == [{"t": "mine"}]
    live.unlink()
    live.symlink_to(_store(outside, HOST_TEXT))  # after the marker was written: it is read later
    assert opencodeid._rows(str(live), "SELECT id FROM session", ()) is None
    assert opencodeid._messages(str(marker)) == []
    # the host user's own store is not a box's to write: a link there still works
    assert opencodeid._rows(str(outside / "opencode.db"), "SELECT id FROM session", ()) == [
        ("ses_aaaaaaaaaa",)
    ]


def test_bnt_10_paths_below_the_anchor_are_plain(tmp_path):
    assert beneath.cell_split("/x/cct-org-a/state/b/c") == ("/x/cct-org-a/state", "b/c")
    assert beneath.cell_split("/x/other/state/b") is None
    (tmp_path / "f").write_text("x")
    for rel in ("../f", "a//f", "./f", "/f", ""):
        with pytest.raises(beneath.EscapeError, match="not a plain path"):
            beneath.lstat(str(tmp_path), rel)
    with pytest.raises(FileNotFoundError):
        beneath.lstat(str(tmp_path), "none/f")
    with pytest.raises(beneath.EscapeError, match="special file"):
        beneath.lstat(str(tmp_path.parent), tmp_path.name)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("plant", [os.mkfifo, os.mkdir, lambda p: os.symlink("nowhere", p)])
def test_bnt_12_a_planted_side_file_is_refused_before_sqlite_opens_it(
    cell, monkeypatch, capsys, suffix, plant
):
    """A fifo there blocked sqlite's open for ever, with the backup lock held."""
    _cfg, state, _outside = cell
    live = _store(state / ".local/share/opencode", "mine")
    plant(str(live) + suffix)
    reached = []
    # never the real open: without the guard it would hang this test
    monkeypatch.setattr(beneath, "sqlite3", _sqlite_with(lambda *a, **kw: reached.append(a)))
    assert tb.cell_snapshot(["--state", str(state), "--to", str(state / "t"), "--limit", "60"]) == 0
    assert "not followed" in json.loads(capsys.readouterr().out)["problem"] and reached == []


@pytest.mark.parametrize("mode", ["WAL", "PERSIST"])
def test_bnt_13_dbs_with_real_side_files_are_still_snapshotted(cell, mode):
    cfg, state, _outside = cell
    live = _store(state / ".local/share/opencode", "mine")
    con = sqlite3.connect(live)
    con.execute(f"PRAGMA journal_mode={mode}")
    con.execute("INSERT INTO session VALUES ('b', '/w', NULL, 1, NULL)")
    con.commit()
    assert Path(str(live) + {"WAL": "-wal", "PERSIST": "-journal"}[mode]).is_file()
    snap = sqlite3.connect(tb.snapshot_db(cfg, str(state)))
    assert snap.execute("SELECT count(*) FROM session").fetchone() == (2,)
    snap.close()
    con.close()
