"""PR-2 (2026-12-18 tmux crash): a pty engine outlives its tmux server and gets a new pane.

Every live test runs on the Iso fixture's `-L` sandbox server and kills THAT server: the prod
default server and the live agents are never touched. The holder, not tmux, owns the engine, so
a dead server is only a lost view; the revive paths reattach a pane instead of resuming.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import socket
import subprocess
import termios
import time
from pathlib import Path

import pytest
from conftest import CCT_BIN, DUMMY, _proc_pids, wait_for
from test_pty import alive

from cct import mapping, panegone, ptyholder, ptyhost
from cct.errors import CctError

pytestmark = pytest.mark.integration

CEILING = 30.0  # generous poll ceilings: a wait returns the moment its condition holds


def _spawn(iso, suffix, ttl="120"):
    """A pty dummy agent on the sandbox server, with the orphan TTL on; (name, ident, record)."""
    iso.env["CCT_PTY_ORPHAN_TTL"] = ttl
    return _spawn_plain(iso, suffix)


def _spawn_plain(iso, suffix):
    """The same, with the TTL setting left as the caller put it in the env or the profile."""
    iso.env["DUMMY_REPAINT_ON_WINCH"] = "1"  # like claude: a reattached pane repaints on resize
    name = iso.name(suffix)
    uuid, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(name, uuid=uuid)
    iso.run(name, "--pty", "--detach", check=0)
    ident = mapping.session_ident(mapping.load(iso.cfg, name), name)
    _attached(iso, ident)
    return name, ident, ptyhost.read_record(iso.cfg, ident)


def _attached(iso, ident):
    wait_for(
        lambda: (ptyhost.read_record(iso.cfg, ident) or {}).get("state") == "attached",
        desc="pen attached",
        timeout=CEILING,
        diag=lambda: (
            f"record={ptyhost.read_record(iso.cfg, ident)} log="
            + Path(iso.cfg.pty_dir, ident + ".holder.log").read_text(errors="replace")[-3000:]
        ),
    )


def _orphaned(iso, ident):
    """The holder noticed the dead server and kept its engine (a ceiling, not a pause)."""
    wait_for(lambda: _state(iso, ident) == "orphaned", desc="holder orphaned", timeout=CEILING)


def _kill_server(iso):
    """kill -9 the sandbox tmux server (the crash), not a polite kill-server."""
    pid = int(iso.tmux("display-message", "-p", "#{pid}").stdout.strip())
    os.kill(pid, signal.SIGKILL)
    wait_for(lambda: not alive(pid), desc="server dead", timeout=CEILING)


def _state(iso, ident):
    return (ptyhost.read_record(iso.cfg, ident) or {}).get("state")


def _writers(sid):
    return _proc_pids(f"dummy-engine.*{sid}")


def test_orphan_01_recover_gives_the_same_engine_a_new_pane(iso):
    name, ident, rec = _spawn(iso, "orph1")
    engine, holder = rec["engine_pid"], rec["holder_pid"]
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    got = ptyhost.read_record(iso.cfg, ident)
    assert alive(engine) and alive(holder) and got["orphaned_at"] > 0
    assert ptyholder.orphan_record(iso.cfg, ident)
    # `cct ls` calls it out instead of passing it off as a plain dormant agent
    ls = json.loads(iso.run("ls", "--json", check=0).stdout)
    assert [d["orphaned"] for d in ls["dormant"] if d["name"] == name] == [True]
    # the dry run lists it; --apply reattaches a pane to the SAME engine
    assert "engine alive, needs a pane" in iso.run("recover", check=0).stdout
    iso.run("recover", "--apply", check=0)
    _attached(iso, ident)
    after = ptyhost.read_record(iso.cfg, ident)
    assert (after["engine_pid"], after["holder_pid"]) == (engine, holder)
    assert after["orphaned_at"] == 0 and after["server_id"] not in ("", got["server_id"])
    assert len(_writers(sid)) == 1  # ONE writer on the conversation, never a second --resume
    # a send after the reattach goes through the pen
    sock = ptyhost.sock_path(iso.cfg, ident)
    wait_for(lambda: os.path.exists(sock), desc="face socket")
    rep = ptyhost.inject(sock, "after-reattach")
    assert rep["ok"] and rep["written"] > 0
    wait_for(
        lambda: [r for r in iso.dummy_received(sid) if "after-reattach" in r["text"]],
        desc="dummy got the typed text",
    )
    assert "reattach=True" in open(os.path.join(iso.cfg.pty_dir, ident + ".holder.log")).read()


def test_orphan_02_ttl_expiry_kills_the_engine(iso):
    name, ident, rec = _spawn(iso, "orph2", ttl="2")
    _kill_server(iso)
    wait_for(lambda: not alive(rec["engine_pid"]), desc="engine killed at TTL", timeout=30)
    wait_for(lambda: ptyhost.read_record(iso.cfg, ident) is None, desc="record dropped")
    assert not ptyholder.orphan_record(iso.cfg, ident)


def test_orphan_03_ttl_zero_is_todays_behaviour(iso):
    name, ident, rec = _spawn(iso, "orph3", ttl="0")
    _kill_server(iso)
    wait_for(lambda: not alive(rec["engine_pid"]), desc="engine killed with the pane")
    assert not alive(rec["holder_pid"]) or wait_for(
        lambda: not alive(rec["holder_pid"]), desc="holder gone"
    )


def test_orphan_04_kill_of_an_orphan_stops_its_holder_and_engine(iso):
    name, ident, rec = _spawn(iso, "orph4")
    _kill_server(iso)
    _orphaned(iso, ident)
    assert iso.run("kill", iso.name("nobody")).returncode != 0  # no orphan, no host: still refused
    assert "would stop the orphaned" in iso.run("kill", name, "--dry-run", check=0).stdout
    iso.run("kill", name, check=0)
    wait_for(lambda: not alive(rec["engine_pid"]) and not alive(rec["holder_pid"]), desc="stopped")
    # like every other kill path it leaves the expected-gone marker: a deliberate end, no finding
    assert os.path.exists(os.path.join(panegone._marker_dir(iso.cfg), name))


def test_orphan_05_restart_and_cct_name_reattach_instead_of_resuming(iso):
    name, ident, rec = _spawn(iso, "orph5")
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    r = iso.run("restart", name, check=0)
    assert "is an orphan" in r.stderr and "--fresh" in r.stderr  # it says what it did instead
    _attached(iso, ident)
    assert ptyhost.read_record(iso.cfg, ident)["engine_pid"] == rec["engine_pid"]
    assert len(_writers(sid)) == 1
    # a second orphaning, this time woken by `cct <name>`. The restart's own kill left an
    # expected-gone marker, which ended with the launch: it must not excuse this server's death
    assert not os.path.exists(os.path.join(panegone._marker_dir(iso.cfg), name))
    _kill_server(iso)
    _orphaned(iso, ident)
    iso.run(name, "--detach", check=0)
    _attached(iso, ident)
    assert ptyhost.read_record(iso.cfg, ident)["engine_pid"] == rec["engine_pid"]
    assert len(_writers(sid)) == 1


def test_orphan_06_a_send_to_an_orphan_wakes_it_through_the_same_check(iso):
    name, ident, rec = _spawn(iso, "orph6")
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    r = iso.run("send", "--from", "cct-test-sender", name, "hello-orphan", timeout=60)
    assert r.returncode == 0, r.stderr
    # Judge the wake by what it produced, not by the instant the send returned: under load the
    # holder's record and the engine's /proc line trail the send's exit. Wait for the reattach
    # to show, then for the one writer on the conversation (the kept engine, never a second).
    _attached(iso, ident)
    wait_for(
        lambda: len(_writers(sid)) == 1,
        desc="one writer on the conversation",
        timeout=30,
        diag=lambda: f"writers={_writers(sid)} record={ptyhost.read_record(iso.cfg, ident)}",
    )
    assert ptyhost.read_record(iso.cfg, ident)["engine_pid"] == rec["engine_pid"]
    wait_for(
        lambda: [r for r in iso.dummy_received(sid) if "hello-orphan" in r["text"]],
        desc="the woken orphan got the message through its pen",
        timeout=30,
    )


def test_orphan_07_the_bare_reattach_command_reads_its_launch_from_the_record(iso):
    name, ident, rec = _spawn(iso, "orph7")
    _kill_server(iso)
    _orphaned(iso, ident)
    cmd = f"{CCT_BIN} pty-host --ident {ident} --reattach"  # what a human or a script would type
    r = iso.tmux("new-session", "-d", "-s", name, "-c", iso.agent_root, cmd)
    assert r.returncode == 0, r.stderr
    _attached(iso, ident)
    assert ptyhost.read_record(iso.cfg, ident)["engine_pid"] == rec["engine_pid"]
    # a reattach with nothing to reattach to says so and ends (no second engine, no resume)
    iso.run("kill", name, check=0)
    wait_for(lambda: not alive(rec["engine_pid"]), desc="engine stopped")
    r = iso.tmux("new-session", "-d", "-s", name + "x", "-c", iso.agent_root, f"{cmd}; sleep 30")
    assert r.returncode == 0, r.stderr
    wait_for(lambda: "nothing to reattach" in iso.pane_text(name + "x"), desc="refusal shown")


def test_orphan_08_autorevive_reattaches_the_kept_engine_with_orphaning_on(iso):
    name, ident, rec = _spawn(iso, "orph8")
    sid = mapping.load(iso.cfg, name)["uuid"]
    iso.env["CCT_AUTOREVIVE_MAX_LOAD"] = "100000"
    iso.run("autorevive", "tick", check=0)  # the sighting of the live server
    _kill_server(iso)
    _orphaned(iso, ident)
    # the load gate must not hold the revive back on a busy box; the watcher ticks until the
    # reattach shows (the daemon does it every interval), never a fixed wait for one tick
    iso.env["CCT_AUTOREVIVE_MAX_LOAD"] = "100000"
    wait_for(
        lambda: iso.run("autorevive", "tick", check=0) and _state(iso, ident) == "attached",
        desc="autorevive reattached the kept engine",
        timeout=60,
        interval=1.0,
    )
    after = ptyhost.read_record(iso.cfg, ident)
    assert after["engine_pid"] == rec["engine_pid"] and len(_writers(sid)) == 1


def test_orphan_09_a_no_pty_restart_of_an_orphan_stops_it_first(iso):
    name, ident, rec = _spawn(iso, "orph9")
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    r = iso.run("restart", name, "--no-pty", check=0)
    assert "is an orphan" not in r.stderr  # nothing is reattached here
    wait_for(lambda: not alive(rec["engine_pid"]) and not alive(rec["holder_pid"]), desc="stopped")
    wait_for(lambda: _writers(sid), desc="the new, plain engine runs")
    assert str(rec["engine_pid"]) not in _writers(sid)  # the kept one is gone: no second writer
    assert not mapping.load(iso.cfg, name).get("pty")
    assert not ptyholder.orphan_record(iso.cfg, ident)


def test_orphan_09b_restart_fresh_replaces_the_kept_engine(iso):
    name, ident, rec = _spawn(iso, "orph9b")
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    r = iso.run("restart", name, "--fresh", check=0)
    assert "is an orphan" not in r.stderr
    _attached(iso, ident)
    assert ptyhost.read_record(iso.cfg, ident)["engine_pid"] != rec["engine_pid"]
    new = ptyhost.read_record(iso.cfg, ident)["engine_pid"]
    assert not alive(rec["engine_pid"]) and str(rec["engine_pid"]) not in _writers(sid)
    assert str(new) in _writers(sid)


def test_orphan_16_a_kill_server_under_an_autorevive_hold_leaves_no_orphan(iso):
    name, ident, rec = _spawn(iso, "orph16", ttl="600")
    iso.run("autorevive", "hold", check=0)  # a deploy: the server's end is deliberate
    _kill_server(iso)
    wait_for(lambda: not alive(rec["engine_pid"]), desc="engine ended with its pane", timeout=30)
    assert not ptyholder.orphan_record(iso.cfg, ident)


def test_orphan_17_a_ttl_lowered_in_the_config_reaches_a_running_holder(iso):
    profile = os.path.join(iso.state_dir, "profile")
    with open(profile, "w", encoding="utf-8") as fh:
        fh.write("CCT_PTY_ORPHAN_TTL=600\n")
    iso.env["CCT_PROFILE"] = profile
    iso.env.pop("CCT_PTY_ORPHAN_TTL", None)
    name, ident, rec = _spawn_plain(iso, "orph17")
    with open(profile, "w", encoding="utf-8") as fh:
        fh.write("CCT_PTY_ORPHAN_TTL=0\n")  # the rollback: edited AFTER the engine started
    _kill_server(iso)
    wait_for(lambda: not alive(rec["engine_pid"]), desc="engine ended: TTL 0 is live", timeout=30)
    assert not ptyholder.orphan_record(iso.cfg, ident)


def test_orphan_09c_cct_name_no_pty_stops_the_orphan_it_will_not_reattach(iso):
    name, ident, rec = _spawn(iso, "orph9c")
    sid = mapping.load(iso.cfg, name)["uuid"]
    _kill_server(iso)
    _orphaned(iso, ident)
    iso.run(name, "--no-pty", "--detach", check=0)  # a plain launch, not a restart
    wait_for(lambda: not alive(rec["engine_pid"]) and not alive(rec["holder_pid"]), desc="stopped")
    wait_for(lambda: _writers(sid), desc="the new, plain engine runs")
    assert str(rec["engine_pid"]) not in _writers(sid)


# ── units: every branch of the new holder/face/lifecycle code, against fakes ──
def _holder(iso, ident="u-orph"):
    h = ptyhost.Holder(iso.cfg, ident)
    ptyhost.ensure_dir(iso.cfg)
    return h


def _cp(rc=0, out=""):
    return subprocess.CompletedProcess(["tmux"], rc, stdout=out, stderr="")


def test_orphan_10_ttl_parsing():
    assert ptyholder.orphan_ttl(None) == ptyholder.orphan_ttl("") == ptyholder.ORPHAN_TTL_DEFAULT
    assert ptyholder.orphan_ttl("junk") == ptyholder.ORPHAN_TTL_DEFAULT
    assert ptyholder.orphan_ttl("90") == 90.0
    assert ptyholder.orphan_ttl("0") == ptyholder.orphan_ttl("-5") == 0.0


def test_orphan_11_server_lost_reads_gone_changed_and_unknown(iso, tmp_path, monkeypatch):
    h = _holder(iso)
    monkeypatch.setattr(h, "_refresh_ttl", lambda **kw: None)  # the sandbox env pins TTL 0
    assert not h._server_lost()  # no server to ask about
    h.tmux_sock = str(tmp_path / "no-such-socket")
    h.ttl = 60.0
    assert h._server_lost()  # dead, whether or not its identity was ever read
    h.server_id = "10:100"
    h.ttl = 0.0
    assert not h._server_lost()  # TTL 0 is the rollback lever
    h.ttl = 60.0
    assert h._server_lost()  # the socket file is gone: ENOENT
    panegone.expect(iso.cfg, h.ident)  # `cct kill` of the last session ends the server too...
    assert not h._server_lost()  # ...and that is a kill, not a crash
    os.unlink(os.path.join(panegone._marker_dir(iso.cfg), h.ident))
    path = str(tmp_path / "s")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)  # bound, never listening: ECONNREFUSED, a killed server's leftover socket
    h.tmux_sock = path
    assert h._server_lost()
    srv.listen(1)
    ids = iter(["10:100", "11:200", "", "10:100"])
    monkeypatch.setattr(h, "_tmux_raw", lambda *a: _cp(0, next(ids) + "\n"))
    assert not h._server_lost()  # alive, same server: the pane going away means what it meant
    assert h._server_lost()  # alive but a DIFFERENT server on the same path: changed
    assert not h._server_lost()  # alive, no answer to the identity query: unknown
    monkeypatch.setattr(h, "_tmux_raw", lambda *a: _cp(1, ""))
    assert h._server_id() == "" and not h._server_lost()
    # a socket that errors some other way (here: a path too long for AF_UNIX) is not "gone"
    h.tmux_sock = "/" + "x" * 300
    assert not h._server_lost()
    monkeypatch.setattr(panegone, "is_expected", lambda *a: 1 / 0)
    assert not h._killed_on_purpose()  # a marker reader that breaks is "not marked", never a crash
    monkeypatch.setattr(panegone, "deliberate_death", lambda *a: 1 / 0)
    assert not h._killed_on_purpose()
    srv.close()


def test_orphan_12_face_lost_orphans_and_expires(iso, monkeypatch):
    h = _holder(iso)
    monkeypatch.setattr(h, "_refresh_ttl", lambda **kw: None)  # the sandbox env pins TTL 0
    h.server_id, h.ttl, h.pane_id, h.tmux_sock = "1:1", 600.0, "%1", "/x"
    h.engine_pid = os.getpid()
    monkeypatch.setattr(h, "_server_lost", lambda: True)
    h._face_lost()
    assert h.orphaned_at > 0 and h.orphaned_mono > 0 and h.done is None and h.reason == ""
    rec = ptyhost.read_record(iso.cfg, h.ident)
    assert rec["state"] == "orphaned" and rec["orphaned_at"] == h.orphaned_at
    assert bus_rows(iso)[-1]["status"] == "orphaned"
    assert h._tmux("display-message") is None  # a dead server's pane id is nobody's to query
    assert not h._orphan_expired()
    h.orphaned_mono -= h.ttl + 1  # our clock: expired by construction, however slow the box
    h.engine_pid = 0
    assert h._orphan_expired() and h.reason == "orphan-ttl"
    assert bus_rows(iso)[-1]["status"] == "orphan-ttl"


def bus_rows(iso):
    return [json.loads(ln) for ln in iso.bus_lines() if '"kind": "pty-host"' in ln]


def test_orphan_13_attach_to_an_orphan_retargets_and_refuses_a_stranger(iso, monkeypatch):
    h = _holder(iso)
    a, b = socket.socketpair()
    # a `--reattach` for a holder that never had an engine is refused, not started
    h._attach(a, {"op": "attach", "ident": h.ident, "reattach": True, "launch": "t"})
    assert json.loads(b.recv(200))["reason"] == "no-engine" and h.done is None
    m, s = os.openpty()
    h.master, h.engine_pid, h.launch, h.argv = m, os.getpid(), "tok", ["eng", "-x"]
    h.pane_id, h.tmux_sock, h.orphaned_at = "%1", "/old", time.time()
    monkeypatch.setattr(h, "_pane_pid", lambda: "77")
    monkeypatch.setattr(h, "_server_id", lambda: "9:9")
    a, b = socket.socketpair()
    req = {
        "op": "attach",
        "ident": h.ident,
        "launch": "tok",
        "reattach": True,
        "pane_id": "%7",
        "tmux_socket": "/new",
        "session": "agent",
        "orphan_ttl": "30",
        "face_pid": 5,
    }
    h._attach(a, req)
    msg, fds, _f, _a = socket.recv_fds(b, 65536, 1)
    reply = json.loads(msg.partition(b"\n")[0])
    assert reply["argv"] == ["eng", "-x"] and reply["reattach"]
    assert (h.pane_id, h.tmux_sock, h.session, h.ttl) == ("%7", "/new", "agent", 30.0)
    assert h.orphaned_at == 0 and h.server_id == "9:9"
    assert ptyhost.read_record(iso.cfg, h.ident)["state"] == "attached"
    os.close(fds[0])


def test_orphan_14_face_args_and_reattach_command(iso):
    pf = ptyhost.parse_face_args
    assert pf(["--ident", "i", "--reattach"]) == ptyhost.FaceArgs("i", "", [], True)
    assert pf(["--ident", "i", "--launch", "t", "--reattach"]).launch == "t"
    assert "reattach=True" in repr(pf(["--ident", "i", "--reattach"]))
    assert pf(["--ident", "i", "--launch", "t", "--", "e"]) != pf(["--ident", "i", "--reattach"])
    for bad, why in (
        # a reattach brings no engine
        (["--ident", "i", "--reattach", "--", "engine"], "--reattach takes no engine argv"),
        (["--reattach"], "are all required"),  # and still names its ident
        (["--ident", "i", "--bogus", "--reattach"], "unexpected '--bogus'"),
    ):
        with pytest.raises(CctError, match=why):
            pf(bad)
    with pytest.raises(CctError, match="missing"):
        pf(["--ident", "i", "--launch", "t"])
    assert ptyhost.wrap_reattach("i", "t")[-5:] == ["--ident", "i", "--launch", "t", "--reattach"]
    args = ptyhost.FaceArgs("i", "t", [], True)
    f = ptyhost.Face(iso.cfg, args)
    with pytest.raises(CctError, match="nothing to reattach"):
        f._spawn_holder()
    assert f._respawn_cmd().endswith("--reattach")
    _m, slave = os.openpty()
    f._orig_termios = termios.tcgetattr(slave)
    assert f._attach_req(24, 80)["reattach"] is True
    f._learn_engine({"argv": ["claude", "--x"]})
    assert args.engine == ["claude", "--x"] and not args.reattach  # now a face like any other
    plain = ptyhost.Face(iso.cfg, ptyhost.FaceArgs("i", "t", ["e"]))
    plain._learn_engine({"argv": ["other"]})
    assert plain.args.engine == ["e"]


def test_orphan_15_orphan_record_needs_a_live_pair_and_a_bound_socket(iso):
    ident = "u-rec"
    ptyhost.ensure_dir(iso.cfg)
    assert ptyholder.orphan_record(iso.cfg, ident) is None  # no record
    path = ptyholder.record_path(iso.cfg, ident)
    me = os.getpid()
    base = {
        "state": "orphaned",
        "launch": "t",
        "holder_pid": me,
        "holder_start": ptyholder._proc_start(me),
        "engine_pid": me,
        "engine_start": ptyholder._proc_start(me),
    }

    def put(**kw):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({**base, **kw}, fh)

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[1]")
    assert ptyholder.orphan_record(iso.cfg, ident) is None  # not a dict
    put(state="attached")
    assert ptyholder.orphan_record(iso.cfg, ident) is None
    put(launch="")
    assert ptyholder.orphan_record(iso.cfg, ident) is None
    put(engine_pid=2**22 + 12345)
    assert ptyholder.orphan_record(iso.cfg, ident) is None  # engine dead
    put()
    assert ptyholder.orphan_record(iso.cfg, ident) is None  # nobody listens on the holder socket
    open(ptyholder.holder_path(iso.cfg, ident), "w").close()
    assert ptyholder.orphan_record(iso.cfg, ident)["launch"] == "t"


def _facts(tmp_path, **env):
    return ptyholder.HolderFacts(str(tmp_path), str(tmp_path), {k: str(v) for k, v in env.items()})


def test_orphan_18_the_ttl_is_read_from_the_live_config(tmp_path):
    profile = tmp_path / "profile"
    h = ptyholder.Holder(_facts(tmp_path, CCT_PROFILE=profile, HOME=tmp_path), "id-18")
    h.ttl = 77.0
    h._refresh_ttl(force=True)
    assert h.ttl == 77.0  # no profile file, no env: the face's request stands
    profile.write_text("CCT_PTY_ORPHAN_TTL=0\n")
    h._refresh_ttl()
    assert h.ttl == 77.0  # looked a moment ago: the loop does not re-read every tick
    h._refresh_ttl(force=True)
    assert h.ttl == 0.0  # a rollback reaches a holder that is already running
    profile.write_text("CCT_PTY_ORPHAN_TTL=900\n")
    h._ttl_read = time.monotonic() - ptyholder.TTL_REREAD - 1
    h._refresh_ttl()
    assert h.ttl == 900.0  # ...and so does a raise, after the re-read interval
    h.cfg.env["CCT_PTY_ORPHAN_TTL"] = "30"
    h._refresh_ttl(force=True)
    assert h.ttl == 30.0  # the env beats the profile, as everywhere
    h.cfg.env.pop("CCT_PTY_ORPHAN_TTL")
    h.cfg.env.pop("CCT_PROFILE")  # default path: $HOME/.cct/config
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text("CCT_PTY_ORPHAN_TTL=5\n")
    h._refresh_ttl(force=True)
    assert h.ttl == 5.0
    h.cfg = None  # a holder whose facts break never dies of the look
    h._refresh_ttl(force=True)
    assert h.ttl == 5.0


def test_orphan_19_the_ttl_clock_is_monotonic_and_a_waiting_face_is_served_first(tmp_path):
    h = ptyholder.Holder(_facts(tmp_path, CCT_PROFILE=tmp_path / "none", HOME=tmp_path), "id-19")
    h.ttl = 60.0
    assert not h._orphan_expired()  # not orphaned at all
    h.orphaned_at = time.time() - 10**6  # the WALL clock says the orphaning was long ago...
    h.orphaned_mono = time.monotonic()
    assert not h._orphan_expired()  # ...a stepped clock changes nothing: the TTL runs on monotonic
    h.orphaned_mono -= 100
    srv, _peer = socket.socketpair()
    h.srv = srv
    assert not h._orphan_expired([srv.fileno()])  # a face is at the door as the TTL runs out
    assert h.done is None
    assert h._orphan_expired([]) and h.reason == "orphan-ttl"  # nobody there: today's ending


def test_orphan_20_a_hold_marker_makes_the_servers_end_deliberate(iso, monkeypatch):
    h = _holder(iso)
    h.server_id = "10:100"
    assert not h._killed_on_purpose()
    path = panegone.hold_path(iso.cfg)
    open(path, "w").close()  # `cct autorevive hold`: the next server exit is deliberate
    assert h._killed_on_purpose()
    os.unlink(path)
    with open(panegone.deliberate_path(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("10:100\n1\n")  # the watcher consumed the hold for THIS server
    assert h._killed_on_purpose()
    h.server_id = "11:200"
    assert not h._killed_on_purpose()  # a different server's later death is a crash again


def test_orphan_21_a_face_asks_for_ttl_zero_on_a_bench_server_unless_configured(iso):
    f = ptyhost.Face(iso.cfg, ptyhost.FaceArgs("i", "t", ["e"]))
    env = dict(f.cfg.env)
    env.pop("CCT_PTY_ORPHAN_TTL", None)
    f.cfg = type("C", (), {"env": env})()
    f.tmux_sock = "/tmp/tmux-1000/cct-test-bench"
    assert f._orphan_ttl_request() == "0"  # a -L server: nobody gives its engines a new pane
    f.tmux_sock = "/tmp/tmux-1000/default"
    assert f._orphan_ttl_request() == ""  # the default server: the holder's own default (3600)
    f.tmux_sock = ""
    assert f._orphan_ttl_request() == ""
    f.tmux_sock = "/tmp/tmux-1000/cct-test-bench"
    env["CCT_PTY_ORPHAN_TTL"] = "90"
    assert f._orphan_ttl_request() == "90"  # an explicit setting is the owner's call


def test_orphan_22_stop_orphan_marks_the_end_and_restart_decides_reattach(iso, monkeypatch, capsys):
    from cct import containerrunner, killguard, lifecycle

    cfg = iso.cfg
    killed = []
    monkeypatch.setattr(lifecycle.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(lifecycle, "_wait_pty_engine_gone", lambda *a, **k: True)
    monkeypatch.setattr(killguard, "guard_reason", lambda pid, **k: None)  # not protected
    lifecycle._stop_orphan(cfg, "nm", "id", {"holder_pid": 4242})
    assert killed == [(4242, signal.SIGTERM)] and panegone.is_expected(cfg, "nm")
    # a stale record whose holder pid resolves to a fleet-critical process: never signalled
    killed.clear()
    os.unlink(os.path.join(iso.cfg.mon_dir, "expected-gone", "nm"))  # part one's marker
    monkeypatch.setattr(killguard, "guard_reason", lambda pid, **k: "a tmux server")
    lifecycle._stop_orphan(cfg, "nm", "id", {"holder_pid": 4242})
    assert killed == [] and not panegone.is_expected(cfg, "nm")
    assert "REFUSING to signal orphan holder pid 4242" in capsys.readouterr().err
    # restart's reading of "will this launch reattach?"
    monkeypatch.setattr(containerrunner, "wanted", lambda *a: False)
    m = {"pty": True}
    assert lifecycle._will_reattach(cfg, m, None, False)
    assert not lifecycle._will_reattach(cfg, m, False, False)  # --no-pty
    assert not lifecycle._will_reattach(cfg, m, None, True)  # --fresh
    assert not lifecycle._will_reattach(cfg, {"pty": False}, None, False)
    assert lifecycle._will_reattach(cfg, {"pty": False}, True, False)  # --pty converts
    monkeypatch.setattr(containerrunner, "wanted", lambda *a: True)
    assert not lifecycle._will_reattach(cfg, m, None, False)  # a contained agent has no holder


def test_orphan_23_restart_usage_names_fresh(iso):
    from cct import cli

    with pytest.raises(CctError, match="--fresh"):
        cli.cmd_restart(iso.cfg, ["a", "b"])


def test_orphan_dummy_engine_survives_a_resize_inside_its_repaint(tmp_path):
    """A reattach sends two SIGWINCHs back to back: the dummy's second repaint runs inside the
    first. Forced here by a full stdout pipe, which holds the first repaint in its write."""
    sid, ready = "00000000-0000-4000-8000-000000000001", bytearray()
    size = tmp_path / "state" / f"winsize-{sid}.json"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DUMMY_STATE_DIR": str(tmp_path / "state"),
        "DUMMY_CLAUDE_DIR": str(tmp_path / "claude"),
        "DUMMY_REPAINT_ON_WINCH": "1",
    }
    master, slave = os.openpty()
    out, into = os.pipe()
    engine = subprocess.Popen(
        [DUMMY, "--session-id", sid], stdin=slave, stdout=into, env=env, cwd=tmp_path
    )

    def drain():
        while select.select([out], [], [], 0)[0]:
            ready.extend(os.read(out, 65536))
        return True

    def resize(count):
        engine.send_signal(signal.SIGWINCH)
        wait_for(
            lambda: json.loads(size.read_text())["count"] >= count,
            desc=f"resize {count} handled",
            timeout=CEILING,
        )

    try:
        # its first output comes after the SIGWINCH handler is in place
        wait_for(lambda: drain() and b"dummy-engine" in ready, desc="boot", timeout=CEILING)
        os.set_blocking(into, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(into, b"x" * 4096)
        os.set_blocking(into, True)
        resize(2)  # its repaint blocks on the full pipe
        wchan = Path("/proc", str(engine.pid), "wchan")  # our own child: where it sleeps
        wait_for(lambda: "pipe" in wchan.read_text(), desc="repaint blocked", timeout=CEILING)
        resize(3)  # ... and this one runs inside it
        # the size file is written BEFORE the repaint, so only an answer proves the engine lived
        os.write(master, b"still-here\r")
        wait_for(
            lambda: drain() and b"echo: still-here" in ready, desc="an answer", timeout=CEILING
        )
    finally:
        engine.kill()
        engine.wait()
        for fd in (master, slave, out, into):
            os.close(fd)
