"""History is never deleted (X38, X39): what leaves the bus, an inbox or the send ledger is kept."""

import io
import json
import os
import subprocess
import sys
import time
import types

import pytest
from conftest import as_host

from cct import (
    archive,
    backup,
    bus,
    dbbus,
    dbcli,
    errlog,
    headless,
    humanlog,
    inbox,
    isolation,
    jsonio,
    mapping,
    messaging,
    orgs,
    peek,
    privacy,
    provenance,
    sendledger,
)
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

ID = "ab" * 16


@pytest.fixture
def cfg(tmp_path):
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_TEST_MODE": "1"}
    env |= {"CCT_PROFILE": "/nonexistent/bus-segments", "CCT_BUS_MAX_BYTES": "300"}
    env |= {"CCT_ROOT": str(tmp_path / "root")}
    c = Config.from_env(env)
    c.ensure_dirs()
    return c


def _say(cfg, *texts, frm="a"):
    for text in texts:
        bus.log_message(cfg, frm, "b", "p", "normal", "msg", f"{text} " + "x" * 90)


def _names(cfg):
    return [os.path.basename(p) for p in bus.generations(cfg)]


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _shown(cfg):
    return [r["text"].split()[0] for r in peek._iter_bus_reversed(cfg)][::-1]


def test_seg_01_the_older_generation_becomes_the_next_numbered_segment(cfg):
    _say(cfg, *(f"m{n}" for n in range(9)))
    names = _names(cfg)
    assert names[:2] == ["messages.000001.jsonl", "messages.000002.jsonl"]
    assert names[-2:] == ["messages.jsonl.1", "messages.jsonl"]
    first = _read(bus.segment_path(cfg, 1))
    _say(cfg, *(f"m{n}" for n in range(9, 18)))
    assert _read(bus.segment_path(cfg, 1)) == first  # a kept segment is never written again
    assert _shown(cfg) == [f"m{n}" for n in range(18)]
    assert [r["text"].split()[0] for r in peek._recent_for(cfg, "b", 18)] == _shown(cfg)
    assert _names(Config.from_env({**cfg.env, "CCT_BUS": "/nonexistent/x/bus.jsonl"})) == []


def test_seg_02_a_crash_between_the_two_renames_loses_nothing(cfg, monkeypatch):
    _say(cfg, *(f"m{n}" for n in range(6)))
    real, calls = os.rename, []

    def dies_second(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError("killed here")
        real(src, dst)

    monkeypatch.setattr(os, "rename", dies_second)
    cfg.env["CCT_BUS_MAX_BYTES"] = "1"
    assert bus.rotate_if_big(cfg) is False
    assert not os.path.exists(cfg.bus + ".1")
    monkeypatch.setattr(os, "rename", real)
    _say(cfg, "m6")
    assert _shown(cfg) == [f"m{n}" for n in range(7)]


def test_seg_03_a_reader_that_meets_a_rotation_opens_the_set_again(cfg, monkeypatch):
    _say(cfg, *(f"m{n}" for n in range(6)))
    cfg.env["CCT_BUS_MAX_BYTES"] = "1"
    real, looks = bus._inodes, []

    def rotates_after_the_first_look(c, failed):
        got = real(c, failed)
        looks.append(got)
        if len(looks) == 1:
            assert bus.rotate_if_big(c) is True
        return got

    monkeypatch.setattr(bus, "_inodes", rotates_after_the_first_look)
    assert _shown(cfg) == [f"m{n}" for n in range(6)]
    assert len(looks) == 4 and looks[0] != looks[1]


def test_seg_04_backup_and_human_log_take_every_generation(cfg):
    _say(cfg, *(f"m{n}" for n in range(9)), frm=humanlog.human_name(cfg))
    snap = backup.backup(cfg, None, stamp="20260101-000000", out=io.StringIO())
    assert set(_names(cfg)) <= set(os.listdir(snap)) and len(_names(cfg)) > 3
    assert len(humanlog._bus_human_sends(cfg, 0, float("inf"))) == 9
    os.utime(bus.segment_path(cfg, 1), (1, 1))  # last written before the window: not read
    assert 0 < len(humanlog._bus_human_sends(cfg, 1000, float("inf"))) < 9


def test_seg_05_a_torn_line_that_ends_a_sealed_generation_is_judged_not_waited_for(
    cfg, monkeypatch, capsys
):
    _say(cfg, *(f"m{n}" for n in range(6)))
    on = Config.from_env({**cfg.env, "CCT_DB": "on", "CCT_DB_STORES": "bus"})
    with open(cfg.bus + ".1", "ab") as fh:
        fh.write(b'{"torn":')
    with pytest.raises(CctError, match=r"of .*\.1: .*nothing queued"):
        dbbus.cmd_import(on, ["--apply"])
    assert dbbus.cmd_import(on, ["--skip-invalid"]) == 0
    seen = capsys.readouterr()
    assert "SKIP byte" in seen.err and seen.out.count("dry run") == len(_names(cfg))
    with open(cfg.bus, "ab") as fh:
        fh.write(b'{"torn":')
    with pytest.raises(CctError, match="incomplete last line"):  # the active bus has a writer
        dbbus.cmd_import(on, ["--skip-invalid"])


def test_seg_06_append_lines_ends_a_torn_tail_and_writes_nothing_for_nothing(tmp_path):
    p = str(tmp_path / "kept" / "x.jsonl")
    jsonio.append_lines(p, b" \n")
    assert not os.path.exists(p)
    jsonio.append_lines(p, b"one")
    jsonio.append_lines(p, b"two\n")
    with open(p, "ab") as fh:
        fh.write(b"torn")
    jsonio.append_lines(p, b"three\n")
    assert _read(p) == b"one\ntwo\ntorn\nthree\n"


def test_seg_07_a_cleared_pane_less_inbox_is_kept_and_never_rejoins(cfg, monkeypatch, capsys):
    headless.store(cfg, "call", "a", "one")
    was = _read(headless._path(cfg, "call"))

    def full(*_a):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(headless, "append_lines", full)
        headless.clear_inbox(cfg, "call")
    assert "could not be archived, kept" in capsys.readouterr().err
    assert _read(headless._path(cfg, "call")) == was  # not filed, so not cleared
    headless.clear_inbox(cfg, "call")
    assert _read(headless.archive_path(cfg, "call")) == was
    assert headless.messages(cfg, "call") == []


def test_seg_08_an_unreadable_pane_less_inbox_is_not_rewritten_as_empty(cfg):
    os.makedirs(headless._path(cfg, "call"))  # there, and not readable as a file
    with pytest.raises(OSError, match="directory"):
        headless.store(cfg, "call", "a", "one")


def _drain(cfg, name, deliver):
    world = types.SimpleNamespace(tmux=None)
    return inbox.drain(cfg, world, name, "claude", deliver=deliver)


def test_seg_09_delivered_parked_rows_are_kept(cfg):
    inbox.park(cfg, "t", "a", "one")
    with open(inbox.path(cfg, "t"), "ab") as fh:
        fh.write(b"{torn\n")
    inbox.park(cfg, "t", "a", "two")
    was = _read(inbox.path(cfg, "t"))
    got = []
    assert _drain(cfg, "t", got.append) == 2
    assert not inbox.has_mail(cfg, "t") and len(got) == 2
    assert _read(inbox.archive_path(cfg, "t")) == was


def test_seg_10_a_refused_drain_moves_only_what_landed(cfg):
    inbox.park(cfg, "t", "a", "one")
    with open(inbox.path(cfg, "t"), "ab") as fh:
        fh.write(b"{torn\n")
    inbox.park(cfg, "t", "a", "two")
    one, torn, two = _read(inbox.path(cfg, "t")).splitlines(keepends=True)

    def refuses_two(payload):
        if payload.endswith("two"):
            raise CctError("a human is typing")

    with pytest.raises(CctError, match="typing"):
        _drain(cfg, "t", refuses_two)
    assert _read(inbox.path(cfg, "t")) == torn + two
    assert _read(inbox.archive_path(cfg, "t")) == one


def test_seg_31_a_swallowed_enter_moves_only_the_rows_that_went_out(cfg, monkeypatch):
    inbox.park(cfg, "t", "a", "one")
    inbox.park(cfg, "t", "a", "two")
    one, two = _read(inbox.path(cfg, "t")).splitlines(keepends=True)
    monkeypatch.setattr("cct.messaging._inject", lambda *_a, **_k: None)
    monkeypatch.setattr(inbox, "_swallowed", lambda *a: a[-1].endswith("two"))
    assert _drain(cfg, "t", None) == 1
    assert _read(inbox.path(cfg, "t")) == two
    assert _read(inbox.archive_path(cfg, "t")) == one


@pytest.mark.parametrize(("head", "first"), [(b'{"n": 0}', [{"n": 0}]), (b"7", [])])
def test_seg_32_the_tail_scan_yields_records_only_and_stops_at_its_budget(monkeypatch, head, first):
    monkeypatch.setattr(peek, "_CHUNK", 8)
    data = head + b'\n{"n": 1}\n{bad\n7\n{"n": 2}\n'

    def scan(budget):
        return list(peek._iter_file_reversed(io.BytesIO(data), None, budget))

    assert scan([len(data) + 8]) == [{"n": 2}, {"n": 1}, *first]
    assert scan([0]) == []
    assert scan([16]) == [{"n": 2}]


def test_seg_33_a_send_with_no_record_is_not_started(cfg):
    assert sendledger.started(cfg, ID) is False
    assert not os.path.exists(sendledger.path(cfg, ID))


@pytest.fixture
def private(cfg, monkeypatch):
    """`who(name, fleet)` writes a real mapping; the fleet `priv` is private."""
    as_host(monkeypatch, cfg.home, cfg.process_env)  # only the host's own records say who is known
    orgs.add_fleet(cfg, "org", "priv", create_org=True)
    orgs.add_fleet(cfg, "org", "pub")
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "")

    def who(name, fleet, *, archived=False):
        root = mapping.archive_config(cfg) if archived else cfg
        rec = {"name": name, "fleet": fleet, "uuid": f"u-{name}-{fleet}"}
        jsonio.write_json_atomic(mapping.path(root, name), rec)
        privacy.reset()

    def flag(state):
        assert dbcli.cmd_org(cfg, ["set-private", "org", "--fleet", "priv", state]) == 0
        privacy.reset()

    who.flag = flag
    flag("on")
    yield who
    privacy.reset()


def _filed(cfg, *parked):
    """Park (sender, text) for `t`, deliver all of it, and say which texts were kept."""
    for sender, text in parked:
        inbox.park(cfg, "t", sender, text)
    return _drained(cfg, len(parked))


def _drained(cfg, count):
    assert _drain(cfg, "t", lambda _p: None) == count and not inbox.has_mail(cfg, "t")
    kept = inbox.archive_path(cfg, "t")
    return [json.loads(x)["text"] for x in _read(kept).splitlines()] if os.path.exists(kept) else []


def test_seg_11_a_private_agents_delivered_text_is_kept_with_its_stamp(cfg, private):
    private("t", "priv")
    assert _filed(cfg, ("a", "secret")) == ["secret"]
    (line,) = _read(inbox.archive_path(cfg, "t")).splitlines()
    assert privacy.row_hidden(cfg, json.loads(line), ("a", "t"))


def test_seg_12_an_old_send_record_answers_and_updates_from_the_archive(cfg):
    sendledger.open_(cfg, ID, target="t", sender="s", kind="send", priority="normal")
    old = sendledger.path(cfg, ID)
    os.utime(old, (1, 1))
    os.utime(os.path.join(os.path.dirname(old), ".pruned"), (1, 1))
    other = "cd" * 16
    sendledger.open_(cfg, other, target="t", sender="s", kind="send", priority="normal")
    assert not os.path.exists(old) and os.path.exists(sendledger.kept_path(cfg, ID))
    assert sendledger.load(cfg, ID)["to"] == "t"
    sendledger.close(cfg, ID, "confirmed", 0, replay=True)  # a replay weeks later
    rec = sendledger.load(cfg, ID)
    assert (rec["to"], rec["rc"], rec["state"]) == ("t", 0, "done")
    assert json.loads(_read(old))["rc"] == 0  # live again, until it ages out once more
    first = _read(sendledger.kept_path(cfg, ID))
    for n in (1, 2):  # archived again: the earlier versions stay beside it
        live = _read(old)
        os.utime(old, (1, 1))
        os.utime(os.path.join(os.path.dirname(old), ".pruned"), (1, 1))
        sendledger.open_(cfg, other, target="t", sender="s", kind="send", priority="normal")
        assert _read(sendledger.kept_path(cfg, ID)) == live
        assert _read(f"{sendledger.kept_path(cfg, ID)}.1") == first
        assert os.path.exists(f"{sendledger.kept_path(cfg, ID)}.2") == (n == 2)
        sendledger.close(cfg, ID, "confirmed", 0, replay=True)


def test_seg_13_an_import_with_nothing_to_read_is_a_refusal(cfg, tmp_path):
    on = Config.from_env({**cfg.env, "CCT_DB": "on", "CCT_DB_STORES": "bus"})
    for args in ([], [str(tmp_path / "gone.jsonl")]):  # no bus yet; a named file that is not there
        with pytest.raises(CctError, match="nothing queued"):
            dbbus.cmd_import(on, args)


def _all_bytes(cfg):
    folder = os.path.dirname(cfg.bus)
    names = sorted(n for n in os.listdir(folder) if n.startswith("messages."))
    return {n: _read(os.path.join(folder, n)) for n in names}


def test_seg_14_a_rotation_that_cannot_list_the_segments_does_not_happen(cfg, monkeypatch, capsys):
    """The review of #1628: "cannot list" read as "none", and segment 1 was overwritten."""
    _say(cfg, *(f"m{n}" for n in range(12)))
    before = _all_bytes(cfg)
    assert len(before) > 4
    capsys.readouterr()

    def fails(_path):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as m:
        m.setattr(bus.os, "listdir", fails)
        _say(cfg, *(f"m{n}" for n in range(12, 20)))
        assert capsys.readouterr().err.count("was not rotated, nothing is lost") == 1  # said once
        assert _shown(cfg)[-1] == "m19"  # a reader shows what it can, and says it is not all
        assert "part of the bus history is not shown" in capsys.readouterr().err
        on = Config.from_env({**cfg.env, "CCT_DB": "on", "CCT_DB_STORES": "bus"})
        with pytest.raises(PermissionError):  # an import must not go on without the segments
            dbbus.cmd_import(on, ["--apply"])
        with pytest.raises(PermissionError):
            backup.backup(cfg, None, stamp="20260101-000000", out=io.StringIO())
    after = _all_bytes(cfg)
    assert after.keys() == before.keys()
    assert after.pop("messages.jsonl").startswith(before.pop("messages.jsonl"))
    assert after == before
    assert _shown(cfg) == [f"m{n}" for n in range(20)]
    _say(cfg, "m20")  # the listing works again: the grown bus rotates
    assert _shown(cfg) == [f"m{n}" for n in range(21)]


def test_seg_15_a_rotation_never_takes_a_segment_name_that_exists(cfg, monkeypatch):
    _say(cfg, *(f"m{n}" for n in range(12)))
    before = _all_bytes(cfg)
    cfg.env["CCT_BUS_MAX_BYTES"] = "1"
    monkeypatch.setattr(bus, "_segments", lambda _c: [])  # whatever makes the count wrong
    assert bus.rotate_if_big(cfg) is False
    assert _all_bytes(cfg) == before


def test_seg_16_a_generation_that_cannot_be_opened_is_named_or_refused(cfg, monkeypatch, capsys):
    _say(cfg, *(f"m{n}" for n in range(12)))
    first, real = bus.segment_path(cfg, 1), open

    def no_first(path, *a, **k):
        if path == first:
            raise PermissionError(13, "Permission denied", path)
        return real(path, *a, **k)

    monkeypatch.setattr(bus, "open", no_first, raising=False)
    shown = _shown(cfg)
    assert 0 < len(shown) < 12 and shown[-1] == "m11"
    assert "000001.jsonl" in capsys.readouterr().err
    with pytest.raises(PermissionError):
        bus.open_generations(cfg, strict=True).__enter__()


# one fake sender: moves every record itself, lock or no lock, in step with the others; then the
# real cleanup, again and again until no old record is live
PRUNER = """
import contextlib, os, sys, time
from cct import sendledger
from cct.config import Config
cfg = Config.from_env(dict(os.environ))
root = os.path.join(cfg.cct_dir, "sends")
print("ready", flush=True)
sys.stdin.readline()
for name in sorted(n for n in os.listdir(root) if n.endswith(".json")):
    with contextlib.suppress(OSError):
        sendledger._shelve(os.path.join(root, name), sendledger.kept_path(cfg, name[:-5]))
end = time.monotonic() + 60
while time.monotonic() < end and any(n.endswith(".json") for n in os.listdir(root)):
    with contextlib.suppress(OSError):  # as the send path does (outbox._ledger)
        sendledger._prune(cfg, time.time() + 7200)  # past the hourly stamp: all of them, always
"""


def test_seg_17_parallel_cleanups_of_the_send_archive_lose_no_record(cfg):
    """The review of bd4983e0: 6 processes at once deleted 30 of 3600 records."""
    root = os.path.join(cfg.cct_dir, "sends")
    ids = [f"{n:032x}" for n in range(0, 1500 << 116, 1 << 116)]  # spread over the 256 folders
    want = {}
    for n, mid in enumerate(ids):
        want[mid] = {f"new {n}".encode()}
        places = [(sendledger.path(cfg, mid), f"new {n}")]
        if n % 2:  # an earlier version is in the archive already
            want[mid].add(f"old {n}".encode())
            places.append((sendledger.kept_path(cfg, mid), f"old {n}"))
        for p, text in places:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(text)
            os.utime(p, (1, 1))
    repo = os.path.dirname(os.path.dirname(os.path.abspath(sendledger.__file__)))
    env = {**cfg.env, "PATH": os.environ["PATH"], "PYTHONPATH": repo}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", PRUNER],
            cwd=repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        for _ in range(6)
    ]
    for p in procs:
        assert p.stdout.readline() == b"ready\n"
    for p in procs:
        p.stdin.write(b"go\n")
        p.stdin.flush()
    for p in procs:
        p.communicate(timeout=90)
    assert [p.returncode for p in procs] == [0] * 6
    assert [n for n in os.listdir(root) if n.endswith(".json")] == []
    kept = {}
    for folder, _dirs, files in os.walk(os.path.join(root, "archive")):
        for name in files:
            kept.setdefault(name[:32], set()).add(_read(os.path.join(folder, name)))
    assert kept == want
    for n, mid in enumerate(ids):  # and the id answers with the newest version
        assert _read(sendledger.kept_path(cfg, mid)) == f"new {n}".encode()


def test_seg_18_a_record_that_cannot_be_archived_stays_live_and_is_named(cfg, monkeypatch):
    sendledger.open_(cfg, ID, target="t", sender="s", kind="send", priority="normal")
    live, kept = sendledger.path(cfg, ID), sendledger.kept_path(cfg, ID)
    os.makedirs(os.path.dirname(kept))
    with open(kept, "w") as fh:
        fh.write("earlier")
    was = _read(live)
    stamp = os.path.join(os.path.dirname(live), ".pruned")
    for p in (live, stamp):
        os.utime(p, (1, 1))

    def no_links(*_a):
        raise PermissionError(1, "no hard links here")

    monkeypatch.setattr(os, "link", no_links)
    with sendledger._ledger_lock(os.path.dirname(live), 0):  # another send holds the ledger
        sendledger._prune(cfg, 10**10)
    assert os.stat(stamp).st_mtime == 1  # left to the next send
    sendledger._prune(cfg, 10**10)
    assert (_read(live), _read(kept)) == (was, b"earlier")
    rows = errlog.read(cfg.cct_dir, component="sendledger")
    assert [r["signature"] for r in rows] == ["record not archived, it stays live"]


def test_seg_19_a_send_that_finds_the_cleanup_just_done_does_nothing(cfg, monkeypatch):
    sendledger.open_(cfg, ID, target="t", sender="s", kind="send", priority="normal")
    os.utime(sendledger.path(cfg, ID), (1, 1))
    looks = iter([False, True])  # another send cleaned up between the look and the lock
    monkeypatch.setattr(sendledger, "_pruned_recently", lambda *_a: next(looks))
    sendledger._prune(cfg, 10**10)
    assert os.path.exists(sendledger.path(cfg, ID))


def test_seg_20_a_cleanup_that_loses_the_race_leaves_the_winners_record(cfg, monkeypatch):
    src, kept = sendledger.path(cfg, ID), sendledger.kept_path(cfg, ID)
    os.makedirs(os.path.dirname(src))
    with open(src, "w") as fh:
        fh.write("the record")
    real = os.rename

    def the_other_one_goes_first(a, b):
        monkeypatch.setattr(os, "rename", real)
        sendledger._shelve(src, kept)
        real(a, b)

    monkeypatch.setattr(os, "rename", the_other_one_goes_first)
    with pytest.raises(FileNotFoundError):
        sendledger._shelve(src, kept)
    assert _read(kept) == b"the record"


# one fake sender of a pane-less inbox; it prints what the store accepted (an error is a refusal)
SENDER = """
import contextlib, os, sys
from cct import headless
from cct.config import Config
cfg = Config.from_env(dict(os.environ))
print("ready", flush=True)
sys.stdin.readline()
for n in range(150):
    text = f"{sys.argv[1]}-{n}"
    with contextlib.suppress(OSError):
        headless.store(cfg, "call", "s", text)
        print(text, flush=True)
"""


def test_seg_21_parallel_senders_and_an_archive_in_the_middle_lose_no_message(cfg):
    """The review of 31ab4f4b: the clear removed the lock file, 534 of 10012 messages were lost."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(headless.__file__)))
    env = {**cfg.env, "PATH": os.environ["PATH"], "PYTHONPATH": repo}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", SENDER, str(who)],
            cwd=repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        for who in range(6)
    ]
    for p in procs:
        assert p.stdout.readline() == b"ready\n"
    for p in procs:
        p.stdin.write(b"go\n")
        p.stdin.flush()
    moved = 0
    while any(p.poll() is None for p in procs):
        moved += archive._retire_paneless(cfg, "call", {}, restore=False)
    accepted = [line.decode() for p in procs for line in p.communicate(timeout=60)[0].split()]
    left = [r["text"] for r in headless.messages(cfg, "call")]
    kept = [json.loads(x)["text"] for x in _read(headless.archive_path(cfg, "call")).splitlines()]
    lost = set(accepted) - set(kept + left)
    assert not lost, f"{len(lost)} of {len(accepted)} accepted messages lost"
    assert sorted(kept + left) == sorted(accepted) and len(accepted) == 900  # none refused, once
    assert moved == len(kept) > 0


def test_seg_22_a_drain_that_waited_on_a_cleared_inbox_locks_the_new_one(cfg, monkeypatch):
    inbox.park(cfg, "t", "a", "one")
    real, looks = inbox._same_inode, []

    def cleared_while_waiting(fd, p):
        looks.append(p)
        if len(looks) == 1:  # another drain took "one" and a park wrote "two" to a new file
            inbox.clear(cfg, "t")
            inbox.park(cfg, "t", "a", "two")
        return real(fd, p)

    monkeypatch.setattr(inbox, "_same_inode", cleared_while_waiting)
    got = []
    assert _drain(cfg, "t", got.append) == 1
    assert got == ["[from a] two"] and len(looks) == 3  # the drain, the park, the drain again
    texts = [json.loads(x)["text"] for x in _read(inbox.archive_path(cfg, "t")).splitlines()]
    assert texts == ["one", "two"]


class _Killed(BaseException):
    """The process ended here: no handler of the code under test runs its clean-up."""


@pytest.mark.parametrize("step", [1, 2, 3])
def test_seg_23_the_old_generation_moves_whole_and_a_kill_at_any_step_loses_nothing(
    cfg, monkeypatch, step
):
    """`<bus>.1` as an older cct left it, and a kill before, between and after the two renames."""
    old = b'{"from":"a","to":"b","text":"before the update"}\n' * 7
    with open(cfg.bus + ".1", "wb") as fh:
        fh.write(old)
    _say(cfg, "m0", "m1")
    active = _read(cfg.bus)
    cfg.env["CCT_BUS_MAX_BYTES"] = "1"
    real, calls = os.rename, []

    def killed(src, dst):
        calls.append((src, dst))
        if len(calls) == step:
            raise _Killed
        real(src, dst)
        if len(calls) + 1 == step == 3:
            raise _Killed  # both renames done, nothing after them

    with monkeypatch.context() as m:
        m.setattr(os, "rename", killed)
        with pytest.raises(_Killed):
            bus.rotate_if_big(cfg)
    assert calls[0] == (cfg.bus + ".1", bus.segment_path(cfg, 1))
    assert sorted(x for x in _all_bytes(cfg).values() if x) == sorted([old, active])
    assert (_read(bus.segment_path(cfg, 1)) == old) == (step > 1)  # whole, or not moved at all
    _say(cfg, "m2", "m3")  # the next writers go on, and rotate past whatever the kill left
    assert old in _all_bytes(cfg).values()
    assert _shown(cfg) == ["before"] * 7 + ["m0", "m1", "m2", "m3"]


def _age(cfg, *ids):
    stamp = os.path.join(cfg.cct_dir, "sends", ".pruned")
    for p in (stamp, *(sendledger.path(cfg, i) for i in ids)):
        os.utime(p, (1, 1))


def test_seg_24_an_archived_record_that_is_done_is_not_opened_again(cfg):
    say = {"target": "t", "sender": "s", "kind": "send", "priority": "normal"}
    sendledger.open_(cfg, ID, **say)
    sendledger.finish(cfg, ID, 0)
    _age(cfg, ID)
    sendledger.open_(cfg, "cd" * 16, **say)
    assert not os.path.exists(sendledger.path(cfg, ID))
    assert sendledger.open_(cfg, ID, **say) is False
    assert sendledger.started(cfg, ID) is False
    rec = sendledger.load(cfg, ID)
    assert (rec["state"], rec["rc"]) == ("done", 0)


def test_seg_25_one_cleanup_archives_the_old_and_settles_the_orphans(cfg, monkeypatch):
    """settle takes the ledger lock itself: called under it, each update would be spooled."""
    say = {"target": "t", "sender": "s", "kind": "send", "priority": "normal"}
    orphan = "cd" * 16
    for i in (ID, orphan):
        sendledger.open_(cfg, i, **say)
    _age(cfg, ID)
    monkeypatch.setattr("cct.outbox.writer_alive", lambda *_a: False)
    held = []
    real = sendledger._spool
    monkeypatch.setattr(sendledger, "_spool", lambda *a: held.append(a) or real(*a))
    sendledger._prune(cfg, time.time())
    assert not os.path.exists(sendledger.path(cfg, ID)) and sendledger.load(cfg, ID)
    assert json.loads(_read(sendledger.path(cfg, orphan)))["state"] == "done"
    assert held == []


def test_seg_26_every_row_is_kept_byte_for_byte_and_a_private_one_stays_hidden(cfg, private):
    private("t", "pub")
    private("s", "priv")
    private("p", "pub")
    for sender in ("s", "p"):
        inbox.park(cfg, "t", sender, f"from {sender}")
    parked = _read(inbox.path(cfg, "t"))
    private("s", "pub")  # public by the time it is delivered: the text is still the private one's
    assert _drained(cfg, 2) == ["from s", "from p"]
    private("t", "priv")
    inbox.park(cfg, "t", "p", "to a private t")
    parked += _read(inbox.path(cfg, "t"))
    private("t", "pub")
    assert _drained(cfg, 1) == ["from s", "from p", "to a private t"]
    assert _read(inbox.archive_path(cfg, "t")) == parked
    kept = [json.loads(x) for x in parked.splitlines()]
    assert [r.get("private_fleet") for r in kept] == ["priv", None, "priv"]
    hidden = [privacy.row_hidden(cfg, r, (r["from"], "t")) for r in kept]
    assert hidden == [True, False, True]


def test_seg_28_a_name_a_private_agent_once_had_deletes_nothing(cfg, private):
    """The review of 127ca365: the stamp counts archived holders, so public rows were deleted."""
    for name in ("t", "s"):
        private(name, "priv", archived=True)
        private(name, "pub")
    assert privacy.stamp(cfg, "s", "t")["private_fleet"] == "priv"  # hidden, and kept
    assert _filed(cfg, ("s", "one"), ("nobody@elsewhere", "two")) == ["one", "two"]
    first = json.loads(_read(inbox.archive_path(cfg, "t")).splitlines()[0])
    assert privacy.row_hidden(cfg, first, ("s", "t"))


def test_seg_29_a_mapping_that_cannot_be_read_deletes_nothing(cfg, private):
    with open(mapping.path(cfg, "t"), "w") as fh:
        fh.write("{torn")
    privacy.reset()
    assert privacy.is_private(cfg, "t")
    assert _filed(cfg, ("a", "one")) == ["one"]


@pytest.mark.parametrize("when", ["messages.jsonl", "messages.jsonl.1", "messages.000001.jsonl"])
def test_seg_27_a_rotation_during_a_backup_leaves_no_generation_out(cfg, monkeypatch, when):
    _say(cfg, *(f"m{n}" for n in range(9)))
    want = set(_all_bytes(cfg).values())
    cfg.env["CCT_BUS_MAX_BYTES"] = "1"
    real = backup._snapshot_path

    def rotates_first(src, *rest):
        if os.path.basename(src) == when and os.path.exists(cfg.bus):
            assert bus.rotate_if_big(cfg) is True
        real(src, *rest)

    monkeypatch.setattr(backup, "_snapshot_path", rotates_first)
    snap = backup.backup(cfg, None, stamp="20260101-000000", out=io.StringIO())
    saved = {_read(os.path.join(snap, n)) for n in os.listdir(snap) if n.startswith("messages.")}
    assert want <= saved


@pytest.mark.parametrize(("real", "fleet"), [("s", "priv"), ("n", None)])
def test_seg_30_a_parked_claim_is_stamped_with_who_really_wrote_it(
    cfg, private, monkeypatch, real, fleet
):
    """`s (as p)` is no name the stamp can place: it gets the proven sender instead."""
    for name, whose in (("t", "pub"), ("p", "pub"), ("n", "pub"), ("s", "priv")):
        private(name, whose)
    monkeypatch.setattr(messaging, "resolved_sender_prov", lambda *_a: ("p", "claimed"))
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: real)
    messaging.send(cfg, World(cfg), "t", "later", from_override="p", on_wake=True, tree="")
    (parked,) = inbox.rows(cfg, "t")
    assert parked["from"] == f"{real} (as p)" and parked.get("private_fleet") == fleet
