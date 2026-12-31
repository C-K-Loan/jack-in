"""Remote delivery (sweep 12-25 remote B3-B7, B9): what ssh said decides, not how many rows wait.
A fake ssh that prints a scripted line; no host is contacted."""

import dataclasses
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import machines, mapping, netoutbox, recover, relocate, remote
from cct.errors import CctError

BLIP = "ssh: Could not resolve hostname hostb: Temporary failure in name resolution"
TYPO = "ssh: Could not resolve hostname hostb: Name or service not known"
DENIED = "hostb: Permission denied (publickey)."


@pytest.fixture
def link(iso, monkeypatch):
    """A cfg whose ssh prints `says` with rc `code`; `calls()` counts its runs, `alerts` lists."""
    script, log = Path(iso.state_dir, "says-ssh"), Path(iso.state_dir, "says.log")
    r = SimpleNamespace(alerts=[], notes=[])

    def says(text, code=255):
        script.write_text(f"#!/bin/sh\necho x >> {log}\necho '{text}' >&2\nexit {code}\n")
        script.chmod(0o755)
        log.write_text("")

    env = {**iso.cfg.env, "CCT_SSH": str(script), "CCT_OUTBOX_RETRY": "0"}
    r.cfg = dataclasses.replace(iso.cfg, env=env)
    r.says, r.calls = says, lambda: len(log.read_text().splitlines())
    monkeypatch.setattr(remote, "_alert_refused", lambda c, h, d: r.alerts.append((h, d)))
    monkeypatch.setattr(remote, "_notify", lambda c, h, row, why: r.notes.append(row["name"]))
    return r


def _queue(cfg, *names):
    for n in names:
        row = {"name": n, "msg": "hello", "high": False, "origin": "", "fast": False}
        netoutbox.queue(cfg, "hostb", row)


def _pass(cfg):
    done, down = remote.replay(cfg, "hostb", io.StringIO())
    return sorted(done.values()), down, len(netoutbox.pending(cfg, "hostb"))


# ---- B3, B4: a resolver failure waits, a refusal ends, for one row and for many ----


@pytest.mark.parametrize("names", [("foo",), ("foo", "bar", "foo")])
@pytest.mark.parametrize("text", [BLIP, TYPO])
def test_rsafe_01_a_name_that_does_not_resolve_keeps_every_queued_row(link, names, text):
    link.says(text)
    _queue(link.cfg, *names)
    assert _pass(link.cfg) == ([], True, len(names))
    assert link.alerts == [] and link.notes == [] and link.calls() == 1


@pytest.mark.parametrize("names", [("foo",), ("foo", "bar", "foo")])
def test_rsafe_02_a_refusing_host_fails_every_row_at_once_and_tells(link, names):
    link.says(DENIED)
    _queue(link.cfg, *names)
    assert _pass(link.cfg) == ([3] * len(names), False, 0)
    assert link.notes == list(names)
    assert {h for h, _ in link.alerts} == {"hostb"} and DENIED in link.alerts[0][1]
    assert link.calls() == 1  # heard once, not once per row


def test_rsafe_03_a_refusal_behind_a_cached_handshake_is_a_refusal_too(link, monkeypatch):
    monkeypatch.setattr(remote, "version_handshake", lambda *a, **k: "1.1.0")
    for names in (("foo",), ("foo", "bar")):
        link.says(DENIED)
        _queue(link.cfg, *names)
        assert _pass(link.cfg) == ([3] * len(names), False, 0)
        assert link.calls() == 1
    link.says(BLIP)
    _queue(link.cfg, "foo")
    assert _pass(link.cfg) == ([], True, 1)


def test_rsafe_04_a_refusal_alerts_once_for_a_whole_queue(iso, monkeypatch):
    sent = []
    from cct import alerts

    monkeypatch.setattr(alerts, "_route", lambda *a: "live")
    monkeypatch.setattr(alerts, "_deliver", lambda c, w, dest, route, text: sent.append(text))
    cfg = dataclasses.replace(iso.cfg, alert_target="boss")
    state = {"refused": DENIED}
    for n in ("a", "b", "c"):
        assert remote._hop(cfg, "hostb", {"name": n}, state, own=False)[0] == 3
    assert len(sent) == 1 and "REFUSED" in sent[0]


def test_rsafe_05_a_fresh_send_to_an_unresolved_name_is_queued_and_says_why(link, capsys):
    link.says(TYPO)
    assert remote.send(link.cfg, "hostb", "foo", "hi") == 9
    err = capsys.readouterr().err
    assert "could not resolve 'hostb'" in err and "typo" in err and "QUEUED" in err
    link.says("ssh: connect to host hostb port 22: Connection timed out")
    assert remote.send(link.cfg, "hostb", "bar", "hi") == 9
    assert "could not resolve" not in capsys.readouterr().err


# ---- B6: rc 127 is "no cct", a word on stderr is not ----


def test_rsafe_10_a_missing_tool_in_a_login_rc_is_not_a_missing_cct(link):
    noise = "bash: fzf: command not found"
    r = subprocess.CompletedProcess([], 0, "ok", noise)
    assert remote._surface(link.cfg, "hostb", r) is r
    with pytest.raises(CctError, match="no 'cct' on its PATH"):
        remote._surface(link.cfg, "hostb", subprocess.CompletedProcess([], 127, "", noise))
    link.says(noise, code=5)
    state = {"v": "1.1.0"}
    row = {"id": "a" * 32, "name": "foo", "msg": "hi"}
    assert remote._hop(link.cfg, "hostb", row, state, own=False)[0] == 5  # the real verdict


# ---- B7, B9.1: one batch cannot hold the host's queue ----


def _rows(n):
    return [{"id": f"{i:032x}", "name": f"t{i}", "msg": "m"} for i in range(n)]


def test_rsafe_20_a_full_batch_is_bounded_and_a_deadline_is_not_hopped_again(iso, monkeypatch):
    seen = {}

    def slow(_cfg, _host, _args, **kw):
        seen.update(kw)
        err = CctError("deadline", 5)
        err.deadline = True
        raise err

    monkeypatch.setattr(remote, "run", slow)
    cfg = dataclasses.replace(iso.cfg, remote_deadline=170.0)
    rows = _rows(32)
    got = remote._batch_hop(cfg, "hostb", rows, {"v": "1.1.0"})
    assert {k: v[0] for k, v in got.items()} == {rows[0]["id"]: netoutbox.RAN_OUT}
    assert 170 < seen["deadline"] <= 170 + 31 * 5


def test_rsafe_21_a_stalled_handshake_ends_the_pass_and_another_contract_does_not(
    iso, monkeypatch, tmp_path
):
    exe = tmp_path / "ssh"
    exe.write_text("#!/bin/sh\nexec sleep 20\n")
    exe.chmod(0o755)
    env = {**iso.cfg.env, "CCT_SSH": str(exe), "CCT_OUTBOX_RETRY": "0"}
    cfg = dataclasses.replace(iso.cfg, env=env, remote_probe_deadline=0.2)
    assert remote._batch_hop(cfg, "hostb", _rows(2), {}) == {}

    def other_contract(*_a, **_k):
        raise CctError("speaks integration contract v9", 3)

    monkeypatch.setattr(remote, "version_handshake", other_contract)
    _queue(cfg, "foo", "bar")
    assert _pass(cfg) == ([], False, 2)  # noted per row and retried; it used to end the retrier
    assert "contract v9" in netoutbox.pending(cfg, "hostb")[0]["last_detail"]


def _far_side(monkeypatch, cost):
    """A far side that runs a batch's rows in turn: `busy*` takes `cost` s, then rc 3."""
    typed, sent = [], {}

    def command(_cfg, rows, _v, nonce, _host=""):
        sent.update(rows=rows, nonce=nonce)
        return "script"

    def run(_cfg, _host, _args, *, deadline, **_kw):
        out, left = "", deadline
        for row in sent["rows"]:
            busy = row["name"].startswith("busy")
            left -= cost if busy else 1
            if left < 0:
                err = CctError("deadline", 5)
                err.deadline, err.partial = True, out + f"@@{sent['nonce']} {row['id']} 1"
                raise err  # the cut header of the running row's frame is no verdict
            typed.extend([] if busy else [row["name"]])
            out += f"@@{sent['nonce']} {row['id']} {3 if busy else 0}\ntext\n"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(remote, "version_handshake", lambda *a, **k: "1.1.0")
    monkeypatch.setattr(remote, "_batch_command", command)
    monkeypatch.setattr(remote, "run", run)
    return typed


def test_rsafe_22_busy_agents_do_not_keep_a_hosts_other_messages_waiting(link, monkeypatch):
    typed = _far_side(monkeypatch, 120)
    cfg = dataclasses.replace(link.cfg, remote_deadline=170.0)
    _queue(cfg, "busy1", "busy2", "busy1", "busy3", "free1", "free2")
    assert _pass(cfg) == ([], False, 6)  # busy1 answered, busy2 was running: the host is up
    assert "ran out of time" in netoutbox.pending(cfg, "hostb")[1]["last_detail"]
    assert _pass(cfg)[0] == [0, 0] and typed == ["free1", "free2"]
    left = [r["name"] for r in netoutbox._in_turn(netoutbox.pending(cfg, "hostb"))]
    assert left == ["busy2", "busy1", "busy1", "busy3"]  # busy2 has waited longest since its turn


def test_rsafe_23_what_ran_before_the_deadline_is_settled(link, monkeypatch):
    typed = _far_side(monkeypatch, 900)
    cfg = dataclasses.replace(link.cfg, remote_deadline=170.0)
    _queue(cfg, "free", "free")
    assert _pass(cfg) == ([0, 0], False, 0) and typed.count("free") == 2
    typed.clear()
    _queue(cfg, "free1", "busy1", "free2")
    assert _pass(cfg) == ([0], False, 2) and typed == ["free1"]
    assert _pass(cfg)[0] == [0] and typed == ["free1", "free2"]
    _queue(cfg, "busy2")
    assert _pass(cfg) == ([], True, 2)  # not one answer: as far as we know the link stalled


def test_rsafe_24_a_killed_hop_hands_over_what_had_arrived(iso, tmp_path):
    exe = tmp_path / "ssh"
    exe.write_text("#!/bin/sh\necho '@@n a 0'\necho typed\nexec sleep 20\n")
    exe.chmod(0o755)
    cfg = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_SSH": str(exe)})
    with pytest.raises(CctError) as e:
        remote.run(cfg, "hostb", [], script="x", deadline=1.0)
    rows = [{"id": "a"}, {"id": "b"}]
    got = remote._ran_out(rows, e.value, "n")
    assert got["a"] == (0, "typed") and got["b"][0] == netoutbox.RAN_OUT
    assert remote._ran_out(rows[:1], e.value, "n") == {"a": (0, "typed")}


# ---- B9.2: the stdin body ----


@pytest.mark.parametrize("on_wake", [False, True])
def test_rsafe_30_an_origin_that_holds_the_old_placeholder_is_left_alone(iso, on_wake):
    row = {"id": "a" * 32, "name": "foo", "msg": "m", "origin": "__CCT_BODY__", "on_wake": on_wake}
    line = remote._send_cmd_stdin(iso.cfg, row, "1.1.0")
    assert "--from __CCT_BODY__" in line and '--file "$f" foo' in line
    assert ("cannot park a relayed" in line) is on_wake


# ---- B9.3, B9.4: the attach ----


@pytest.fixture
def attach(link, monkeypatch, tmp_path):
    codes, argvs, naps = [], [], []
    monkeypatch.setattr(remote, "TTY_PATH", str(tmp_path / "no-tty"))
    monkeypatch.setattr(remote, "_ssh_child", lambda argv: argvs.append(argv) or codes.pop(0))
    monkeypatch.setattr(remote, "_nap", naps.append)
    link.codes, link.argvs, link.naps = codes, argvs, naps
    return link


@pytest.mark.parametrize("text", [DENIED, TYPO])
def test_rsafe_40_a_first_attach_that_cannot_work_ends_at_once(attach, capsys, text):
    attach.says(text)
    attach.codes[:] = [255]
    assert remote.attach(attach.cfg, "hostb", "foo") == 255
    assert attach.naps == [] and text in capsys.readouterr().err


@pytest.mark.parametrize(("text", "code"), [(BLIP, 255), ("Connection timed out", 255), ("", 0)])
def test_rsafe_41_a_host_that_may_come_back_is_waited_for(attach, text, code):
    attach.says(text, code)
    attach.codes[:] = [255, 0]
    assert remote.attach(attach.cfg, "hostb", "foo") == 0
    assert attach.naps == [1.0]


def test_rsafe_42_a_probe_that_stalls_does_not_end_the_attach(attach, monkeypatch):
    def stalls(*_a, **_k):
        raise CctError("wedged", 3)

    monkeypatch.setattr(remote, "run", stalls)
    assert remote._attach_hopeless(attach.cfg, "hostb") == ""


def test_rsafe_43_an_attach_never_rides_the_shared_master(attach, monkeypatch):
    monkeypatch.setattr(remote, "_control_path", lambda cfg, host: "/run/x/cm-1")
    attach.says("", 0)
    attach.codes[:] = [0]
    remote.attach(attach.cfg, "hostb", "foo")
    assert (
        "ControlPath=none" in attach.argvs[0] and "ControlPath=/run/x/cm-1" not in attach.argvs[0]
    )
    assert "ControlPath=/run/x/cm-1" in remote.ssh_argv(attach.cfg, "hostb", ["who"])


# ---- B9.8, B9.9: relocate ----


@pytest.mark.parametrize(
    "plan", [{}, {"op": 1}, {"op": {"args": {}}}, {"op": {"args": {"old": 1, "new": 2}}}, []]
)
def test_rsafe_50_a_damaged_recovery_file_is_named_not_a_traceback(iso, plan):
    path = Path(iso.cfg.cct_dir, "relocate-pending.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    assert relocate._pending(iso.cfg) is None
    path.write_text(json.dumps(plan))
    with pytest.raises(CctError, match="cannot read recovery state") as e:
        relocate._pending(iso.cfg)
    assert str(path) in str(e.value)
    whole = {"op": {"args": {"old": 1, "new": 2, "members": []}}, "phase": "moving"}
    path.write_text(json.dumps(whole | {"live": [], "dirs": [], "recent_seconds": 0}))
    assert relocate._pending(iso.cfg)["phase"] == "moving"


def test_rsafe_51_another_accounts_own_sessions_in_that_cwd_do_not_block_the_move(
    iso, monkeypatch, tmp_path
):
    from test_relocate import FakeWorld, layout, session

    from cct import transcripts

    old, new = layout(iso)
    name, uid, jf = session(iso, old)
    roots = [iso.projects_dir, str(tmp_path / "second")]
    monkeypatch.setattr(transcripts, "account_roots", lambda cfg: roots)
    theirs = Path(roots[1], transcripts.encode(old), "somebody.jsonl")
    theirs.parent.mkdir(parents=True)
    theirs.write_text("{}\n")
    os.utime(theirs, (0, 0))
    merged = Path(roots[1], transcripts.encode(new), f"{uid}.jsonl")
    merged.parent.mkdir()
    merged.write_text("{}\n")  # the rest of an interrupted merge: still refused
    with pytest.raises(CctError, match="no mapped uuid"):
        relocate.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    merged.unlink()
    out = io.StringIO()
    assert relocate.relocate(iso.cfg, FakeWorld(iso.cfg), old, new, out=out) == 0
    assert mapping.load(iso.cfg, name)["cwd"] == new and not jf.exists()
    assert theirs.exists() and f"LEFT {theirs.parent}" in out.getvalue()


# ---- B9.10, B9.11: recover ----


def test_rsafe_60_one_agents_bug_does_not_end_the_others_revive(iso, monkeypatch):
    def steps(_cfg, _world, name):
        yield 0.0
        if name == "b":
            raise KeyError("uuid")
        return True, ""

    monkeypatch.setattr(recover, "_revive_steps", steps)
    out = io.StringIO()
    assert recover._revive_all(iso.cfg, None, ["a", "b", "c"], out) == ["b"]
    assert "NOT revived — KeyError: 'uuid'" in out.getvalue() and "[3/3]" in out.getvalue()


def test_rsafe_61_recover_refuses_to_list_when_tmux_cannot_be_asked(iso):
    world = SimpleNamespace(tmux=SimpleNamespace(unreadable=lambda: "Permission denied"))
    with pytest.raises(CctError, match="cannot ask tmux what is live"):
        recover.cmd_recover(iso.cfg, world, [], out=io.StringIO())


# ---- B9.12, perf 1: machines ----


def test_rsafe_70_this_machines_own_alias_is_not_an_unregistered_host(iso):
    env = {**iso.cfg.env, "CCT_HOST_ALIASES": "box-self"}
    cfg = dataclasses.replace(iso.cfg, env=env)
    Path(cfg.cct_dir).mkdir(parents=True, exist_ok=True)
    Path(cfg.cct_dir, "hosts").write_text("box-self\nbox-b\n")
    assert machines.referenced_hosts(cfg) == ["box-b"]


def test_rsafe_71_the_machines_file_is_parsed_once_until_it_changes(iso, monkeypatch):
    path = Path(iso.cfg.cct_dir, "machines")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("box-a=one\n")
    parsed = []
    real = machines._parse
    monkeypatch.setattr(machines, "_parse", lambda p: parsed.append(p) or real(p))
    assert [machines.friendly(iso.cfg, h) for h in ("box-a", "BOX-A", "z")] == ["one", "one", "z"]
    assert len(parsed) == 1
    path.write_text("box-a=second\n")
    assert machines.friendly(iso.cfg, "box-a") == "second" and len(parsed) == 2
    path.unlink()
    assert machines.friendly(iso.cfg, "box-a") == "box-a" and real(str(path)) == {}
