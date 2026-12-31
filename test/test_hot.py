"""HOT section — transcript readers cost O(new bytes), not O(file) (review B2/B3, issue #14).

Every verify tick re-parsed the whole transcript three times; the monitor re-scanned every
session's file per pass; `cct <unknown-name>` parsed every transcript in the store. The
readers are now INCREMENTAL per process (append-only files, monotone answers) with a persisted
title index for the store-wide scan. The contract pinned here: an incremental answer equals the
answer a full read gives, under appends, torn tails, truncation, rotation and same-length
rewrites -- and the cost of a warm tick is bounded.
"""

import json
import os
import time

import pytest

from cct import transcripts as T


def _rec(**kw):
    kw.setdefault("timestamp", "2026-11-03T10:00:00.000Z")
    return json.dumps(kw) + "\n"


def _user(text, ts="2026-11-03T10:00:01.000Z"):
    return _rec(type="user", message={"role": "user", "content": text}, timestamp=ts)


@pytest.fixture(autouse=True)
def _fresh_readers():
    T.invalidate_incremental()
    yield
    T.invalidate_incremental()


# ── HOT-01 incremental == full, under every way a file can move ─────────────
def test_hot_01_incremental_readers_track_appends_torn_tails_truncation_and_rotation(tmp_path):
    jf = str(tmp_path / "t.jsonl")
    with open(jf, "w") as fh:
        fh.write(_rec(type="session-start", cwd="/w"))
        fh.write(_user("one"))
    assert T.user_line_count(jf) == 1
    assert T.payload_ran(jf, "two") is False
    assert T.queue_events(jf, "two") == []
    # append: only the new bytes are read, the answers move
    with open(jf, "a") as fh:
        fh.write(
            _rec(
                type="queue-operation",
                operation="enqueue",
                content="two",
                timestamp="2026-11-03T10:00:02.000Z",
            )
        )
        fh.write(_user("two", ts="2026-11-03T10:00:03.000Z"))
        fh.write('{"type": "user", "message": {"role": "user", "content": "torn')  # no newline
    assert T.user_line_count(jf) == 2  # the torn tail is not a line yet
    assert T.user_line_count(jf) == 2  # the torn line is NOT consumed
    assert T.payload_ran(jf, "two") is True
    assert [e[1] for e in T.queue_events(jf, "two")] == ["enqueue"]
    # the torn line completes: counted exactly once, never twice
    with open(jf, "a") as fh:
        fh.write(' three"}}\n')
    assert T.user_line_count(jf) == 3
    assert T.payload_ran(jf, "torn three") is True
    # STICKY: a payload that ran stays run even if the file is later truncated past it
    assert T.payload_ran(jf, "two") is True
    # truncation: shorter than the consumed offset -> re-read from byte 0
    with open(jf, "w") as fh:
        fh.write(_user("only"))
    assert T.user_line_count(jf) == 1 and T.payload_ran(jf, "only") is True
    assert T.queue_events(jf, "two") == []  # the enqueue is gone with the truncation
    # rotation: a different inode at the same path
    os.replace(str(tmp_path / "t.jsonl"), str(tmp_path / "old"))
    with open(jf, "w") as fh:
        fh.write(_user("a"))
        fh.write(_user("b"))
    assert T.user_line_count(jf) == 2
    # same-length rewrite: the mtime moves while the size does not -> re-read
    time.sleep(0.01)
    with open(jf, "w") as fh:
        fh.write(_user("c"))
        fh.write(_user("d"))
    os.utime(jf, ns=(time.time_ns(), time.time_ns()))
    assert T.payload_ran(jf, "d") is True
    # unreadable: the documented defaults, no exception
    assert T.user_line_count(str(tmp_path / "nope")) == 0
    assert T.payload_ran(str(tmp_path / "nope"), "x") is False
    assert T.queue_events(str(tmp_path / "nope"), "x") == []


def test_hot_02_since_and_record_shape_rules_survive_the_incremental_read(tmp_path):
    jf = str(tmp_path / "t.jsonl")
    old, new = "2026-11-03T10:00:00.000Z", "2026-11-03T10:00:10.000Z"
    since = T._iso_epoch("2026-11-03T10:00:05.000Z")
    with open(jf, "w") as fh:
        fh.write(_user("hello", ts=old))  # older than since: not ours
        fh.write(
            _rec(
                type="user",
                message={"role": "user", "content": [{"type": "tool_result", "content": "hello"}]},
                timestamp=new,
            )
        )
        fh.write("not json at all\n")
        fh.write(_rec(type="queue-operation", operation="enqueue", content="hello", timestamp=old))
        fh.write(_rec(type="queue-operation", operation="remove", content="hello"))  # no timestamp
    assert T.payload_ran(jf, "hello", since) is False  # old record + a tool_result block
    assert T.queue_events(jf, "hello", since) == []
    with open(jf, "a") as fh:
        fh.write(_user("hello", ts=new))
        fh.write(_rec(type="queue-operation", operation="dequeue", content="hello", timestamp=new))
    assert T.payload_ran(jf, "hello", since) is True
    assert [e[1] for e in T.queue_events(jf, "hello", since)] == ["dequeue"]
    assert T.user_line_count(jf) == 3  # the tool_result record IS a type:user record (as before)


# ── HOT-03 scan_transcript is incremental too (the monitor's title read) ────
def test_hot_03_scan_transcript_sees_a_later_title_and_a_rotated_file(tmp_path):
    jf = str(tmp_path / "s.jsonl")
    with open(jf, "w") as fh:
        fh.write(_rec(type="session-start", cwd="/first"))
        fh.write(_rec(type="custom-title", customTitle="one", sessionId="sid-1"))
    assert T.scan_transcript(jf) == ("one", "sid-1", "/first")
    with open(jf, "a") as fh:
        fh.write(_rec(type="custom-title", customTitle="two", sessionId="sid-1"))
        fh.write("{broken\n")
        fh.write('{"type": "custom-title"')  # TORN (no newline): left for the next read
    assert T.scan_transcript(jf) == ("two", "sid-1", "/first")
    with open(jf, "a") as fh:
        fh.write(', "customTitle": "three", "sessionId": "sid-1"}\n')
    assert T.scan_transcript(jf) == ("three", "sid-1", "/first")
    with open(jf, "w") as fh:  # truncated to a title-less file: the old title must not linger
        fh.write(_rec(type="session-start", cwd="/second"))
    assert T.scan_transcript(jf) == (None, None, "/second")
    assert T.scan_transcript(str(tmp_path / "missing")) == (None, None, None)
    with open(jf, "a") as fh:
        fh.write('{"type": "custom-title", "cwd": "/x" broken\n')  # unparseable in both arms
    assert T.scan_transcript(jf) == (None, None, "/second")


# ── HOT-04 the last-message preview reads the TAIL ─────────────────────────
def test_hot_04_last_message_preview_reads_only_as_far_back_as_it_must(tmp_path):
    jf = str(tmp_path / "p.jsonl")
    with open(jf, "w") as fh:
        fh.write(
            _rec(
                type="assistant",
                message={
                    "role": "assistant",
                    "content": [{"type": "text", "text": "the  last   words"}],
                },
            )
        )
        for _ in range(3000):  # ~200 KB of footer rows after it: past one 64 KiB window
            fh.write(_rec(type="cost-state", payload="x" * 60))
    assert T.last_message_preview(jf) == "the last words"
    assert T.last_message_preview(jf, maxlen=8) == "the las…"
    with open(jf, "a") as fh:
        fh.write(
            _rec(
                type="user",
                message={"role": "user", "content": [{"type": "tool_result", "content": "noise"}]},
            )
        )
        fh.write("garbage\n")
        fh.write(_rec(type="user", message={"role": "user", "content": "   "}))
    assert T.last_message_preview(jf) == "the last words"  # block/blank/garbage all skipped
    assert T.last_message_preview(str(tmp_path / "none")) == ""
    with open(str(tmp_path / "empty.jsonl"), "w"):
        pass
    assert T.last_message_preview(str(tmp_path / "empty.jsonl")) == ""


# ── HOT-05 the store-wide title scan is a persisted index ───────────────────
def test_hot_05_find_by_title_rescans_only_what_changed(iso, monkeypatch):
    cfg = iso.cfg
    u1, p1 = iso.seed_transcript(iso.agent_root, title="alpha")
    u2, p2 = iso.seed_transcript(iso.agent_root, title="beta")
    scans = []
    real = T._scan_resume
    monkeypatch.setattr(T, "_scan_resume", lambda jf, prev: (scans.append(jf), real(jf, prev))[1])
    assert [m[1] for m in T.find_by_title(cfg, "alpha")] == [u1]
    assert sorted(scans) == sorted([p1, p2])  # first build: everything scanned once
    assert os.path.exists(T._title_index_path(cfg))
    scans.clear()
    assert [m[1] for m in T.find_by_title(cfg, "beta")] == [u2]
    assert scans == []  # unchanged store: stats only, no file read
    # a changed file is re-scanned; a vanished one is dropped; a new one picked up
    time.sleep(0.01)
    with open(p1, "a") as fh:
        fh.write(_rec(type="custom-title", customTitle="gamma", sessionId=u1))
    os.unlink(p2)
    u3, p3 = iso.seed_transcript(iso.agent_root, title="beta")
    assert [m[1] for m in T.find_by_title(cfg, "gamma")] == [u1]
    assert sorted(scans) == sorted([p1, p3])
    assert [m[1] for m in T.find_by_title(cfg, "beta")] == [u3]
    assert [m[1] for m in T.find_by_title(cfg, "alpha")] == []
    # a corrupt cache is an empty one: rebuilt, never an error
    with open(T._title_index_path(cfg), "w") as fh:
        fh.write("{not json")
    scans.clear()
    assert [m[1] for m in T.find_by_title(cfg, "gamma")] == [u1]
    assert sorted(scans) == sorted([p1, p3])
    # an unwritable cache dir is tolerated (the scan still answers)
    monkeypatch.setattr(
        T, "write_json_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    os.unlink(p3)
    assert [m[1] for m in T.find_by_title(cfg, "gamma")] == [u1]
    # a transcript that vanishes between the glob and the stat is skipped
    real_stat = os.stat
    monkeypatch.setattr(
        os,
        "stat",
        lambda p, *a, **k: (
            (_ for _ in ()).throw(OSError("gone")) if p == p1 else real_stat(p, *a, **k)
        ),
    )
    assert T.find_by_title(cfg, "gamma") == []


# ── HOT-06 a warm verify tick is bounded ────────────────────────────────────
def test_hot_06_a_warm_tick_on_a_big_transcript_is_cheap(tmp_path):
    jf = str(tmp_path / "big.jsonl")
    with open(jf, "w") as fh:
        for i in range(60000):  # ~12 MB
            fh.write(_user(f"message number {i} " + "x" * 150, ts="2026-11-03T10:00:00.000Z"))
    t0 = time.monotonic()
    T.user_line_count(jf)
    T.payload_ran(jf, "needle", 1.0)
    T.queue_events(jf, "needle", 1.0)
    cold = time.monotonic() - t0
    with open(jf, "a") as fh:
        fh.write(_user("needle", ts="2026-11-03T10:00:09.000Z"))
    t0 = time.monotonic()
    for _ in range(10):  # ten ticks, one append between: each reads the new bytes only
        assert T.user_line_count(jf) == 60001
        assert T.payload_ran(jf, "needle", 1.0) is True
        T.queue_events(jf, "needle", 1.0)
    warm = (time.monotonic() - t0) / 10
    assert warm < max(0.05, cold / 20), (cold, warm)  # a tick is no longer O(file)


def test_hot_13_same_timestamp_queue_events_keep_file_order(tmp_path):
    """cct-36 (O13): sorted() tie-broke by operation NAME, so remove-then-enqueue in one
    millisecond read as enqueue-then-remove: a queued message looked removed."""
    jf = str(tmp_path / "t.jsonl")
    ts = "2026-11-03T10:00:02.000Z"
    with open(jf, "w") as fh:
        for op in ("remove", "enqueue"):
            fh.write(_rec(type="queue-operation", operation=op, content="two", timestamp=ts))
        fh.write(_rec(type="queue-operation", operation="enqueue", content="two", timestamp=ts))
        fh.write(
            _rec(
                type="queue-operation",
                operation="remove",
                content="two",
                timestamp="2026-11-03T10:00:01.000Z",
            )
        )
    assert [e[1] for e in T.queue_events(jf, "two")] == ["remove", "remove", "enqueue", "enqueue"]


# ── cct-39: the PERSISTED title index resumes a grown transcript, not from byte 0 ──
def test_hot_04_title_index_resumes_a_grown_file_from_its_saved_offset(tmp_path):
    jf = str(tmp_path / "s.jsonl")
    with open(jf, "w") as fh:
        fh.write(_rec(type="session-start", cwd="/first"))
        fh.write(_rec(type="custom-title", customTitle="one", sessionId="sid-1"))
    t, sid, cwd, ino, off = T._scan_resume(jf, None)
    assert (t, sid, cwd) == ("one", "sid-1", "/first") and off == os.path.getsize(jf)
    with open(jf, "a") as fh:
        fh.write(_rec(type="custom-title", customTitle="two", sessionId="sid-1"))
        fh.write('{"type": "custom-title"')  # torn tail: not consumed, offset stays before it
    size_before_torn = off + len(_rec(type="custom-title", customTitle="two", sessionId="sid-1"))
    t2, _sid, cwd2, ino2, off2 = T._scan_resume(jf, [ino, off, t, sid, cwd])
    assert (t2, cwd2, ino2) == ("two", "/first", ino) and off2 == size_before_torn
    # a poisoned resume point proves only the APPENDED bytes were read: the first record's cwd
    # is not re-read (it would have been "/first"); the saved value is carried instead
    t3, _s3, c3, _i3, _o3 = T._scan_resume(jf, [ino, off, "kept", "sid-1", "/saved"])
    assert (t3, c3) == ("two", "/saved")
    # another inode, or a file shorter than the offset, is scanned from byte 0
    assert T._scan_resume(jf, [ino + 1, off, "x", "y", "/z"])[2] == "/first"
    assert T._scan_resume(jf, [ino, 10**9, "x", "y", "/z"])[2] == "/first"
    with open(jf, "w") as fh:
        fh.write("no newline yet")
    assert T._scan_resume(jf, None)[:3] == (None, None, None)


def test_hot_05_title_index_rows_resume_only_a_file_that_grew(tmp_path):
    from cct.config import Config

    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / "p"
    proj.mkdir(parents=True)
    jf = proj / "a.jsonl"
    jf.write_text(
        _rec(type="session-start", cwd="/c")
        + _rec(type="custom-title", customTitle="t1", sessionId="s")
    )
    cfg = Config.from_env({"HOME": str(home), "CCT_DIR": str(tmp_path / "cct")})
    idx = T.title_index(cfg)
    assert idx[str(jf)][1] == "t1"
    jf.write_text(jf.read_text() + _rec(type="custom-title", customTitle="t2", sessionId="s"))
    assert T.title_index(cfg)[str(jf)][1] == "t2"  # grew: resumed
    # the same-size rewrite path: a different title of equal length must be seen (full re-scan)
    jf.write_text(jf.read_text().replace('"t2"', '"t3"'))
    assert T.title_index(cfg)[str(jf)][1] == "t3"
    raw = json.loads(open(T._title_index_path(cfg)).read())
    raw[str(jf)] = raw[str(jf)][:5]  # a legacy 5-field row is still readable
    open(T._title_index_path(cfg), "w").write(json.dumps(raw))
    assert T.title_index(cfg)[str(jf)][1] == "t3"
    raw[str(jf)] = [0, 0, None, None, None]  # legacy row, stale key: full scan, upgraded to 7
    open(T._title_index_path(cfg), "w").write(json.dumps(raw))
    assert T.title_index(cfg)[str(jf)][1] == "t3"
    assert len(json.loads(open(T._title_index_path(cfg)).read())[str(jf)]) == 7

    def vanish(*a, **k):
        raise OSError("gone")

    jf.write_text(jf.read_text() + _rec(type="custom-title", customTitle="t4", sessionId="s"))
    orig = T._scan_resume
    T._scan_resume = vanish
    try:
        assert T.title_index(cfg)[str(jf)][1] is None  # unreadable file: an empty row, no crash
    finally:
        T._scan_resume = orig


# ── HOT-14..16 a first read is CHUNKED and PREFILTERED, with the same answers ─
def _whole_file_lines(jf, needle=b""):
    """The pre-chunking reader, verbatim: one read, one decode, one split, then the filter."""
    with open(jf, "rb") as fh:
        chunk = fh.read()
    cut = chunk.rfind(b"\n")
    lines = [] if cut < 0 else chunk[:cut].decode("utf-8", "replace").split("\n")
    return [ln for ln in lines if needle.decode() in ln]


def _queue_op(op, ts):
    return _rec(type="queue-operation", operation=op, content="needle", timestamp=ts)


def _awkward_transcript(jf):
    since = T._iso_epoch("2026-11-03T10:00:05.000Z")
    new = "2026-11-03T10:00:10.000Z"
    hold = "Held peer message — from x; preview: «needle» — not delivered to Claude (1 held). why"
    with open(jf, "wb") as fh:
        fh.write(b"\n\n")  # empty lines
        fh.write(_user("needle", ts="2026-11-03T10:00:00.000Z").encode())  # before `since`
        fh.write(_user("grüße 日本語 " + "y" * 300, ts=new).encode())
        fh.write(b'{"type": "user", "bad utf8": "\xff\xfe \xe2\x82"}\n')  # invalid + truncated seq
        fh.write(b"\xe2\x82\n")  # a line that is nothing but a truncated sequence
        fh.write(b'not json "user" at all\n')
        fh.write(_rec(type="assistant", message={"content": "x" * 500}).encode())
        fh.write(_queue_op("enqueue", new).encode())
        fh.write(_rec(type="system", content=hold, timestamp=new).encode())
        fh.write(_rec(type="custom-title", customTitle="t1", sessionId="s1", cwd="/w").encode())
        fh.write(_user("the needle ran", ts=new).encode())
        fh.write(_queue_op("remove", new).encode())
        fh.write(_user("last complete line", ts=new).encode())
        fh.write(b'{"type": "user", "message": {"content": "torn needle')  # torn tail
    return since


def _answers(jf, since):
    T.invalidate_incremental()
    return (
        T.user_line_count(jf),
        T.payload_ran(jf, "needle", since),
        T.payload_ran(jf, "no such text", since),
        T.queue_events(jf, "needle", since),
        T.held_events(jf, "needle", since),
        T.pending_queue(jf),
        T.scan_transcript(jf),
    )


def test_hot_14_a_chunked_read_gives_the_whole_file_answers_at_every_chunk_size(
    tmp_path, monkeypatch
):
    jf = str(tmp_path / "t.jsonl")
    since = _awkward_transcript(jf)
    size = os.path.getsize(jf)
    monkeypatch.setattr(T, "_CHUNK", size + 1)  # one piece: the pre-chunking read
    want = _answers(jf, since)
    assert want[0] == 5 and want[1] is True and want[2] is False
    assert [e[1] for e in want[3]] == ["enqueue", "remove"] and len(want[4]) == 1
    needles = (b"", b'"user"', b'"queue-operation"', b"Held peer message", b"zz-absent")
    for chunk in (1, 2, 3, 7, 64, 333, 1024, size - 1, size):
        monkeypatch.setattr(T, "_CHUNK", chunk)
        assert _answers(jf, since) == want, chunk
        for needle in needles:
            T.invalidate_incremental()
            st, lines = T._read_new(jf, (jf, "t"), list, needle)
            assert list(lines) == _whole_file_lines(jf, needle), (chunk, needle)
            # the torn tail is never consumed, whatever the chunking
            with open(jf, "rb") as fh:
                assert st.offset == fh.read().rfind(b"\n") + 1
    # the torn line completes and one more arrives: only those two are handed out
    with open(jf, "ab") as fh:
        fh.write(b'"}}\n' + _user("after").encode())
    st, lines = T._read_new(jf, (jf, "t"), list, b'"user"')
    assert [json.loads(ln)["message"]["content"] for ln in lines] == ["torn needle", "after"]
    assert st.offset == os.path.getsize(jf)
    # a file with no complete line at all: nothing handed out, nothing consumed
    with open(jf, "wb") as fh:
        fh.write(b'{"type": "user"')
    T.invalidate_incremental()
    st, lines = T._read_new(jf, (jf, "t"), list, b'"user"')
    assert list(lines) == [] and st.offset == 0


class _SpyFile:
    def __init__(self, fh, reads):
        self._fh, self._reads = fh, reads

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()

    def read(self, n=-1):
        data = self._fh.read(n)
        self._reads.append(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._fh, name)


def test_hot_15_a_first_read_never_holds_more_than_a_chunk_or_decodes_an_unusable_line(
    tmp_path, monkeypatch
):
    """The cost this pins: `cct send` to an agent with a 137 MB transcript read the file in one
    piece once per reader (860 MB peak RSS, 3.7 CPU-s). Revert the chunking and `max(reads)`
    is the file size; revert the needle and every line reaches the reader."""
    jf = str(tmp_path / "big.jsonl")
    with open(jf, "w") as fh:
        for i in range(4000):
            fh.write(_rec(type="assistant", message={"content": f"reply {i} " + "x" * 200}))
        fh.write(_user("needle", ts="2026-11-03T10:00:09.000Z"))
    size = os.path.getsize(jf)
    reads: list[int] = []
    monkeypatch.setattr(T, "_CHUNK", 4096)
    monkeypatch.setattr(T, "open", lambda *a, **k: _SpyFile(open(*a, **k), reads), raising=False)
    assert T.user_line_count(jf) == 1
    assert T.payload_ran(jf, "needle", 1.0) is True
    assert T.queue_events(jf, "needle", 1.0) == [] and T.held_events(jf, "needle", 1.0) == []
    assert size > 200 * 4096 // 4 and max(reads) <= 4096 and sum(reads) >= 4 * size
    handed: list[str] = []
    real = T._lines_with
    monkeypatch.setattr(T, "_lines_with", lambda *a: (handed.append(ln) or ln for ln in real(*a)))
    T.invalidate_incremental()
    assert T.user_line_count(jf) == 1 and T.queue_events(jf, "needle", 1.0) == []
    assert len(handed) == 1 and '"user"' in handed[0]  # 4000 assistant rows never decoded


def test_hot_16_a_file_that_moves_between_the_look_and_the_read_is_never_misread(tmp_path):
    jf = str(tmp_path / "t.jsonl")

    def looked():
        with open(jf, "w") as fh:
            fh.write(_user("one") + _user("two"))
        T.invalidate_incremental()
        return T._read_new(jf, (jf, "t"), list)

    st, lines = looked()
    os.remove(jf)  # gone
    assert list(lines) == [] and st.offset == 0
    st, lines = looked()
    os.replace(jf, str(tmp_path / "old"))  # rotated: another inode at the path
    with open(jf, "w") as fh:
        fh.write(_user("other file"))
    assert list(lines) == [] and st.offset == 0
    assert T.user_line_count(jf) == 1  # and a later reader takes the new file from byte 0
    st, lines = looked()
    with open(jf, "w"):  # truncated in place, same inode
        pass
    assert list(lines) == [] and st.offset == 0
    with open(jf, "w") as fh:
        fh.write(_user("a") + _user("b") + _user("c"))
    assert len(list(T._read_new(jf, (jf, "t"), list)[1])) == 3  # shorter-or-rewritten: re-read
    # a reader that answers without looking (sticky) leaves the lines unread and nothing open
    assert T.payload_ran(jf, "a") is True and T.payload_ran(jf, "a") is True
