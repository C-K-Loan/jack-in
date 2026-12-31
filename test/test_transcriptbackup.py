"""TB: sandbox-only backup, rewrite, interruption, index and exclusive restore contracts."""

import contextlib
import dataclasses
import fcntl
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from conftest import REPO, as_host

from cct import (
    beneath,
    cli,
    db,
    dbq,
    lifecycle,
    remote,
    transcriptbackfill,
    transcriptpurge,
    transcripts,
)
from cct import transcriptbackup as tb
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError, failed
from cct.jsonio import read_json

ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def setup(iso, monkeypatch):
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
    )
    # a host without a profile of its own shows nobody any row
    as_host(monkeypatch, os.path.join(iso.state_dir, "account"), iso.env)
    cfg = Config.from_env(iso.env)
    db.init(cfg)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    return cfg


def _file(cfg, body=b'{"type":"session_meta"}\n', *, engine="codex", name=ID):
    if engine == "codex":
        path = Path(cfg.codex_dir) / "sessions/2026/11/10" / f"rollout-2026-11-10-{name}.jsonl"
    else:
        path = Path(cfg.projects_dir) / "project" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def _drain(cfg):
    dbq.drain(cfg, tb.STORE)
    return tb.records(cfg)


def _backup(cfg, capsys):
    assert tb.command(cfg, ["backup"]) == 0
    return capsys.readouterr().out


def test_tb_01_append_rewrite_missing_restore_and_queue_order(setup, iso, capsys):
    cfg = setup
    source = _file(cfg, b"first\n")
    name = iso.name("owner")
    iso.write_mapping(name, uuid=ID, engine="codex")
    assert "transferred 6 bytes" in _backup(cfg, capsys)
    assert tb.records(cfg) == []  # queued, not a direct DB write
    pending = dbq.pending(cfg, tb.STORE)
    assert len(pending) == 1
    assert pending[0]["mode"] == dbq.MODE_QUEUE
    first = _drain(cfg)[0]
    assert first["owner"] == name and first["engine_uuid"] == ID
    backup = Path(first["backup_path"])
    assert backup.read_bytes() == b"first\n"
    assert source.read_bytes() == b"first\n"
    assert first["sha256"] == hashlib.sha256(b"first\n").hexdigest()
    assert "transferred 0 bytes" in _backup(cfg, capsys)
    assert dbq.pending(cfg, tb.STORE) == []
    with source.open("ab") as fh:
        fh.write(b"tail\n")
    assert "transferred 5 bytes" in _backup(cfg, capsys)
    appended = _drain(cfg)[0]
    assert appended["backup_path"] == first["backup_path"]
    assert backup.read_bytes() == b"first\ntail\n"
    # The earlier committed prefix remains restorable during a later partial append.
    with backup.open("ab") as fh:
        fh.write(b"partial uncommitted")
    target = str(Path(iso.state_dir) / "old-prefix")
    tb.restore(cfg, ID, target)
    assert Path(target).read_bytes() == b"first\ntail\n"
    # Codex compaction/rewrites can change an earlier prefix even while size grows.
    source.write_bytes(b"rewritten longer contents\n")
    assert "transferred 26 bytes" in _backup(cfg, capsys)
    rewritten = _drain(cfg)[0]
    assert rewritten["backup_path"] != first["backup_path"]
    assert backup.read_bytes() == b"first\ntail\npartial uncommitted"
    assert Path(rewritten["backup_path"]).read_bytes() == source.read_bytes()
    source.rename(source.with_suffix(".moved"))
    _backup(cfg, capsys)
    missing = _drain(cfg)[0]
    assert missing["state"] == "missing" and missing["backup_path"] == rewritten["backup_path"]
    _backup(cfg, capsys)
    assert not dbq.pending(cfg, tb.STORE)  # later timers leave an already-missing row alone
    assert tb.command(cfg, ["find", name]) == 0
    assert json.loads(capsys.readouterr().out)[0]["owner"] == name
    assert tb.command(cfg, ["find", "absent"]) == 1
    restored = str(Path(iso.state_dir) / "restored")
    assert tb.command(cfg, ["restore", ID, "--to", restored, "--dry-run"]) == 0
    assert not Path(restored).exists()
    assert tb.command(cfg, ["restore", ID, "--to", restored]) == 0
    assert Path(restored).read_bytes() == b"rewritten longer contents\n"
    assert Path(restored).stat().st_mode & 0o777 == 0o600
    with pytest.raises(CctError, match="refusing to overwrite"):
        tb.restore(cfg, ID, restored)
    with pytest.raises(CctError, match="no backup"):
        tb.restore(cfg, "absent", restored)
    # Idempotent queue replay and ordinary column/body consistency.
    op = pending[0]["line"]
    assert db.apply(cfg, [op])[0]["outcome"] == db.FOUND
    with contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE transcripts SET owner='drift'")
        assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_tb_02_interrupted_stream_resumes_actual_prefix(setup, monkeypatch, capsys):
    cfg = setup
    source = _file(cfg, b"0123456789\n")
    real_append = ts.Store.append

    def interrupted(self, path, fh, offset, size):
        self.request("append", path, offset=offset, size=size)
        self.out.write(fh.read(4))
        self.out.close()  # EOF after four bytes, real worker retains and fsyncs its partial
        self.proc.wait()
        raise failed("injected interrupted transport")

    monkeypatch.setattr(ts.Store, "append", interrupted)
    with pytest.raises(CctError, match="interrupted transport"):
        tb.backup(cfg)
    assert dbq.pending(cfg, tb.STORE) == []
    assert tb.records(cfg) == []
    checkpoint = read_json(tb._checkpoint(cfg, tb.discover(cfg)[0]))
    partial = Path(cfg.transcripts_dest) / checkpoint["pending"]
    assert partial.read_bytes() == source.read_bytes()[:4]
    monkeypatch.setattr(ts.Store, "append", real_append)
    assert "transferred 7 bytes" in _backup(cfg, capsys)
    assert _drain(cfg)[0]["backup_path"] == str(partial)
    assert partial.read_bytes() == source.read_bytes()


def test_tb_03_stat_only_preview_and_gates(setup, iso, monkeypatch, capsys):
    cfg = setup
    _file(cfg)
    before = {str(p): p.stat().st_size for p in Path(iso.state_dir).rglob("*") if p.is_file()}
    # A body open would fail this dry-run test; mapping discovery has no mappings to read.
    monkeypatch.setattr(ts, "Store", lambda *a: pytest.fail("dry-run opened transport"))
    assert tb.command(cfg, ["backup", "--dry-run", "--host", "local"]) == 0
    assert "1 transcripts" in capsys.readouterr().out
    after = {str(p): p.stat().st_size for p in Path(iso.state_dir).rglob("*") if p.is_file()}
    assert before == after
    for values in ({"CCT_DB": "off"}, {"CCT_DB_STORES": "orgs"}):
        off = Config.from_env({**iso.env, **values})
        with pytest.raises(CctError, match="off"):
            tb.command(off, ["backup"])
        with pytest.raises(CctError, match="off"):
            tb.worker(off, ["--root", cfg.transcripts_dest])
    with pytest.raises(CctError, match="CCT_DB_PRIMARY is unset"):
        tb.backup(Config.from_env({**cfg.env, "CCT_DB_PRIMARY": ""}))
    assert not Path(cfg.transcripts_dest).exists()
    assert not Path(cfg.db_queue_dir).exists()
    assert iso.run("transcripts", "--help", check=0).stdout.startswith("cct transcripts")


def test_tb_04_account_subagent_compressed_archive_and_move(setup, iso, capsys):
    cfg = setup
    active = _file(cfg, engine="claude")
    child = active.parent / "subagents/agent-child.jsonl"
    child.parent.mkdir()
    child.write_bytes(b"child")
    account = Path(cfg.claude_dir + "-other") / "projects"
    account.mkdir(parents=True)
    (account / "account.jsonl").write_bytes(b"account")
    name = iso.name("account")
    iso.write_mapping(name, uuid="account", engine="claude")
    # An archived mapping still associates its transcript with its owner.
    mapping_cfg = __import__("cct.mapping", fromlist=["archive_config"])
    archive_cfg = mapping_cfg.archive_config(cfg)
    Path(archive_cfg.map_dir).mkdir(parents=True)
    (Path(archive_cfg.map_dir) / "--help.json").write_text(json.dumps({"uuid": ID}))
    source = _file(cfg, name=ID)
    compressed = source.with_suffix(".jsonl.zst")
    compressed.write_bytes(b"opaque compressed bytes")
    source.with_suffix(".ignore").write_bytes(b"ignored")
    rows = tb.discover(cfg)
    assert len(rows) == 5
    assert next(r for r in rows if r["local_path"] == str(active))["owner"] == "--help"
    assert next(r for r in rows if r["engine_uuid"] == "account")["owner"] == name
    _backup(cfg, capsys)
    _drain(cfg)
    archived = Path(cfg.codex_dir) / "archived_sessions" / source.name
    archived.parent.mkdir()
    source.rename(archived)
    _backup(cfg, capsys)
    rows = _drain(cfg)
    moved = [r for r in rows if r["engine"] == "codex" and r["engine_uuid"] == ID]
    assert len(moved) == 3
    assert sum(r["state"] == "missing" for r in moved) == 1
    # Target collision includes dangling symlinks.
    dangling = Path(iso.state_dir) / "dangling"
    dangling.symlink_to("nowhere")
    with pytest.raises(CctError, match="overwrite"):
        tb.restore(cfg, ID, str(dangling), dry_run=True)


@pytest.mark.parametrize(
    "changes",
    [
        {"v": 2},
        {"size": -1},
        {"size": True},
        {"size": 1.5},
        {"mtime": float("inf")},
        {"mtime": "bad"},
        {"host": "other"},
        {"engine": "unsupported"},
        {"state": "deleted"},
        {"local_path": "relative"},
        {"sha256": "bad"},
        {"backup_path": ""},
        {"engine_uuid": ""},
    ],
)
def test_tb_05_primary_refuses_invalid_or_other_host_records(setup, changes):
    cfg = setup
    rec = json.loads((Path(REPO) / "contracts/fixtures/transcript-index.json").read_text())
    rec.update(changes)
    op = db.make_op(cfg, tb.STORE, "set", {"record": rec}, writer="tester")
    result = db.apply(cfg, [op])[0]
    assert result["outcome"] == db.REFUSED
    assert tb.records(cfg) == []


@pytest.mark.parametrize("rec", [None, {}, {"extra": "x"}])
def test_tb_06_primary_refuses_malformed_record(setup, rec):
    cfg = setup
    op = db.make_op(cfg, tb.STORE, "set", {"record": rec}, writer="tester")
    assert db.apply(cfg, [op])[0]["outcome"] == db.REFUSED


def test_tb_07_host_delegation_and_parser(setup, monkeypatch, capsys):
    cfg = setup
    calls = []

    def run(c, host, args, **kwargs):
        calls.append((host, args, kwargs))
        return subprocess.CompletedProcess([], 7, "remote output\n", "remote error\n")

    monkeypatch.setattr(remote, "run", run)
    assert tb.command(cfg, ["backup", "--host", "other", "--dry-run"]) == 7
    assert calls == [("other", ["transcripts", "backup", "--dry-run"], {"deadline": 0})]
    out = capsys.readouterr()
    assert out.out == "remote output\n" and out.err == "remote error\n"
    usage = r"transcripts: backup \[--dry-run\]"
    for args, why in (
        ([], usage),
        (["backup", "--host"], "--host applies to backup"),
        (["find"], usage),
        (["find", ID, "--dry-run"], usage),
        (["restore", ID], usage),
        (["restore", ID, "--to", "/unused", "--host", "other"], f"no backup for {ID}"),
        (["backup", "--host", "other", "--host", "another"], usage),
        (["backup", "--typo"], usage),
    ):
        with pytest.raises(CctError, match=why):
            tb.command(cfg, args)
    for args in ([], ["--root", "relative"], ["--other", "/absolute"]):
        with pytest.raises(CctError, match="root"):
            tb.worker(cfg, args)
    with pytest.raises(CctError, match="host label"):
        tb.backup(Config.from_env({**cfg.env, "CCT_HOST": "../bad"}), dry_run=True)
    for host in ("-oBad", "with space"):
        with pytest.raises(CctError, match="remote host"):
            ts.Store(cfg, f"{host}:/absolute")


def test_tb_08_lock_and_source_or_backup_changes(setup, capsys, monkeypatch):
    cfg = setup
    source = _file(cfg, b"original\n")
    Path(cfg.db_queue_dir).mkdir(parents=True)
    with open(Path(cfg.db_queue_dir) / ".transcripts.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(CctError, match="already running"):
            tb.backup(cfg)
    append = ts.Store.append

    def rewrite(self, path, fh, offset, size):
        append(self, path, fh, offset, size)
        source.write_bytes(b"replaced\n")

    monkeypatch.setattr(ts.Store, "append", rewrite)
    assert tb.backup(cfg) == 1  # the file that changed under the copy is skipped, not fatal
    assert "source changed" in capsys.readouterr().err
    assert tb.records(cfg) == []
    monkeypatch.setattr(ts.Store, "append", append)
    _backup(cfg, capsys)
    _drain(cfg)
    # Empty transcripts sync too; short source truncations trigger a new generation.
    source.write_bytes(b"")
    _backup(cfg, capsys)
    assert _drain(cfg)[0]["synced_size"] == 0


def test_tb_09_probe_integrity_checks_and_transport_limits(setup, iso):
    cfg = setup
    with ts.Store(cfg, cfg.transcripts_dest) as store:
        assert store.probe("new") == {"size": 0, "sha256": ts.EMPTY_SHA}
        store.append("new", io.BytesIO(b"abcdef"), 0, 6)
        assert store.probe("new", hashed=False) == {"size": 6, "sha256": ""}
        out = io.BytesIO()
        store.restore("new", out, 3, hashlib.sha256(b"abc").hexdigest())
        assert out.getvalue() == b"abc"
    with (
        ts.Store(cfg, cfg.transcripts_dest) as store,
        pytest.raises(CctError, match="worker stopped"),
    ):
        store.append("new", io.BytesIO(b"bad"), 0, 3)
    with (
        ts.Store(cfg, cfg.transcripts_dest) as store,
        pytest.raises(CctError, match="worker stopped"),
    ):
        store.restore("new", io.BytesIO(), 6, "0" * 64)
    for relative in ("../escape", "/absolute"):
        with pytest.raises(CctError, match="escapes"):
            ts.serve(
                cfg.transcripts_dest,
                io.BytesIO(
                    json.dumps({"path": relative, "op": "probe", "hash": True}).encode() + b"\n"
                ),
                io.BytesIO(),
            )
    root = Path(cfg.transcripts_dest)
    (root / "link").symlink_to(iso.state_dir)
    with pytest.raises(CctError, match="escapes"):
        ts._path(str(root), "link/escape")
    with pytest.raises(CctError, match="unknown store"):
        ts.serve(str(root), io.BytesIO(b'{"op":"unknown","path":"ok"}\n'), io.BytesIO())
    with pytest.raises(CctError, match="shortened"):
        ts.digest(io.BytesIO(b"x"), 2)
    with pytest.raises(CctError, match="interrupted"):
        ts.copy_bytes(io.BytesIO(b"x"), io.BytesIO(), 2)
    with pytest.raises(CctError, match="absolute"):
        ts.split_location("relative")
    with pytest.raises(OSError, match="unreadable"):
        tb._walk_error(OSError("unreadable"))


def test_tb_10_remote_stream_and_cli_handlers(setup, iso, capsys):
    cfg = setup
    # A streaming fake SSH runs its command without buffering stdin (unlike the DB hop stub).
    ssh = Path(iso.state_dir) / "stream-ssh"
    ssh.write_text('#!/bin/sh\nfor arg do cmd="$arg"; done\nexec /bin/sh -c "$cmd"\n')
    ssh.chmod(0o755)
    env = {
        **cfg.env,
        "CCT_SSH": str(ssh),
        "PATH": str(Path(REPO) / "bin") + os.pathsep + cfg.env["PATH"],
    }
    remote_cfg = Config.from_env(env)
    with ts.Store(remote_cfg, "other:" + cfg.transcripts_dest) as store:
        store.append("remote", io.BytesIO(b"remote"), 0, 6)
        assert store.probe("remote")["size"] == 6
    assert cli.cmd_transcripts(cfg, ["backup", "--dry-run"]) == 0
    assert "0 transcripts" in capsys.readouterr().out
    r = iso.run("_transcript-store", "--root", cfg.transcripts_dest, check=0)
    assert r.stdout == ""


def test_tb_11_priority_and_metadata_races(setup, monkeypatch):
    cfg = setup
    # Exercise the real low-priority implementation without renicing pytest itself.
    from importlib import reload

    with monkeypatch.context() as patch:
        reload(ts)
        nice = []
        patch.setattr(os, "nice", nice.append)
        patch.setattr(ts.shutil, "which", lambda *a, **k: None)
        ts.low_priority(cfg)
        patch.setattr(ts.shutil, "which", lambda *a, **k: "/fake-ionice")
        ran = []
        patch.setattr(ts.subprocess, "run", lambda *a, **k: ran.append((a, k)))
        ts.low_priority(cfg)
        assert nice == [10, 10] and ran[0][0][0][:3] == ["/fake-ionice", "-c", "3"]
    source = _file(cfg)
    stat = os.lstat

    def vanished(path, *a, **k):
        if str(path) == str(source):
            raise FileNotFoundError
        return stat(path, *a, **k)

    monkeypatch.setattr(os, "lstat", vanished)
    assert tb.discover(cfg) == []


def test_tb_12_queue_failure_after_copy_and_destination_change(setup, monkeypatch, capsys, iso):
    cfg = setup
    source = _file(cfg, b"saved before queue outage\n")
    writer = dbq.write_queued

    def unavailable(*a):
        raise failed("queue unavailable")

    monkeypatch.setattr(dbq, "write_queued", unavailable)
    with pytest.raises(CctError, match="queue unavailable"):
        tb.backup(cfg)
    checkpoint = read_json(tb._checkpoint(cfg, tb.discover(cfg)[0]))
    original = Path(cfg.transcripts_dest) / checkpoint["pending"]
    assert original.read_bytes() == source.read_bytes()
    assert not checkpoint["record"]
    monkeypatch.setattr(dbq, "write_queued", writer)
    assert "transferred 0 bytes" in _backup(cfg, capsys)
    assert _drain(cfg)[0]["backup_path"] == str(original)
    # A config change must not reuse a pointer to the former destination.
    env = {**cfg.env, "CCT_TRANSCRIPTS_DEST": str(Path(iso.state_dir) / "other-bulk")}
    other = Config.from_env(env)
    _backup(other, capsys)
    changed = _drain(other)[0]
    assert changed["backup_path"].startswith(other.transcripts_dest + "/")
    assert original.read_bytes() == Path(changed["backup_path"]).read_bytes()
    # New ownership is an index change, even when there is no new tail.
    iso.write_mapping(iso.name("new-owner"), uuid=ID, engine="codex")
    assert "transferred 0 bytes" in _backup(other, capsys)
    assert _drain(other)[0]["owner"] == iso.name("new-owner")


def test_tb_13_batch_boundary_immutable_generations_and_long_filenames(setup, capsys):
    cfg = setup
    # This crosses the queue batch boundary without retaining whole file bodies in memory.
    for i in range(257):
        _file(cfg, b"", name=f"{i:036d}")
    _backup(cfg, capsys)
    assert len(dbq.pending(cfg, tb.STORE)) == 257
    assert len(_drain(cfg)) == 257
    assert "transferred 0 bytes" in _backup(cfg, capsys)
    assert not dbq.pending(cfg, tb.STORE)
    sessions = Path(cfg.codex_dir) / "sessions"
    sessions.rename(sessions.with_name("moved-sessions"))
    _backup(cfg, capsys)
    assert len(dbq.pending(cfg, tb.STORE)) == 257
    assert all(r["state"] == "missing" for r in _drain(cfg))
    # Generations put the ID in a directory, so a valid 255-byte source basename fits.
    relative = "host/engine/" + "x" * 255
    generation = tb._generation(relative)
    assert len(Path(generation).name) == 255
    assert len(Path(tb._generation(relative)).name) == 255


def test_tb_14_restore_corruption_and_old_schema_are_loud(setup, iso, capsys, monkeypatch):
    cfg = setup
    source = _file(cfg, b"authentic\n")
    _backup(cfg, capsys)
    rec = _drain(cfg)[0]
    target = str(Path(iso.state_dir) / "bad-restore")

    def corrupt_stream(self, path, fh, size, sha):
        fh.write(b"corrupted\n")

    monkeypatch.setattr(ts.Store, "restore", corrupt_stream)
    with pytest.raises(CctError, match="restored checksum mismatch"):
        tb.restore(cfg, ID, target)
    assert Path(target).read_bytes() == b"corrupted\n"
    assert source.read_bytes() == Path(rec["backup_path"]).read_bytes() == b"authentic\n"
    # Never advertise a backup the destination changed during transfer.
    source.write_bytes(b"updated source\n")
    append = ts.Store.append

    def corrupt_backup(self, path, fh, offset, size):
        append(self, path, fh, offset, size)
        with open(Path(self.root) / path, "r+b") as backup:
            backup.write(b"!")

    monkeypatch.setattr(ts.Store, "append", corrupt_backup)
    with pytest.raises(CctError, match="destination differs"):
        tb.backup(cfg)
    assert tb.records(cfg)[0] == rec
    with contextlib.closing(db._connect_rw(db.primary_path(cfg))) as con:
        con.execute("PRAGMA user_version = 3")
    with pytest.raises(CctError, match="schema 4"):
        tb.records(cfg)


def test_tb_15_history_owner_special_files_and_sandbox_gate(setup, iso):
    from conftest import assert_sandboxed

    cfg = setup
    _file(cfg)
    name = iso.name("history")
    iso.write_mapping(name, uuid="current", engine="codex", history=[{}, "invalid", {"uuid": ID}])
    special = Path(cfg.projects_dir) / "pipe.jsonl"
    special.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(special)
    rows = tb.discover(cfg)
    assert len(rows) == 1 and rows[0]["owner"] == name
    bad = {**cfg.env, "CCT_TRANSCRIPTS_DEST": "remote:/real-bulk"}
    assert any("TRANSCRIPTS_DEST" in p for p in assert_sandboxed(bad, [iso.state_dir], {}))


def test_tb_16_unchanged_files_are_not_probed_every_run_but_verified_on_a_cadence(
    setup, monkeypatch, capsys
):
    """51k unchanged files cost ~11 MB of probes per run: none now, until a verify is due."""
    path = _file(setup, b"one\n")
    other = _file(setup, b"two\n", name=ID.replace("1", "2"))
    probes: list[str] = []
    real = ts.Store.probe

    def spy(self, p, *, hashed=True):
        probes.append(p)
        return real(self, p, hashed=hashed)

    monkeypatch.setattr(ts.Store, "probe", spy)
    assert "transferred 8 bytes" in _backup(setup, capsys)
    assert probes  # the first run verifies (no stamp yet) and copies
    probes.clear()
    assert "transferred 0 bytes" in _backup(setup, capsys)
    assert probes == []  # nothing changed, verify not due: not one round trip
    with path.open("ab") as fh:
        fh.write(b"more\n")  # a changed file is still probed and only its tail travels
    out = _backup(setup, capsys)
    assert "transferred 5 bytes" in out and len(probes) == 2  # one file: prefix probe + verify
    probes.clear()
    # the destination copy of the OTHER file vanishes: undetected until a verify is due ...
    for gen in Path(setup.transcripts_dest).rglob(other.name):
        gen.unlink()
    assert "transferred 0 bytes" in _backup(setup, capsys) and probes == []
    # ... and healed by the verify pass (every run when the cadence is 0)
    monkeypatch.setenv("CCT_TRANSCRIPTS_VERIFY_S", "0")
    setup.env["CCT_TRANSCRIPTS_VERIFY_S"] = "0"
    assert "transferred 4 bytes" in _backup(setup, capsys) and probes
    assert any(Path(setup.transcripts_dest).rglob(other.name))


def _org_state(tmp_path, cfg, monkeypatch, agents=("one", "two")):
    """A fake /home/cct-org-acme/state with a real WAL opencode.db + prompt history."""
    state = tmp_path / "home" / "cct-org-acme" / "state"
    db_dir = state / ".local/share/opencode"
    db_dir.mkdir(parents=True)
    (state / ".local/state/opencode").mkdir(parents=True)
    (state / ".local/state/opencode/prompt-history.jsonl").write_text('{"input":"hi"}\n')
    con = sqlite3.connect(db_dir / "opencode.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE session(id TEXT)")
    con.execute("INSERT INTO session VALUES ('ses_1')")
    con.commit()  # the row is in the -wal: a bare copy of opencode.db would not hold it
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "home" / "cct-org-*" / "state")
    monkeypatch.setattr(tb, "container_agents", lambda c: {"cct-org-acme": list(agents)})
    return state, con


def test_tb_17_contained_agents_state_is_snapshotted_backed_up_and_found(
    setup, tmp_path, monkeypatch, capsys
):
    cfg = setup
    state, con = _org_state(tmp_path, cfg, monkeypatch)
    live = state / ".local/share/opencode/opencode.db"
    assert (state / ".local/share/opencode/opencode.db-wal").stat().st_size > 0
    assert len(tb.discover(cfg)) == 2  # stat only (db + history): no snapshot is taken
    assert not Path(cfg.db_queue_dir, "transcript-snap").exists()
    out = _backup(cfg, capsys)
    assert "transferred" in out
    recs = {r["local_path"]: r for r in _drain(cfg)}
    row = recs[str(live)]
    assert row["engine"] == "opencode" and row["owner"] == "one,two"
    assert row["engine_uuid"] == "opencode.db@cct-org-acme"
    copy = sqlite3.connect(row["backup_path"])  # the backed-up bytes are a whole, readable db
    assert copy.execute("SELECT id FROM session").fetchall() == [("ses_1",)]
    copy.close()
    hist = recs[str(state / ".local/state/opencode/prompt-history.jsonl")]
    assert (
        hist["owner"] == "one,two" and Path(hist["backup_path"]).read_bytes() == b'{"input":"hi"}\n'
    )
    # find by either agent name returns the live path's row; an unrelated name finds nothing
    for who in ("one", "two"):
        assert tb.command(cfg, ["find", who]) == 0
        assert str(live) in capsys.readouterr().out
    assert tb.command(cfg, ["find", "on"]) == 1
    capsys.readouterr()
    # unchanged: no re-snapshot, nothing transferred; changed: a fresh consistent copy
    assert "transferred 0 bytes" in _backup(cfg, capsys)
    # the real writer is another process; one that stays open in this one would make sqlite
    # reuse its descriptor, which the "what did sqlite open" check refuses
    con.close()
    con = sqlite3.connect(live)
    con.execute("INSERT INTO session VALUES ('ses_2')")
    con.commit()
    _backup(cfg, capsys)
    newest = [r for r in _drain(cfg) if r["local_path"] == str(live)][0]
    copy = sqlite3.connect(newest["backup_path"])
    assert copy.execute("SELECT count(*) FROM session").fetchone() == (2,)
    copy.close()
    con.close()


def test_tb_18_find_names_the_live_paths_before_any_backup_and_unreadable_is_skipped(
    setup, tmp_path, monkeypatch, capsys
):
    cfg = setup
    state, con = _org_state(tmp_path, cfg, monkeypatch, agents=("solo",))
    assert tb.command(cfg, ["find", "solo"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["local_path"] for r in rows} == {
        str(state / ".local/share/opencode/opencode.db"),
        str(state / ".local/state/opencode"),
    }
    assert all(r["state"] == "live" and r["owner"] == "solo" for r in rows)
    assert tb.command(cfg, ["find", "stranger"]) == 1
    capsys.readouterr()
    # a db sqlite refuses is reported and skipped; the rest of the backup still runs
    (state / ".local/share/opencode/opencode.db").write_bytes(b"not a database" * 100)
    for extra in ("-wal", "-shm"):
        Path(str(state / ".local/share/opencode/opencode.db") + extra).unlink(missing_ok=True)
    assert tb.command(cfg, ["backup"]) == 0
    assert "not snapshotted" in capsys.readouterr().err
    assert tb.snapshot_db(cfg, str(tmp_path / "no-db-here")) == ""  # a state dir without a db
    monkeypatch.setattr(beneath, "connect_ro", lambda *a, **kw: sqlite3.connect(":memory:"))
    monkeypatch.setattr(db, "backup_copy", lambda src, dest: [("*** in database main ***",)])
    # the child itself, in this process: a snapshot that fails integrity_check
    assert (
        tb.cell_snapshot(["--state", str(state), "--to", str(tmp_path / "t"), "--limit", "60"]) == 0
    )
    assert "integrity check" in json.loads(capsys.readouterr().out)["problem"]
    monkeypatch.undo()
    # the glob matching nothing / an unreadable dir yields no contained sources at all
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "none-*")
    assert tb.org_states(cfg) == []
    con.close()


def test_tb_19_container_agents_are_every_engines_agents_of_container_orgs(setup, iso, monkeypatch):
    from cct import containerrunner, orgs

    cfg = setup
    iso.write_mapping(iso.name("c1"), engine="opencode", fleet="acme-dev")
    iso.write_mapping(iso.name("c2"), engine="claude", fleet="acme-dev")
    iso.write_mapping(iso.name("c3"), engine="opencode", fleet="")
    monkeypatch.setattr(orgs, "org_of_fleet", lambda c, f: "acme" if f else None)
    monkeypatch.setattr(orgs, "folder_of", lambda c, o: "acme")
    monkeypatch.setattr(
        containerrunner, "effective", lambda c, org, fleet="": "container" if org else "scope"
    )
    assert tb.container_agents(cfg) == {"cct-org-acme": [iso.name("c1"), iso.name("c2")]}


def test_tb_20_contained_claude_and_codex_are_found_and_backed_up(setup, tmp_path, monkeypatch):
    cfg = setup
    state = tmp_path / "home" / "cct-org-acme" / "state"
    cl = state / ".claude/projects/-w-acme-p"
    cx = state / ".codex/sessions/2026/12/07"
    cl.mkdir(parents=True)
    cx.mkdir(parents=True)
    (cl / f"{ID}.jsonl").write_text('{"type":"user"}\n')
    (cx / "rollout-2026-12-07T10-00-00-0000.jsonl").write_text('{"type":"session_meta"}\n')
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "home" / "cct-org-*" / "state")
    monkeypatch.setattr(tb, "container_agents", lambda c: {"cct-org-acme": ["cl", "cx"]})
    monkeypatch.setattr(
        tb.mapping,
        "load_listing",
        lambda c, n: {"engine": {"cl": "claude", "cx": "codex"}.get(n, "claude")},
    )
    got = {(r["engine"], r["local_path"]) for n in ("cl", "cx") for r in tb.contained_paths(cfg, n)}
    assert got == {
        ("claude", str(state / ".claude/projects")),
        ("codex", str(state / ".codex/sessions")),
    }
    assert tb.contained_paths(cfg, "stranger") == []
    srcs, _ = tb._sources(cfg)
    assert ("claude", str(state / ".claude/projects")) in srcs
    assert ("codex", str(state / ".codex/sessions")) in srcs


def test_no_destination_configured_refuses_instead_of_defaulting_to_a_remote_host(iso):
    import dataclasses

    import pytest

    from cct import transcriptbackup
    from cct.config import Config
    from cct.errors import CctError

    cfg = dataclasses.replace(iso.cfg, transcripts_dest="")
    with pytest.raises(CctError, match="CCT_TRANSCRIPTS_DEST"):
        transcriptbackup.backup(cfg)
    unset = {k: v for k, v in iso.cfg.env.items() if k != "CCT_TRANSCRIPTS_DEST"}
    assert Config.from_env(unset).transcripts_dest == ""  # nothing fills one in


def test_tb_60_one_unreadable_file_does_not_stop_the_files_after_it(setup, capsys, monkeypatch):
    """F5 (opus round 12-07): files go in path order, so one that always fails blocked the rest."""
    cfg = setup
    bad = _file(cfg, b"locked\n", name="00000000-0000-0000-0000-00000000000a")
    good = _file(cfg, b"fine\n", name="00000000-0000-0000-0000-00000000000b")
    assert str(bad) < str(good)
    real = beneath.open_file

    def opener(anchor, rel, seen):
        if os.path.join(anchor, rel) == str(bad):
            raise PermissionError(13, "Permission denied", str(bad))
        return real(anchor, rel, seen)

    monkeypatch.setattr(beneath, "open_file", opener)
    assert tb.backup(cfg) == 1
    out = capsys.readouterr()
    assert "1 file(s) skipped" in out.err and str(bad) in out.err and "Permission denied" in out.err
    monkeypatch.undo()
    got = {Path(r["local_path"]).name: r for r in _drain(cfg)}
    assert list(got) == [good.name] and got[good.name]["synced_size"] == 5
    # nothing of the failed file was invented, and the next run (readable again) takes it
    assert tb.backup(cfg) == 0
    assert sorted(Path(r["local_path"]).name for r in _drain(cfg)) == [bad.name, good.name]


def test_tb_21_an_unreadable_tree_is_skipped_not_fatal_and_its_files_are_not_marked_missing(
    setup, capsys
):
    """F5, third path: os.walk's onerror used to re-raise and abort the whole run."""
    cfg = setup
    locked = _file(cfg, b"inside\n", name="00000000-0000-0000-0000-00000000000c")
    other = _file(cfg, b"outside\n", engine="claude", name="00000000-0000-0000-0000-00000000000d")
    assert tb.backup(cfg) == 0  # both backed up while readable
    assert len(_drain(cfg)) == 2
    capsys.readouterr()
    sub = locked.parent
    sub.chmod(0)
    try:
        assert tb.backup(cfg) == 1
        err = capsys.readouterr().err
        assert "unreadable tree" in err and str(sub) in err and "1 file(s) skipped" in err
        got = {Path(r["local_path"]).name: r["state"] for r in _drain(cfg)}
        # the file under the dir we could not read is unknown, NOT gone; the other one is intact
        assert got == {locked.name: "present", other.name: "present"}
        with pytest.raises(OSError, match="Permission denied"):  # a dry-run/find still says so
            tb.discover(cfg)
    finally:
        sub.chmod(0o755)


@pytest.mark.parametrize("flags", [["--apply", "--dry-run"], ["--dry-run", "--apply"]])
@pytest.mark.parametrize("verb", [["purge", "--fleet", "o/f"], ["backfill-tags"]])
def test_apply_with_dry_run_refuses_and_reaches_no_verb(iso, monkeypatch, verb, flags):
    reached = []
    for mod in (transcriptpurge, transcriptbackfill):
        monkeypatch.setattr(mod, "command", lambda *a: reached.append(a))
    with pytest.raises(CctError, match="--apply and --dry-run contradict") as e:
        tb.command(iso.cfg, [*verb, *flags])
    assert e.value.exit_code == EXIT_USAGE
    assert reached == []


A, B = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000b2"


def _claude(cfg, body, *, project="project", name=A, mtime=None):
    path = Path(cfg.projects_dir) / project / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def test_tb_b5_restore_takes_the_newest_conversation_not_the_last_path(setup, iso, capsys):
    cfg = setup
    _claude(cfg, b"stale\n", project="z-old", mtime=1_000_000)
    _claude(cfg, b"stale\nlive\n", project="a-new")
    _backup(cfg, capsys)
    _drain(cfg)
    target = Path(iso.state_dir) / "restored"
    assert tb.command(cfg, ["restore", A, "--to", str(target)]) == 0
    assert target.read_bytes() == b"stale\nlive\n"
    old = str(Path(cfg.projects_dir) / "z-old" / f"{A}.jsonl")
    chosen = Path(iso.state_dir) / "chosen"
    argv = ["restore", A, "--to", str(chosen), "--host", "sandbox", "--path", old]
    assert tb.command(cfg, argv) == 0
    assert chosen.read_bytes() == b"stale\n"
    with pytest.raises(CctError, match="no backup"):
        tb.command(cfg, ["restore", A, "--to", str(chosen), "--host", "elsewhere"])
    for bad in (["find", A, "--path", "p"], ["restore", A, "--to", "t", "--path"]):
        with pytest.raises(CctError, match="--path applies to restore"):
            tb.command(cfg, bad)


def test_tb_b5_an_id_that_names_several_files_must_be_chosen(setup, iso, capsys):
    cfg = setup
    one = _claude(cfg, b"one\n", project="one", name="prompt-history")
    _claude(cfg, b"two\n", project="two", name="prompt-history")
    _backup(cfg, capsys)
    _drain(cfg)
    target = Path(iso.state_dir) / "history"
    argv = ["restore", "prompt-history", "--to", str(target)]
    with pytest.raises(CctError, match="names 2 different files"):
        tb.command(cfg, argv)
    assert not target.exists()
    assert tb.command(cfg, [*argv, "--path", str(one)]) == 0
    assert target.read_bytes() == b"one\n"


def test_tb_b6_find_takes_the_newest_copy_inside_one_tree(setup):
    cfg = setup
    live = []
    ids = [f"00000000-0000-0000-0000-00000000000{n}" for n in range(1, 7)]
    for n, sid in enumerate(ids):
        _claude(cfg, b"old\n", project=f"{'az'[n % 2]}{n}-old", name=sid, mtime=1_000_000)
        live.append(str(_claude(cfg, b"new\n", project=f"{'za'[n % 2]}{n}-new", name=sid)))
    transcripts.invalidate_path_index()
    # the first lookups glob, later ones read the built index: both take the newest
    assert [transcripts.find_transcript(cfg, sid) for sid in ids] == live
    assert [transcripts.find_transcript(cfg, sid, cfg.projects_dir) for sid in ids] == live
    assert transcripts.find_transcript(cfg, B) is None
    # a newer copy listed after an older one replaces it; an older one does not
    idx: dict = {}
    old, new = str(Path(cfg.projects_dir) / "a0-old"), str(Path(live[0]).parent)
    for folder in (old, new, old):
        transcripts._list_project_dir(folder, idx)
    assert idx[ids[0]] == live[0]


@pytest.mark.parametrize("when", ["before", "prefix", "append", "rewrite", "after"])
def test_tb_b7_a_source_that_changes_mid_run_is_skipped_not_fatal(setup, capsys, monkeypatch, when):
    cfg = setup
    first = _claude(cfg, b"0123456789\n", project="a")
    later = _claude(cfg, b"later\n", project="b", name=B)
    if when == "prefix":
        _backup(cfg, capsys)
        _drain(cfg)
        later.write_bytes(b"later\nmore\n")
        first.write_bytes(b"0123456789\nmore\n")
    real_discover, real_append = tb.discover, ts.Store.append

    def shrink():
        first.write_bytes(b"01\n")

    def discover(*a, **kw):
        found = real_discover(*a, **kw)
        if when in ("before", "prefix"):
            shrink()
        return found

    def append(self, path, fh, offset, size):
        # a source is opened by descriptor (no link followed): it is known by its inode
        ours = os.fstat(fh.fileno()).st_ino == first.stat().st_ino
        if when == "append" and ours:
            shrink()
        if when == "rewrite" and ours:
            first.write_bytes(b"ABCDEFGHIJ\n")
        real_append(self, path, fh, offset, size)
        if when == "after" and ours:
            shrink()

    monkeypatch.setattr(tb, "discover", discover)
    monkeypatch.setattr(ts.Store, "append", append)
    assert tb.backup(cfg) == 1
    assert "1 file(s) skipped" in capsys.readouterr().err
    rows = {r["local_path"]: r for r in _drain(cfg)}
    assert Path(rows[str(later)]["backup_path"]).read_bytes() == later.read_bytes()


def test_tb_b7_what_arrived_is_indexed_when_a_later_file_aborts(setup, capsys, monkeypatch):
    cfg = setup
    first = _claude(cfg, b"first\n", project="a")
    _claude(cfg, b"later\n", project="b", name=B)
    real = ts.Store.append
    seen = []

    def append(self, path, fh, offset, size):
        seen.append(fh.name)
        if len(seen) > 1:
            raise failed("injected transport failure")
        real(self, path, fh, offset, size)

    monkeypatch.setattr(ts.Store, "append", append)
    with pytest.raises(CctError, match="injected"):
        tb.backup(cfg)
    assert [r["local_path"] for r in _drain(cfg)] == [str(first)]


def _killed(monkeypatch):
    """The next database send dies with all but one byte written."""
    real = ts.Store.append

    def dies(self, path, fh, offset, size):
        self.request("append", path, offset=offset, size=size)
        self.out.write(fh.read(size - 1))
        self.out.close()
        self.proc.wait()
        raise failed("killed mid transfer")

    monkeypatch.setattr(ts.Store, "append", dies)
    return lambda: monkeypatch.setattr(ts.Store, "append", real)


def _fake_db(tmp_path, cfg, monkeypatch):
    """An org database whose snapshot is a byte copy, so a test controls its exact content."""
    state, con = _org_state(tmp_path, cfg, monkeypatch)
    con.close()
    live = state / ".local/share/opencode/opencode.db"
    for extra in ("-wal", "-shm"):
        Path(str(live) + extra).unlink(missing_ok=True)

    def copy(c, state, target, deadline):
        shutil.copyfile(live, target)
        return ""

    # the content is not a database: the child that would open it with sqlite is not started
    monkeypatch.setattr(tb, "_snapshot_child", copy)
    stamp = [1_800_000_000.0]

    def write(body):
        live.write_bytes(body)
        stamp[0] += 86400.0
        os.utime(live, (stamp[0], stamp[0]))

    def backup(capsys):
        out = _backup(cfg, capsys)
        return next(r for r in _drain(cfg) if r["local_path"] == str(live)), out

    return write, backup


def _held(cfg):
    return sorted(p.read_bytes() for p in Path(cfg.transcripts_dest).rglob("opencode.db"))


def test_tb_b8_every_distinct_database_generation_is_kept(setup, tmp_path, capsys, monkeypatch):
    cfg = setup
    write, backup = _fake_db(tmp_path, cfg, monkeypatch)
    bodies = [f"content number {n:02d}".encode() for n in range(12)]
    rows = []
    for body in bodies:
        write(body)
        rows.append(backup(capsys)[0])
    for _ in range(5):
        write(bodies[-1])
        assert backup(capsys)[0]["backup_path"] == rows[-1]["backup_path"]
    assert _held(cfg) == bodies
    assert [Path(r["backup_path"]).read_bytes() for r in rows] == bodies


def test_tb_b8_identical_content_is_stored_once(setup, tmp_path, capsys, monkeypatch):
    cfg = setup
    write, backup = _fake_db(tmp_path, cfg, monkeypatch)
    write(b"state A")
    first = backup(capsys)[0]
    write(b"state B")
    second = backup(capsys)[0]
    write(b"state A")
    again, out = backup(capsys)
    assert again["backup_path"] == first["backup_path"] != second["backup_path"]
    assert _held(cfg) == [b"state A", b"state B"]
    # appending to the reused copy keeps what was there as its beginning
    write(b"state A and more")
    grown = backup(capsys)[0]
    assert grown["backup_path"] == first["backup_path"]
    write(b"state A")  # that file now holds more: the old content gets its own copy again
    assert backup(capsys)[0]["backup_path"] not in (first["backup_path"], second["backup_path"])
    assert _held(cfg) == [b"state A", b"state A and more", b"state B"]


def test_tb_b8_a_killed_send_is_finished_and_no_copy_is_removed(
    setup, tmp_path, capsys, monkeypatch
):
    cfg = setup
    write, backup = _fake_db(tmp_path, cfg, monkeypatch)
    write(b"state A")
    first = backup(capsys)[0]
    checkpoint = Path(tb._checkpoint(cfg, first))
    marker = Path(cfg.db_queue_dir, "transcript-snap/cct-org-acme/opencode.db.sending")
    revive = _killed(monkeypatch)
    write(b"the second state")
    with pytest.raises(CctError, match="killed"):
        backup(capsys)
    revive()
    partial = read_json(str(checkpoint))["pending"]
    write(b"a third, later state")
    # the db moved on, but the snapshot being sent is kept and finishes where it stopped
    second = backup(capsys)[0]
    assert second["backup_path"].endswith(partial) and not marker.exists()
    assert _held(cfg) == [b"state A", b"the second state"]


def test_tb_b9_unreadable_contained_trees_are_reported_and_coverage_is_said(
    setup, tmp_path, capsys, monkeypatch
):
    cfg = setup
    state = tmp_path / "home" / "cct-org-acme" / "state"
    project = state / ".claude/projects/p"
    project.mkdir(parents=True)
    (project / f"{A}.jsonl").write_bytes(b"inside\n")
    cfg.env["CCT_ORG_STATE_GLOB"] = str(tmp_path / "home" / "cct-org-*" / "state")
    monkeypatch.setattr(tb, "container_agents", lambda c: {})
    assert "not backed up: opencode run directly on the host" in _backup(cfg, capsys)
    _drain(cfg)
    project.chmod(0)
    try:
        for argv in (["backup", "--dry-run"], ["backup"]):
            assert tb.command(cfg, argv) == 1
            out = capsys.readouterr()
            assert "unreadable tree" in out.err and "not backed up" in out.out
        assert [r["state"] for r in _drain(cfg)] == ["present"]
    finally:
        project.chmod(0o755)


def test_tb_b10_restore_of_a_copy_that_is_not_here_leaves_no_target(setup, iso, capsys):
    cfg = setup
    _claude(cfg, b"body\n")
    _backup(cfg, capsys)
    rec = _drain(cfg)[0]
    target = Path(iso.state_dir) / "gone"
    copy = Path(rec["backup_path"])
    copy.write_bytes(b"BODY\n")  # same size, wrong bytes: the worker refuses the read
    with pytest.raises(CctError, match="worker stopped"):
        tb.restore(cfg, A, str(target))
    assert not target.exists()
    copy.unlink()
    with pytest.raises(CctError, match="backup is not at") as here:
        tb.restore(cfg, A, str(target))
    assert "local to host" not in str(here.value)
    with pytest.raises(CctError, match="local to host sandbox"):
        tb.restore(dataclasses.replace(cfg, host_label="other"), A, str(target))
    assert not target.exists()


def test_tb_b10_a_partial_restore_is_kept_and_a_missing_folder_has_no_copies(
    setup, iso, capsys, monkeypatch, tmp_path
):
    cfg = setup
    _claude(cfg, b"body\n")
    _backup(cfg, capsys)
    _drain(cfg)
    target = Path(iso.state_dir) / "partial"

    def half(self, path, fh, size, sha):
        fh.write(b"bo")
        raise failed("injected interrupted restore")

    monkeypatch.setattr(ts.Store, "restore", half)
    with pytest.raises(CctError, match="interrupted restore"):
        tb.restore(cfg, A, str(target))
    assert target.read_bytes() == b"bo"
    assert ts.copies(str(tmp_path), "no/.generations/1/a.jsonl") == []


def _entry(n, day):
    return json.dumps({"n": n, "timestamp": f"2026-01-{day:02d}T00:00:00.000Z"}).encode() + b"\n"


@pytest.mark.parametrize(
    ("live", "stale", "why"),
    [
        (b"one\ntwo\nthree\n", b"one\n", "beginning of it"),
        (_entry(1, 1) + _entry(2, 9), _entry(1, 1) + _entry(3, 5), "latest last entry, 2026-01-09"),
        (b"edited\nagain\n", b"other\n", "newest file time"),
    ],
)
def test_tb_b5_a_copy_made_later_does_not_win_and_the_choice_is_said(
    setup, iso, capsys, live, stale, why
):
    cfg = setup
    newer_stale = why != "newest file time"
    _claude(cfg, live, project="a-live", mtime=2_000_000 if not newer_stale else 1_000_000)
    _claude(cfg, stale, project="z-copy", mtime=1_000_000 if not newer_stale else 2_000_000)
    _backup(cfg, capsys)
    _drain(cfg)
    target = Path(iso.state_dir) / "restored"
    tb.restore(cfg, A, str(target))
    out = capsys.readouterr().out
    assert target.read_bytes() == live
    assert "2 differing copies" in out and why in out and "z-copy" in out and "--path" in out


def test_tb_b5_copies_that_cannot_be_read_are_said(setup, iso, capsys):
    cfg = setup
    _claude(cfg, b"first\n", project="a", mtime=1_000_000)
    _claude(cfg, b"second\n", project="b", mtime=2_000_000)
    _backup(cfg, capsys)
    rows = sorted(_drain(cfg), key=lambda r: r["local_path"])
    Path(rows[0]["backup_path"]).unlink()
    Path(rows[1]["backup_path"]).write_bytes(b"SECOND\n")
    with pytest.raises(CctError, match="worker stopped"):
        tb.restore(cfg, A, str(Path(iso.state_dir) / "none"))
    out = capsys.readouterr()
    assert "not there" in out.err and "worker stopped" in out.err
    assert "no copy could be compared" in out.out


def test_tb_b6_a_long_lived_index_sees_a_newer_copy(setup):
    cfg = setup
    old = _claude(cfg, b"old\n", project="one", mtime=1_000_000)
    transcripts.invalidate_path_index()
    transcripts.expect_lookups(64)
    assert transcripts.find_transcript(cfg, A) == str(old)
    new = _claude(cfg, b"new\n", project="two")
    assert transcripts.find_transcript(cfg, A) == str(new)


def test_tb_b7_a_folder_that_lists_but_cannot_be_entered_is_reported(setup, capsys):
    cfg = setup
    kept = _claude(cfg, b"inside\n", project="locked")
    link = Path(cfg.projects_dir).parent / "tree-link"
    link.symlink_to(cfg.projects_dir)
    _claude(cfg, b"outside\n", project="open", name=B)
    _backup(cfg, capsys)
    _drain(cfg)
    kept.parent.chmod(0o444)
    try:
        assert tb.backup(cfg) == 1
        assert "unreadable tree" in capsys.readouterr().err
        assert {r["state"] for r in _drain(cfg)} == {"present"}
    finally:
        kept.parent.chmod(0o755)


def _account_copy(cfg, project, *, name=A, mtime=None):
    path = Path(cfg.claude_dir + "-b") / "projects" / project / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"account\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return os.path.realpath(path)


def test_tb_b6_another_account_root_gives_the_newest_copy_with_and_without_its_index(setup):
    cfg = setup
    old = _account_copy(cfg, "one", mtime=1_000_000)
    transcripts.invalidate_path_index()
    assert transcripts.find_transcript(cfg, A) == old  # too few lookups for an index: the glob
    newer = _account_copy(cfg, "two", mtime=2_000_000)
    assert transcripts.find_transcript(cfg, A) == newer
    assert transcripts.find_transcript(cfg, B) is None
    transcripts.expect_lookups(64)
    assert transcripts.find_transcript(cfg, A) == newer  # the lookup that builds the index
    newest = _account_copy(cfg, "three")
    assert transcripts.find_transcript(cfg, A) == newest  # a built index re-lists first
    os.unlink(newest)
    assert transcripts.find_transcript(cfg, A) == newer  # a listed file that is gone
    assert transcripts.find_transcript(cfg, B) is None  # a miss on a built index still globs


def test_tb_b6_one_scan_builds_another_accounts_index_once_and_trusts_it(setup):
    cfg = setup
    here = _claude(cfg, b"here\n", project="one", name=B)
    there = _account_copy(cfg, "one")
    transcripts.invalidate_path_index()
    with transcripts.scan_once(cfg):
        assert transcripts.find_transcript(cfg, B) == str(here)
        assert transcripts.find_transcript(cfg, A) == there
        assert transcripts.find_transcript(cfg, "0" * 36) is None
    with transcripts.scan_once(cfg):  # the index of that root is kept, not rebuilt
        assert transcripts.find_transcript(cfg, A) == there
