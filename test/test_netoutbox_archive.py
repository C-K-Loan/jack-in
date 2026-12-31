"""The cross-host queue and the receiver's seen ids lose nothing: what leaves the live file is
in an append-only archive first (USER's rule: chat history is never deleted).
"""

import json
import os
import time

import pytest

from cct import errlog, errors, mapping, netoutbox, privacy
from cct.jsonio import append_lines, write_json_atomic

HOST = "h"


def _row(msg, origin="", name="a"):
    return {"name": name, "msg": msg, "high": False, "origin": origin, "fast": False}


def _raw(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _rows(path):
    return [json.loads(ln) for ln in _raw(path).splitlines()]


def _queue_file(cfg):
    return netoutbox._file(cfg, HOST)


def _archive(cfg):
    return netoutbox.archive_path(cfg, HOST)


def _age_failures(cfg):
    """Put every `fail` row past FAIL_KEEP."""
    rows = _rows(_queue_file(cfg))
    for r in rows:
        if r["op"] == "fail":
            r["ts"] = time.time() - netoutbox.FAIL_KEEP - 5
    with open(_queue_file(cfg), "w", encoding="ascii") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))


def _fail_and_age(cfg, msg, origin=""):
    mid = netoutbox.queue(cfg, HOST, _row(msg, origin))
    netoutbox.drain(cfg, HOST, lambda r: (errors.EXIT_USAGE, "no such target"))
    _age_failures(cfg)
    return mid


def _block_archive(path):
    """Make every append to `path` fail for real: a folder has its name."""
    os.makedirs(path)


def test_noa_01_a_failed_message_keeps_its_text_after_it_leaves_the_queue_file(iso):
    mid = _fail_and_age(iso.cfg, "the text nobody got")
    netoutbox._compact(iso.cfg, HOST)
    assert _raw(_queue_file(iso.cfg)) == ""
    kept = _rows(_archive(iso.cfg))
    assert [(r["op"], r["id"]) for r in kept] == [("queue", mid), ("fail", mid)]
    assert kept[0]["msg"] == "the text nobody got" and "no such target" in kept[1]["reason"]
    assert netoutbox.hosts(iso.cfg) == [] and netoutbox.failed(iso.cfg, HOST) == []


def test_noa_02_the_archive_only_grows(iso):
    first = _fail_and_age(iso.cfg, "one")
    netoutbox._compact(iso.cfg, HOST)
    before = _raw(_archive(iso.cfg))
    netoutbox._compact(iso.cfg, HOST)  # nothing leaves: nothing is written
    assert _raw(_archive(iso.cfg)) == before
    second = _fail_and_age(iso.cfg, "two")
    netoutbox._compact(iso.cfg, HOST)
    after = _raw(_archive(iso.cfg))
    assert after.startswith(before) and first in before and second in after[len(before) :]


@pytest.mark.parametrize(
    "rc",
    [errors.EXIT_OK, errors.EXIT_UNCONFIRMED, errors.EXIT_HELD, errors.EXIT_BLOCKED],
)
def test_noa_03_a_closed_message_is_archived_exactly_as_it_was_written(iso, rc):
    own = netoutbox.queue(iso.cfg, HOST, _row("keep me"))
    written = _raw(_queue_file(iso.cfg))
    netoutbox.drain(iso.cfg, HOST, lambda r: (rc, ""), own=own)
    assert _raw(_queue_file(iso.cfg)) == ""
    assert _raw(_archive(iso.cfg)).startswith(written)
    rows = _rows(_archive(iso.cfg))
    assert [(r["op"], r["id"]) for r in rows] == [("queue", own), ("close", own)]
    assert rows[0]["msg"] == "keep me" and rows[1]["rc"] == rc


def test_noa_05_a_line_that_is_no_row_is_archived_too(iso):
    waiting = netoutbox.queue(iso.cfg, HOST, _row("still queued"))
    with open(_queue_file(iso.cfg), "a", encoding="ascii") as fh:
        fh.write('{"op": "queue", "msg": "torn\n[1]\n')
    netoutbox._compact(iso.cfg, HOST)
    assert _raw(_archive(iso.cfg)) == '{"op": "queue", "msg": "torn\n[1]\n'
    assert [r["id"] for r in _rows(_queue_file(iso.cfg))] == [waiting]


def test_noa_06_no_archive_no_compaction(iso):
    mid = _fail_and_age(iso.cfg, "not lost")
    before = _raw(_queue_file(iso.cfg))
    _block_archive(_archive(iso.cfg))
    netoutbox._compact(iso.cfg, HOST)
    assert _raw(_queue_file(iso.cfg)) == before and mid in before
    assert not [f for f in os.listdir(netoutbox._dir(iso.cfg)) if ".tmp" in f]
    assert errlog.read(iso.cfg.cct_dir)[-1]["signature"] == "rows not archived"


def test_noa_07_a_kill_before_the_rename_leaves_the_rows_in_both_files(iso, monkeypatch):
    mid = _fail_and_age(iso.cfg, "in both")

    def killed(src, dst):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(netoutbox.os, "replace", killed)
        with pytest.raises(KeyboardInterrupt):
            netoutbox._compact(iso.cfg, HOST)
    assert mid in _raw(_queue_file(iso.cfg)) and mid in _raw(_archive(iso.cfg))


@pytest.fixture
def private_fleet(iso, monkeypatch):
    """A private fleet with `secret-agent` in it; `agent` is in an ordinary one."""
    for name, fleet in (("secret-agent", "hush"), ("agent", "open")):
        write_json_atomic(
            mapping.path(iso.cfg, name), {"name": name, "fleet": fleet, "uuid": "u-" + name}
        )
    monkeypatch.setattr(privacy, "_fleets", lambda cfg: frozenset({"hush"}))
    privacy.reset()
    yield
    privacy.reset()


def test_noa_08_a_private_senders_messages_are_archived_like_all_others(iso, private_fleet):
    """Nothing stays in the queue file for good, and nothing is sent again."""
    said = {}
    for origin in ("secret-agent", "secret-agent@here", "agent", "gone-agent", "human", ""):
        mid = netoutbox.queue(iso.cfg, HOST, _row(f"from <{origin}>", origin))
        netoutbox.drain(iso.cfg, HOST, lambda r: (errors.EXIT_FAILED, ""), own=mid)
        said[mid] = f"from <{origin}>"
    said[_fail_and_age(iso.cfg, "failed words", "secret-agent")] = "failed words"
    for _ in range(3):
        netoutbox._compact(iso.cfg, HOST)
        assert netoutbox.pending(iso.cfg, HOST) == [] == netoutbox.failed(iso.cfg, HOST)
    sent = []
    netoutbox.drain(iso.cfg, HOST, sent.append)
    assert sent == [] and _raw(_queue_file(iso.cfg)) == ""
    kept = {r["id"]: r["msg"] for r in _rows(_archive(iso.cfg)) if r["op"] == "queue"}
    assert kept == said


def test_noa_08e_both_archives_are_born_private(iso, monkeypatch):
    old = os.umask(0o002)
    try:
        _fail_and_age(iso.cfg, "mode")
        netoutbox._compact(iso.cfg, HOST)
        _old_id(iso.cfg, monkeypatch)
    finally:
        os.umask(old)
    for path in (_archive(iso.cfg), netoutbox.seen_archive_path(iso.cfg)):
        assert os.stat(path).st_mode & 0o777 == 0o600


# ── the receiver's seen ids ─────────────────────────────────────────────────────────────────────
def _old_id(cfg, monkeypatch, rc=0):
    """An id recorded with a 1970 clock, already moved to the archive by a compaction."""
    old = netoutbox.new_id()
    with open(netoutbox._seen_path(cfg), "a", encoding="ascii") as fh:
        fh.write(json.dumps({"id": old, "rc": rc, "ts": 1}) + "\n")
    monkeypatch.setattr(netoutbox, "SEEN_COMPACT_BYTES", 0)
    netoutbox.mark_seen(cfg, netoutbox.new_id(), 0)
    assert old not in _raw(netoutbox._seen_path(cfg))
    return old


def test_noa_09_an_id_that_left_the_live_file_is_still_not_typed_again(iso, monkeypatch):
    old = _old_id(iso.cfg, monkeypatch, rc=5)
    assert old in _raw(netoutbox.seen_archive_path(iso.cfg))
    with netoutbox.claim(iso.cfg, old) as got:
        assert got == ("seen", 5)
    assert netoutbox.seen_rc(iso.cfg, netoutbox.new_id()) is None


def test_noa_10_seen_ids_stay_live_when_they_cannot_be_archived(iso, monkeypatch):
    old, new = netoutbox.new_id(), netoutbox.new_id()
    with open(netoutbox._seen_path(iso.cfg), "a", encoding="ascii") as fh:
        fh.write(json.dumps({"id": old, "rc": 0, "ts": 1}) + "\n")
    _block_archive(netoutbox.seen_archive_path(iso.cfg))
    monkeypatch.setattr(netoutbox, "SEEN_COMPACT_BYTES", 0)
    netoutbox.mark_seen(iso.cfg, new, 0)
    assert netoutbox.seen_rc(iso.cfg, old) == 0 and netoutbox.seen_rc(iso.cfg, new) == 0
    # an id in neither file: the unreadable archive is named, and the send goes on
    assert netoutbox.seen_rc(iso.cfg, netoutbox.new_id()) is None
    signatures = [r["signature"] for r in errlog.read(iso.cfg.cct_dir)]
    assert signatures == ["rows not archived", "seen archive unreadable"]


def test_noa_11_the_archive_search_wants_the_whole_row(iso):
    """The id inside another row, in a torn line, or without an rc is no verdict; a last line
    without its newline is."""
    sid, other = netoutbox.new_id(), netoutbox.new_id()
    path = netoutbox.seen_archive_path(iso.cfg)
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(path, "w", encoding="ascii"):
        pass
    assert netoutbox.seen_rc(iso.cfg, sid) is None  # created, nothing written yet
    decoys = [
        json.dumps({"id": other, "rc": 0, "was": sid}),
        f'{{"id": "{sid}", "rc"',
        json.dumps({"id": sid, "rc": None}),
    ]
    with open(path, "w", encoding="ascii") as fh:
        fh.write("\n".join(decoys) + "\n")
    assert netoutbox.seen_rc(iso.cfg, sid) is None
    with open(path, "a", encoding="ascii") as fh:
        fh.write(json.dumps({"id": sid, "rc": 8}))
    assert netoutbox.seen_rc(iso.cfg, sid) == 8


def test_noa_12_a_torn_last_line_of_the_seen_file_is_archived(iso, monkeypatch):
    with open(netoutbox._seen_path(iso.cfg), "a", encoding="ascii") as fh:
        fh.write('{"id": "torn')
    monkeypatch.setattr(netoutbox, "SEEN_COMPACT_BYTES", 0)
    netoutbox.mark_seen(iso.cfg, netoutbox.new_id(), 0)
    assert _raw(netoutbox.seen_archive_path(iso.cfg)) == '{"id": "torn\n'


def test_noa_13_an_archive_with_a_torn_last_line_takes_the_next_row_on_its_own_line(iso):
    path = _archive(iso.cfg)
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="ascii") as fh:
        fh.write('{"half')
    mid = _fail_and_age(iso.cfg, "after a crash")
    netoutbox._compact(iso.cfg, HOST)
    lines = _raw(path).splitlines()
    assert lines[0] == '{"half' and json.loads(lines[1])["id"] == mid


def test_noa_14_no_lines_is_no_write(tmp_path):
    path = str(tmp_path / "kept.jsonl")
    append_lines(path, b"\n \n")
    assert not os.path.exists(path)
    append_lines(path, b"{}")
    assert _raw(path) == "{}\n"
