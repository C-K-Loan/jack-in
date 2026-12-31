"""IPC section — the socket transport (cct/ipc.py): a send that never touches the pane.

Claude Code >= 2.1.224 binds a per-session Unix socket that accepts a stream-json user line
and reads it between tool calls. cct's whole draft-safety apparatus exists because delivery
was keystrokes into a pane a human may be typing in; this transport writes the line to the
socket instead, and the headline property is IPC-06: an attached human's parked draft
survives a delivery byte-for-byte, where the keystroke path had to refuse (HTY-01).

Unit tier: socket discovery and the wire line against a fake server. Integration tier: the
dummy engine binds the same socket shape (only when CCT_IPC_SOCK_DIR names a sandbox dir) and
records every socket arrival via:"ipc", so a test can prove the pty carried nothing. The live
leg against a real `claude` lives in test_live.py (LIVE-07, CCT_LIVE=1): it spends a turn.
"""

import json
import os
import socket
import threading

import pytest
from conftest import attached, wait_for
from test_hty import arrivals, send, spawn_ready, type_draft, user_count
from test_snd import spawn_ready as spawn_maybe_busy

from cct import codexid, ipc
from cct.config import Config
from cct.engines import ENGINES
from cct.errors import CctError


def _dir(iso, tag="ipc"):
    d = os.path.join(iso.state_dir, tag)
    os.makedirs(d, exist_ok=True)
    return d


def _ipc_env(iso, tag="ipc"):
    return {"CCT_IPC_SOCK_DIR": _dir(iso, tag)}


def _via_ipc(iso, uuid, payload):
    return [r for r in iso.dummy_received(uuid) if r.get("via") == "ipc" and payload in r["text"]]


def _via_pty(iso, uuid, payload):
    return [r for r in arrivals(iso, uuid, payload) if r.get("via") != "ipc"]


# ── unit tier ───────────────────────────────────────────────────────────────
def test_ipc_01_socket_dir_follows_claude_s_layout_unless_overridden(iso, monkeypatch):
    env = {k: v for k, v in iso.env.items() if k != "CCT_IPC_SOCK_DIR"}
    cfg = Config.from_env(env)
    monkeypatch.setattr(os, "getuid", lambda: 0)
    assert ipc.socket_dir(cfg) == "/tmp/cc-socks"  # claude's own path
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    assert ipc.socket_dir(cfg) == "/tmp/cc-socks-1000"
    assert ipc.socket_dir(Config.from_env({**env, "CCT_IPC_SOCK_DIR": "/x/y"})) == "/x/y"
    # the desktop shape (measured 2026-11-04): XDG_RUNTIME_DIR first, then the /tmp layouts
    xdg = Config.from_env({**env, "XDG_RUNTIME_DIR": "/run/user/1000"})
    assert ipc.socket_dirs(xdg) == [
        "/run/user/1000/cc-socks",
        "/tmp/cc-socks-1000",
        "/tmp/cc-socks",
    ]
    assert ipc.socket_dir(xdg) == "/run/user/1000/cc-socks"
    assert ipc.socket_dirs(Config.from_env({**env, "CCT_IPC_SOCK_DIR": "/x/y"})) == ["/x/y"]


def test_ipc_02_wanted_is_the_transport_knob_crossed_with_the_engine_flag(iso):
    cfg = iso.cfg
    claude, codex = ENGINES["claude"], ENGINES["codex"]
    assert ipc.wanted(cfg, claude, None) == "auto"  # cfg default is auto
    assert ipc.wanted(cfg, codex, None) == ""  # the engine has no socket
    assert ipc.wanted(cfg, claude, "ipc") == "require"
    assert ipc.wanted(cfg, codex, "ipc") == "require"  # explicit: refused later, not ignored
    assert ipc.wanted(cfg, claude, "scrape") == ""
    assert ipc.wanted(cfg, claude, "control") == ""


class _Tmux:
    def __init__(self, out, rc=0):
        self.out, self.rc = out, rc

    def run(self, *a, **k):
        import subprocess

        if self.rc == "raise":
            from cct.errors import failed

            raise failed("tmux down")
        return subprocess.CompletedProcess(a, self.rc, stdout=self.out, stderr="")


class _World:
    def __init__(self, tmux):
        self.tmux = tmux


def test_ipc_03_socket_for_finds_the_engine_pid_under_the_pane(iso, tmp_path, monkeypatch):
    cfg = Config.from_env({**iso.env, "CCT_IPC_SOCK_DIR": str(tmp_path)})
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None: {pane, 4242, 4243})
    # a STALE FILE (not a socket) at the pane pid must not be found; the child's socket is
    (tmp_path / "4000.sock").write_text("stale")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(tmp_path / "4242.sock"))
    try:
        assert ipc.socket_for(cfg, _World(_Tmux("4000\n")), "x") == str(tmp_path / "4242.sock")
        # the pane pid wins when it has a live socket of its own
        own = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        os.unlink(tmp_path / "4000.sock")
        own.bind(str(tmp_path / "4000.sock"))
        assert ipc.socket_for(cfg, _World(_Tmux("4000\n")), "x") == str(tmp_path / "4000.sock")
        own.close()
    finally:
        srv.close()
    # no candidate has a socket -> None; and every way the pane pid is unknowable -> None
    # a socket bound in a LATER candidate dir is still found (the fleet's XDG layout vs /tmp)
    second = tmp_path / "second"
    second.mkdir()
    monkeypatch.setattr(ipc, "socket_dirs", lambda cfg: [str(tmp_path / "nope"), str(second)])
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None: {pane})
    s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s2.bind(str(second / "4000.sock"))
    try:
        assert ipc.socket_for(cfg, _World(_Tmux("4000\n")), "x") == str(second / "4000.sock")
    finally:
        s2.close()
    monkeypatch.setattr(ipc, "socket_dirs", lambda cfg: [str(tmp_path)])
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None: None)
    os.unlink(tmp_path / "4000.sock")
    assert ipc.socket_for(cfg, _World(_Tmux("4000\n")), "x") is None
    assert ipc.socket_for(cfg, _World(_Tmux("", rc=1)), "x") is None  # tmux refused
    assert ipc.socket_for(cfg, _World(_Tmux("nope\n")), "x") is None  # not a pid
    assert ipc.socket_for(cfg, _World(_Tmux("\n")), "x") is None  # no pane
    assert ipc.socket_for(cfg, _World(_Tmux("", rc="raise")), "x") is None  # tmux down


def test_ipc_04_deliver_writes_exactly_one_stream_json_user_line(tmp_path):
    path = str(tmp_path / "1.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    got = []

    def serve():
        conn, _ = srv.accept()
        buf = b""
        while not buf.endswith(b"\n"):
            buf += conn.recv(65536)
        got.append(buf)
        conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    ipc.deliver(path, "[from a@h] héllo\nline two")
    t.join(5)
    assert got == [
        b'{"type": "user", "message": {"role": "user", "content": '
        b'"[from a@h] h\\u00e9llo\\nline two"}}\n'
    ]
    srv.close()
    # nothing listening: a CLEAN rc-3 refusal that says nothing was delivered
    with pytest.raises(CctError) as e:
        ipc.deliver(path, "x")
    assert e.value.exit_code == 3 and "nothing delivered" in str(e.value)


# ── integration tier (dummy engine binds the socket) ────────────────────────
@pytest.mark.integration
def test_ipc_05_a_send_rides_the_socket_and_the_pty_carries_nothing(iso):
    env = _ipc_env(iso)
    name, uuid = spawn_ready(iso, "ipc-plain", **env)
    r = send(iso, name, "over the wire", env=env)
    assert r.returncode == 0, r.stderr
    assert len(_via_ipc(iso, uuid, "over the wire")) == 1  # arrived on the socket
    assert _via_pty(iso, uuid, "over the wire") == []  # and never as keystrokes
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows[-1]["target_state"] == "ipc" and rows[-1]["text"] == "over the wire"
    assert "[from" in _via_ipc(iso, uuid, "over the wire")[0]["text"]  # attribution kept


@pytest.mark.integration
def test_ipc_06_an_attached_human_draft_survives_a_delivery_byte_for_byte(iso):
    """THE PROPERTY THE TRANSPORT EXISTS FOR. HTY-01 proves the keystroke path must REFUSE
    (rc 3) when a human is attached with a draft parked; here the same situation delivers
    rc 0, the draft is untouched, and the message is in the transcript."""
    env = _ipc_env(iso)
    name, uuid = spawn_ready(iso, "ipc-draft", **env)
    type_draft(iso, name, "half a thought the human is still typing")
    with attached(iso, name):
        r = send(iso, name, "lands beside the draft", env=env, timeout=30)
        assert r.returncode == 0, r.stderr
        assert "half a thought the human is still typing" in iso.pane_text(name)
    assert len(_via_ipc(iso, uuid, "lands beside the draft")) == 1
    assert _via_pty(iso, uuid, "lands beside the draft") == []
    # and the dummy's transcript carries the same record shape live claude writes
    p = iso.transcript_path(iso.agent_root, uuid)
    recs = [json.loads(ln) for ln in open(p) if '"user"' in ln]
    ours = [x for x in recs if "lands beside the draft" in json.dumps(x)]
    assert ours and ours[-1]["isMeta"] is True and ours[-1]["userType"] == "external"


@pytest.mark.integration
def test_ipc_07_the_knob_still_selects_keystrokes_and_require_refuses_without_a_socket(iso):
    env = _ipc_env(iso)
    name, uuid = spawn_ready(iso, "ipc-knob", **env)
    r = send(iso, name, "typed on purpose", env={**env, "CCT_SEND_TRANSPORT": "scrape"})
    assert r.returncode == 0, r.stderr
    assert len(_via_pty(iso, uuid, "typed on purpose")) == 1  # keystrokes, as asked
    assert _via_ipc(iso, uuid, "typed on purpose") == []
    # `ipc` REQUIRES the socket: point cct at an empty dir and it refuses before typing
    r = send(
        iso,
        name,
        "must not be typed",
        env={"CCT_IPC_SOCK_DIR": _dir(iso, "empty"), "CCT_SEND_TRANSPORT": "ipc"},
    )
    assert r.returncode == 3
    assert "ipc transport required" in r.stderr and "no cross-session socket" in r.stderr
    assert arrivals(iso, uuid, "must not be typed") == []
    # a dead socket file (engine gone, file left) is a rc-3 refusal too, never a hang
    stale = _dir(iso, "stale")
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    pane = iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip()
    dead.bind(os.path.join(stale, f"{pane}.sock"))
    dead.close()  # bound then closed: the path is a socket nobody listens on
    r = send(iso, name, "nobody listens", env={"CCT_IPC_SOCK_DIR": stale})
    assert r.returncode == 3 and "could not reach the target's socket" in r.stderr


@pytest.mark.integration
def test_ipc_08_a_busy_target_queues_the_line_itself_and_no_keystrokes_are_sent(iso):
    env = _ipc_env(iso)
    name, uuid = spawn_maybe_busy(iso, "ipc-busy", wait=False, BUSY_SECONDS="3", **env)
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    before = user_count(iso, uuid)
    r = send(iso, name, "while cooking", env=env, timeout=30)
    # the engine's own queue record is the verdict (rc 5 queued, or rc 0 if the turn ended
    # inside the verify window) -- either way nothing was typed and nothing was refused
    assert r.returncode in (0, 5), r.stderr
    assert len(_via_ipc(iso, uuid, "while cooking")) == 1
    assert _via_pty(iso, uuid, "while cooking") == []
    wait_for(lambda: user_count(iso, uuid) == before + 1, desc="replayed after the turn")


@pytest.mark.integration
def test_ipc_09_parked_mail_drains_through_the_socket_before_the_payload(iso):
    env = _ipc_env(iso)
    name, uuid = spawn_ready(iso, "ipc-park", **env)
    iso.tmux("kill-session", "-t", f"={name}:")  # dormant now
    r = iso.run("send", "--on-wake", name, "parked first", check=0)
    # The revived engine binds its socket only AFTER its prompt, so the FIRST lookup (right
    # after create_session) provably misses and the post-settle re-check is the path that finds
    # it -- the race a real claude revive runs, pinned deterministically. `ipc` (require) must
    # therefore judge a revive after that wait, not before it.
    r = send(
        iso,
        name,
        "the wake-up",
        env={**env, "DUMMY_IPC_BIND_AFTER_READY": "0.3", "CCT_SEND_TRANSPORT": "ipc"},
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows[-1]["target_state"] == "ipc"  # found AFTER the settle wait, used anyway
    uuid2 = iso.read_mapping(name)["uuid"]
    got = [x["text"] for x in iso.dummy_received(uuid2) if x.get("via") == "ipc"]
    assert [t for t in got if "parked first" in t] and [t for t in got if "the wake-up" in t]
    assert got.index(next(t for t in got if "parked first" in t)) < got.index(
        next(t for t in got if "the wake-up" in t)
    )
    assert not any(
        r.get("via") != "ipc" and "parked first" in r["text"] for r in iso.dummy_received(uuid2)
    )


@pytest.mark.integration
def test_ipc_09b_require_on_a_revive_that_binds_nothing_refuses_after_the_wait(iso):
    env = _ipc_env(iso)
    name, _uuid = spawn_ready(iso, "ipc-req", **env)
    iso.tmux("kill-session", "-t", f"={name}:")
    r = send(
        iso,
        name,
        "never typed",
        # the revived engine binds far too late to count as "bound": past the 1 s wait
        env={**env, "DUMMY_IPC_BIND_AFTER_READY": "5", "CCT_SEND_TRANSPORT": "ipc"},
        timeout=60,
    )
    assert r.returncode == 3, r.stderr
    assert "revived" in r.stderr and "bound no cross-session socket" in r.stderr
    assert name in iso.live_sessions()  # revived, but nothing typed into it
    assert arrivals(iso, iso.read_mapping(name)["uuid"], "never typed") == []


def test_ipc_04b_wait_for_socket_returns_as_soon_as_it_appears_or_gives_up(
    iso, tmp_path, monkeypatch
):
    cfg = Config.from_env({**iso.env, "CCT_IPC_SOCK_DIR": str(tmp_path)})
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None: {pane})
    world = _World(_Tmux("4000\n"))
    assert ipc.wait_for_socket(cfg, world, "x", 0.3) is None  # nothing ever binds: gives up
    late = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    threading.Timer(0.3, lambda: late.bind(str(tmp_path / "4000.sock"))).start()
    assert ipc.wait_for_socket(cfg, world, "x", 5.0) == str(tmp_path / "4000.sock")
    late.close()


def test_ipc_train82_a_socket_owned_by_another_uid_is_never_returned(iso, tmp_path, monkeypatch):
    cfg = Config.from_env({**iso.env, "CCT_IPC_SOCK_DIR": str(tmp_path)})
    monkeypatch.setattr(codexid, "_descendants", lambda pane, parents=None: {pane})
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(tmp_path / "4000.sock"))
    try:
        world = _World(_Tmux("4000\n"))
        assert ipc.socket_for(cfg, world, "x") == str(tmp_path / "4000.sock")  # ours
        real_stat = os.stat

        def foreign(path, *a, **k):
            st = real_stat(path, *a, **k)
            return os.stat_result((st.st_mode, *st[1:4], os.getuid() + 1, *st[5:]))

        monkeypatch.setattr(os, "stat", foreign)
        assert ipc.socket_for(cfg, world, "x") is None  # same socket, someone else's uid
    finally:
        srv.close()
