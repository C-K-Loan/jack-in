"""A spawn brief lands once, in the right conversation, and cct says truthfully whether it did."""

import glob
import json
import os
import time

import pytest

from cct import lifecycle
from cct.config import Config
from cct.errors import CctError, failed
from cct.resolve import SpawnArgs


class _Tmux:
    """A pane showing codex's ready row (or `screen`), recording what is typed."""

    def __init__(self, screen="› Ask Codex to do anything", live=True):
        self.screen, self.live, self.sent = screen, live, []

    def has_session(self, name):
        return self.live

    def capture_pane(self, name, scrollback=None):
        return self.screen

    def send_literal(self, name, text):
        self.sent.append(text)
        return True

    def send_enter(self, name):
        self.sent.append("<enter>")
        return True


class _World:
    def __init__(self, tmux, m):
        self.tmux, self.m = tmux, m

    def mapping(self, name):
        return None if self.m is None else dict(self.m)


M = {"engine": "codex", "cct_uuid": "IDENT-L"}


@pytest.fixture
def quick(iso, monkeypatch):
    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "_capture_codex_id", lambda *_a: None)
    env = dict(iso.env, CCT_SEND_VERIFY_TIMEOUT="0", CCT_READY_TIMEOUT="0.05")
    return Config.from_env(env)


def _stage(cfg, text="the first brief", launch=""):
    bp = lifecycle.brief_path_for(cfg, "IDENT-L")
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write(text)
    if launch:
        with open(bp + ".launch", "w", encoding="utf-8") as fh:
            fh.write(launch)
    return bp


def _parked(cfg, name="a"):
    out = []
    for p in sorted(glob.glob(os.path.join(cfg.cct_dir, "briefs", f"undelivered-{name}-*.txt"))):
        with open(p, encoding="utf-8") as fh:
            out.append(fh.read())
    return out


def _bus(cfg):
    with open(os.path.join(cfg.cct_dir, "messages.jsonl"), encoding="utf-8") as fh:
        return fh.read()


# ── B2: a pending brief belongs to one launch ────────────────────────────────


def test_b2_pane_gone_before_ready_parks_and_says_so(quick):
    bp = _stage(quick)
    world = _World(_Tmux(live=False), M)
    assert lifecycle.rename_when_ready(quick, world, "a") == 0
    assert not os.path.exists(bp)
    assert _parked(quick) == ["the first brief"]
    assert "pane was gone" in _bus(quick) and "brief-undelivered" in _bus(quick)


def test_b2_a_renamed_name_is_not_a_gone_pane(quick):
    bp = _stage(quick)

    class _Renamed(_World):
        def mapping(self, name):
            m, self.m = self.m, None
            return m

    assert lifecycle.rename_when_ready(quick, _Renamed(_Tmux(live=False), M), "a") == 0
    assert os.path.isfile(bp) and _parked(quick) == []


@pytest.mark.parametrize("boom", [failed("human draft"), TimeoutError("tmux 30s")])
def test_b2_a_titler_that_dies_before_delivery_parks_the_brief(quick, monkeypatch, boom):
    bp = _stage(quick)

    def drain(*_a):
        raise boom

    monkeypatch.setattr(lifecycle, "_drain_inbox", drain)
    with pytest.raises(type(boom)):
        lifecycle.rename_when_ready(quick, _World(_Tmux(), M), "a")
    assert not os.path.exists(bp) and _parked(quick) == ["the first brief"]
    assert type(boom).__name__ in _bus(quick)


def test_b2_a_dialog_only_titler_that_dies_touches_no_brief(quick, monkeypatch):
    bp = _stage(quick)

    class _Broken(_Tmux):
        def has_session(self, name):
            raise failed("tmux timeout")

    with pytest.raises(CctError):
        lifecycle.rename_when_ready(quick, _World(_Broken(), M), "a", dialog_only=True)
    assert os.path.isfile(bp) and _parked(quick) == []


def test_b2_an_older_launch_titler_never_types_or_parks_a_newer_brief(quick):
    bp = _stage(quick, "the second brief", "L2")
    ready, gone = _Tmux(), _Tmux(live=False)
    assert lifecycle.rename_when_ready(quick, _World(ready, M), "a", launch="L1") == 0
    assert lifecycle.rename_when_ready(quick, _World(gone, M), "a", launch="L1") == 0
    assert ready.sent == [] and os.path.isfile(bp) and _parked(quick) == []


def test_b2_a_new_launch_parks_the_earlier_brief_instead_of_typing_it(iso):
    """`cct <name> --new` keeps the name's cct_uuid: the old brief must not reach it."""
    name = iso.name("brfl")
    iso.run(name, "--detach", env={"NEVER_READY": "1"}, check=0)
    iso.run("kill", name, check=0)
    ident = iso.read_mapping(name)["cct_uuid"]
    bp = lifecycle.brief_path_for(iso.cfg, ident)
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("for the FIRST")
    # a brief belongs to its launch: without this record the first launch's detached titler, which
    # now sees its pane killed, may park it before the second launch does (and prints nothing here)
    with open(bp + ".launch", "w", encoding="utf-8") as fh:
        fh.write("the-first-launch")
    r = iso.run(name, "--detach", "--new", env={"NEVER_READY": "1"}, check=0)
    assert not os.path.exists(bp)
    assert _parked(iso.cfg, name) == ["for the FIRST"]
    assert "written for an earlier launch" in r.stderr


def test_b2_two_parked_briefs_in_one_second_are_both_kept(quick, monkeypatch):
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1000.0)
    for text in ("one", "two"):
        _stage(quick, text)
        lifecycle.park_stale_briefs(quick, M, "a")
    assert sorted(_parked(quick)) == ["one", "two"]


def test_b2_two_parkers_in_one_second_never_get_one_name(quick, monkeypatch):
    monkeypatch.setattr(lifecycle.time, "time", lambda: 1000.0)
    first = lifecycle._parked_path(quick, "a")
    second = lifecycle._parked_path(quick, "a")  # nothing was written in between
    assert first != second and os.path.exists(first) and os.path.exists(second)


def test_b2_a_failed_move_leaves_no_empty_parked_file(quick, monkeypatch):
    bp = _stage(quick)

    def refuse(*_a):
        raise PermissionError("read-only")

    monkeypatch.setattr(lifecycle.os, "replace", refuse)
    with pytest.raises(PermissionError):
        lifecycle._brief_not_delivered(quick, "a", M)
    assert os.path.exists(bp) and _parked(quick) == []


def test_b2_a_brief_another_titler_took_is_not_reported(quick, monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "pending_brief", lambda *_a: "/nonexistent/brief.txt")
    lifecycle._brief_not_delivered(quick, "a", M)
    assert capsys.readouterr().err == ""


def test_b2_a_brief_without_a_launch_belongs_to_any_titler(quick):
    lifecycle.write_brief_file(quick, M, "a", "no launch", "")
    bp = lifecycle.brief_path_for(quick, "IDENT-L")
    assert os.path.exists(bp) and not os.path.exists(bp + ".launch")
    assert lifecycle._claims_brief(bp, "some-launch")


def test_b2_the_titler_is_told_its_launch(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: seen.append(argv))
    eng = lifecycle.engines.get(iso.cfg, "claude")
    lifecycle._spawn_titler(iso.cfg, "a", False, "none", eng, SpawnArgs(brief="b"), launch="L9")
    assert seen[0][-2:] == ["--launch", "L9"]


# ── B3: only the brief's own text, submitted, counts ─────────────────────────


def _jsonl(tmp_path, *recs):
    jf = tmp_path / "t.jsonl"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 5))
    jf.write_text("".join(json.dumps({"timestamp": stamp, **r}) + "\n" for r in recs))
    return str(jf)


def _user(content):
    return {"type": "user", "message": {"role": "user", "content": content}}


def _landed(jf, brief="the brief", tmux=None, m=None, **kw):
    world = _World(tmux or _Tmux(), M)
    return lifecycle._brief_landed(world, "a", jf, brief, m, time.time() - 1, **kw)


def test_b3_a_tool_result_of_parked_mail_is_not_the_brief(tmp_path):
    jf = _jsonl(tmp_path, _user([{"type": "tool_result", "content": "ok"}]), _user("parked mail"))
    assert not _landed(jf)


def test_b3_the_briefs_own_turn_counts(tmp_path):
    assert _landed(_jsonl(tmp_path, _user("the brief")))
    assert _landed(_jsonl(tmp_path, _user("<command-name>/loop</command-name>")), "/loop 5m x")


@pytest.mark.parametrize(
    ("ops", "want"),
    [
        ([("enqueue", "")], True),
        ([("enqueue", ""), ("remove", "absorbed_mid_turn")], True),
        ([("enqueue", ""), ("remove", "")], False),
    ],
)
def test_b3_a_queued_brief_counts_and_a_dropped_one_does_not(tmp_path, ops, want):
    recs = [
        {"type": "queue-operation", "operation": o, "content": "the brief", "reason": r}
        for o, r in ops
    ]
    assert _landed(_jsonl(tmp_path, *recs)) is want


@pytest.mark.parametrize(
    ("engine", "screen"),
    [
        ("codex", "› fix the flaky test in the gate"),
        ("claude", "❯ [Pasted text #1 +3 lines] fix the flaky test in the gate"),
    ],
)
def test_b3_text_left_in_the_input_box_did_not_land(engine, screen):
    brief = "fix the flaky test in the gate"
    m = {"engine": engine}
    assert not _landed(None, brief, _Tmux(screen), m)


def test_b3_a_submitted_brief_on_screen_landed():
    screen = "› fix the flaky test\n• Working\n› Ask Codex to do anything"
    assert _landed(None, "fix the flaky test", _Tmux(screen), {"engine": "codex"})


def test_b3_codex_pending_block_holds_it(monkeypatch):
    monkeypatch.setattr(lifecycle.engines, "codex_holds", lambda *_a: True)
    assert _landed(None, m={"engine": "codex"}, awaits_transcript=True)


def test_b3_a_claude_session_without_a_file_yet_has_not_taken_it():
    assert not _landed(None, tmux=_Tmux("the brief"), awaits_transcript=True)


def test_b3_tool_results_arriving_after_the_typing_do_not_confirm_it(iso, quick):
    uuid, jf = iso.seed_transcript(iso.agent_root)

    class _Busy(_Tmux):
        def send_enter(self, name):  # parked mail's turn goes on; the brief is eaten
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 5))
            row = _user([{"type": "tool_result", "content": "ok"}])
            with open(jf, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"timestamp": stamp, **row}) + "\n")
            return super().send_enter(name)

    lifecycle._deliver_brief(quick, _World(_Busy(live=False), M), "a", uuid, "never typed")
    assert "never typed" in _parked(quick)


def test_b3_a_brief_still_in_the_codex_box_is_not_confirmed(quick):
    brief = "fix the flaky test in the gate"
    world = _World(_Tmux(f"› {brief}", live=False), M)
    lifecycle._deliver_brief(quick, world, "a", "", brief, {"engine": "codex"})
    assert _parked(quick) == [brief]


# ── B7 / B8 / the delivery itself ────────────────────────────────────────────


def test_b7_a_carrier_delivery_unconfirmed_never_invites_a_resend(quick, monkeypatch, capsys):
    got = []
    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *_a: got.append)
    lifecycle._deliver_brief(quick, _World(_Tmux(), M), "a", "", "go now", {"engine": "claude"})
    err = capsys.readouterr().err
    assert got == ["go now"] and "delivered, not yet confirmed" in err
    assert "cct send" not in err and _parked(quick) == []
    assert "brief-unconfirmed" in _bus(quick)


def test_b8_a_pane_that_died_unconfirmed_parks_the_brief(quick, monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *_a: [].append)
    world = _World(_Tmux(live=False), M)
    lifecycle._deliver_brief(quick, world, "a", "", "go now", {"engine": "claude"})
    assert "pane died" in capsys.readouterr().err and _parked(quick) == ["go now"]


def test_b2_a_delivery_that_raises_keeps_the_text(quick, monkeypatch, capsys):
    _stage(quick, launch="L1")

    def timeout(*_a, **_k):
        raise TimeoutError("tmux 30s")

    monkeypatch.setattr(lifecycle, "_deliver_brief", timeout)
    with pytest.raises(TimeoutError):
        lifecycle.rename_when_ready(quick, _World(_Tmux(), M), "a", launch="L1")
    assert _parked(quick) == ["the first brief"] and "cct peek a" in capsys.readouterr().err


def test_b3_a_brief_that_lands_just_before_the_resend_is_not_sent_again(quick, monkeypatch):
    sent = []
    monkeypatch.setattr("cct.messaging.send", lambda *_a, **_k: sent.append(1))
    lifecycle._brief_fallback(quick, _World(_Tmux(), M), "a", "b", None, None, lambda: True)
    assert sent == []


def test_a_lost_carrier_reply_says_may_have_landed_and_never_invites_a_resend(
    quick, monkeypatch, capsys
):
    def lost(_text):
        err = failed("the face closed without answering")
        err.maybe_typed = True
        raise err

    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *_a: lost)
    _stage(quick)
    world = _World(_Tmux(), {**M, "engine": "claude", "uuid": "1111"})
    assert lifecycle.rename_when_ready(quick, _World(_Tmux(), M), "a") == 5
    assert lifecycle._deliver_brief(quick, world, "a", "1111", "go now", world.m) == 5
    err = capsys.readouterr().err
    assert "may have landed" in err and "Peek before re-sending" in err
    assert "cct send" not in err and "did NOT land" not in err and _parked(quick) == []


@pytest.mark.parametrize(
    "after",
    [
        {**M, "uuid": "2222"},  # `--new`: same cct_uuid, another conversation
        {**M, "uuid": "1111", "cct_uuid": "OTHER"},  # the name changed hands
        None,  # renamed or removed
    ],
)
def test_the_resend_never_reaches_another_conversation(quick, monkeypatch, capsys, after):
    sent = []
    monkeypatch.setattr("cct.messaging.send", lambda *a, **_k: sent.append(a) or 0)
    before = {**M, "uuid": "1111"}
    world = _World(_Tmux("nothing of ours"), before)

    def replaced(_name):
        world.m = after
        return True

    world.tmux.send_enter = replaced
    lifecycle._deliver_brief(quick, world, "a", "1111", "go now", dict(before))
    assert sent == [] and _parked(quick) == ["go now"]
    assert "another conversation" in capsys.readouterr().err


def test_a_newer_launch_stops_the_resend_even_without_a_conversation_id(quick, monkeypatch):
    """codex has no uuid at spawn: only the launch tells `--new` apart."""
    sent = []
    monkeypatch.setattr("cct.messaging.send", lambda *a, **_k: sent.append(a) or 0)
    lifecycle.record_launch(quick, M, "a", "L1")
    world = _World(_Tmux("nothing of ours"), M)

    def relaunched(_name):
        lifecycle.record_launch(quick, M, "a", "L2")
        return True

    world.tmux.send_enter = relaunched
    lifecycle._deliver_brief(quick, world, "a", "", "go now", dict(M), launch="L1")
    assert sent == [] and _parked(quick) == ["go now"]


def test_the_same_launch_still_resends(quick, monkeypatch):
    sent = []
    monkeypatch.setattr("cct.messaging.send", lambda *a, **_k: sent.append(a) or 0)
    lifecycle.record_launch(quick, M, "a", "L1")
    world = _World(_Tmux("nothing of ours"), M)
    lifecycle._deliver_brief(quick, world, "a", "", "go now", dict(M), launch="L1")
    assert len(sent) == 1 and _parked(quick) == []


def test_an_old_brief_that_cannot_be_moved_does_not_stop_the_launch(quick, monkeypatch, capsys):
    bp = _stage(quick)
    moves = []

    def full_disk(*a):
        moves.append(a)
        raise OSError("no space")

    monkeypatch.setattr(lifecycle.os, "replace", full_disk)
    lifecycle.park_stale_briefs(quick, M, "a")
    assert len(moves) == 1 and os.path.isfile(bp)
    assert "could not park" in capsys.readouterr().err
