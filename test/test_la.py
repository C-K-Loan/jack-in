"""LA section — last-activity truth (TEST_SPEC §36).

`cct ls` keyed every age + recency off the transcript FILE's mtime. On
2026-08-18 a sweep restamped EVERY transcript under ~/.claude/projects inside 11
minutes (23:27-23:38) and the roster then reported ~38 agents "active minutes
ago" whose newest real message was 1-2 DAYS old. Agents read that roster to
decide who is alive, so it lied fleet-wide. The key is now
``transcripts.last_activity_epoch`` — the newest timestamp INSIDE the transcript,
written by claude at record time and unforgeable by any toucher of the file.

Unit tier: fixture transcripts with PLANTED embedded timestamps and PLANTED
mtimes, no tmux and no subprocess — a test about a lying clock may not depend on
a real one. FIX-REVERT (run, not assumed): degrade `last_activity_epoch` to plain
`getmtime` and LA-01/01b/02b/03b/04/04b/05/06 go RED; leave it intact but put
`os.path.getmtime` back into `_live_recency` / `classify_dormant` and LA-01b/03b/
04/04b go RED. LA-02 and LA-03 stay green under both BY DESIGN — they assert the
fallback arms, which the reverted key also satisfies.
"""

import datetime
import io
import json
import os
import time

import pytest
from conftest import FakeWorld

from cct import adopt, fleet, transcripts

_DAY = 86400.0
_SLACK = 5  # seconds: wall-clock jitter between planting a stamp and asserting it


def _iso(epoch):
    """The exact shape claude writes: UTC, milliseconds, trailing 'Z'."""
    dt = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _raise_oserror(_p):
    raise OSError


def _write_lines(iso, stem, *lines):
    """Write raw jsonl lines VERBATIM into the sandbox projects tree."""
    d = os.path.join(iso.projects_dir, transcripts.encode(iso.agent_root))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{stem}.jsonl")
    with open(p, "w") as fh:
        fh.writelines(line + "\n" for line in lines)
    return p


def _seed_swept(iso, *, said_at, swept_to, title="Swept"):
    """A transcript whose newest real turn is `said_at` but whose FILE mtime was
    bumped to `swept_to` — the exact 2026-08-18 shape. Returns (uuid, path)."""
    uuid, p = iso.seed_transcript(
        iso.agent_root,
        title=title,
        extra_lines=[
            {
                "type": "user",
                "timestamp": _iso(said_at - 600),
                "message": {"role": "user", "content": "an earlier turn"},
            },
            {
                "type": "assistant",
                "timestamp": _iso(said_at),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "newest"}]},
            },
        ],
    )
    os.utime(p, (swept_to, swept_to))
    return uuid, p


# ── LA-01: sweep immunity ────────────────────────────────────────────────────
def test_la_01_embedded_timestamp_beats_swept_mtime(iso):
    """LA-01 [U] a transcript whose last embedded timestamp is 2 DAYS old but whose
    file was touched to NOW scores the OLD embedded time. THE sweep-immunity case:
    key it off getmtime again and the score jumps to now -> RED."""
    now = time.time()
    said = now - 2 * _DAY
    _uuid, p = _seed_swept(iso, said_at=said, swept_to=now)
    # the sweep really landed: the file's own clock says "seconds ago" and lies.
    assert os.path.getmtime(p) == pytest.approx(now, abs=_SLACK)
    assert adopt.age(os.path.getmtime(p)).endswith("s")  # sub-minute, per the file
    # ...while the transcript itself says two days.
    assert transcripts.last_activity_epoch(p) == pytest.approx(said, abs=_SLACK)
    assert adopt.age(transcripts.last_activity_epoch(p)) == "2d"


def test_la_01b_roster_row_carries_real_age_not_sweep_age(iso):
    """LA-01 [U] roster half — the value the human actually reads. A swept dormant row
    renders '2d', and the live recency key scores the embedded time. The row keeps
    its ``mtime`` KEY (no consumer renamed) but the VALUE is activity truth."""
    now = time.time()
    said = now - 2 * _DAY
    name = iso.name("la-swept")
    uuid, _p = _seed_swept(iso, said_at=said, swept_to=now)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)

    scan = fleet.scan_mappings(iso.cfg)
    dormant, broken, _paneless = fleet.classify_dormant(iso.cfg, scan, set())
    row = next(e for e in dormant if e["name"] == name)
    assert "mtime" in row  # additive-only: the KEY name is preserved for consumers
    assert row["mtime"] == pytest.approx(said, abs=_SLACK)
    assert adopt.age(row["mtime"]) == "2d"  # the rendered column; getmtime -> "0s"
    assert not broken

    # the live bucket's sort key reads the same truth (started_at NOT consulted:
    # a swept mapping stamped "now" would otherwise mask the fix).
    assert fleet._live_recency(iso.cfg, {"uuid": uuid, "started_at": now}) == pytest.approx(
        said, abs=_SLACK
    )


# ── LA-02: mtime fallback when the transcript carries no truth ───────────────
def test_la_02_no_parseable_timestamp_falls_back_to_mtime(iso):
    """LA-02 [U] every way a line can fail to yield a timestamp — absent field,
    non-string, empty string, unparseable string, malformed JSON, and a bare
    scalar line that parses but has no fields — falls through to getmtime. No
    truth to prefer means the old key is still better than nothing."""
    pinned = time.time() - 3 * _DAY
    p = _write_lines(
        iso,
        "la-nots",
        '{"type":"user"}',  # no timestamp field at all
        '{"type":"user","timestamp":1787130208}',  # non-string -> not a stamp
        '{"type":"user","timestamp":""}',  # empty string -> not a stamp
        '{"type":"user","timestamp":"yesterday-ish"}',  # unparseable -> ValueError
        '{"type":"user" BROKEN',  # malformed JSON -> line skipped
        "5",  # bare scalar: parses, but has no .get
    )
    os.utime(p, (pinned, pinned))
    assert transcripts.last_activity_epoch(p) == pytest.approx(pinned, abs=_SLACK)
    assert adopt.age(transcripts.last_activity_epoch(p)) == "3d"


def test_la_02b_newest_wins_regardless_of_line_order(iso):
    """LA-02 [U] the score is the NEWEST embedded stamp, not the last LINE: claude
    interleaves records (an attachment can be written after the turn it belongs to),
    so a trailing older stamp must not win. Take-the-last-line -> RED."""
    now = time.time()
    newest = now - 3600
    p = _write_lines(
        iso,
        "la-order",
        '{"type":"user","timestamp":"%s"}' % _iso(now - 4 * _DAY),
        '{"type":"assistant","timestamp":"%s"}' % _iso(newest),
        '{"type":"attachment","timestamp":"%s"}' % _iso(now - 2 * _DAY),  # older, LAST
    )
    os.utime(p, (now, now))
    assert transcripts.last_activity_epoch(p) == pytest.approx(newest, abs=_SLACK)


# ── LA-03: unreadable / missing ─────────────────────────────────────────────
def test_la_03_unreadable_transcript_scores_zero(iso, monkeypatch):
    """LA-03 [U] a missing file scores 0.0, and so does the race where the file is
    readable but its mtime is not (it vanished between the read and the stat) —
    'unknown = oldest', the same score the old getmtime-OSError arm produced."""
    gone = os.path.join(iso.projects_dir, "no-such-dir", "gone.jsonl")
    assert transcripts.last_activity_epoch(gone) == 0.0
    p = _write_lines(iso, "la-race", '{"type":"user"}')  # readable, no stamps
    monkeypatch.setattr(transcripts.os.path, "getmtime", _raise_oserror)
    assert transcripts.last_activity_epoch(p) == 0.0


def test_la_03b_broken_classification_and_zero_score_unchanged(iso):
    """LA-03 [U] classification is untouched: a mapping whose transcript is GONE is
    still broken (never dormant). A dormant transcript that EXISTS but cannot be READ
    scores 0.0 and sorts last — 'unknown = oldest'. This is strictly stronger than the
    old key, which happily stat'ed a path it could never parse -> RED on revert."""
    from cct import mapping as mapping_mod

    broke = iso.name("la-broke")
    iso.write_mapping(broke, uuid="aaaaaaaa-1111-2222-3333-444444444444", cwd=iso.agent_root)
    # an UNREADABLE transcript that still EXISTS: a directory at the transcript
    # path. find_transcript globs it (so the row is dormant, not broken) but any
    # open() of it raises IsADirectoryError — an OSError, deterministically.
    unread = iso.name("la-unread")
    u_uuid = "bbbbbbbb-1111-2222-3333-444444444444"
    os.makedirs(
        os.path.join(iso.projects_dir, transcripts.encode(iso.agent_root), u_uuid + ".jsonl"),
        exist_ok=True,
    )
    iso.write_mapping(unread, uuid=u_uuid, cwd=iso.agent_root)

    scan = {n: (mapping_mod.load_listing(iso.cfg, n) or {}) for n in (broke, unread)}
    dormant, broken, _paneless = fleet.classify_dormant(iso.cfg, scan, set())
    assert [e["name"] for e in broken] == [broke]  # transcript missing -> broken
    assert [(e["name"], e["mtime"]) for e in dormant] == [(unread, 0.0)]


# ── LA-05/06: the read is BOUNDED (the roster may not read 300 MB per row) ──
def test_la_05_tail_window_is_bounded_and_still_finds_the_truth(iso):
    """LA-05 [U] a transcript far bigger than the read window, at the REAL
    ``_TAIL_BYTES``: the window opens mid-record (its leading fragment is dropped —
    a fragment can never parse, so this is belt-and-braces) and the stamped record
    behind it still scores over the swept mtime. The roster runs this per row on
    every `cct ls`; 310 mapped transcripts total 4.5 GB, one of them 306 MB,
    so reading each whole costs 4.8s against the X-09 <5s floor — 0.11s bounded."""
    now = time.time()
    said = now - 6 * 3600
    pad = "x" * (transcripts._TAIL_BYTES + 20_000)
    p = _write_lines(
        iso,
        "la-big",
        json.dumps({"type": "user", "timestamp": _iso(now - 9 * _DAY), "pad": pad}),
        json.dumps({"type": "assistant", "timestamp": _iso(said)}),
    )
    os.utime(p, (now, now))
    assert os.path.getsize(p) > transcripts._TAIL_BYTES  # the window really IS a window
    assert transcripts.last_activity_epoch(p) == pytest.approx(said, abs=_SLACK)


def test_la_06_stampless_tail_grows_until_it_covers_the_file(iso, monkeypatch):
    """LA-06 [U] every stamped record sits BEHIND the first window (a long stamp-less
    tail): the bounded read must not score such a file by luck, so the search keeps
    growing until it covers the file and the real stamp still beats the swept mtime.
    Window shrunk to 64 B so the case is instant instead of megabyte-sized. RENAMED
    from ..._re_reads_the_whole_file (AGE part A): the GUARANTEE this pins is unchanged,
    but the old name described an access pattern the code no longer uses, and a name
    that lies about the mechanism is how LA-05's false parenthetical survived."""
    now = time.time()
    said = now - 4 * _DAY
    p = _write_lines(
        iso,
        "la-tailless",
        json.dumps({"type": "assistant", "timestamp": _iso(said)}),
        *['{"type":"progress","note":"%s"}' % ("y" * 40) for _ in range(20)],
    )
    os.utime(p, (now, now))
    monkeypatch.setattr(transcripts, "_TAIL_BYTES", 64)
    assert transcripts.last_activity_epoch(p) == pytest.approx(said, abs=_SLACK)


def test_la_06b_stampless_whole_file_falls_back_to_mtime(iso, monkeypatch):
    """LA-06 [U] the same oversized file with NO stamp anywhere: the whole-file
    re-read comes up empty too, so getmtime is the honest last resort."""
    pinned = time.time() - 8 * _DAY
    p = _write_lines(
        iso,
        "la-nostamp-big",
        *['{"type":"progress","note":"%s"}' % ("z" * 40) for _ in range(20)],
    )
    os.utime(p, (pinned, pinned))
    monkeypatch.setattr(transcripts, "_TAIL_BYTES", 64)
    assert transcripts.last_activity_epoch(p) == pytest.approx(pinned, abs=_SLACK)
    assert adopt.age(transcripts.last_activity_epoch(p)) == "8d"


# ── LA-07: the window GROWS, so cost is O(distance to the stamp) ────────────
def test_la_07_window_doubles_and_stops_before_reading_the_file_whole(iso, monkeypatch):
    """LA-07 [U] a stamp just past the FIRST window is found by the SECOND, and the
    read stops there. Pinned by TALLYING BYTES READ, because the value alone cannot
    tell doubling from the old one-window-then-whole-file rule — both return this
    same stamp, which is precisely why the old rule's cost went unnoticed for two
    months. On one real store a 68.1 MB transcript hit that path and cost 668.4 ms of
    the roster's 878.5 ms, 76% of the total for 1 of 449 rows (2026-10-20)."""
    now = time.time()
    said = now - 5 * 3600
    stamped = json.dumps({"type": "assistant", "timestamp": _iso(said)})
    footer = '{"type":"cost-state","note":"%s"}' % ("y" * 30)  # claude's footer: NO timestamp
    p = _write_lines(
        iso,
        "la-grow",
        json.dumps({"type": "user", "timestamp": _iso(now - 9 * _DAY), "pad": "x" * 3000}),
        stamped,
        *[footer for _ in range(4)],
    )
    os.utime(p, (now, now))  # swept: a getmtime fallback would read as "now"
    size = os.path.getsize(p)
    monkeypatch.setattr(transcripts, "_TAIL_BYTES", 256)

    # The geometry is COMPUTED and asserted, never hand-counted: the stamped record must
    # start outside window 1 and sit wholly inside window 2, or this test would pass for
    # the wrong reason (a third doubling) the moment a row's shape changes.
    tail_after_stamp = (len(footer) + 1) * 4
    stamp_from_eof = tail_after_stamp + len(stamped) + 1
    assert tail_after_stamp < 256 < stamp_from_eof <= 512 < size, (
        tail_after_stamp,
        stamp_from_eof,
        size,
    )

    reads: list[int] = []
    real_open = open

    class _Tallied:
        """Delegates to the real handle and records how many bytes each read returns."""

        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            self._fh.__enter__()
            return self

        def __exit__(self, *exc):
            return self._fh.__exit__(*exc)

        def seek(self, *a):
            return self._fh.seek(*a)

        def read(self, *a):
            buf = self._fh.read(*a)
            reads.append(len(buf))
            return buf

    def _counting_open(path, *a, **k):
        fh = real_open(path, *a, **k)
        return _Tallied(fh) if path == p else fh

    monkeypatch.setattr("builtins.open", _counting_open)
    assert transcripts.last_activity_epoch(p) == pytest.approx(said, abs=_SLACK)
    # the stamp lives outside window 1 (256 B) and inside window 2 (512 B)
    assert reads == [256, 512], reads
    # the cost assertion: strictly less than the file, which the old rule exceeded
    assert sum(reads) < size
    assert size not in reads  # the file was never read whole


# ── LA-04: sort order follows activity, not the sweep ───────────────────────
class _TmuxStub:
    """Read-only tmux stub whose live set is injected (FakeWorld's lists none)."""

    def __init__(self, names):
        self._names = list(names)

    def list_session_names(self):
        return list(self._names)


def test_la_04_dormant_sort_follows_embedded_not_mtime(iso):
    """LA-04 [U] two dormant sessions with mtimes INVERTED against their embedded
    times: 'chatty' spoke an hour ago but its file is 10 days old, 'quiet' spoke 5
    days ago but the sweep stamped its file NOW. Order must follow the embedded
    times (chatty first). Sort on getmtime and the order flips -> RED."""
    now = time.time()
    chatty, quiet = iso.name("la-chatty"), iso.name("la-quiet")
    c_uuid, _ = _seed_swept(iso, said_at=now - 3600, swept_to=now - 10 * _DAY, title="Chatty")
    q_uuid, _ = _seed_swept(iso, said_at=now - 5 * _DAY, swept_to=now, title="Quiet")
    iso.write_mapping(chatty, uuid=c_uuid, cwd=iso.agent_root)
    iso.write_mapping(quiet, uuid=q_uuid, cwd=iso.agent_root)

    scan = fleet.scan_mappings(iso.cfg)
    dormant, _broken, _paneless = fleet.classify_dormant(iso.cfg, scan, set())
    assert [e["name"] for e in dormant] == [chatty, quiet]
    assert [adopt.age(e["mtime"]) for e in dormant] == ["1h", "5d"]


def test_la_04b_live_sort_follows_embedded_not_mtime(iso):
    """LA-04 [U] the same inversion through the live bucket of the rendered
    `cct ls`: the ● rows sort by activity, so the sweep cannot float a days-idle
    agent to the top of the roster. Sort on getmtime and the two rows swap -> RED."""
    now = time.time()
    chatty, quiet = iso.name("la-live-chatty"), iso.name("la-live-quiet")
    c_uuid, _ = _seed_swept(iso, said_at=now - 3600, swept_to=now - 10 * _DAY, title="LiveChatty")
    q_uuid, _ = _seed_swept(iso, said_at=now - 5 * _DAY, swept_to=now, title="LiveQuiet")
    # started_at is EQUAL for both, so only the transcript can order them.
    iso.write_mapping(chatty, uuid=c_uuid, cwd=iso.agent_root, started_at=int(now))
    iso.write_mapping(quiet, uuid=q_uuid, cwd=iso.agent_root, started_at=int(now))

    world = FakeWorld(iso.cfg, live=(quiet, chatty))
    world.tmux = _TmuxStub([quiet, chatty])  # tmux order puts the LIAR first
    buf = io.StringIO()
    assert fleet.ls(iso.cfg, world, out=buf) == 0
    rows = [ln for ln in buf.getvalue().splitlines() if ln.lstrip().startswith("●")]
    assert next(i for i, ln in enumerate(rows) if chatty in ln) < next(
        i for i, ln in enumerate(rows) if quiet in ln
    )
