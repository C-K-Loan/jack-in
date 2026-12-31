"""STK/VOC — `cct set-task` + the agent state vocabulary (TEST_SPEC section 52).

Unit by default: `name=` skips the identity ladder, so the record logic runs in-process with no
tmux. The integration leg at the bottom proves the FLEET SURFACES (ls/who) actually carry the
fields — a record on disk that no surface renders would be a field nobody reads.
"""

import calendar
import io
import json
import os
import time

import pytest
from test_flt import spawn

from cct import fleet, status
from cct.errors import CctError
from cct.resolve import World

A = "stk-a"


def _set(iso, *args, name=A, **kw):
    return status.set_task(
        iso.cfg, World(iso.cfg), *args, name=iso.name(name), out=io.StringIO(), **kw
    )


def _state(iso, *args, name=A, **kw):
    return status.agent_status(
        iso.cfg, World(iso.cfg), *args, name=iso.name(name), out=io.StringIO(), **kw
    )


def _rec(iso, name=A):
    return status.record(iso.cfg, iso.name(name))


def _shown(iso, name=A):
    buf = io.StringIO()
    status.set_task(iso.cfg, World(iso.cfg), name=iso.name(name), out=buf)
    return buf.getvalue()


# ── STK-01 the limits REFUSE, never truncate ────────────────────────────────
def test_stk_01_task_over_limit_refused_with_the_number(iso):
    with pytest.raises(CctError) as e:
        _set(iso, "x" * 81)
    assert "81 chars, limit 80" in str(e.value) and e.value.exit_code == 1
    assert _rec(iso) == {}  # refused BEFORE any write: no half-record on disk
    _set(iso, "x" * 80)  # the boundary itself is accepted
    assert _rec(iso)["task"] == "x" * 80


def test_stk_01b_outcome_over_limit_refused(iso):
    _set(iso, "ship it")
    with pytest.raises(CctError) as e:
        _set(iso, done="y" * 81)
    assert "outcome is 81 chars, limit 80" in str(e.value)
    assert _rec(iso)["task"] == "ship it"  # the open task survives a refused close


# ── STK-02 --ref splits on the FIRST colon; an unknown type keeps everything ─
def test_stk_02_ref_splits_on_first_colon_only(iso):
    _set(iso, "read the docs", ref="url:https://example.com/a:b#frag")
    rec = _rec(iso)
    assert (rec["ref_type"], rec["ref"]) == ("url", "https://example.com/a:b#frag")


def test_stk_02b_unknown_type_is_other_and_keeps_the_whole_string(iso):
    _set(iso, "notion thing", ref="notion:abc-123")
    rec = _rec(iso)
    # type=other per spec, but the WORD that says where to look is not dropped
    assert (rec["ref_type"], rec["ref"]) == ("other", "notion:abc-123")


def test_stk_02c_ref_without_a_colon_or_an_id_refused(iso):
    with pytest.raises(CctError) as e:
        _set(iso, "t", ref="noparse")
    assert "--ref needs <type>:<id>" in str(e.value)
    with pytest.raises(CctError) as e:
        _set(iso, "t", ref="file:")
    assert "names a type but no id" in str(e.value)


def test_stk_02d_known_types_keep_their_own_name(iso):
    for kind in status.REF_TYPES:
        _set(iso, f"work on {kind}", ref=f"{kind}:42")
        assert _rec(iso)["ref_type"] == kind


# ── STK-03/04 --done appends, --clear does not ──────────────────────────────
def test_stk_03_done_appends_history_and_clears_current(iso):
    _set(iso, "ship the ladder", ref="tracker:TASK-167")
    _set(iso, done="landed in e2d8537")
    rec = _rec(iso)
    assert [k for k in ("task", "ref", "ref_type", "started_at") if k in rec] == []
    assert len(rec["tasks"]) == 1
    entry = rec["tasks"][0]
    assert entry["task"] == "ship the ladder" and entry["outcome"] == "landed in e2d8537"
    assert entry["ref_type"] == "tracker" and entry["ended_at"]


def test_stk_04_clear_does_not_append(iso):
    _set(iso, "abandon me")
    _set(iso, clear=True)
    rec = _rec(iso)
    assert "task" not in rec and "tasks" not in rec


def test_stk_04b_clear_is_idempotent_done_is_not(iso):
    assert _set(iso, clear=True) == 0  # the asked END STATE already holds
    with pytest.raises(CctError) as e:
        _set(iso, done="nothing")
    assert "no current task to close" in str(e.value)


# ── STK-05 history cap ──────────────────────────────────────────────────────
def test_stk_05_history_caps_at_50_newest_last(iso):
    for i in range(55):
        _set(iso, f"task {i}")
        _set(iso, done=f"done {i}")
    hist = _rec(iso)["tasks"]
    assert len(hist) == status.HISTORY_CAP == 50
    assert hist[-1]["outcome"] == "done 54" and hist[0]["outcome"] == "done 5"


# ── STK-06 NEITHER verb wipes the other's half (the defect this unit fixes) ─
def test_stk_06_agent_status_keeps_the_task_and_set_task_keeps_the_state(iso):
    _set(iso, "build set-task", ref="github:example-org/demo-app#12")
    _state(iso, "working", "on the pins")
    rec = _rec(iso)
    assert rec["task"] == "build set-task" and rec["ref"] == "example-org/demo-app#12"
    assert rec["state"] == "working" and rec["reason"] == "on the pins"
    _set(iso, "next thing")
    rec = _rec(iso)
    assert rec["state"] == "working" and rec["reason"] == "on the pins"
    assert rec["task"] == "next thing"


def _backdate(iso, field, stamp="2026-01-01T00:00:00Z", name=A):
    """Rewrite one stamp in the record on disk, in the past.

    A same-second rewrite is INVISIBLE at the record's 1-second resolution, so a pin that
    compares before/after within one test cannot tell "not rewritten" from "rewritten with the
    same value" — measured: the arm for this guard SURVIVED until the stamp spanned a value the
    code under test could not have produced.
    """
    path = os.path.join(iso.cfg.status_dir, iso.name(name) + ".json")
    with open(path) as fh:
        rec = json.load(fh)
    rec[field] = stamp
    with open(path, "w") as fh:
        json.dump(rec, fh, indent=2)
    return stamp


def test_stk_06b_set_task_does_not_refresh_the_state_stamp(iso):
    _state(iso, "working", "published once")
    stamped = _backdate(iso, "updated_at")
    _set(iso, "a task an hour later")
    # updated_at is the STATE's freshness (the observer gates on it): a task change must not
    # make a stale state look just-published.
    assert _rec(iso)["updated_at"] == stamped
    assert _rec(iso)["started_at"] > stamped


def test_stk_06c_a_task_first_record_still_identifies_itself(iso):
    _set(iso, "no state yet")
    rec = _rec(iso)
    assert rec["session_name"] == iso.name(A) and rec["identifier"] == iso.name(A)
    assert rec["updated_at"]  # minted on first write, so a reader can always parse the age
    assert rec["state"] == "" and rec["reason"] == ""


# ── STK-07 a new task over an open one is SUPERSEDED, not closed ────────────
def test_stk_07_supersede_appends_an_entry_with_no_outcome_key(iso):
    _set(iso, "first")
    _set(iso, "second")
    rec = _rec(iso)
    assert rec["task"] == "second" and len(rec["tasks"]) == 1
    entry = rec["tasks"][0]
    assert entry["task"] == "first" and entry["ended_at"]
    assert "outcome" not in entry  # the ABSENCE says "replaced", so no word is invented


def test_stk_07b_a_ref_only_task_is_archived_too(iso):
    # a tracker task has NO text, so a guard that only looked at `task` would drop it from
    # history without a trace
    _set(iso, "", ref="tracker:TASK-1")
    _set(iso, "", ref="tracker:TASK-2")
    hist = _rec(iso)["tasks"]
    assert [e["ref"] for e in hist] == ["TASK-1"] and "task" not in hist[0]


# ── STK-08 text required EXCEPT with a tracker ref (the closed conflict) ─────
def test_stk_08_text_required_except_for_a_tracker_ref(iso):
    with pytest.raises(CctError) as e:
        _set(iso, "", ref="file:docs/x.md")
    assert "only --ref task:<id> / tracker:<id> may stand alone" in str(e.value)
    assert _set(iso, "", ref="tracker:TASK-167") == 0
    rec = _rec(iso)
    assert rec["ref"] == "TASK-167" and "task" not in rec


# ── STK-09 the bare read ────────────────────────────────────────────────────
def test_stk_09_bare_read_shows_task_ref_and_age(iso):
    """THE AGE IS PINNED BY SHAPE, NOT BY VALUE (fixed 2026-10-12).

    This asserted "started 0s ago" and reddened a gate at load 23.7 with "started 1s ago": two
    `cct` invocations land in different seconds on a loaded box, so the literal was a wall-clock
    constant standing in for the condition "an age is rendered". My own test, my own flake class,
    and the same one tonight's sweep inherits. The regex keeps BOTH things the case cares about —
    the unit is seconds, not minutes, and the number is small — without depending on which second
    the second invocation lands in.
    """
    import re

    _set(iso, "read me", ref="jira:ABC-12")
    out = _shown(iso)
    assert "read me" in out and "[jira:ABC-12]" in out
    m = re.search(r"started (\d+)s ago", out)
    assert m and int(m.group(1)) < 60, out


def test_stk_09b_bare_read_with_nothing_says_so_and_counts_history(iso):
    assert "no current task" in _shown(iso)
    _set(iso, "one")
    _set(iso, done="shipped")
    assert "no current task (1 in history)" in _shown(iso)


# ── STK-10 contradictions ───────────────────────────────────────────────────
def test_stk_10_contradicting_flags_refused(iso):
    with pytest.raises(CctError) as e:
        _set(iso, done="x", clear=True)
    assert "contradict" in str(e.value)
    with pytest.raises(CctError) as e:
        _set(iso, "new text", done="x")
    assert "takes no new text" in str(e.value)


# ── STK-11 the record shape: frozen C5 prefix + additive tail, in order ─────
def test_stk_11_frozen_prefix_then_additive_tail_in_order(iso):
    _state(iso, "waiting", "for the reviewer", on="agent")
    _set(iso, "shaped", ref="tracker:TASK-1")
    _set(iso, done="ok")
    _set(iso, "shaped again", ref="tracker:TASK-2")
    keys = list(_rec(iso))
    assert keys[:5] == ["session_name", "identifier", "state", "reason", "updated_at"]
    assert keys[5:] == ["on", "task", "ref_type", "ref", "started_at", "tasks"]


def test_stk_11b_a_never_tasked_agent_keeps_the_five_key_file(iso):
    _state(iso, "idle")
    # C2 additive-keys: a field that is never minted cannot break an external reader
    assert list(_rec(iso)) == ["session_name", "identifier", "state", "reason", "updated_at"]


# ── VOC-01/02/03 the enum and --on ─────────────────────────────────────────
def test_voc_01_unknown_state_refused_with_the_list(iso):
    with pytest.raises(CctError) as e:
        _state(iso, "cooking", "pre-enum word")
    msg = str(e.value)
    assert "unknown state 'cooking'" in msg and e.value.exit_code == 1
    for word in status.STATES:
        assert word in msg
    assert _rec(iso) == {}  # refused, and nothing written


def test_voc_02_waiting_defaults_to_other_blocked_stays_blank(iso):
    _state(iso, "waiting", "on something")
    assert _rec(iso)["on"] == "other"
    _state(iso, "blocked", "on something else")
    # only `waiting` defaults: inventing a target for `blocked` would hide WHICH someone
    # must act, on the one signal that means someone must.
    assert "on" not in _rec(iso)


def test_voc_03_on_target_validated(iso):
    with pytest.raises(CctError) as e:
        _state(iso, "blocked", "needs USER", on="user")
    assert "unknown --on target 'user'" in str(e.value)
    _state(iso, "blocked", "needs USER", on="human")
    assert _rec(iso)["on"] == "human"


def test_voc_04_reason_over_limit_refused_with_the_number(iso):
    """VOC-04 the reason limit REFUSES with the number, and it is 1500 -- NOT set-task's 80.

    RAISED 80 -> 1500 FROM FIELD DATA (USER build order D, 2026-10-23), not from a guess:
    home-project's real status records carry up to FIVE full-sentence segments at ~1200 chars, so
    the 320 first proposed would itself have refused live traffic. The reason is the Inbox
    payload -- each "| Q:", "REVIEW:" and HARD blocker segment has to be one or two FULL
    SELF-CONTAINED SENTENCES -- because a question that needs the agent opened to be understood
    is a question nobody can answer from the dashboard.

    THE TWO LIMITS ARE PINNED AGAINST EACH OTHER, because the one mistake here is one constant
    serving both verbs, which is what it WAS. A task is a label and the 10-word rule still
    governs it, so set-task must not move when this does; STK-01 holds the 80 end.

    AND THE REALISTIC CASE IS LOAD-BEARING, not decoration: a boundary-only test passes against
    ANY shared constant, so it would have passed at 80 and at 320 alike and told us nothing.
    """
    from cct.status import REASON_MAX, TEXT_MAX

    assert (TEXT_MAX, REASON_MAX) == (80, 1500), (TEXT_MAX, REASON_MAX)
    # SIZED OFF THE CONSTANT, never a literal (cct-architect's hazard note). A literal payload
    # drifts from the limit the moment the limit moves, and the failure is silent in the worst
    # direction: a payload that is no longer OVER the limit stops provoking the refusal, so the
    # case can no longer tell a working guard from a deleted one and arm voc-04 goes green while
    # LOOKING armed. REASON_MAX + 1 cannot drift.
    over = REASON_MAX + 1
    with pytest.raises(CctError) as e:
        _state(iso, "working", "r" * over)
    assert f"reason is {over} chars, limit {REASON_MAX}" in str(e.value)
    assert e.value.exit_code == 1
    assert _rec(iso) == {}, "a refusal left a half-record on disk"

    # the boundary itself is accepted
    _state(iso, "working", "r" * REASON_MAX)
    assert len(_rec(iso)["reason"]) == REASON_MAX

    # FIVE FULL-SENTENCE SEGMENTS at the shape the field data showed: this is what the bump is
    # FOR, and it is > 320, so it also pins that the intermediate proposal was insufficient.
    real = " | ".join(
        [
            "Rebuilding the slice cache after the routing change landed on all four hosts.",
            "Q: should prefer-live wait for the state-carrying query, or ship refusal-on-ambiguity "
            "now and revisit at U2? The census shows 10 colliding names, 9 of them dead-dead rows.",
            "REVIEW: the sbxbin teardown is registered at module level now, so import-time "
            "failures are covered; the SIGTERM remainder still needs the reaper unit.",
            "Q: do you want the reason-bump and the inbox verb in one sha, or split so the bump "
            "ships tonight while nine agents are waiting to re-stamp?",
            "HARD: cannot verify the host-c arm until its Linux side has cct installed.",
        ]
    )
    assert 320 < len(real) <= REASON_MAX, len(real)
    _state(iso, "working", real)
    assert _rec(iso)["reason"] == real, "a full-sentence Inbox reason was altered"

    # and set-task is UNMOVED by the bump -- independent limits, not a shared one
    with pytest.raises(CctError) as e2:
        _set(iso, "t" * 81)
    assert "81 chars, limit 80" in str(e2.value)


def test_voc_05_a_state_change_drops_a_stale_on_target(iso):
    _state(iso, "blocked", "needs USER", on="human")
    # PROVE THE PREMISE: one line both writes and clears `on`, so a test that only looks at the
    # END state passes when that line is deleted — the target was never there to drop. Measured:
    # the arm SURVIVED until this assertion existed.
    assert _rec(iso)["on"] == "human"
    _state(iso, "working", "unblocked")
    # `on` belongs to the WAIT, not to the agent: carrying it into `working` would publish a
    # wait target for an agent that is no longer waiting.
    assert "on" not in _rec(iso)


def test_voc_06_out_of_vocabulary_state_on_disk_is_read_unchanged(iso):
    os.makedirs(iso.cfg.status_dir, exist_ok=True)
    path = os.path.join(iso.cfg.status_dir, iso.name(A) + ".json")
    legacy = {
        "session_name": iso.name(A),
        "identifier": iso.name(A),
        "state": "ready_for_review",
        "reason": "pre-enum",
        "updated_at": "2026-10-05T01:00:10Z",
    }
    with open(path, "w") as fh:
        json.dump(legacy, fh, indent=2)
    # TOLERATE ON READ: the reader shows it verbatim and does not rewrite it
    assert status.record(iso.cfg, iso.name(A))["state"] == "ready_for_review"
    assert fleet._status_fields(iso.cfg, iso.name(A))["state"] == "ready_for_review"
    _set(iso, "a task beside the legacy state")
    with open(path) as fh:
        assert json.load(fh)["state"] == "ready_for_review"


def test_voc_07_a_corrupt_record_reads_as_absent_not_as_a_crash(iso):
    os.makedirs(iso.cfg.status_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.status_dir, iso.name(A) + ".json"), "w") as fh:
        fh.write("{not json")
    assert status.record(iso.cfg, iso.name(A)) == {}
    assert "no current task" in _shown(iso)


# ── STK-12 summary() is the fan-out renderer: cache, never a request ───────
def test_stk_12_summary_prefers_text_then_cache_then_ref():
    assert status.summary({}) == ""
    assert status.summary({"ref_type": "tracker", "ref": "T-1"}) == "tracker:T-1"
    assert status.summary({"title_cache": "cached", "ref_type": "tracker", "ref": "T-1"}) == (
        "cached  [tracker:T-1]"
    )
    assert status.summary({"task": "typed", "title_cache": "cached"}) == "typed"


# ── STK-09c the age formatter: unparsable in, compact out ──────────────────
def test_stk_09c_age_units_and_an_unparsable_stamp(monkeypatch):
    now = calendar.timegm(time.gmtime())
    # FROZEN: `_age` reads the wall clock, so a second ticking between the stamp and the call
    # turned "5s" into "6s" under gate load (9f58de5 gate). The clock is injected, not raced.
    monkeypatch.setattr(status.time, "time", lambda: float(now))
    for delta, want in ((5, "5s"), (180, "3m"), (7200, "2h"), (localtime := 200000, "2d")):
        stamp = time.strftime(status._FMT, time.gmtime(now - delta))
        assert status._age(stamp) == want, (delta, localtime)
    # a stamp no strptime can read is '?', never a crash and never a fake age: this record is
    # hand-edited by nobody, but it IS read from disk and disks hold whatever was written
    assert status._age("not-a-stamp") == "?" and status._age("") == "?"


def test_stk_09d_an_unparsable_started_at_renders_as_unknown(iso):
    _set(iso, "task with a broken stamp")
    _backdate(iso, "started_at", "yesterday-ish")
    assert "started ? ago" in _shown(iso)


# ── STK-13 the tracker read-cache (display-time resolution) ─────────────────
def test_stk_13_a_tracker_ref_renders_its_cached_title_or_the_bare_ref_and_never_calls_out(iso):
    """#64: the client is gone. A record that CACHED a title while it existed still shows it (the
    cache is read-only history); one without shows the ref; nothing resolves at display time."""
    _set(iso, "", ref="tracker:TASK-9")
    assert "tracker:TASK-9" in _shown(iso) and "title_cache" not in _rec(iso)
    ident = _rec(iso)["identifier"]
    rec = status.record(iso.cfg, iso.name(A), ident)
    status._write(iso.cfg, ident, status._compose(rec, title_cache="Old Title", title_cache_at="t"))
    assert "Old Title" in _shown(iso)
    _set(iso, "", ref="tracker:TASK-2")
    assert "title_cache" not in _rec(iso)  # a cache for the OLD ref must not survive it
    _set(iso, "my own words", ref="tracker:TASK-2")
    assert "my own words" in _shown(iso)


# ── STK-14 the ladder refusal names the verb ───────────────────────────────
def test_stk_14_no_identity_refuses_per_verb(iso):
    env = {k: v for k, v in iso.env.items() if k not in ("TMUX", "TMUX_PANE", "CCT_SEND_ORIGIN")}
    from cct.config import Config

    cfg = Config.from_env(env)
    with pytest.raises(CctError) as e:
        status.set_task(cfg, World(cfg), "x")
    assert "cct set-task: not inside a tmux session" in str(e.value)
    with pytest.raises(CctError) as e:
        status.agent_status(cfg, World(cfg), "working")
    assert "cct agent-status: not inside a tmux session" in str(e.value)


# ── STK-15 the FLEET SURFACES carry the fields (integration) ───────────────
@pytest.mark.integration
def test_stk_15_ls_and_who_json_carry_task_and_state(iso):
    name = spawn(iso, "grove-dev")
    iso.run_in(name, "register", "registry blurb", "--project", iso.name("grove"), check=0)
    iso.run_in(name, "set-task", "surface me", "--ref", "tracker:TASK-7", check=0)
    iso.run_in(name, "agent-status", "blocked", "needs USER", "--on", "human", check=0)
    live = json.loads(iso.run("ls", "--json", check=0).stdout)["live"]
    row = next(r for r in live if r["name"] == name)
    assert (row["task"], row["ref_type"], row["ref"]) == ("surface me", "tracker", "TASK-7")
    assert (row["state"], row["on"]) == ("blocked", "human") and row["started_at"]
    who = json.loads(iso.run("who", iso.name("grove"), "--json", check=0).stdout)
    entry = next(e for e in who if e["name"] == name)
    assert entry["task"] == "surface me" and entry["state"] == "blocked"
    assert entry["working_on"] == "registry blurb"  # the registry blurb keeps its own meaning
    table = iso.run("who", iso.name("grove"), check=0).stdout
    assert "surface me  [tracker:TASK-7]" in table  # the agent's own task wins in the table


@pytest.mark.integration
def test_stk_15b_a_row_without_a_status_record_is_unchanged(iso):
    name = spawn(iso, "grove-dev")
    row = next(
        r for r in json.loads(iso.run("ls", "--json", check=0).stdout)["live"] if r["name"] == name
    )
    for k in ("state", "on", "task", "ref_type", "ref", "started_at", "title_cache"):
        assert k not in row  # never minted: the envelope is byte-identical for a bare session


# ── STK-16 THE LOCK BOUNDARY, the invariant the unit is named for ──────────
def test_stk_16_both_verbs_read_and_write_inside_one_exclusive_lock(iso, monkeypatch):
    """REVIEWER FINDING (cct-rev-lastact, PASS on b49b930..baf1f4d): "ONE record neither verb
    wipes" rests on read-modify-write INSIDE one exclusive flock, and NOTHING OBSERVED IT.

    Both of its arms survived against the whole suite: deleting set_task's flock entirely, and
    keeping the lock but moving the READ outside it (the lost-update shape). The code was right and
    the invariant was deletable.

    Its own suggestion, and it is the right one: this needs no concurrency harness and no second
    process. Stub the record/write seam, record the ORDER of lock-acquire, read, write,
    lock-release, and assert it. Deterministic, no fork, kills both arms.
    """
    import contextlib

    from cct import status as status_mod

    for verb in ("set_task", "agent_status"):
        events: list[str] = []

        @contextlib.contextmanager
        def _watched_lock(_path, events=events):
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

        real_record, real_write = status_mod.record, status_mod._write

        def _watched_record(*a, events=events, _real=real_record, **kw):
            events.append("read")
            return _real(*a, **kw)

        def _watched_write(*a, events=events, _real=real_write, **kw):
            events.append("write")
            return _real(*a, **kw)

        monkeypatch.setattr(status_mod, "locked", _watched_lock)
        monkeypatch.setattr(status_mod, "record", _watched_record)
        monkeypatch.setattr(status_mod, "_write", _watched_write)
        if verb == "set_task":
            _set(iso, "under the lock")
        else:
            _state(iso, "working", "under the lock")
        # the READ and the WRITE both sit strictly between one acquire and its release
        assert events[0] == "lock", (verb, events)
        assert events[-1] == "unlock", (verb, events)
        inside = events[1:-1]
        assert "read" in inside and "write" in inside, (verb, events)
        assert inside.index("read") < inside.index("write"), (verb, events)
        assert events.count("lock") == events.count("unlock") == 1, (verb, events)


def test_stk_18_inbox_lists_open_items_and_writes_nothing(iso, tmp_path):
    """STK-18 [U] `cct inbox`: the OPEN Q:/REVIEW:/HARD items, own by default, READ-ONLY.

    It parses the fleet's existing TEXT contract -- a question is a "| Q: <text>" segment in the
    agent-status reason, a review request is "REVIEW: ...", a hard blocker is "HARD: ..." -- and
    it reads the same records agent-status writes, with NO dashboard dependency. That last
    constraint is why it cannot consult dash-answers.json even though that is where answers live.

    OPEN MEANS STILL IN THE REASON, asserted here as a decision: a reason is rewritten on every
    re-stamp, so an item disappears when its author stops reporting it. That is the only
    answered-signal available -- the dashboard keys answers by `qid`, and agent-status v2's
    `questions: [{qid, q, ts}]` field is not shipped, so a reason's text carries no id to key on.

    READ-ONLY IS THE STRUCTURAL ONE, and it is the U0 lesson one verb later: a "read" that
    creates a dir or writes a record is the failure mode a listing verb is most likely to have,
    so the status dir is snapshotted before and after rather than argued about.
    """
    import os as _os

    other = "stk18-other"
    _state(
        iso,
        "working",
        "Rebuilding the cache. | Q: ship refusal-on-ambiguity now? | REVIEW: "
        "the teardown is module level now.",
    )
    _state(iso, "blocked", "HARD: host-c has no cct on its Linux side.", on="human", name=other)

    before = sorted(_os.listdir(iso.cfg.status_dir))
    buf = io.StringIO()
    rc = status.inbox(iso.cfg, World(iso.cfg), name=iso.name(A), out=buf)
    own = buf.getvalue()
    assert rc == 0
    # OWN ONLY: my two segments, and NOT the other agent's blocker
    assert "Q" in own and "ship refusal-on-ambiguity now?" in own, own
    assert "REVIEW" in own and "teardown is module level" in own, own
    assert "host-c has no cct" not in own, "own-by-default leaked another agent's item"
    assert "2 open item(s)" in own, own

    # --all: every agent's record, including the HARD blocker
    buf2 = io.StringIO()
    assert status.inbox(iso.cfg, World(iso.cfg), show_all=True, out=buf2) == 0
    allout = buf2.getvalue()
    assert "host-c has no cct" in allout and "ship refusal-on-ambiguity now?" in allout, allout
    assert "HARD" in allout

    # READ-ONLY: not one byte of status state changed, and no new file appeared
    assert sorted(_os.listdir(iso.cfg.status_dir)) == before, "a listing verb wrote to disk"

    # A PLAIN SEGMENT IS NOT AN ITEM -- otherwise every status line becomes an inbox entry and
    # the verb is noise rather than a queue.
    _state(iso, "working", "Rebuilding the cache. | just a progress note.")
    buf3 = io.StringIO()
    status.inbox(iso.cfg, World(iso.cfg), name=iso.name(A), out=buf3)
    assert "no open items" in buf3.getvalue(), buf3.getvalue()

    # A `blocked` STATE IS ITSELF AN OPEN ITEM even with no HARD: prefix -- the state is the
    # report, and an agent that blocked without spelling it is the case most worth surfacing.
    _state(iso, "blocked", "waiting on a ruling", on="human")
    buf4 = io.StringIO()
    status.inbox(iso.cfg, World(iso.cfg), name=iso.name(A), out=buf4)
    assert "BLOCKED" in buf4.getvalue() and "waiting on a ruling" in buf4.getvalue()


def test_stk_20_inbox_through_the_cli_and_a_junk_record(iso):
    """STK-20 [I] the `cct inbox` VERB itself, plus a status dir with an unreadable file.

    STK-18 drives `status.inbox` directly, which leaves the CLI handler -- flag parsing, the
    unknown-flag refusal, the World construction -- entirely unexercised. That is the gap the
    100% floor found: a verb can be fully tested at the function level and still have a dispatch
    nobody ran.

    THE JUNK RECORD IS THE TOLERATE-ON-READ PROPERTY, and it matters more for a LISTING verb than
    for a writer: one corrupt or half-written file in the status dir must cost its own row, never
    the whole inbox. An inbox that refuses to print because one file is broken is worse than one
    that is short by a line.
    """
    import os as _os

    _state(iso, "working", "Rebuilding. | Q: ship it now or wait for U2?")

    # the VERB, through the CLI: own scope resolves via --name, and the item appears
    own = iso.run("inbox", "--name", iso.name(A), check=0)
    assert "ship it now or wait for U2?" in own.stdout, own.stdout
    assert "1 open item(s)" in own.stdout, own.stdout

    # --all through the CLI
    allout = iso.run("inbox", "--all", check=0)
    assert "ship it now or wait for U2?" in allout.stdout, allout.stdout
    assert "fleet-wide" in allout.stdout

    # an unknown flag is a LOUD refusal, never silently ignored
    bad = iso.run("inbox", "--nope", check=None)
    assert bad.returncode == 1, (bad.returncode, bad.stdout, bad.stderr)
    assert "--nope" in (bad.stdout + bad.stderr)

    # A JUNK FILE IN THE STATUS DIR costs its own row and nothing else: not a traceback, not an
    # empty inbox. Both shapes -- unparseable, and valid JSON that is not a record.
    _os.makedirs(iso.cfg.status_dir, exist_ok=True)
    with open(_os.path.join(iso.cfg.status_dir, "zz-corrupt.json"), "w") as fh:
        fh.write("{not json at all")
    with open(_os.path.join(iso.cfg.status_dir, "zz-empty.json"), "w") as fh:
        fh.write("{}")
    still = iso.run("inbox", "--all", check=0)
    assert "ship it now or wait for U2?" in still.stdout, still.stdout
    assert "Traceback" not in (still.stdout + still.stderr)


# ── STK-17 --name IS A PATH COMPONENT, so it is VALIDATED ──────────────────
def test_stk_17_a_traversal_name_is_refused_and_writes_nothing(iso):
    """`_path` joins the identifier under status_dir with no check, and `mapping.load` answers
    None for an unknown name, so `--name ../../x` used to fall through to the raw string and
    write x.json (plus .lock and .tmp) OUTSIDE status_dir. Both verbs go through the one
    `_identity` ladder; both must refuse at the name, before any file exists."""
    import os as _os

    outside = _os.path.realpath(_os.path.join(iso.cfg.status_dir, "..", ".."))
    before = set(_os.listdir(outside))
    # raw strings on purpose, bypassing _state/_set's iso.name() prefixing: the shape is the point
    verbs = {
        "agent-status": lambda n: status.agent_status(
            iso.cfg, World(iso.cfg), "working", name=n, out=io.StringIO()
        ),
        "set-task": lambda n: status.set_task(
            iso.cfg, World(iso.cfg), "x", name=n, out=io.StringIO()
        ),
    }
    for verb, call in verbs.items():
        for bad in ("../../stk17-escape", "stk17/sub", "a:b", "x@y", "../" + iso.name("real")):
            with pytest.raises(CctError) as e:
                call(bad)
            assert e.value.exit_code == 1, (verb, bad)  # usage, from validate_name
        # the generic refusal names the flag it is about (the ':'/'@' arms name the char)
        with pytest.raises(CctError, match=f"{verb} --name"):
            call("../../stk17-escape")
    assert set(_os.listdir(outside)) == before  # nothing escaped status_dir
    assert not _os.path.exists(_os.path.join(iso.cfg.status_dir, "..", "..", "stk17-escape.json"))
    # the CLI surface refuses the same way (rc 1, named flag), nothing written
    r = iso.run("agent-status", "working", "--name", "../../stk17-cli", check=None)
    assert r.returncode == 1 and "--name" in (r.stdout + r.stderr)
    r = iso.run("set-task", "x", "--name", "../../stk17-cli", check=None)
    assert r.returncode == 1 and "--name" in (r.stdout + r.stderr)
    assert not any(f.startswith("stk17") for f in _os.listdir(outside))
    # and a VALID explicit name still works exactly as before (positive control)
    assert _state(iso, "working") == 0
    assert _rec(iso)["state"] == "working"
