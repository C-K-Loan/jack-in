"""EID: real fork/worker process chains and negative identity proofs, sandbox stores only."""

import contextlib
import json
import os
import signal
import socket
import struct
import threading
from pathlib import Path

import pytest
from conftest import CCT_BIN, DUMMY, FakeWorld, wait_for

from cct import alerts, cli, lifecycle, mapping, provenance, ptyhost, tmuxctl, workerid
from cct.config import Config
from cct.errors import CctError
from cct.outbox import _proc_start
from cct.resolve import World


def _rows(path):
    return (
        [json.loads(line) for line in Path(path).read_text().splitlines()]
        if Path(path).exists()
        else []
    )


def _launching_worker(iso, source, target, worker):
    """A tool child forked by the actual engine before it execs the sandbox dummy."""
    gate, result = Path(iso.state_dir, "go"), Path(iso.state_dir, "result.json")
    script = Path(iso.state_dir, "engine-with-worker")
    workdir = Path(iso.agent_root, "worker-cwd")
    workdir.mkdir()
    args = [
        CCT_BIN,
        "send",
        *(["--as-worker-of", source] if worker else []),
        target,
        "identity-proof",
    ]
    script.write_text(
        "#!/usr/bin/env python3\nimport json,os,subprocess,sys,time\n"
        f"if os.environ.get('CCT_SEND_ORIGIN') == {source!r} and os.fork() == 0:\n"
        f"    gate = {str(gate)!r}\n"
        "    deadline = time.monotonic() + 30\n"
        "    while not os.path.exists(gate) and time.monotonic() < deadline: time.sleep(.02)\n"
        "    env = dict(os.environ)\n"
        "    for k in ('CCT_SEND_ORIGIN','TMUX','TMUX_PANE'): env.pop(k,None)\n"
        "    env['CLAUDECODE'] = '1'\n"
        f"    args = {args!r}\n"
        f"    os.chdir({str(workdir)!r})\n"
        "    p = subprocess.run(args,env=env,capture_output=True,text=True,\n"
        "                       start_new_session=True)\n"
        f"    dest = {str(result)!r}\n"
        "    with open(dest+'.tmp','w') as f: json.dump(dict(rc=p.returncode,err=p.stderr),f)\n"
        "    os.replace(dest+'.tmp',dest)\n"
        "    os._exit(0)\n"
        f"os.execv({DUMMY!r},[{DUMMY!r},*sys.argv[1:]])\n"
    )
    script.chmod(0o755)
    return script, gate, result


@pytest.mark.parametrize("supervised", [False, True])
@pytest.mark.parametrize("worker", [False, True])
def test_eid_01_real_fork_and_worker_send_without_identity_environment(iso, supervised, worker):
    parent, source, target = (iso.name(n) for n in ("parent", "source", "target"))
    script, gate, result = _launching_worker(iso, source, target, worker)
    env = {"CCT_ENGINE_CMD_CLAUDE": str(script)}
    iso.run(target, "--detach", "--no-pty", check=0)
    iso.wait_ready(target)
    if worker:
        iso.run(source, "--detach", "--pty" if supervised else "--no-pty", env=env, check=0)
    else:
        iso.run(parent, "--detach", "--no-pty", env=env, check=0)
        iso.wait_ready(parent)
        iso.run(
            "branch",
            "proof",
            "--from",
            parent,
            "--as",
            source,
            "--no-brief",
            "--pty" if supervised else "--no-pty",
            env=env,
            check=0,
        )
    iso.wait_ready(source)
    m = iso.read_mapping(source)
    if supervised:
        ident = mapping.session_ident(m, source)
        rec = wait_for(lambda: ptyhost.read_record(iso.cfg, ident), desc="engine recorded")
        engine, face = rec["engine_pid"], rec["face_pid"]
        # The initial holder still descends from the face. Only a real tier-1 recovery
        # reparents it, which is the ancestry gap this regression must actually exercise.
        os.kill(face, signal.SIGKILL)
        wait_for(
            lambda: (
                (r := ptyhost.read_record(iso.cfg, ident))
                and r["state"] == "attached"
                and r["face_pid"] != face
                and r["engine_pid"] == engine
            ),
            desc="new face attached to the same engine",
        )
    gate.touch()
    data = wait_for(
        lambda: result.exists() and json.loads(result.read_text()), timeout=35, desc="worker result"
    )
    assert data["rc"] == 0, data["err"]
    (row,) = [r for r in _rows(iso.cfg.bus) if r["text"] == "identity-proof"]
    assert row["from"] == source
    assert row["provenance"] == (provenance.WORKER_VERIFIED if worker else provenance.ESTABLISHED)
    received = iso.dummy_received(iso.read_mapping(target)["uuid"])
    stamp = f"worker of {source} (verified)" if worker else source
    assert any(r["text"].startswith(f"[from {stamp}] identity-proof") for r in received)
    assert not [r for r in _rows(alerts.alerts_path(iso.cfg)) if r.get("target") == target]
    assert iso.read_mapping(source)["uuid"] == m["uuid"]


def test_eid_02_claim_and_same_cwd_cannot_verify_a_worker_but_unknown_still_alarms(iso):
    parent, target = iso.name("parent"), iso.name("target")
    iso.run(parent, "--detach", check=0)
    iso.run(target, "--detach", check=0)
    iso.wait_ready(parent)
    iso.wait_ready(target)
    before = _rows(iso.cfg.bus)
    r = iso.run("send", "--as-worker-of", parent, target, "forged", env={"CCT_SEND_ORIGIN": parent})
    assert r.returncode == 1 and "cannot verify worker" in r.stderr
    assert _rows(iso.cfg.bus) == before
    iso.run("send", target, "real-unknown", env={"CLAUDECODE": "1", "CCT_SEND_ORIGIN": ""}, check=0)
    (row,) = [r for r in _rows(iso.cfg.bus) if r["text"] == "real-unknown"]
    assert row["from"] == "unknown-agent" and row["provenance"] == provenance.UNKNOWN
    (alert,) = [r for r in _rows(alerts.alerts_path(iso.cfg)) if r.get("target") == target]
    assert alert["provenance"] == provenance.UNKNOWN


@contextlib.contextmanager
def _server(path, reply):
    """One real socket, deliberately owned by pytest rather than a mapped face."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)

    def answer():
        conn, _ = srv.accept()
        with conn, contextlib.suppress(OSError):
            conn.recv(4096)
            conn.sendall(json.dumps(reply).encode() + b"\n")

    thread = threading.Thread(target=answer)
    thread.start()
    try:
        yield
    finally:
        thread.join(timeout=5)
        srv.close()
        assert not thread.is_alive()


def test_eid_03_a_fake_socket_cannot_claim_the_real_pane_pid(iso):
    name = iso.name("victim")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111", pty=True)
    m = mapping.set_fields(iso.cfg, name, tmux_socket=tmuxctl.named_socket(iso.cfg))
    iso.raw_session(name)
    world = World(iso.cfg)
    pane_pid = int(iso.tmux("display-message", "-p", "-t", name, "#{pane_pid}").stdout)
    ident = mapping.session_ident(m, name)
    Path(iso.cfg.pty_dir).mkdir(parents=True, exist_ok=True)
    Path(ptyhost.record_path(iso.cfg, ident)).write_text(
        json.dumps(
            {
                "engine_pid": os.getpid(),
                "engine_start": _proc_start(os.getpid()),
            }
        )
    )
    fake = {"pid": pane_pid, "ident": ident, "engine_pid": os.getpid()}
    with _server(ptyhost.sock_path(iso.cfg, ident), fake):
        assert workerid.engine_ancestor(iso.cfg, world) == ""


@pytest.mark.parametrize(
    "fault",
    [
        "normal",
        "not-pty",
        "bad-pid",
        "unrelated",
        "no-start",
        "stale",
        "no-face",
        "offline",
        "wrong-ident",
        "wrong-engine",
        "reused",
    ],
)
def test_eid_04_candidate_records_never_suffice_without_all_proof(iso, monkeypatch, fault):
    name, pid, face = iso.name("candidate"), 41001, 41002
    m = {"pty": fault != "not-pty", "uuid": "11111111-1111-4111-8111-111111111111"}
    rec = {"engine_pid": pid, "engine_start": "start"}
    if fault == "bad-pid":
        rec["engine_pid"] = "41001"
    if fault == "unrelated":
        rec["engine_pid"] = 41003
    if fault == "no-start":
        rec["engine_start"] = ""
    monkeypatch.setattr(ptyhost, "read_record", lambda *a: rec)
    calls = []

    def ticks(p):
        calls.append(p)
        if p == pid and (fault == "stale" or (fault == "reused" and calls.count(pid) > 1)):
            return "other"
        return "start"

    monkeypatch.setattr(workerid, "_proc_start", ticks)
    monkeypatch.setattr(workerid, "_pane_pids", lambda *a: set() if fault == "no-face" else {face})

    def request(*a, **kw):
        assert kw["peer_starts"] == {face: "start"}
        if fault == "offline":
            raise CctError("face unavailable")
        return {
            "ident": "other" if fault == "wrong-ident" else mapping.session_ident(m, name),
            "engine_pid": face if fault == "wrong-engine" else pid,
        }

    monkeypatch.setattr(ptyhost, "request", request)
    assert workerid._attests(iso.cfg, FakeWorld(iso.cfg), name, m, {pid}) == (fault == "normal")


@pytest.mark.parametrize(
    "fault", ["normal", "wrong-pid", "wrong-uid", "empty-start", "recycled", "unsupported"]
)
def test_eid_05_kernel_peer_identity_checks_all_evidence(iso, monkeypatch, fault):
    pid = 42001

    class Conn:
        def getsockopt(self, *a):
            return struct.pack(
                "3i", pid + (fault == "wrong-pid"), os.getuid() + (fault == "wrong-uid"), 0
            )

    if fault == "unsupported":
        monkeypatch.delattr(socket, "SO_PEERCRED")
    monkeypatch.setattr(
        "cct.outbox._proc_start", lambda p: "other" if fault == "recycled" else "start"
    )
    if fault == "normal":
        ptyhost._assert_server_peer(Conn(), {pid: "start"})
    else:
        with pytest.raises(CctError, match=r"kernel peer|live mapped pane"):
            ptyhost._assert_server_peer(Conn(), {pid: "" if fault == "empty-start" else "start"})


def test_eid_06_peer_is_rechecked_after_the_response(iso, monkeypatch):
    path = Path(iso.state_dir, "peer.sock")
    reads = []

    def ticks(pid):
        reads.append(pid)
        return "start" if len(reads) == 1 else "recycled"

    monkeypatch.setattr("cct.outbox._proc_start", ticks)
    with _server(path, {"ident": "anything"}), pytest.raises(CctError, match="live mapped pane"):
        ptyhost.request(str(path), {"op": "hello"}, peer_starts={os.getpid(): "start"})
    assert len(reads) == 2


@pytest.mark.parametrize("fault", ["none", "claimed", "unmapped", "dead", "wrong-parent"])
def test_eid_07_worker_parent_must_be_mapped_live_and_structurally_established(
    iso, monkeypatch, fault
):
    parent = iso.name("parent")
    if fault != "unmapped":
        iso.write_mapping(parent, uuid="u")
    sig = provenance.Signals(
        "" if fault == "none" else parent,
        lifecycle.SELF_RESOLVED,
        parent if fault == "claimed" else "",
        "",
    )
    if fault == "claimed":
        sig = sig._replace(ancestry_name="")
    if fault == "wrong-parent":
        sig = sig._replace(ancestry_name="other")
    monkeypatch.setattr(provenance, "gather", lambda *a: sig)
    world = FakeWorld(iso.cfg, live=[] if fault == "dead" else [parent])
    with pytest.raises(CctError, match="cannot verify worker"):
        workerid.parent_sender(iso.cfg, world, parent)


def test_eid_08_empty_and_corrupt_process_tables_fail_closed(iso, monkeypatch):
    assert workerid._ancestors({2: (3, ""), 3: (2, "")}, 2) == {2, 3}
    assert workerid._ancestors({}, 1) == set()
    Path(iso.cfg.pty_dir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(lifecycle, "_ps_parents", dict)
    assert workerid.engine_ancestor(iso.cfg, FakeWorld(iso.cfg)) == ""


def test_eid_11_the_candidates_are_the_listing_read_once_in_its_order(iso, monkeypatch):
    for n in ("zz-first", "aa-second"):
        iso.write_mapping(iso.name(n))
    listing = mapping.load_all_listing(iso.cfg)
    assert list(listing) == mapping.all_names(iso.cfg)  # why the listing stands in for the names
    Path(iso.cfg.pty_dir).mkdir(parents=True, exist_ok=True)
    reads, asked = [], []
    monkeypatch.setattr(mapping, "load_all_listing", lambda cfg: reads.append("listing") or listing)
    monkeypatch.setattr(mapping, "all_names", lambda *a, **k: reads.append("names") or [])
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: {pid: (1, "")})
    monkeypatch.setattr(
        workerid,
        "_attests",
        lambda cfg, world, name, m, chain: asked.append((name, m)) or name == iso.name("zz-first"),
    )
    assert workerid.engine_ancestor(iso.cfg, FakeWorld(iso.cfg)) == iso.name("zz-first")
    assert asked == list(listing.items()) and reads == ["listing"]  # every candidate, one read


@pytest.mark.parametrize("extra", [["--from", "someone"], ["--on-wake"], ["--_no-attribution"]])
def test_eid_09_worker_options_do_not_silently_lose_semantics(iso, extra):
    r = iso.run("send", "--as-worker-of", iso.name("parent"), *extra, iso.name("target"), "msg")
    assert r.returncode == 1 and "cannot combine" in r.stderr


def test_eid_10_cli_refuses_unsupported_routes_and_parses_terminator(iso):
    assert iso.run("send", "--as-worker-of").returncode == 1
    assert iso.run("send", "--as-worker-of", "", "target", "msg").returncode == 1
    assert "local agent sends" in iso.run("send-human", "--as-worker-of", "p", "msg").stderr
    iso.set_hosts("peer")
    r = iso.run("send", "--as-worker-of", "p", "peer:target", "msg")
    assert r.returncode == 1 and "local-only" in r.stderr
    opts, rest = cli._parse_send_flags(["--", "target", "--as-worker-of", "literal"], dm_only=False)
    assert rest == ["target", "--as-worker-of", "literal"] and opts.worker_of == ""


# ── a kept engine carries the TMUX_PANE of a server that died (ptyholder sweep, item 3) ──────
@pytest.fixture
def moved(iso, monkeypatch):
    """This process is the engine `me`, started in pane %5 and now hosted in pane %9."""
    name = iso.name("me")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111", pty=True)
    iso.write_mapping(iso.name("plain"), uuid="21111111-1111-4111-8111-111111111111")
    ident = mapping.session_ident(mapping.load(iso.cfg, name), name)
    Path(iso.cfg.pty_dir).mkdir(parents=True, exist_ok=True)
    me = os.getpid()
    rec = {"engine_pid": me, "engine_start": _proc_start(me), "pane_id": "%9", "state": "attached"}

    def put(**kw):
        Path(ptyhost.record_path(iso.cfg, ident)).write_text(json.dumps({**rec, **kw}))

    put()
    iso.env["TMUX_PANE"] = "%5"
    monkeypatch.setattr(workerid, "_started_in", lambda pid: "%5" if pid == me else "")
    return name, put


def test_eid_10_the_pane_an_engine_left_is_stale_and_no_other(iso, moved, monkeypatch):
    _name, put = moved
    stale = workerid.env_pane_is_stale
    assert stale(iso.cfg)
    put(pane_id="%5")
    assert not stale(iso.cfg)  # it still sits there
    put(pane_id="%5", state="orphaned")
    assert stale(iso.cfg)  # that server is dead, whoever has %5 now
    put(engine_start="1")
    assert not stale(iso.cfg)  # a recycled pid is not the engine
    put()
    iso.env["TMUX_PANE"] = "%4"
    assert not stale(iso.cfg)  # not what the engine was given: a forgery stays visible
    iso.env["TMUX_PANE"] = ""
    assert not stale(iso.cfg)
    iso.env["TMUX_PANE"] = "%5"
    monkeypatch.setattr(ptyhost, "read_record", lambda *a: (_ for _ in ()).throw(OSError("io")))
    assert not stale(iso.cfg)


def test_eid_11_started_in_reads_the_kernels_copy_of_the_environment(tmp_path):
    import subprocess

    p = subprocess.Popen(["sleep", "60"], env={"PATH": os.environ["PATH"], "TMUX_PANE": "%31"})
    try:
        wait_for(lambda: workerid._started_in(p.pid) == "%31", desc="exec done")
    finally:
        p.kill()
        p.wait()
    assert workerid._started_in(p.pid) == ""


@pytest.mark.parametrize("attested", [True, False])
def test_eid_12_a_kept_engine_is_never_taken_for_the_agent_in_its_old_pane(
    iso, moved, monkeypatch, attested
):
    name, _put = moved
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda w: ("", lifecycle.SELF_BARE))
    monkeypatch.setattr(lifecycle, "env_pane_name", lambda cfg, w: "somebody-else")
    monkeypatch.setattr(workerid, "engine_ancestor", lambda cfg, w: name if attested else "")
    monkeypatch.setattr(lifecycle, "self_origin", lambda cfg: "")
    want = (name, lifecycle.SELF_RESOLVED) if attested else ("", lifecycle.SELF_UNKNOWN)
    assert lifecycle.self_session_id(iso.cfg, FakeWorld(iso.cfg)) == want  # and never "bare"


def test_eid_13_a_pane_the_engine_was_never_in_is_still_refused(iso, moved, monkeypatch):
    name, _put = moved
    iso.env["TMUX_PANE"] = "%4"
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda w: ("", lifecycle.SELF_BARE))
    monkeypatch.setattr(lifecycle, "env_pane_name", lambda cfg, w: "somebody-else")
    monkeypatch.setattr(workerid, "engine_ancestor", lambda cfg, w: name)
    with pytest.raises(CctError, match="refusing an identity"):
        lifecycle.self_session_id(iso.cfg, FakeWorld(iso.cfg))


def test_eid_14_a_pane_that_answers_itself_never_makes_the_variable_stale(iso, moved, monkeypatch):
    """The stale rule is for an engine the tree finds in NO pane; the owner rules see no env."""
    name, _put = moved
    world = FakeWorld(iso.cfg)
    monkeypatch.setattr(lifecycle, "env_pane_name", lambda cfg, w: "somebody-else")
    monkeypatch.setattr(workerid, "engine_ancestor", lambda cfg, w: name)
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda w: ("", lifecycle.SELF_BARE))
    assert workerid.env_pane_is_stale(iso.cfg)
    assert lifecycle.self_session_id(iso.cfg, world) == (name, lifecycle.SELF_RESOLVED)
    assert provenance.proven_name(iso.cfg, world) == name  # it owns its records, nobody else's
    with pytest.raises(CctError, match=f"runs in '{name}'"):
        provenance.refuse_foreign(iso.cfg, world, "somebody-else", "inbox post")
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda w: (name, lifecycle.SELF_RESOLVED))
    with pytest.raises(CctError, match="refusing an identity"):
        lifecycle.self_session_id(iso.cfg, world)


def test_an_engine_record_outside_the_store_is_not_read(iso, monkeypatch, tmp_path):
    """CCT_PTY_DIR is the caller's: a planted record and a planted socket would prove any name."""
    name = iso.name("victim")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111", pty=True)
    monkeypatch.setattr(workerid, "_attests", lambda *a: True)  # the planted pair answers
    Path(iso.cfg.pty_dir).mkdir(parents=True, exist_ok=True)
    assert workerid.engine_ancestor(iso.cfg, FakeWorld(iso.cfg)) == name
    planted = Config.from_env({**iso.env, "CCT_PTY_DIR": str(tmp_path)})
    assert workerid.engine_ancestor(planted, FakeWorld(planted)) == ""


@pytest.mark.parametrize("unread", [{7}, {8}])
def test_eid_start_time_that_cannot_be_read_fails_closed_with_a_reason(monkeypatch, capsys, unread):
    """pid 7 is the engine, pid 8 the only pane process."""
    asked = []
    monkeypatch.setattr(mapping, "session_ident", lambda m, n: "i")
    monkeypatch.setattr(ptyhost, "read_record", lambda c, i: {"engine_pid": 7, "engine_start": "s"})
    monkeypatch.setattr(workerid, "_proc_start", lambda p: "" if p in unread else "s")
    monkeypatch.setattr(workerid, "_pane_pids", lambda w, n: {8})
    monkeypatch.setattr(ptyhost, "request", lambda *a, **k: asked.append(a))
    assert workerid._attests(None, None, "a", {"pty": True}, {7}) is False
    assert asked == []
    assert f"cannot read the start time of pid {min(unread)}" in capsys.readouterr().err
