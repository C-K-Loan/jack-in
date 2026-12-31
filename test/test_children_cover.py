# ruff: noqa: F811, F401
"""CHILDREN (B2): the output, dispatch and error paths of `cct wait` that the wait tests skip."""

from __future__ import annotations

import io
import json

import pytest
from test_children import _wait, rig

from cct import children, cli
from cct.errors import CctError


def _kids(rig):
    rig.add("boss")
    rig.add("w1", spawned_by="id-boss")


def test_chc_01_a_session_without_an_id_has_no_children(rig):
    rig.maps["lone"] = {}
    assert children.children_of(rig.cfg, "lone") == []
    assert children.children_of(rig.cfg, "nobody") == []


def test_chc_02_a_metric_that_cannot_be_written_never_fails_the_wait(rig, monkeypatch, capsys):
    _kids(rig)
    rig.states["w1"] = "done"

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(children, "append_jsonl", boom)
    assert _wait(rig)[0] == 0
    assert "metric not written: disk full" in capsys.readouterr().err


def test_chc_03_json_and_text_reports(rig):
    _kids(rig)
    rig.states["w1"] = "done"
    rc, out = _wait(rig, as_json=True)
    body = json.loads(out)
    assert rc == 0 and body["result"] == "ok" and body["children"] == {"w1": "done"}
    rig.states["w1"] = "blocked"
    rc, out = _wait(rig)
    assert rc == children.EXIT_NEEDS_ANSWER and "needs an answer: w1" in out


def test_chc_04_parse_rejects_a_bad_timeout_and_takes_name(rig):
    assert children.parse(["--children", "--name", "me", "--idle", "--json"])["name"] == "me"
    with pytest.raises(CctError, match="--timeout wants seconds"):
        children.parse(["--children", "--timeout", "soon"])
    with pytest.raises(CctError, match="say what to wait on"):
        children.parse(["--json"])


def test_chc_05_run_help_orphans_and_refusals(rig):
    out = io.StringIO()
    assert children.run(rig.cfg, rig.world(), children.parse(["--help"]), out) == 0
    assert "usage: cct wait" in out.getvalue()
    rig.add("boss", live=False)
    rig.add("w1", spawned_by="id-boss")
    out = io.StringIO()
    assert children.run(rig.cfg, rig.world(), children.parse(["--orphans"]), out) == 0
    assert "w1\tparent boss is gone" in out.getvalue() and "1 orphan(s)" in out.getvalue()
    out = io.StringIO()
    children.run(rig.cfg, rig.world(), children.parse(["--orphans", "--json"]), out)
    assert json.loads(out.getvalue())["orphans"] == [{"name": "w1", "parent": "boss"}]


def test_chc_06_run_outside_a_session_is_refused_and_inside_it_waits(rig, monkeypatch):
    from cct import lifecycle

    monkeypatch.setattr(lifecycle, "self_session_name", lambda c, w: "")
    out = io.StringIO()
    opts = children.parse(["--children"])
    assert children.run(rig.cfg, rig.world(), opts, out) == children.EXIT_REFUSED
    assert "not inside a session" in out.getvalue()
    _kids(rig)
    rig.states["w1"] = "done"
    out = io.StringIO()
    opts = children.parse(["--children", "--name", "boss", "--any", "--timeout", "5"])
    assert children.run(rig.cfg, rig.world(), opts, out) == 0


def test_chc_07_the_cli_verb_dispatches(rig, monkeypatch):
    seen = {}
    monkeypatch.setattr(children, "run", lambda cfg, w, o, out=None: seen.update(o) or 0)
    assert cli.cmd_wait(rig.cfg, ["--children", "--any"]) == 0
    assert seen["mode"] == "any"


def _peers(rig, **states):
    for n, s in states.items():
        rig.add(n)
        rig.states[n] = s
        rig.turns[n] = 1


def _peer_wait(rig, names, **kw):
    out = io.StringIO()
    kw.setdefault("timeout", 20)
    rc = children.wait(
        rig.cfg, rig.world(), "", peers=names, clock=rig.clock, sleep=rig.sleep, out=out, **kw
    )
    return rc, out.getvalue()


def test_chc_08_an_already_idle_peer_returns_at_once_with_its_reason(rig, monkeypatch):
    from cct import status as status_mod

    _peers(rig, p1="idle")
    monkeypatch.setattr(
        status_mod, "record", lambda c, n, u="": {"state": "idle", "turn": 1, "reason": "all done"}
    )
    rc, text = _peer_wait(rig, ["p1"])
    assert rc == 0 and text == "p1\tidle\tall done\n" and rig.now[0] == 0.0
    rc, text = _peer_wait(rig, ["p1", "p1"], as_json=True)
    data = json.loads(text)
    assert rc == 0 and data["children"] == {"p1": "idle"} and data["reasons"] == {"p1": "all done"}


def test_chc_09_a_working_peer_is_waited_for_and_all_needs_every_peer(rig):
    _peers(rig, p1="working", p2="idle")

    def tick(now):
        rig.states["p1"] = "idle"

    rig.on_tick = tick
    rc, text = _peer_wait(rig, ["p1", "p2"], mode="all")
    assert rc == 0 and rig.now[0] == 5.0 and "p1\tidle" in text


def test_chc_10_any_returns_on_the_first_idle_peer_and_a_slow_one_times_out(rig):
    _peers(rig, p1="working", p2="idle")
    assert _peer_wait(rig, ["p1", "p2"], mode="any")[0] == 0
    _peers(rig, p3="working")
    rc, text = _peer_wait(rig, ["p3"], timeout=10)
    assert rc == children.EXIT_TIMEOUT and "still running: p3" in text


def test_chc_11_a_blocked_peer_needs_an_answer(rig):
    _peers(rig, p1="blocked")
    assert _peer_wait(rig, ["p1"])[0] == children.EXIT_NEEDS_ANSWER


def test_chc_12_a_stopped_peer_has_its_own_rc_and_an_unknown_one_is_refused(rig):
    _peers(rig, p1="idle")
    rig.add("gone1", live=False)
    rc, text = _peer_wait(rig, ["gone1"])
    assert rc == children.EXIT_GONE and "gone or stopped, will never go idle: gone1" in text
    rc, text = _peer_wait(rig, ["p1", "gone1"], mode="all")
    assert rc == children.EXIT_GONE
    rc, text = _peer_wait(rig, ["nobody", "p1"])
    assert rc == children.EXIT_REFUSED and "no such session: nobody" in text
    out = io.StringIO()
    rig.add("me")
    assert children.wait(rig.cfg, rig.world(), "me", peers=["me"], out=out) == 22
    assert "cannot watch itself" in out.getvalue()


def test_chc_13_a_peer_that_never_published_a_status_is_no_signal(rig):
    rig.add("p1")
    assert _peer_wait(rig, ["p1"], timeout=10)[0] == children.EXIT_NO_SIGNAL


def test_chc_14_parse_takes_names_after_idle_and_keeps_the_children_flag(rig, monkeypatch):
    assert children.parse(["--idle", "a", "b", "--any", "--timeout", "9"])["peers"] == ["a", "b"]
    assert children.parse(["--children", "--idle"])["peers"] == []
    assert children.parse(["--children", "--idle", "--json"])["idle_ok"] is True
    with pytest.raises(CctError, match="separate waits"):
        children.parse(["--children", "--idle", "a"])
    from cct import lifecycle

    monkeypatch.setattr(lifecycle, "self_session_name", lambda c, w: "")
    _peers(rig, p1="idle")
    out = io.StringIO()
    assert children.run(rig.cfg, rig.world(), children.parse(["--idle", "p1"]), out) == 0
    assert "p1\tidle" in out.getvalue()
