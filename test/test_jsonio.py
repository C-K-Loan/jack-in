"""jsonio pins (feature 49; the bus bytes under 18 and 52): exact bytes and locking.

External readers (a task board, cct-top, completion, audit-ls-coverage) parse these files, so
each writer is held to golden BYTES, not a json round-trip. In-process, no tmux."""

import fcntl
import os
import threading
import time

import pytest

from cct import jsonio

# insertion order != sorted order, a non-ASCII string, null, nested list and dict
_REC = {"z": 1, "a": "caf\u00e9 \u2192", "n": None, "l": [1, 2], "d": {"k": True}}
_FLAT = b'{"z": 1, "a": "caf\\u00e9 \\u2192", "n": null, "l": [1, 2], "d": {"k": true}}'
_INDENT2 = (
    b'{\n  "z": 1,\n  "a": "caf\\u00e9 \\u2192",\n  "n": null,\n  "l": [\n    1,\n    2\n  ],\n'
    b'  "d": {\n    "k": true\n  }\n}'
)


def test_write_json_atomic_golden_bytes_default(tmp_path):
    # default: one line, ", " / ": " separators, ASCII escapes, insertion order, NO newline
    p = tmp_path / "new-dir" / "m.json"  # parent missing -> created
    jsonio.write_json_atomic(str(p), _REC)
    assert p.read_bytes() == _FLAT


def test_write_json_atomic_golden_bytes_indent2(tmp_path):
    p = tmp_path / "r.json"
    jsonio.write_json_atomic(str(p), _REC, indent=2)
    assert p.read_bytes() == _INDENT2


def test_write_json_atomic_fsyncs_tmp_then_replaces_in_same_dir(tmp_path, monkeypatch):
    p = str(tmp_path / "m.json")
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(
        os, "replace", lambda a, b: (events.append(("replace", a, b)), real_replace(a, b))[1]
    )
    jsonio.write_json_atomic(p, {"k": 1})
    tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
    assert events == ["fsync", ("replace", tmp, p)]  # the tmp is PER WRITER, same dir
    assert not os.path.exists(tmp)
    assert os.listdir(os.path.dirname(p)) == ["m.json"]  # and nothing else is left behind


def test_write_json_atomic_concurrent_writers_never_crash_each_other(tmp_path):
    """Two unlocked writers used to share ONE tmp name, so the loser's os.replace raised
    FileNotFoundError (its tmp had been moved away by the winner). With a per-writer tmp both
    replaces succeed, the file holds one of the two documents whole, and no tmp survives."""
    p = str(tmp_path / "shared.json")
    start = threading.Barrier(2)
    errors = []

    def writer(tag):
        try:
            start.wait()
            for _ in range(50):
                jsonio.write_json_atomic(p, {"by": tag})
        except BaseException as e:  # pragma: no cover  # defensive-unreachable (writer error)
            errors.append(e)

    ts = [threading.Thread(target=writer, args=(t,)) for t in ("a", "b")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    assert jsonio.read_json(p) in ({"by": "a"}, {"by": "b"})  # whole, from one writer
    assert os.listdir(tmp_path) == ["shared.json"]  # no stray tmp files


def test_write_json_atomic_a_failed_write_unlinks_its_own_tmp(tmp_path, monkeypatch):
    p = str(tmp_path / "m.json")
    jsonio.write_json_atomic(p, {"old": True})

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        jsonio.write_json_atomic(p, {"new": True})
    assert jsonio.read_json(p) == {"old": True}  # the old file stands
    assert os.listdir(tmp_path) == ["m.json"]  # the tmp did not survive the failure


def test_read_json_missing_corrupt_and_unreadable_give_the_default(tmp_path):
    sentinel = object()
    bad = tmp_path / "bad.json"
    bad.write_bytes(b'{"torn": ')
    latin = tmp_path / "latin.json"
    latin.write_bytes(b'"\xff"')  # UnicodeDecodeError is a ValueError
    for path in (tmp_path / "missing.json", bad, latin, tmp_path):  # tmp_path: a directory
        assert jsonio.read_json(str(path), sentinel) is sentinel
    assert jsonio.read_json(str(tmp_path / "missing.json")) is None  # default default


def test_read_json_other_errors_propagate(tmp_path, monkeypatch):
    p = tmp_path / "ok.json"
    p.write_text("{}")

    def boom(fh):
        raise RuntimeError("not an IO or parse error")

    monkeypatch.setattr(jsonio.json, "load", boom)
    with pytest.raises(RuntimeError):
        jsonio.read_json(str(p), {})


def _blocked(path, mode):
    """True if a fresh open-file-description cannot take `mode` on path right now."""
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def test_locked_is_exclusive_on_dot_lock_held_across_the_body(tmp_path):
    p = str(tmp_path / "new-dir" / "reg.json")  # parent missing -> created
    with jsonio.locked(p):
        assert os.path.exists(p + ".lock")
        assert _blocked(p + ".lock", fcntl.LOCK_SH)  # exclusive: even a shared probe waits
        assert not os.path.exists(p)  # the lock never touches the data file
    assert not _blocked(p + ".lock", fcntl.LOCK_EX)  # released on exit


def _waits_for_a_shared_holder(path, write):
    """write() must block while another description holds LOCK_SH on `path` itself."""
    started, done = threading.Event(), threading.Event()
    with open(path, "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_SH)
        t = threading.Thread(target=lambda: (started.set(), write(), done.set()))
        t.start()
        started.wait(5)
        time.sleep(0.3)  # an unlocked write lands in microseconds once the thread runs
        waited = not done.is_set()
        fcntl.flock(holder, fcntl.LOCK_UN)
    t.join(5)
    return waited and done.is_set()


def test_append_jsonl_golden_bytes_and_exclusive_lock_on_the_file(tmp_path):
    p = tmp_path / "new-dir" / "bus.jsonl"  # parent missing -> created
    jsonio.append_jsonl(str(p), _REC)
    jsonio.append_jsonl(str(p), {"b": 2})
    assert p.read_bytes() == _FLAT + b"\n" + b'{"b": 2}\n'
    assert _waits_for_a_shared_holder(str(p), lambda: jsonio.append_jsonl(str(p), {"c": 3}))
    assert p.read_bytes().endswith(b'\n{"c": 3}\n')


def test_append_jsonl_seq_golden_bytes_and_exclusive_lock_on_the_file(tmp_path):
    p = tmp_path / "new-dir" / "j.jsonl"
    assert jsonio.append_jsonl_seq(str(p), dict(_REC, seq=99)) == (1, b"")
    first = b'{"seq": 1, ' + _FLAT[1:]
    assert p.read_bytes() == first + b"\n"
    got = []
    assert _waits_for_a_shared_holder(
        str(p), lambda: got.append(jsonio.append_jsonl_seq(str(p), {"b": 2}))
    )
    assert got == [(2, first)]
    assert p.read_bytes() == first + b'\n{"seq": 2, "b": 2}\n'


def test_append_jsonl_seq_fields_from_prev_ride_last_and_see_the_prev_line(tmp_path):
    p = str(tmp_path / "c.jsonl")
    jsonio.append_jsonl_seq(p, {"a": 1})
    seen = []

    def chain(prev):
        seen.append(prev)
        return {"h": len(prev), "a": "fp"}  # a same-named key: value replaced in rec's slot

    jsonio.append_jsonl_seq(p, {"a": 2, "b": 3}, fields_from_prev=chain)
    assert seen == [b'{"seq": 1, "a": 1}']
    with open(p, "rb") as fh:
        assert fh.read().splitlines()[-1] == b'{"seq": 2, "a": "fp", "b": 3, "h": 18}'


def test_append_jsonl_seq_counts_only_an_int_seq(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"seq": 4}\n{"seq": "7"}\n')  # a string seq is skipped, not added to
    assert jsonio.append_jsonl_seq(str(p), {})[0] == 5


@pytest.mark.xfail(
    strict=True,
    reason="DEFECTS D7: seq is read from the final 64 KiB only, so a longer last line restarts it",
)
def test_append_jsonl_seq_survives_a_last_line_over_the_tail_window(tmp_path):
    p = str(tmp_path / "big.jsonl")
    seqs = [jsonio.append_jsonl_seq(p, rec)[0] for rec in ({"a": 1}, {"x": "y" * 70000}, {"b": 2})]
    assert seqs == [1, 2, 3]
