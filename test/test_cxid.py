"""CXID section — codex session-id capture (TEST_SPEC §49).

Codex takes no session id at spawn, so cct resumed with `codex resume --last`: the GLOBALLY newest
conversation. Measured on user-linux 2026-10-04, that is not a theoretical hazard. The live codex
session `cct-neutral-review` owned conversation `01a10513`, last written 06:08. An unrelated
conversation `01a10841` was written at 20:52 by a codex app-server-daemon outside any cct pane. So
`--last` that day resumed THE DAEMON'S conversation under that session's name, and reported success.
That pair is why ruling (b) is REFUSE rather than a labelled fallback: resuming the wrong
conversation is data loss wearing a success message.

The id is recoverable without guessing because a live codex process holds its rollout file OPEN and
the file name ends in the id. Three things the obvious implementation gets wrong, all pinned here:
the descriptor NUMBER is incidental (threads share one fd table), the name is NOT a hyphen split
(an ISO timestamp with hyphens precedes the uuid), and ONE pane tree can hold TWO rollout files.
"""

import json
import os

import pytest
from conftest import DUMMY  # the dummy-engine SCRIPT; the sibling dir of the same name is not it

from cct import codexid
from cct import mapping as mapping_mod

ROLLOUT = (
    "/home/x/.codex/sessions/2026/10/04/"
    "rollout-2026-10-04T06-02-07-01a10513-85e8-7b81-aa2f-ecb3837a1a96.jsonl"
)
SID = "01a10513-85e8-7b81-aa2f-ecb3837a1a96"
OTHER = "01a10841-a103-75a2-8ec7-50a418c21ebc"


def fake_tree(monkeypatch, cfg, holders):
    """Pretend the pane's tree is {pid: [open paths]}. Returns nothing; patches the two seams.

    Patches `_descendants` and `_open_targets` rather than /proc or os.listdir: faking os.listdir
    process-wide would also intercept every unrelated directory read in the harness, and a test
    that passes because of THAT is passing for a reason nobody chose.
    """
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: set(holders))
    monkeypatch.setattr(codexid, "_open_targets", holders.get)


def rollout_for(cfg, sid, when="2026-10-04T06-02-07"):
    return os.path.join(
        cfg.codex_dir, "sessions", "2026", "10", "04", f"rollout-{when}-{sid}.jsonl"
    )


# ── CXID-01 the parse, including the wrong one that LOOKS right ─────────────
def test_cxid_01_the_id_is_the_anchored_uuid_not_a_hyphen_split():
    """THE WRONG PARSE PRODUCES A PLAUSIBLE NON-EMPTY STRING, which is why this is pinned.

    The file name embeds an ISO timestamp that also uses hyphens, so `name.split("-")[1]` yields
    "2026": truthy, wrong, and invisible to any assertion that only checks for non-emptiness.
    """
    base = os.path.basename(ROLLOUT)
    m = codexid.ROLLOUT_ID.search(base)
    assert m and m.group(1) == SID
    assert base.split("-")[1] == "2026", "the naive parse really does yield this"
    assert codexid.ROLLOUT_ID.search(base).group(1) != "2026"
    # and it must not match a file that merely mentions a uuid without being a rollout
    assert codexid.ROLLOUT_ID.search(f"notes-{SID}.jsonl") is None
    assert codexid.ROLLOUT_ID.search("rollout-2026-10-04T06-02-07-nope.jsonl") is None


# ── CXID-02 the three states ────────────────────────────────────────────────
def test_cxid_02_the_reader_is_tri_state(iso, monkeypatch):
    """id / "" / UNKNOWN, like transcripts.transcript_holder. "We looked and found nothing" and
    "we could not look" license opposite actions: the first may refuse a resume, the second must
    not, because refusing on an unreadable process table would refuse a perfectly safe resume."""
    cfg = iso.cfg
    fake_tree(monkeypatch, cfg, {11: [rollout_for(cfg, SID)]})
    assert codexid.session_id_for_pane(cfg, 11) == SID

    fake_tree(monkeypatch, cfg, {11: ["/tmp/unrelated.log"]})
    assert codexid.session_id_for_pane(cfg, 11) == "", "looked, nothing open -> empty"

    fake_tree(monkeypatch, cfg, {11: None})
    assert codexid.session_id_for_pane(cfg, 11) == codexid.ID_UNKNOWN, "unreadable -> UNKNOWN"

    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: None)
    assert codexid.session_id_for_pane(cfg, 11) == codexid.ID_UNKNOWN, "no process table -> UNKNOWN"
    assert codexid.session_id_for_pane(cfg, 0) == codexid.ID_UNKNOWN, "no pane pid -> UNKNOWN"


def test_cxid_03_a_descriptor_number_is_never_matched_on(iso, monkeypatch):
    """The brief said "fd 52u". 52 is where codex happened to land, and the same descriptor appears
    in every thread because threads share one fd table. Matching the NUMBER would break the day
    codex opens a different count of files, so the match is on the TARGET PATH."""
    cfg = iso.cfg
    # the rollout sits at an arbitrary descriptor, among many others
    fake_tree(monkeypatch, cfg, {7: ["/dev/null", "/tmp/a", rollout_for(cfg, SID), "/tmp/b"]})
    assert codexid.session_id_for_pane(cfg, 7) == SID


def test_cxid_04_two_rollouts_in_one_tree_is_undecidable(iso, monkeypatch):
    """ARCHITECT RULING: two distinct ids under one pane -> UNKNOWN -> the refusal path.

    Returning the lowest pid's would be a coin flip wearing a result. Real on the box this was
    written on: two distinct codex conversations were open at once (01a10513 in a cct pane,
    01a10841 held by an app-server-daemon), so a scan rooted too high finds both.
    """
    cfg = iso.cfg
    fake_tree(monkeypatch, cfg, {3: [rollout_for(cfg, SID)], 4: [rollout_for(cfg, OTHER)]})
    assert codexid.session_id_for_pane(cfg, 3) == codexid.ID_UNKNOWN
    # the SAME id seen through several threads is NOT ambiguity — that is the normal case
    fake_tree(monkeypatch, cfg, {3: [rollout_for(cfg, SID)], 4: [rollout_for(cfg, SID)]})
    assert codexid.session_id_for_pane(cfg, 3) == SID


def test_cxid_05_a_rollout_outside_the_codex_store_is_not_a_session(iso, monkeypatch):
    """Scoped to the configured codex dir, so a file called rollout-<uuid>.jsonl anywhere else on
    disk — a backup, a copy in /tmp, someone's test fixture — cannot be mistaken for a session."""
    cfg = iso.cfg
    fake_tree(monkeypatch, cfg, {9: [f"/tmp/elsewhere/rollout-2026-10-04T06-02-07-{SID}.jsonl"]})
    assert codexid.session_id_for_pane(cfg, 9) == ""


# ── CXID-06..11 persistence, refusal, override, surfaces ────────────────────
def test_cxid_06_persist_once_verify_forever_drift_flagged_not_healed(iso, monkeypatch):
    """ARCHITECT RULING (a): the first successful read persists; later reads only verify and NEVER
    overwrite. A stored id is what every resume has already been promised, so silently repointing
    it is the class of bug this unit closes — the repoint would be invisible and the next resume
    would land somewhere else. A disagreement is surfaced as DRIFT and the operator decides."""
    cfg = iso.cfg
    name = iso.name("cx6")
    iso.write_mapping(name, uuid="", engine="codex")
    fake_tree(monkeypatch, cfg, {5: [rollout_for(cfg, SID)]})

    got, note = codexid.capture(cfg, name, 5)
    assert (got, note) == (SID, ""), "first read persists"
    assert iso.read_mapping(name)["uuid"] == SID

    # the pane now holds a DIFFERENT conversation
    fake_tree(monkeypatch, cfg, {5: [rollout_for(cfg, OTHER)]})
    got, note = codexid.capture(cfg, name, 5)
    assert got == SID, "the stored id is returned, NOT the observed one"
    assert iso.read_mapping(name)["uuid"] == SID, "and it is not overwritten on disk"
    assert "drift" in note and OTHER[:8] in note
    assert iso.read_mapping(name)["codex_id_drift"] == OTHER

    # agreement again clears the flag rather than leaving a stale warning shouting forever
    fake_tree(monkeypatch, cfg, {5: [rollout_for(cfg, SID)]})
    got, note = codexid.capture(cfg, name, 5)
    assert (got, note) == (SID, "")
    assert not iso.read_mapping(name).get("codex_id_drift")


def test_cxid_07_an_id_that_appears_late_is_still_captured(iso, monkeypatch):
    """ARCHITECT PIN 1: a spawn whose rollout file opens AFTER ready still ends up captured.

    The spawn-ready attempt is bounded and may legitimately miss; the lazy backstop is what makes
    capture eventually certain. Modelled here as the read returning nothing first and the id
    appearing on a later look — which is exactly the sequence the window cannot wait out.
    """
    cfg = iso.cfg
    name = iso.name("cx7")
    iso.write_mapping(name, uuid="", engine="codex")

    fake_tree(monkeypatch, cfg, {5: []})  # ready, but the rollout is not open yet
    assert codexid.capture(cfg, name, 5) == ("", "")
    assert iso.read_mapping(name)["uuid"] == "", "nothing learned, nothing written"

    fake_tree(monkeypatch, cfg, {5: [rollout_for(cfg, SID)]})  # a later path looks again
    assert codexid.capture(cfg, name, 5)[0] == SID
    assert iso.read_mapping(name)["uuid"] == SID, "the backstop closes the window's miss"


def test_cxid_08_a_codex_resume_with_no_id_is_refused_rc1(iso):
    """ARCHITECT PIN 2 and ruling (b): REFUSE, and with a NON-RETRYABLE code.

    rc 1, not 3: no retry can fix a missing id — either something captures it or the operator
    chooses the risk explicitly. An rc-3 refusal would be hammered forever by any retry loop,
    which is the AT-06/REV-05 hazard.
    """
    name = iso.name("cx8")
    iso.write_mapping(name, uuid="", engine="codex")
    r = iso.run(name, check=None, timeout=90)
    assert r.returncode == 1, f"expected rc 1 (non-retryable), got {r.returncode}: {r.stderr}"
    assert "no session id captured" in r.stderr
    assert "--last" in r.stderr and "adopt" in r.stderr, "the refusal must name both escapes"


def test_cxid_09_the_last_override_works_and_is_recorded(iso):
    """ARCHITECT PIN 3: the explicit override performs the old behaviour and is LOGGED.

    Logged durably, not just printed: `resume_status=last-override` is the field `ls`/`who` already
    surface, so "this session was resumed by whatever conversation happened to be newest" is still
    discoverable months later when its history looks wrong. A stderr line is gone by then.
    """
    from cct import resolve as resolve_mod

    name = iso.name("cx9")
    iso.write_mapping(name, uuid="", engine="codex")
    m = mapping_mod.load(iso.cfg, name) or {}
    res = resolve_mod._record_res(iso.cfg, name, m, force_new=False, allow_last=True)
    assert res is not None and res.mode == "resume"
    assert any("OVERRIDE" in n for n in res.notes), res.notes
    assert any("may not be this session" in n for n in res.notes), res.notes
    # and WITHOUT the override the same call refuses
    with pytest.raises(Exception) as ei:
        resolve_mod._record_res(iso.cfg, name, m, force_new=False)
    assert getattr(ei.value, "exit_code", None) == 1


def test_cxid_10_ls_says_why_a_codex_session_cannot_resume(iso, monkeypatch):
    """The visible reason, by ruling. In `ls --json` as an additive key and in the TABLE view as
    a warning footer — never in the piped text, which is byte-frozen under CONTRACT-1 for the
    telegram bridge and audit-ls-coverage.py. agy says its own risk out loud, since its id is not
    capturable today."""
    from cct import fleet as fleet_mod

    cfg = iso.cfg
    cx, ag = iso.name("cx10"), iso.name("ag10")
    iso.write_mapping(cx, uuid="", engine="codex")
    iso.write_mapping(ag, uuid="", engine="agy")
    live = [
        (cx, mapping_mod.load_listing(cfg, cx) or {}, 0.0),
        (ag, mapping_mod.load_listing(cfg, ag) or {}, 0.0),
    ]

    class _T:
        def run(self, *a, **k):
            raise OSError("no tmux in this test")

    class _W:
        tmux = _T()

    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: None)
    risks = fleet_mod.resume_risks(cfg, _W(), live)
    assert "newest-conversation, may cross" in risks[ag], risks
    assert "no session id" in risks[cx] and "--last" in risks[cx], risks

    # AND the other way a tmux object can fail to answer: one that has no run() at all. Most
    # tmux doubles in this suite implement has_session/capture_pane and nothing else, so a new
    # world.tmux.run call in a shared path raises AttributeError rather than OSError — which is
    # exactly how the spawn-ready capture broke 7 unrelated tests before it was made to degrade.
    class _NoRun:
        pass

    class _WBad:
        tmux = _NoRun()

    risks = fleet_mod.resume_risks(cfg, _WBad(), live)
    assert "no session id" in risks[cx], "ls must still report the stored state it can see"
    assert "may cross" in risks[ag], risks


def test_cxid_11_the_override_is_recorded_durably_through_a_real_spawn(iso):
    """ARCHITECT PIN 3, through the lifecycle rather than the resolver.

    CXID-09 pins the resolver's half (the override is honoured, with a loud note). This pins the
    DURABLE half: `resume_status=last-override` lands in the mapping, which is the field `ls`/`who`
    already surface. A printed warning is gone by the time someone asks why a session's history
    looks wrong; the mapping is not.

    Runs under the dummy engine via CCT_ENGINE_CMD_CODEX, so no real codex is spawned.
    """
    name = iso.name("cx11")
    iso.write_mapping(name, uuid="", engine="codex")
    r = iso.run(name, "--last", env={"CCT_ENGINE_CMD_CODEX": DUMMY}, check=None, timeout=120)
    assert r.returncode == 0, f"the override must WORK, not merely be accepted: {r.stderr}"
    assert "OVERRIDE" in r.stderr, r.stderr
    assert iso.read_mapping(name)["resume_status"] == "last-override", iso.read_mapping(name)


def test_cxid_12_the_backstop_fills_a_gap_and_is_free_otherwise(iso, monkeypatch):
    """`codexid.backstop` is the half called from kill/send/restart/peek/monitor, and `kill` is the
    one that cannot wait: after it the process is gone, its descriptor with it, and the id is
    unrecoverable forever.

    It deliberately does NOT verify a stored id against the pane. Verification belongs where its
    outcome can be SEEN — `ls`, which reports drift — because a silent verify on `kill` would
    detect a disagreement at the exact moment nobody is looking.
    """
    cfg = iso.cfg
    gap, done, cl = iso.name("cx12gap"), iso.name("cx12done"), iso.name("cx12claude")
    iso.write_mapping(gap, uuid="", engine="codex")
    iso.write_mapping(done, uuid=SID, engine="codex")
    iso.write_mapping(cl, uuid="", engine="claude")
    fake_tree(monkeypatch, cfg, {42: [rollout_for(cfg, OTHER)]})

    class _T:
        def __init__(self):
            self.calls = 0

        def run(self, *a, **k):
            self.calls += 1

            class _R:
                returncode = 0
                stdout = "42\n"

            return _R()

    class _W:
        def __init__(self):
            self.tmux = _T()

    w = _W()
    codexid.backstop(cfg, w, gap)
    assert iso.read_mapping(gap)["uuid"] == OTHER, "an empty id is filled from the pane"

    before = w.tmux.calls
    codexid.backstop(cfg, w, done)
    assert iso.read_mapping(done)["uuid"] == SID, "a stored id is never touched here"
    codexid.backstop(cfg, w, cl)
    assert iso.read_mapping(cl)["uuid"] == "", "a non-codex session is not touched"
    assert w.tmux.calls == before, "and neither case even asks tmux — free on the common path"


def test_cxid_13_the_daemon_era_id_comes_from_our_own_injected_text(iso):
    """THE DAEMON-ERA CAPTURE PATH, and why it is not a guess.

    Under codex 0.160 a shared app-server daemon owns the rollout file, so the open-descriptor
    scan finds nothing in the pane's tree — verified on a real throwaway session: fresh spawn and
    even after a completed turn, the reader returned "". The daemon held the file (pid 4121555)
    and held TWO sessions' rollouts at once, outside every pane tree.

    Codex's own `history.jsonl` records {session_id, ts, text} per prompt. When the prompt is a
    string CCT INJECTED, matching it is cct recognising its own payload. Measured on the box:
    1,526 rows, 1,476 distinct texts, 14 texts (~1%) under more than one session — so EXACTLY ONE
    match is required and a repeat is undecidable, never attributed. cwd and timestamp were both
    available and both rejected: the throwaway and cct-neutral-review share cwd /home/user/Agent.
    """
    cfg = iso.cfg
    os.makedirs(cfg.codex_dir, exist_ok=True)
    hist = os.path.join(cfg.codex_dir, "history.jsonl")
    rows = [
        {"session_id": SID, "ts": 1, "text": "[from cct-dev-lastact] say ok"},
        {"session_id": OTHER, "ts": 2, "text": "a repeated message"},
        {"session_id": SID, "ts": 3, "text": "a repeated message"},
        {"session_id": OTHER, "ts": 4, "text": "unique to other"},
    ]
    with open(hist, "w") as fh:
        fh.write("not json\n")  # a torn append is not a record
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    assert codexid.id_from_history(cfg, "[from cct-dev-lastact] say ok") == SID
    assert codexid.id_from_history(cfg, "unique to other") == OTHER
    assert codexid.id_from_history(cfg, "a repeated message") == codexid.ID_UNKNOWN, (
        "a text seen in two sessions is undecidable, not attributed to either"
    )
    assert codexid.id_from_history(cfg, "never sent") == "", "looked, no such prompt"
    assert codexid.id_from_history(cfg, "") == ""

    os.remove(hist)
    assert codexid.id_from_history(cfg, "x") == codexid.ID_UNKNOWN, "no history file = cannot look"

    # and it reconciles under the SAME policy as the descriptor path
    name = iso.name("cx13")
    iso.write_mapping(name, uuid="", engine="codex")
    with open(hist, "w") as fh:
        fh.write(json.dumps(rows[0]) + "\n")
    assert codexid.capture_by_text(cfg, name, rows[0]["text"]) == (SID, "")
    assert iso.read_mapping(name)["uuid"] == SID
    with open(hist, "w") as fh:
        fh.write(json.dumps({"session_id": OTHER, "ts": 9, "text": "later"}) + "\n")
    got, note = codexid.capture_by_text(cfg, name, "later")
    assert got == SID and "drift" in note, "drift flagged, stored id untouched"
    assert iso.read_mapping(name)["uuid"] == SID


def test_cxid_14_the_send_hook_captures_only_where_there_is_a_gap(iso):
    """THE SEND HOOK's decision and capture, pinned as one function.

    Scoped deliberately. The end-to-end version — spawn a live codex session, clear its id, send,
    assert capture — is not here: clearing the stored id is precisely what removes the transcript
    `send` verifies against, so the send falls back to pane-progress and stalls 120 s in the
    sandbox. The one-line call site in messaging.py is therefore executed by the coverage leg but
    NOT mutation-pinned, and that is stated rather than papered over with an arm I cannot kill.
    """
    cfg = iso.cfg
    name = iso.name("cx14")
    iso.write_mapping(name, uuid="", engine="codex")
    os.makedirs(cfg.codex_dir, exist_ok=True)
    text = "[from someone] hello"
    with open(os.path.join(cfg.codex_dir, "history.jsonl"), "w") as fh:
        fh.write(json.dumps({"session_id": SID, "ts": 1, "text": text}) + "\n")

    assert codexid.capture_after_send(cfg, {"engine": "claude", "uuid": ""}, name, text) == ""
    assert iso.read_mapping(name)["uuid"] == "", "a claude session is not touched"
    assert codexid.capture_after_send(cfg, {"engine": "codex", "uuid": SID}, name, text) == ""
    assert iso.read_mapping(name)["uuid"] == "", "an already-identified session is not re-read"

    got = codexid.capture_after_send(cfg, {"engine": "codex", "uuid": ""}, name, text)
    assert got == SID and iso.read_mapping(name)["uuid"] == SID, "the gap is filled"


def test_cxid_15_a_dormant_codex_revive_refuses_through_send(iso):
    """The revive-on-send path, end to end, which the refusal must also cover (ruling b).

    No backstop is possible here and that is the point: the session is DORMANT, so the process
    that held the descriptor is gone and the prompt that would identify it was never sent. rc 1.
    """
    name = iso.name("cx15")
    iso.write_mapping(name, uuid="", engine="codex")
    r = iso.run("send", name, "anything", check=None, timeout=150)
    assert r.returncode == 1, f"expected rc 1, got {r.returncode}: {r.stderr}"
    assert "cannot revive it safely" in r.stderr
    assert f"cct {name} --last" in r.stderr, "the refusal must name the override exactly"


# ── CXID-16..20 — the REAL implementations, not the seams ───────────────────
def test_cxid_16_the_real_proc_walk_runs_against_this_process(iso):
    """THE SEAMS HID THE IMPLEMENTATION. Every case above patches `_descendants` and
    `_open_targets`, so until this test the real /proc walk and process-table read had NEVER
    executed in the suite — 32 uncovered statements, which is exactly what the 100% floor is for.

    Run against THIS process, which is a real process tree with real open descriptors, so the
    walk is exercised rather than modelled.
    """
    me = os.getpid()
    kids = codexid._descendants(me)
    assert kids is not None and me in kids, "a process is its own descendant for this purpose"

    # an unreadable process table is "cannot tell", not "nothing there"
    assert codexid._descendants(me, parents={}) is None

    with open(os.path.join(iso.agent_root, "cxid16.txt"), "w") as fh:
        fh.write("x")
        fh.flush()
        targets = codexid._open_targets(me)
        assert targets is not None
        assert any(t.endswith("cxid16.txt") for t in targets), "the real fd table is read"
    assert codexid._open_targets(999_999_999) is None, "a pid with no fd dir is not inspectable"


def test_cxid_17_the_backstop_survives_every_shape_tmux_can_answer_with(iso):
    """`backstop` asks tmux for one pane pid, and tmux can answer in four unhelpful ways: raise,
    exit non-zero, print nothing, or print something that is not a number. None of them may
    propagate out of a capture attempt, because capture rides on verbs whose job is something
    else entirely (kill, send, peek)."""
    cfg = iso.cfg
    name = iso.name("cx17")
    iso.write_mapping(name, uuid="", engine="codex")

    def world_answering(rc, stdout):
        class _T:
            def run(self, *a, **k):
                class _R:
                    returncode = rc

                _R.stdout = stdout
                return _R()

        class _W:
            tmux = _T()

        return _W()

    for rc, out, why in (
        (1, "123\n", "non-zero exit"),
        (0, "", "no output"),
        (0, "not-a-pid\n", "unparseable pid"),
    ):
        codexid.backstop(cfg, world_answering(rc, out), name)
        assert iso.read_mapping(name)["uuid"] == "", f"{why} must capture nothing, quietly"


def test_cxid_18_capture_after_send_swallows_an_unreadable_history(iso, monkeypatch):
    """A send that SUCCEEDED must never be reported as failed because an optimisation could not
    read a file. The hook therefore swallows OSError from the lookup."""
    cfg = iso.cfg
    name = iso.name("cx18")
    iso.write_mapping(name, uuid="", engine="codex")

    def boom(*a, **k):
        raise OSError("history unreadable")

    monkeypatch.setattr(codexid, "capture_by_text", boom)
    assert codexid.capture_after_send(cfg, {"engine": "codex", "uuid": ""}, name, "t") == ""
    assert iso.read_mapping(name)["uuid"] == ""


def test_cxid_19_ls_reports_a_successful_capture_and_a_drift_in_the_same_sweep(iso, monkeypatch):
    """The two `resume_risks` arms that only fire when capture SUCCEEDS: the in-memory fix-up (so
    the row in THIS invocation shows the id just captured) and the drift note. CXID-10 covers only
    the cannot-look case, which left both of these unexecuted."""
    from cct import fleet as fleet_mod

    cfg = iso.cfg
    fresh, drifted = iso.name("cx19a"), iso.name("cx19b")
    iso.write_mapping(fresh, uuid="", engine="codex")
    iso.write_mapping(drifted, uuid=SID, engine="codex")
    live = [
        (fresh, mapping_mod.load_listing(cfg, fresh) or {}, 0.0),
        (drifted, mapping_mod.load_listing(cfg, drifted) or {}, 0.0),
    ]

    # No tmux double here on purpose: _pane_table is patched below, so a double's run() would be
    # DEAD CODE in this test — which the coverage floor would (and did) flag.
    class _W:
        tmux = object()

    from cct import lifecycle as life_mod

    # patched on lifecycle, not fleet: resume_risks imports it at call time, so fleet never
    # holds the name and patching there silently patches nothing
    monkeypatch.setattr(life_mod, "_pane_table", lambda w: ({}, {77: fresh, 78: drifted}, ""))
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: {pane})
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [rollout_for(cfg, OTHER)])

    risks = fleet_mod.resume_risks(cfg, _W(), live)
    assert fresh not in risks, "a session whose id was just captured has no risk to report"
    assert live[0][1]["uuid"] == OTHER, "and the row in THIS sweep shows the new id"
    assert "drift" in risks[drifted], risks
    assert iso.read_mapping(drifted)["uuid"] == SID, "drift never overwrites"


def test_cxid_20_a_codex_restart_with_no_id_refuses_rc1(iso):
    """`restart` kills and relaunches, so it is the last moment an id can be read — the backstop
    runs first, and only then does the refusal fire. Its own message, not the generic no-uuid one,
    because the reason and the escape are codex-specific."""
    name = iso.name("cx20")
    iso.write_mapping(name, uuid="", engine="codex")
    r = iso.run("restart", name, check=None, timeout=150)
    assert r.returncode == 1, f"expected rc 1, got {r.returncode}: {r.stderr}"
    assert "cannot restart safely" in r.stderr
    assert f"cct {name} --last" in r.stderr


def test_cxid_21_the_last_unexercised_branches(iso, monkeypatch):
    """The remaining partial branches, each a real shape rather than a coverage chore.

    A process tree where a child is reached TWICE (the `seen` guard), a pid whose fd table holds
    nothing matching, a drift flag already recording this same observation (so it is not rewritten
    every sweep), a blank line in history.jsonl, and a history row with no session_id.
    """
    cfg = iso.cfg

    # A CYCLE is the only way the walk reaches a pid twice: with one ppid each, every child has
    # exactly one path to it. Real tables cannot cycle, which is precisely why the `seen` guard
    # is unverifiable without constructing one.
    from cct import lifecycle as life_mod

    monkeypatch.setattr(life_mod, "_ps_parents", lambda: {2: (3, ""), 3: (2, "")})
    assert codexid._descendants(2) == {2, 3}, "a cycle must terminate, not spin"

    # a tree holding a file UNDER the codex store that is not a rollout at all
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: {9})
    monkeypatch.setattr(
        codexid,
        "_open_targets",
        lambda pid: [os.path.join(cfg.codex_dir, "sessions", "notes.txt"), "/dev/null"],
    )
    assert codexid.session_id_for_pane(cfg, 9) == ""

    # drift already recorded with THIS observation: the note still fires and the file is NOT
    # rewritten, so a stable disagreement does not churn the mapping on every sweep
    name = iso.name("cx21")
    iso.write_mapping(name, uuid=SID, engine="codex", codex_id_drift=OTHER)
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [rollout_for(cfg, OTHER)])
    before = os.path.getmtime(mapping_mod.path(cfg, name))
    got, note = codexid.capture(cfg, name, 9)
    assert got == SID and "drift" in note
    assert os.path.getmtime(mapping_mod.path(cfg, name)) == before, "same drift is not re-written"

    # history rows that are blank or carry no session_id
    hist = os.path.join(cfg.codex_dir, "history.jsonl")
    os.makedirs(cfg.codex_dir, exist_ok=True)
    with open(hist, "w") as fh:
        fh.write("\n")
        fh.write(json.dumps({"ts": 1, "text": "orphan row, no session_id"}) + "\n")
        fh.write(json.dumps({"session_id": SID, "ts": 2, "text": "real"}) + "\n")
    assert codexid.id_from_history(cfg, "orphan row, no session_id") == ""
    assert codexid.id_from_history(cfg, "real") == SID

    # agreement with NO flag recorded: the quiet common path through _reconcile
    quiet = iso.name("cx21q")
    iso.write_mapping(quiet, uuid=SID, engine="codex")
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [rollout_for(cfg, SID)])
    assert codexid.capture(cfg, quiet, 9) == (SID, "")

    # a tmux whose run() RAISES, which backstop must swallow
    class _Boom:
        def run(self, *a, **k):
            raise OSError("tmux is gone")

    class _WBoom:
        tmux = _Boom()

    gap = iso.name("cx21g")
    iso.write_mapping(gap, uuid="", engine="codex")
    codexid.backstop(cfg, _WBoom(), gap)
    assert iso.read_mapping(gap)["uuid"] == "", "a raising tmux captures nothing, quietly"


def test_cxid_22_the_spawn_ready_capture_polls_then_gives_up(iso, monkeypatch):
    """`lifecycle._capture_codex_id`, which until now had NEVER EXECUTED — 10 statements the
    coverage floor found after the flakes cleared and stopped masking it.

    Three shapes: the pane is found and the id is there (return at once), the pane is not in the
    table at all (nothing to read), and the id never appears (poll to the deadline and give up
    quietly, because a spawn must not hang on an optimisation).
    """
    from cct import lifecycle as life_mod

    cfg = iso.cfg
    name = iso.name("cx22")
    iso.write_mapping(name, uuid="", engine="codex")

    class _W:
        tmux = object()

    monkeypatch.setattr(life_mod, "_pane_table", lambda w: ({}, {55: name}, ""))
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None, **k: {pane})
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [rollout_for(cfg, SID)])
    life_mod._capture_codex_id(cfg, _W(), name)
    assert iso.read_mapping(name)["uuid"] == SID, "found on the first look"

    # the pane is not in the table: nothing to read, no poll
    other = iso.name("cx22b")
    iso.write_mapping(other, uuid="", engine="codex")
    life_mod._capture_codex_id(cfg, _W(), other)
    assert iso.read_mapping(other)["uuid"] == "", "no pane for this name -> no capture"

    # the id never appears: poll once, then give up at the deadline rather than hang the spawn
    monkeypatch.setattr(codexid, "_open_targets", lambda pid: [])
    monkeypatch.setattr(life_mod, "_CODEX_ID_WINDOW", 0.2)
    monkeypatch.setattr(life_mod, "_pane_table", lambda w: ({}, {55: other}, ""))
    life_mod._capture_codex_id(cfg, _W(), other)
    assert iso.read_mapping(other)["uuid"] == "", "gave up quietly"


def test_cxid_new_starts_fresh_over_a_dead_spawn(iso):
    """A died launch leaves a codex record with no id: `--new` starts over, not a resume."""
    from cct import resolve as resolve_mod

    name = iso.name("cxnew")
    iso.write_mapping(name, uuid="", engine="codex")
    m = mapping_mod.load(iso.cfg, name) or {}
    assert resolve_mod._record_res(iso.cfg, name, m, force_new=True) is None
    with pytest.raises(Exception, match="--new"):
        resolve_mod._record_res(iso.cfg, name, m, force_new=False)
