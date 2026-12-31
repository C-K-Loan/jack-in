"""RBK: `cct rollback` cuts a claude chat back N turns into a NEW session; nothing is deleted."""

from __future__ import annotations

import hashlib
import io
import json
import os
import types

import pytest

from cct import lifecycle, mapping, messaging, monitor, rollback, transcripts
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError

OLD = "11111111-1111-4111-8111-111111111111"


def _row(kind, uid, parent, **kw):
    base = {
        "type": kind,
        "uuid": uid,
        "parentUuid": parent,
        "sessionId": OLD,
        "session_id": OLD,
        "timestamp": f"2026-12-07T10:0{len(uid) % 10}:00.000Z",
        "isSidechain": False,
    }
    return {**base, **kw}


def _transcript():
    """A real-shaped claude file: titles, a queue row, tool results, a meta row, 4 typed turns."""
    r = [
        {"type": "custom-title", "customTitle": "agent-x", "sessionId": OLD},
        {"type": "queue-operation", "operation": "enqueue", "sessionId": OLD},
        _row("user", "u1", None, message={"role": "user", "content": "hello, set up the repo"}),
        _row("assistant", "a1", "u1", message={"role": "assistant", "content": [
            {"type": "text", "text": "ok"}, {"type": "tool_use", "id": "t1", "name": "Bash"}]}),
        _row("user", "r1", "a1", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}),
        _row("assistant", "a2", "r1", message={"role": "assistant", "content": "repo ready"}),
        _row("user", "u2", "a2", message={"role": "user",
                                          "content": "[from cct-master@host-a] next"}),
        _row("assistant", "a3", "u2", message={"role": "assistant", "content": "on it"}),
        _row("user", "m1", "a3", isMeta=True, message={"role": "user", "content": "caveat text"}),
        _row("user", "u3", "a3", message={"role": "user", "content": [
            {"type": "text", "text": "OOPS wrong paste " + "x" * 200}]}),
        _row("assistant", "a4", "u3", message={"role": "assistant", "content": "huh"}),
        _row("user", "u4", "a4", message={"role": "user",
                                          "content": "<command-name>/model</command-name>"}),
        _row("user", "u5", "a4", message={"role": "user", "content": "please ignore that"}),
        _row("assistant", "a5", "u5", message={"role": "assistant", "content": "sure"}),
    ]  # fmt: skip
    return "".join(json.dumps(x) + "\n" for x in r) + '{"type": "user", "mess'  # torn tail


@pytest.fixture
def rig(tmp_path, monkeypatch):
    proj = tmp_path / "projects" / "-w-x"
    proj.mkdir(parents=True)
    src = proj / f"{OLD}.jsonl"
    src.write_text(_transcript(), encoding="utf-8")
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    state = {"map": {"engine": "claude", "uuid": OLD, "cwd": "/w/x"}, "live": False, "calls": []}
    world = types.SimpleNamespace(
        mapping=lambda n: state["map"],
        has_live=lambda n: state["live"],
    )
    monkeypatch.setattr(transcripts, "terminal_uuid", lambda c, u: (u, 0))
    monkeypatch.setattr(
        transcripts, "find_transcript", lambda c, u, root="": str(proj / f"{u}.jsonl")
    )
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: ("someone-else", "ok"))
    monkeypatch.setattr(
        lifecycle, "_kill_and_wait", lambda w, n: state["calls"].append("kill") or True
    )
    monkeypatch.setattr(
        lifecycle,
        "restart",
        lambda c, w, n, **k: state["calls"].append("restart") or state["restart_rc"],
    )
    monkeypatch.setattr(monitor, "classify", lambda c, w, n: state.get("cls", "idle"))
    state["restart_rc"] = 0
    monkeypatch.setattr(
        messaging, "send", lambda c, w, n, t, **k: state["calls"].append(("send", t)) or 0
    )

    def set_fields(c, name, **kv):
        state["map"] = {**state["map"], **{k: v for k, v in kv.items() if k != "merge"}}
        state["calls"].append("map")
        return state["map"]

    monkeypatch.setattr(mapping, "set_fields", set_fields)
    return types.SimpleNamespace(cfg=cfg, world=world, state=state, src=src, proj=proj)


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_rbk_01_turns_are_what_was_typed_not_tool_results_or_meta_rows(rig):
    ts = rollback.turns_of(str(rig.src))
    assert [t.uuid for t in ts] == ["u1", "u2", "u3", "u5"]  # no tool_result, meta, command echo
    assert [t.sender for t in ts] == ["human", "cct-master@host-a", "human", "human"]
    assert ts[2].text.startswith("OOPS wrong paste") and ts[0].line == 2  # torn tail ignored


def test_rbk_02_pick_cut_by_count_by_uuid_and_the_refusals(rig):
    ts = rollback.turns_of(str(rig.src))
    k, cut = rollback.pick_cut(ts, 2, "")
    assert (k, [t.uuid for t in cut]) == (2, ["u3", "u5"])
    assert rollback.pick_cut(ts, None, "")[0] == 3  # default: the last turn
    assert rollback.pick_cut(ts, None, "u2")[0] == 1
    for bad, why in (
        ((9, ""), "the conversation has only 4 turns"),
        ((4, ""), "would remove the whole conversation"),
        ((0, ""), "--turns wants a positive number"),
        ((None, "nope"), "no user message nope"),
    ):
        with pytest.raises(CctError, match=why):
            rollback.pick_cut(ts, *bad)


def test_rbk_03_dry_run_lists_cuts_warns_and_changes_nothing(rig):
    before = _sha(rig.src)
    out = io.StringIO()
    assert rollback.run(rig.cfg, rig.world, "ag", n=2, out=out) == 0
    text = out.getvalue()
    assert "CUT" in text and "OOPS wrong paste" in text and "NOT undone" in text
    assert "nothing changed" in text and rig.state["calls"] == []
    assert _sha(rig.src) == before and [p.name for p in rig.proj.iterdir()] == [rig.src.name]
    bare = io.StringIO()
    rollback.run(rig.cfg, rig.world, "ag", out=bare)  # no --turns: just the list
    assert "pick one" in bare.getvalue()


def test_rbk_04_apply_copies_the_prefix_into_a_new_uuid_and_keeps_the_old_file(rig):
    before = _sha(rig.src)
    out = io.StringIO()
    assert rollback.run(rig.cfg, rig.world, "ag", n=2, why="wrong paste", apply=True, out=out,
                        who="cct-cli-cl") == 0  # fmt: skip
    assert _sha(rig.src) == before  # NEVER edited
    new = rig.state["map"]["uuid"]
    assert new != OLD and rig.state["map"]["cwd"] == "/w/x"
    dst = rig.proj / f"{new}.jsonl"
    rows = [json.loads(x) for x in dst.read_text().splitlines()]
    uuids = {r["uuid"] for r in rows if "uuid" in r}
    assert uuids == {"u1", "a1", "r1", "a2", "u2", "a3", "m1"}  # everything before u3
    assert all(r.get("sessionId") == new for r in rows if "sessionId" in r)
    assert all(r.get("session_id") == new for r in rows if "session_id" in r)  # both spellings
    assert not [r for r in rows if r.get("parentUuid") and r["parentUuid"] not in uuids]  # chain
    titles = [r["customTitle"] for r in rows if r["type"] == "custom-title"]
    assert titles[-1] == f"ag [rolled back {new[:8]}]"  # unique: the old file keeps its own
    assert "NOT undone" in out.getvalue() and not list(rig.proj.glob("*.tmp"))


def test_rbk_05_the_mapping_records_the_supersession_and_the_agent_is_told(rig):
    rig.state["live"] = True
    rollback.run(rig.cfg, rig.world, "ag", n=1, why="bad summary", apply=True, who="boss")
    (entry,) = rig.state["map"]["rollbacks"]
    assert entry["from"] == OLD and entry["to"] == rig.state["map"]["uuid"]
    assert (entry["turns"], entry["why"], entry["by"]) == (1, "bad summary", "boss") and entry["at"]
    assert rig.state["calls"][:3] == ["kill", "map", "restart"]  # stop, mapping, then the pane
    (sent,) = [c for c in rig.state["calls"] if isinstance(c, tuple)]
    assert sent[1].startswith("[cct] rolled back 1 turns by boss: bad summary")


def test_rbk_06_a_second_rollback_chains_from_the_new_file_and_keeps_every_one(rig, monkeypatch):
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    first = rig.state["map"]["uuid"]
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)  # one MORE turn off the new file
    second = rig.state["map"]["uuid"]
    assert len({OLD, first, second}) == 3
    assert [e["from"] for e in rig.state["map"]["rollbacks"]] == [OLD, first]  # history kept
    assert {p.stem for p in rig.proj.iterdir()} == {OLD, first, second}  # nothing deleted
    assert len(rollback.turns_of(str(rig.proj / f"{second}.jsonl"))) == 2


def test_rbk_06b_a_dormant_agent_stays_dormant(rig):
    out = io.StringIO()
    assert rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=out) == 0
    assert rig.state["calls"] == ["map"]  # no wake, and no note that would start a turn
    assert "stays dormant" in out.getvalue()


def test_rbk_07_refusals_leave_everything_untouched(rig):
    rig.state["live"], rig.state["cls"] = True, "cooking"
    with pytest.raises(CctError, match="not idle"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert rig.state["calls"] == [] and [p.name for p in rig.proj.iterdir()] == [rig.src.name]
    rig.state["live"] = False
    for engine in ("codex", "opencode"):
        rig.state["map"] = {"engine": engine, "uuid": OLD}
        with pytest.raises(CctError, match="only claude"):
            rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    rig.state["map"] = {"engine": "claude", "uuid": OLD}
    with pytest.raises(CctError, match="only 4 turns"):
        rollback.run(rig.cfg, rig.world, "ag", n=5, apply=True)
    with pytest.raises(CctError, match="whole conversation"):
        rollback.run(rig.cfg, rig.world, "ag", n=4, apply=True)
    assert rig.state["calls"] == [] and len(list(rig.proj.iterdir())) == 1


def test_rbk_08_wait_idle_waits_for_the_turn_then_goes_and_self_is_refused(rig, monkeypatch):
    seq = iter(["cooking", "cooking", "idle", "idle"])
    rig.state["live"] = True
    monkeypatch.setattr(monitor, "classify", lambda c, w, n: next(seq))
    naps = []
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, wait_idle=60.0, sleep=naps.append,
                 out=io.StringIO())  # fmt: skip
    assert len(naps) == 2 and "kill" in rig.state["calls"] and "restart" in rig.state["calls"]
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: ("ag", "ok"))
    with pytest.raises(CctError, match="running this command"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)


def test_rbk_09_parse_accepts_the_documented_flags_and_rejects_the_rest():
    o = rollback.parse(["ag", "--turns", "2", "--why", "oops", "--apply", "--wait-idle=30"])
    assert o == {"apply": True, "n": 2, "why": "oops", "wait_idle": 30.0, "name": "ag"}
    assert rollback.parse(["ag", "--to", "u2", "--dry-run"])["to"] == "u2"
    assert rollback.parse(["ag", "--wait-idle"])["wait_idle"] > 0
    for bad in ([], ["a", "b"], ["ag", "--turns"], ["ag", "--turns", "x"], ["ag", "--bogus"],
                ["ag", "--turns", "1", "--to", "u"], ["ag", "--dry-run", "--apply"]):  # fmt: skip
        with pytest.raises(CctError, match="usage: cct rollback <name>"):
            rollback.parse(bad)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a 0500 directory")
def test_rbk_10_an_unwritable_destination_is_a_clean_refusal_with_no_debris(rig, tmp_path):
    rig.proj.chmod(0o500)
    try:
        with pytest.raises(CctError, match="copying the conversation failed"):
            rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
        assert rig.state["calls"] == []  # mapping untouched, pane untouched
    finally:
        rig.proj.chmod(0o700)


def test_rbk_11_the_cli_verb_is_registered_and_routes(monkeypatch):
    from cct import cli, commands

    assert "rollback" in {c.name for c in commands.COMMANDS}
    assert cli._DISPATCH["rollback"] == "cmd_rollback"
    seen = {}
    monkeypatch.setattr(cli, "_relay", lambda cfg, t, norm, *a: (None, "ag"))
    monkeypatch.setattr(
        rollback, "run", lambda cfg, world, name, **k: seen.update(name=name, **k) or 0
    )
    monkeypatch.setattr(cli, "World", lambda cfg: "W")
    assert cli.cmd_rollback(object(), ["ag", "--turns", "3", "--apply"]) == 0
    assert seen == {"name": "ag", "n": 3, "apply": True}


def test_rbk_12_odd_rows_are_not_turns_and_each_refusal_names_itself(rig, monkeypatch):
    odd = [
        {"type": "user", "isCompactSummary": True, "message": {"content": "summary"}},
        {"type": "user", "message": {"content": 7}},
        {"type": "user", "message": {"content": "   "}},
        ["user"],
        {"type": "user", "uuid": "k1", "message": {"content": "kept"}},
    ]
    p = rig.proj / "odd.jsonl"
    p.write_text("".join(json.dumps(x) + "\n" for x in odd), encoding="utf-8")
    assert [t.uuid for t in rollback.turns_of(str(p))] == ["k1"]
    rig.state["map"] = None
    with pytest.raises(CctError, match="no mapping"):
        rollback.run(rig.cfg, rig.world, "ag", n=1)
    rig.state["map"] = {"engine": "claude"}
    with pytest.raises(CctError, match="no recorded conversation"):
        rollback.run(rig.cfg, rig.world, "ag", n=1)
    rig.state["map"] = {"engine": "claude", "uuid": "gone"}
    monkeypatch.setattr(transcripts, "find_transcript", lambda c, u, root="": None)
    with pytest.raises(CctError, match="no transcript on disk"):
        rollback.run(rig.cfg, rig.world, "ag", n=1)
    monkeypatch.setattr(
        transcripts, "find_transcript", lambda c, u, root="": str(rig.proj / "empty.jsonl")
    )
    (rig.proj / "empty.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(CctError, match="no turns to roll back"):
        rollback.run(rig.cfg, rig.world, "ag", n=1)


def test_rbk_13_a_torn_row_inside_the_prefix_refuses_and_a_failed_restart_sends_no_note(rig):
    lines = rig.src.read_text().splitlines()
    lines[3] = lines[3][:20]  # torn in the MIDDLE: the chain would break
    rig.src.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(CctError, match="cannot copy the conversation"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert rig.state["calls"] == [] and not list(rig.proj.glob("*.tmp"))
    rig.src.write_text(_transcript(), encoding="utf-8")
    rig.state["restart_rc"] = 1
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO())
    assert not [c for c in rig.state["calls"] if isinstance(c, tuple)]


def test_rbk_14_json_dry_run_gives_the_dash_every_turn_with_its_uuid_and_the_cut_flag(rig):
    out = io.StringIO()
    rollback.run(rig.cfg, rig.world, "ag", to="u3", as_json=True, out=out)
    doc = json.loads(out.getvalue())
    assert [(t["uuid"], t["cut"]) for t in doc["turns"]] == [
        ("u1", False), ("u2", False), ("u3", True), ("u5", True)
    ]  # fmt: skip
    assert doc["cut"] == 2 and "NOT undone" in doc["note"] and rig.state["calls"] == []
    assert rollback.parse(["ag", "--json"])["as_json"] is True


def _append_turn(path, uid, text):
    row = _row("user", uid, "a5", message={"role": "user", "content": text})
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def test_rbk_15_the_pane_is_stopped_before_the_cut_so_a_late_message_is_kept(rig, monkeypatch):
    """F01: a message delivered after the idle check lands in the old file; it must survive."""
    rig.state["live"] = True
    rig.src.write_text(_transcript().rsplit("\n", 1)[0] + "\n", encoding="utf-8")  # no torn tail
    order = []

    def kill(w, n):
        order.append("kill")
        _append_turn(rig.src, "late", "report from a worker")  # typed up to the moment of death
        return True

    monkeypatch.setattr(lifecycle, "_kill_and_wait", kill)
    monkeypatch.setattr(lifecycle, "restart", lambda c, w, n, **k: order.append("restart") or 0)
    rollback.run(rig.cfg, rig.world, "ag", to="u5", apply=True, out=io.StringIO())
    new = rig.state["map"]["uuid"]
    kept = {json.loads(x).get("uuid") for x in (rig.proj / f"{new}.jsonl").read_text().splitlines()}
    assert "late" not in kept and "u5" not in kept and "u3" in kept  # cut u5 and everything after
    # and with --turns the late message COUNTS: the cut is computed after the pane stopped
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO())
    assert order[0] == "kill"


NOTIF = "<task-notification>done</task-notification>"
INTR = "[Request interrupted by user]"


def test_rbk_16_task_notifications_and_interrupts_are_not_turns(rig):
    rig.src.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in [
                _row("user", "h1", None, message={"content": "real question"}),
                _row("user", "n1", "h1", message={"content": NOTIF}),
                _row("user", "i1", "n1", message={"content": [{"type": "text", "text": INTR}]}),
                _row("user", "h2", "i1", message={"content": "the accidental broadcast"}),
                _row("user", "n2", "h2", message={"content": NOTIF}),
            ]
        ),
        encoding="utf-8",
    )  # fmt: skip
    ts = rollback.turns_of(str(rig.src))
    assert [t.uuid for t in ts] == ["h1", "h2"]  # --turns 1 cuts the broadcast, not a marker


def test_rbk_17_waiting_for_idle_cannot_make_it_cut_more_than_asked(rig, monkeypatch):
    """F03: the agent takes a new turn while --wait-idle waits; N is counted afterwards."""
    from cct import move

    rig.src.write_text(_transcript().rsplit("\n", 1)[0] + "\n", encoding="utf-8")
    rig.state["live"] = True

    def wait(cfg, world, name, cap, sleep, out, verb="move"):
        _append_turn(rig.src, "t-new", "a brand new request")

    monkeypatch.setattr(move, "_wait_idle", wait)
    rollback.run(rig.cfg, rig.world, "ag", n=1, wait_idle=5.0, apply=True, out=io.StringIO())
    (entry,) = rig.state["map"]["rollbacks"]
    new = rig.state["map"]["uuid"]
    rows = [json.loads(x) for x in (rig.proj / f"{new}.jsonl").read_text().splitlines()]
    uuids = {r.get("uuid") for r in rows}
    assert entry["turns"] == 1 and "t-new" not in uuids and "u5" in uuids  # exactly ONE turn cut


def test_rbk_18_a_failed_courtesy_note_does_not_make_a_done_rollback_fail(rig, monkeypatch, capsys):
    rig.state["live"] = True

    def boom(*a, **k):
        raise CctError("target is not ready")

    monkeypatch.setattr(messaging, "send", boom)
    assert rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO()) == 0
    assert "note to 'ag' was not delivered" in capsys.readouterr().err


def test_rbk_19_the_refusal_names_rollback_and_copied_rows_are_byte_for_byte(rig, monkeypatch):
    from cct import move

    rig.state["live"], rig.state["cls"] = True, "cooking"
    with pytest.raises(
        CctError, match=r"cct rollback: 'ag' is still cooking.*nothing was stopped or changed"
    ):
        rollback.run(
            rig.cfg, rig.world, "ag", n=1, apply=True, wait_idle=0.001, sleep=lambda s: None
        )
    assert "cct move:" not in str(move.IDLE_WAIT_DEFAULT)
    rig.state["live"] = False
    odd = b'{"type":"user","uuid":"b1","message":{"content":"caf\xc3\xa9 \xff\xfe bad bytes"}}\n'
    keep = _row("user", "k2", None, message={"content": "after"})
    body = (
        odd
        + (json.dumps(keep) + "\n").encode()
        + (json.dumps(keep | {"uuid": "k3"}) + "\n").encode()
    )
    rig.src.write_bytes(body)
    rig.state["live"] = False
    # the invalid-UTF-8 row is not valid JSON: refused, never silently rewritten
    with pytest.raises(CctError, match="cannot copy"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO())
    ok = b'{"type":"user","uuid":"b1","note":"caf\xc3\xa9","message":{"content":"x"}}\n'
    rig.src.write_bytes(ok + body.split(b"\n", 1)[1])
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO())
    new = rig.state["map"]["uuid"]
    assert (rig.proj / f"{new}.jsonl").read_bytes().startswith(ok)  # untouched row, same bytes


def test_rbk_20_a_copy_that_fails_after_the_pane_stopped_puts_the_pane_back(rig):
    rig.state["live"] = True
    lines = rig.src.read_text().splitlines()
    lines[3] = lines[3][:20]  # torn in the middle: found only when copying, after the kill
    rig.src.write_text("\n\n".join(lines) + "\n", encoding="utf-8")  # blank lines are skipped
    with pytest.raises(CctError, match="cannot copy"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert rig.state["calls"] == ["kill", "restart"] and "rollbacks" not in rig.state["map"]
    assert [p.name for p in rig.proj.iterdir()] == [rig.src.name]


def test_rbk_cmd_rollback_returns_the_relayed_verdict_for_a_remote_name(rig, monkeypatch):
    from cct import cli

    monkeypatch.setattr(cli, "_relay", lambda *a, **k: (7, None))
    assert cli.cmd_rollback(rig.cfg, ["somehost:ag", "--turns", "1"]) == 7


@pytest.mark.parametrize("flags", [["--apply", "--dry-run"], ["--dry-run", "--apply"]])
def test_rbk_apply_with_dry_run_refuses(flags):
    with pytest.raises(CctError, match="usage: cct rollback"):
        rollback.parse(["ag", "--turns", "1", *flags])


def _restart_raises(*_a, **_k):
    raise CctError("cct restart: 'ag' was stopped and NOT restarted", 3)


def test_rbk_20_a_restart_that_raises_still_says_where_the_mapping_points(rig, monkeypatch, capsys):
    rig.state["live"] = True
    monkeypatch.setattr(lifecycle, "restart", _restart_raises)
    assert rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO()) == 3
    err = capsys.readouterr().err
    assert rig.state["map"]["uuid"] in err and "was stopped and NOT restarted" in err


def test_rbk_21_a_failed_put_back_does_not_replace_the_copy_error(rig, monkeypatch, capsys):
    rig.state["live"] = True
    lines = rig.src.read_text().splitlines()
    lines[3] = lines[3][:20]  # torn in the middle: the copy refuses
    rig.src.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "restart", _restart_raises)
    with pytest.raises(CctError, match="cannot copy the conversation"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert "putting the pane back failed" in capsys.readouterr().err


def _kept_engine(cfg, ident):
    """The record of a pty holder that kept its engine: this process plays both."""
    from cct import ptyholder

    me, start = os.getpid(), ptyholder._proc_start(os.getpid())
    os.makedirs(cfg.pty_dir, exist_ok=True)
    rec = {"holder_pid": me, "holder_start": start, "engine_pid": me, "engine_start": start}
    with open(ptyholder.record_path(cfg, ident), "w", encoding="utf-8") as fh:
        json.dump({**rec, "state": "orphaned", "launch": "l"}, fh)


def test_rbk_21_a_kept_engine_without_a_pane_refuses(rig):
    """B3: the mapping went to the clone, the engine stayed on the old file, rc said "done"."""
    rig.state["map"] |= {"pty": True, "cct_uuid": "c-1"}
    _kept_engine(rig.cfg, mapping.session_ident(rig.state["map"], "ag"))
    with pytest.raises(CctError, match=r"no pane but its engine still runs.*cct kill ag") as e:
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert e.value.exit_code == EXIT_FAILED  # not BLOCKED: the dash would offer to wait
    assert rig.state["calls"] == [] and rig.state["map"]["uuid"] == OLD
    assert [p.name for p in rig.proj.iterdir()] == [rig.src.name]
    assert rollback.run(rig.cfg, rig.world, "ag", n=1, out=io.StringIO()) == 0  # listing is fine


def test_rbk_22_an_agent_that_does_not_stop_is_not_rolled_back(rig, monkeypatch):
    rig.state["live"] = True
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda w, n: False)
    with pytest.raises(CctError, match="did not stop; nothing was rolled back"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert rig.state["calls"] == [] and rig.state["map"]["uuid"] == OLD


def test_rbk_23_the_conversation_is_looked_up_again_after_the_stop(rig, monkeypatch):
    rig.state["live"] = True
    rolled = "22222222-2222-4222-8222-222222222222"

    def kill(w, n):  # the conversation rolled into a new file during the wait
        rows = [_row("user", f"n{i}", None, message={"content": f"new {i}"}) for i in range(3)]
        (rig.proj / f"{rolled}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
        monkeypatch.setattr(transcripts, "terminal_uuid", lambda c, u: (rolled, 1))
        return True

    monkeypatch.setattr(lifecycle, "_kill_and_wait", kill)
    rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True, out=io.StringIO())
    (entry,) = rig.state["map"]["rollbacks"]
    assert entry["from"] == rolled and entry["turns"] == 1


def test_rbk_24_an_unreadable_conversation_puts_the_pane_back(rig, monkeypatch):
    rig.state["live"] = True

    def kill(w, n):
        rig.state["calls"].append("kill")
        rig.src.rename(rig.proj / "moved-by-a-relocate")
        return True

    monkeypatch.setattr(lifecycle, "_kill_and_wait", kill)
    with pytest.raises(CctError, match=r"cannot read the conversation \(No such file"):
        rollback.run(rig.cfg, rig.world, "ag", n=1, apply=True)
    assert rig.state["calls"] == ["kill", "restart"] and rig.state["map"]["uuid"] == OLD
