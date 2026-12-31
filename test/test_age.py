"""AGE section — last activity is the age EVERYWHERE (TEST_SPEC §65).

LA (§36) made `cct ls` activity-keyed and scoped itself out of the picker: "picker/top age
live and dormant rows off mapping started_at. Nothing else to switch." That second half was
the bug. `started_at` is when a session was SPAWNED, so `cct top` reported a week-old agent's
age as its birthday while `cct ls` reported the truth. Measured before the fix: of 485
comparable claude rows, 69 disagreed with the dashboard's own last-message truth.

Unit tier: planted transcripts with planted stamps and planted mtimes, no tmux, no
subprocess. FIX-REVERT (run, not assumed): put `_age(m.get("started_at"))` back into
`picker._row_from_mapping` and AGE-01/05/06 go RED; drop the chain follow from
`recency_epoch` and AGE-05 alone goes RED; restore `reverse=(by == "activity")` and AGE-08
goes RED while AGE-07 stays green, because the bucket collapse and the direction are
different defects in the same expression.
"""

import datetime
import json
import os
import time

import pytest
from conftest import FakeWorld

from cct import fleet, picker, top, transcripts

_DAY = 86400.0
_SLACK = 5


def _iso(epoch):
    dt = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _said(epoch):
    return {
        "type": "assistant",
        "timestamp": _iso(epoch),
        "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
    }


# ── AGE-01: one ladder, both verbs ──────────────────────────────────────────
def test_age_01_a_mapped_row_ages_off_last_activity_not_started_at(iso):
    """AGE-01 [U] THE DEFECT: `started_at` is the SPAWN time, so a long-running agent
    reported its own birthday as its age. The transcript says 2 d, `started_at` says
    9 d, and both verbs must say 2 d."""
    now = time.time()
    spoke = now - 2 * _DAY
    uuid, _p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(spoke)])
    name = iso.name("age-one")
    iso.write_mapping(name, uuid=uuid, started_at=int(now - 9 * _DAY))
    m = {"uuid": uuid, "started_at": int(now - 9 * _DAY)}

    assert transcripts.recency_epoch(iso.cfg, m) == pytest.approx(spoke, abs=_SLACK)
    assert fleet._live_recency(iso.cfg, m) == pytest.approx(spoke, abs=_SLACK)
    row = picker._row_from_mapping(iso.cfg, name, "dormant")
    assert row.age == "2d"  # not "9d"
    assert row.recency == pytest.approx(spoke, abs=_SLACK)


def test_age_01b_the_fallback_ladder_is_started_at_then_zero(iso):
    """AGE-01 [U] 79 of 524 real claude rows have no usable transcript -- 44 carry no
    uuid, 35 name one that is not there -- so the `started_at` rung is load-bearing,
    not defensive."""
    born = time.time() - 3 * _DAY
    assert transcripts.recency_epoch(iso.cfg, {"started_at": int(born)}) == pytest.approx(
        born, abs=_SLACK
    )
    gone = {"uuid": "no-such-uuid-at-all", "started_at": int(born)}
    assert transcripts.recency_epoch(iso.cfg, gone) == pytest.approx(born, abs=_SLACK)
    assert transcripts.recency_epoch(iso.cfg, {}) == 0.0
    assert transcripts.recency_epoch(iso.cfg, {"started_at": "not-a-number"}) == 0.0


# ── AGE-02: unmanaged keep file mtime BY RULING ─────────────────────────────
def test_age_02_unmanaged_rows_keep_file_mtime(iso):
    """AGE-02 [U] 36,036 unowned transcripts are not the who-is-alive roster, and the
    ladder's cost is per row. Same reasoning LA applies to adoptables."""
    now = time.time()
    uuid, p = iso.seed_transcript(
        iso.agent_root, title="Orphan", extra_lines=[_said(now - 9 * _DAY)]
    )
    os.utime(p, (now - 3600, now - 3600))  # mtime 1h, newest stamp 9d
    rows = picker.build_rows(iso.cfg, FakeWorld(iso.cfg, live=set()))
    un = [r for r in rows if r.kind == "unmanaged" and r.uuid == uuid]
    assert un, "the seeded transcript should be unmanaged"
    assert un[0].age == "1h"  # the MTIME, deliberately, not the 9d stamp


# ── AGE-03/04: the index behind find_transcript ─────────────────────────────
def test_age_03_an_index_miss_falls_back_to_the_targeted_glob(iso):
    """AGE-03 [U] the fallback is what keeps the freshness-sensitive callers correct:
    registry phantom detection and the post-spawn resolve ask about a transcript created
    SECONDS AGO, after the index for this build was taken."""
    transcripts.invalidate_path_index()
    seen, _p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    for _ in range(transcripts._INDEX_AFTER + 1):  # force the index to exist
        transcripts.find_transcript(iso.cfg, seen)
    assert transcripts._index.paths is not None, "the threshold should have built it"

    fresh, fp = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    assert fresh not in transcripts._index.paths  # created AFTER the snapshot
    assert transcripts.find_transcript(iso.cfg, fresh) == fp  # found anyway, via the glob


def test_age_03d_a_miss_relists_only_moved_dirs_and_never_globs(iso, monkeypatch):
    """AGE-03 [U] an index miss no longer globs EVERY project dir (143 misses = 0.8 s of an
    `ls --all --json`): it re-lists the dirs that are new or whose mtime moved. Freshness is
    unchanged: a file made after the snapshot, in an old dir or a new one, still resolves."""
    transcripts.invalidate_path_index()
    seen, sp = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    old = time.time() - 3600
    os.utime(os.path.dirname(sp), (old, old))  # a settled dir, so its mtime is trusted
    for _ in range(transcripts._INDEX_AFTER + 1):
        transcripts.find_transcript(iso.cfg, seen)
    assert transcripts._index.paths is not None

    real_glob = transcripts.glob.glob

    def _no_store_glob(pattern: str, *a: object, **k: object) -> list[str]:
        assert not pattern.endswith(".jsonl"), "a miss on a built index must not glob the store"
        return real_glob(pattern, *a, **k)  # the account-root listing is a different, cheap glob

    monkeypatch.setattr(transcripts.glob, "glob", _no_store_glob)
    assert transcripts.find_transcript(iso.cfg, "no-such-uuid") is None  # a true miss
    same, same_p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    assert os.path.dirname(same_p) == os.path.dirname(sp)  # an OLD dir that moved
    assert transcripts.find_transcript(iso.cfg, same) == same_p
    other, other_p = iso.seed_transcript(
        os.path.join(iso.agent_root, "elsewhere"), extra_lines=[_said(time.time())]
    )
    assert os.path.dirname(other_p) != os.path.dirname(sp)  # a NEW project dir
    assert transcripts.find_transcript(iso.cfg, other) == other_p


def test_age_03e_a_dir_touched_this_tick_is_never_trusted(iso, monkeypatch):
    """AGE-03 [U] filesystem timestamps are coarse: a file made in the same tick AFTER our
    listing leaves the dir mtime unchanged. A dir touched within the tick is recorded as
    always-stale, so the later file is found even with the mtime pinned back to the same value."""
    transcripts.invalidate_path_index()
    seen, sp = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    pdir = os.path.dirname(sp)
    for _ in range(transcripts._INDEX_AFTER + 1):
        transcripts.find_transcript(iso.cfg, seen)
    assert transcripts._index.dirs[pdir] == -1  # fresh dir: not trusted
    pinned = os.stat(pdir).st_mtime_ns
    late, late_p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    os.utime(pdir, ns=(pinned, pinned))  # the same-tick case: mtime did not move
    assert transcripts.find_transcript(iso.cfg, late) == late_p


def test_age_03b_a_stale_index_entry_does_not_resolve(iso):
    """AGE-03 [U] a hit is existence-checked: the index is a snapshot, and a file deleted
    since it was taken must not resolve just because it was there once."""
    transcripts.invalidate_path_index()
    uuid, p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    for _ in range(transcripts._INDEX_AFTER + 1):
        transcripts.find_transcript(iso.cfg, uuid)
    assert transcripts._index.paths and uuid in transcripts._index.paths
    os.remove(p)
    assert transcripts.find_transcript(iso.cfg, uuid) is None


def test_age_03c_the_index_builder_tolerates_a_store_it_cannot_walk(iso):
    """AGE-03 [U] the builder must DEGRADE, never raise: `find_transcript` is on the resolve
    path of almost every verb, so a store that cannot be walked has to fall through to the
    glob and return None rather than take the fleet down.

    Three shapes the real store actually contains, and the gate found all three uncovered:
    a non-directory entry sitting directly in `projects_dir` (claude writes sidecar files
    there), a non-`.jsonl` file inside a project dir (the `custom-title.json` sidecars), and
    a root that cannot be read at all.
    """
    transcripts.invalidate_path_index()
    uuid, path = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    # a plain FILE where a project dir would be, and a non-transcript file inside a real one
    with open(os.path.join(iso.projects_dir, "not-a-project-dir"), "w") as fh:
        fh.write("x")
    with open(os.path.join(os.path.dirname(path), "custom-title.json"), "w") as fh:
        fh.write('{"customTitle":"x"}')
    for _ in range(transcripts._INDEX_AFTER + 1):
        transcripts.find_transcript(iso.cfg, uuid)
    assert transcripts._index.paths is not None
    assert transcripts.find_transcript(iso.cfg, uuid) == path  # the real one still resolves
    assert "not-a-project-dir" not in transcripts._index.paths
    assert "custom-title" not in transcripts._index.paths

    # a root that cannot be walked at all: {} and no exception, so the caller globs and gets None
    assert transcripts._build_path_index(os.path.join(iso.projects_dir, "no", "such", "dir")) == {}
    transcripts.invalidate_path_index()
    missing = os.path.join(iso.projects_dir, "also-absent")
    for _ in range(transcripts._INDEX_AFTER + 1):
        assert transcripts.find_transcript(iso.cfg, uuid, root=missing) is None


def test_age_04_the_index_is_not_built_for_one_lookup(iso):
    """AGE-04 [U] MEASURED crossover (508 uuids, 191 project dirs, 3 repeats per N,
    strategies alternating): N=1 glob 1.5 ms vs index 46.2; N=32 a dead tie 31.9 vs 32.6;
    N=508 glob 617.6 vs index 104.6. Threshold 32, so `cct send` resolving ONE uuid pays
    exactly today's single glob and nothing more."""
    transcripts.invalidate_path_index()
    uuid, p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    assert transcripts.find_transcript(iso.cfg, uuid) == p
    assert transcripts._index.paths is None, "one lookup must not build a whole-store index"
    for _ in range(transcripts._INDEX_AFTER - 2):
        transcripts.find_transcript(iso.cfg, uuid)
    assert transcripts._index.paths is None  # still under the threshold
    transcripts.find_transcript(iso.cfg, uuid)
    assert transcripts._index.paths is not None


def test_age_04b_the_index_lifetime_is_one_roster_build(iso):
    """AGE-04 [U] NOT a process-lifetime cache (R7, as for chain terminals): `cct top
    --interval` re-snapshots in ONE process, so an index outliving a tick would serve
    paths for a store that has moved on."""
    transcripts.invalidate_path_index()
    uuid, _p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(time.time())])
    for _ in range(transcripts._INDEX_AFTER + 1):
        transcripts.find_transcript(iso.cfg, uuid)
    assert transcripts._index.paths is not None
    picker.build_rows(iso.cfg, FakeWorld(iso.cfg, live=set()))
    assert transcripts._index.lookups == 0, "build_rows must invalidate at entry"


# ── AGE-05: the roll chain ──────────────────────────────────────────────────
def test_age_05_recency_follows_the_roll_chain(iso):
    """AGE-05 [U] a mapping keeps the SPAWN uuid forever and `find_transcript` returns
    hits[0] for ONE uuid, following nothing -- so a rolled session's recency lives in a
    file the stored uuid does not name. 3 of 570 rows on a real store, understated by up
    to 29.2 h, and they are exactly the acceptance baseline's negative deltas."""
    now = time.time()
    old_spoke, new_spoke = now - 30 * 3600, now - 600
    successor, _sp = iso.seed_transcript(iso.agent_root, extra_lines=[_said(new_spoke)])
    rolled, rp = iso.seed_transcript(iso.agent_root, extra_lines=[_said(old_spoke)])
    with open(rp, "a") as fh:  # the marker claude writes when a conversation moves file
        fh.write(
            json.dumps(
                {
                    "type": "continued-in",
                    "sessionId": rolled,
                    "continuedInSessionId": successor,
                    "timestamp": _iso(now - 1800),
                }
            )
            + "\n"
        )
    m = {"uuid": rolled, "started_at": int(now - 9 * _DAY)}
    got = transcripts.recency_epoch(iso.cfg, m)
    # The marker's OWN timestamp is the trap: it is the newest stamp IN THE ROLLED FILE, so
    # a ladder that does not follow the chain returns now-1800 instead of the stale
    # now-108000 and looks almost right. My first draft named the successor in `sessionId`
    # rather than `continuedInSessionId` and caught exactly that near-miss value.
    assert got == pytest.approx(new_spoke, abs=_SLACK), "must read the SUCCESSOR's stamp"
    assert got != pytest.approx(old_spoke, abs=_SLACK)


# ── AGE-06/07/08: the numeric key and the sort ──────────────────────────────
def test_age_06_top_json_exposes_the_numeric_recency(iso):
    """AGE-06 [I] TOP-09 amended: existing fields FROZEN, ADDITIVE allowed with their own
    spec line. cct-dashboard-dev reverse-engineers recency from the rendered string
    today; this is that value."""
    now = time.time()
    spoke = now - 4 * 3600
    uuid, _p = iso.seed_transcript(iso.agent_root, extra_lines=[_said(spoke)])
    name = iso.name("age-json")
    iso.write_mapping(name, uuid=uuid, started_at=int(now - 9 * _DAY))
    rows = top.snapshot(iso.cfg, FakeWorld(iso.cfg, live=set()))
    row = next(r for r in rows if r["name"] == name)
    assert row["age"] == "4h"
    assert row["last_activity_epoch"] == pytest.approx(spoke, abs=_SLACK)


def test_age_07_the_sort_reads_the_numeric_not_the_rendered_bucket():
    """AGE-07 [U] the rendered age is floor-rounded to ONE unit, so re-parsing it
    collapsed 567 distinct epochs into 107 buckets and left 538 of 570 rows (94%) tied;
    the largest bucket was 33 rows all rendering "64d", ordered among themselves by name.
    Two rows inside one bucket must still order by their true recency."""
    now = time.time()
    # THE NAMES ARE ANTI-CORRELATED WITH RECENCY ON PURPOSE. My first draft named the fresher
    # row "aa-newer" and the older one "zz-older", so alphabetical order and recency order
    # AGREED and the assertion held under either key -- age-07 SURVIVED against it. The arm
    # found a confounded fixture, which is what arms are for. Now the fresher row sorts LAST
    # by name, so only a recency key can produce the expected order.
    rows = [
        {
            "name": "aa-older",
            "age": "2h",
            "last_activity_epoch": now - 2.9 * 3600,
            "state": "idle",
            "fleet": "a",
            "tags": [],
        },
        {
            "name": "zz-fresher",
            "age": "2h",
            "last_activity_epoch": now - 2.1 * 3600,
            "state": "idle",
            "fleet": "a",
            "tags": [],
        },
    ]
    assert [r["name"] for r in top.sort_rows(rows, "activity")] == ["zz-fresher", "aa-older"]
    # and the rendered strings really were identical, so the old key could not tell them apart
    assert rows[0]["age"] == rows[1]["age"] == "2h"


def test_age_07b_an_old_remote_peer_without_the_field_still_interleaves():
    """AGE-07 [U] an un-upgraded host's `cct top --json` sends `age` and no numeric.
    Scoring those 0.0 would park EVERY remote row at "oldest"; deriving from the rendered
    string is the old coarse path, kept for exactly this case."""
    now = time.time()
    rows = [
        {"name": "remote-old", "age": "3h", "state": "idle", "fleet": "a", "tags": []},
        {
            "name": "local-new",
            "age": "1m",
            "last_activity_epoch": now - 60,
            "state": "idle",
            "fleet": "a",
            "tags": [],
        },
        {"name": "remote-mid", "age": "30m", "state": "idle", "fleet": "a", "tags": []},
    ]
    assert [r["name"] for r in top.sort_rows(rows, "activity")] == [
        "local-new",
        "remote-mid",
        "remote-old",
    ]
    # `now` is passed in because the clock is read ONCE PER SORT, not per row (see
    # `_recency_of`): per-row reads made two equal rendered ages differ by microseconds and
    # made AGE-08's tiebreak unreachable for exactly these old-peer rows.
    assert top._recency_of({"age": "?"}, time.time()) == 0.0  # unknown stays "oldest"


def test_age_08_every_sort_is_ascending_and_activity_is_freshest_first():
    """AGE-08 [U] TWO defects fell out of one `reverse=`. DIRECTION: `sort_rows` has
    always documented "freshest first" and did the opposite -- `_age_seconds("1h")` is
    3600 against `("5m")` 300, and reverse put the LARGER age first, so the least recently
    active session was listed at the top. TIEBREAK: reverse flipped the WHOLE tuple, so
    the name tiebreak ran descending under activity and ascending everywhere else."""
    now = time.time()
    mk = lambda n, secs: {  # noqa: E731
        "name": n,
        "age": "x",
        "last_activity_epoch": now - secs,
        "state": "idle",
        "fleet": "a",
        "tags": [],
    }
    assert [r["name"] for r in top.sort_rows([mk("old", 3600), mk("new", 300)], "activity")] == [
        "new",
        "old",
    ]
    # both permutations here too. This fixture DOES carry last_activity_epoch so its tiebreak
    # was always reached -- unlike test_cov_top's, which took the old-peer fallback and passed
    # on fixture order alone -- but a one-permutation assertion is an accident waiting for the
    # property to change underneath it, which is what happened over there.
    zulu, abel = mk("zulu", 300), mk("abel", 300)
    for tied in ([zulu, abel], [abel, zulu]):
        assert [r["name"] for r in top.sort_rows(tied, "activity")] == ["abel", "zulu"], tied
    assert "reverse" not in top.sort_rows.__code__.co_names
