"""REMOTE-FAST: ssh connection reuse, the cached version probe, one overall send deadline.

Measured host-a -> host-b, 2026-11-13: a hop paid a full ssh handshake because every call forced
ControlMaster=no/ControlPath=none (`ssh true` 0.23-0.31 s vs 0.03 s reused; the `cct peek` hop
445 ms -> 178 ms), and `send` paid it twice for the version probe. The multiplexing is safe
because a client NEVER becomes the master (the RMT-07 hang): a detached master is spawned after
a hop and clients only reuse a live socket.
"""

import dataclasses
import os
import socket
import subprocess
import time

import pytest

from cct import remote, sshlink
from cct.errors import CctError


def _cfg(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, **env})


def _fake_ssh(tmp_path, rc=0, out=""):
    log = tmp_path / "ssh.log"
    exe = tmp_path / "fakessh"
    exe.write_text(
        f"#!/bin/sh\necho \"$@\" >> {log}\n[ -n '{out}' ] && printf '%s' '{out}'\nexit {rc}\n"
    )
    exe.chmod(0o755)
    return str(exe), log


def _wait(path, n=1):
    end = time.time() + 5
    while True:
        lines = path.read_text().splitlines() if path.exists() else []
        if len(lines) >= n or time.time() > end:
            return lines
        time.sleep(0.02)


def test_rf_00_wait_polls_until_the_line_lands(tmp_path):
    """`_wait` must sleep-and-retry (the sleep line was timing-covered): the file appears late."""
    import threading

    log = tmp_path / "late.log"
    threading.Timer(0.2, lambda: log.write_text("one\n")).start()
    assert _wait(log) == ["one"]


def _listen(sock):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock)
    srv.listen(1)
    return srv


def test_rf_01_mux_knob_defaults(iso):
    assert remote._mux_enabled(iso.cfg) is False  # test harness: off, argv stays RMT-04 frozen
    assert remote._mux_enabled(_cfg(iso, CCT_SSH_MUX="on")) is True
    assert remote._mux_enabled(_cfg(iso, CCT_SSH_MUX="off")) is False
    prod = dataclasses.replace(iso.cfg, test_mode=False)
    assert remote._mux_enabled(prod) is True  # production default
    assert remote._mux_enabled(dataclasses.replace(prod, env={"CCT_SSH_MUX": "off"})) is False


def test_rf_02_socket_path_is_short_private_and_per_host(iso, tmp_path):
    cfg = dataclasses.replace(iso.cfg, cct_dir=str(tmp_path / "d"))
    a, b = remote._mux_path(cfg, "host-b"), remote._mux_path(cfg, "mac")
    assert a != b and a.startswith(str(tmp_path / "d" / "ssh")) and len(a) < remote._MUX_PATH_MAX
    assert os.stat(os.path.dirname(a)).st_mode & 0o777 == 0o700
    deep = dataclasses.replace(iso.cfg, cct_dir=str(tmp_path / ("x" * 120)))
    long_path = remote._mux_path(deep, "host-b")  # too deep for sun_path: private /tmp dir instead
    assert long_path.startswith(f"/tmp/cct-ssh-{os.getuid()}/") and len(long_path) < 108


def test_rf_03_live_stale_and_absent_sockets(tmp_path):
    sock = str(tmp_path / "s")
    assert sshlink.live(sock) is False  # absent
    srv = _listen(sock)
    assert sshlink.live(sock) is True
    srv.close()  # the file stays, nothing listens: a stale master socket
    assert os.path.exists(sock) and sshlink.live(sock) is False
    assert not os.path.exists(sock)  # removed, so ssh never prints its "Control socket" noise


def test_rf_04_argv_reuses_only_a_live_master(iso, tmp_path):
    cfg = dataclasses.replace(_cfg(iso, CCT_SSH_MUX="on"), cct_dir=str(tmp_path / "c"))
    assert "ControlPath=none" in remote.ssh_argv(cfg, "host-b", ["peek", "a"])  # no master yet
    sock = remote._mux_path(cfg, "host-b")
    srv = _listen(sock)
    argv = remote.ssh_argv(cfg, "host-b", ["peek", "a"])
    assert f"ControlPath={sock}" in argv and "ControlMaster=no" in argv  # reuse, never create
    srv.close()
    assert "ControlPath=none" in remote.ssh_argv(cfg, "host-b", ["peek", "a"])
    assert "ControlPath=none" in remote.ssh_argv(iso.cfg, "host-b", ["peek", "a"])  # knob off


def test_rf_05_master_is_spawned_detached_once(iso, tmp_path):
    exe, log = _fake_ssh(tmp_path)
    cfg = dataclasses.replace(_cfg(iso, CCT_SSH_MUX="on", CCT_SSH=exe), cct_dir=str(tmp_path / "c"))
    remote.ensure_master(cfg, "host-b")
    (line,) = _wait(log)
    assert (
        "-fN" not in line.split() and "ControlMaster=yes" in line and "ControlPersist=10m" in line
    )
    assert f"ControlPath={remote._mux_path(cfg, 'host-b')}" in line and line.endswith("host-b true")
    srv = _listen(remote._mux_path(cfg, "host-b"))
    remote.ensure_master(cfg, "host-b")  # live master: nothing more to start
    time.sleep(0.2)
    assert len(log.read_text().splitlines()) == 1
    srv.close()
    remote.ensure_master(_cfg(iso, CCT_SSH=exe), "host-b")  # knob off: never
    remote.ensure_master(cfg, "-oProxyCommand=x")  # a dash host never reaches ssh
    remote.ensure_master(cfg, "bad host")
    time.sleep(0.2)
    assert len(log.read_text().splitlines()) == 1
    remote.ensure_master(
        dataclasses.replace(cfg, env={**cfg.env, "CCT_SSH": "/nonexistent/ssh"}), "other"
    )  # an unspawnable ssh is silent


def test_rf_06_run_starts_a_master_after_success_not_after_ssh_failure(iso, tmp_path):
    exe, log = _fake_ssh(tmp_path)
    cfg = dataclasses.replace(_cfg(iso, CCT_SSH_MUX="on", CCT_SSH=exe), cct_dir=str(tmp_path / "c"))
    assert remote.run(cfg, "host-b", ["peek", "a"]).returncode == 0
    lines = _wait(log, 2)
    assert any("ControlPersist=10m" in ln for ln in lines) and any("peek" in ln for ln in lines)
    bad_exe, bad_log = _fake_ssh(tmp_path / "..", rc=255)
    bad = dataclasses.replace(cfg, env={**cfg.env, "CCT_SSH": bad_exe})
    assert remote.run(bad, "x", ["peek", "a"]).returncode == 255
    time.sleep(0.2)
    assert not any("ControlPersist=10m" in ln for ln in bad_log.read_text().splitlines())


def test_rf_07_attach_starts_a_master_before_exec(iso, monkeypatch, tmp_path):
    exe, log = _fake_ssh(tmp_path)
    cfg = dataclasses.replace(_cfg(iso, CCT_SSH_MUX="on", CCT_SSH=exe), cct_dir=str(tmp_path / "c"))
    seen = []
    monkeypatch.setattr(remote, "_ssh_child", lambda a: seen.append(a) or 0)
    remote.attach(cfg, "host-b", "agent")
    assert seen and "-t" in seen[0]
    assert any("ControlPersist=10m" in ln for ln in _wait(log))


# ── cached version probe ────────────────────────────────────────────────────
def _count_probe(monkeypatch, contract="v1", ours=True):
    calls = []

    def fake(cfg, host):
        calls.append(host)
        return (contract, "9.9.9", ours)

    monkeypatch.setattr(remote, "_probe_hop", fake)
    return calls


def test_rf_08_probe_is_cached_when_positive(iso, monkeypatch):
    cfg = _cfg(iso, CCT_REMOTE_PROBE_TTL="60")
    calls = _count_probe(monkeypatch)
    first = remote._probe(cfg, "host-b")
    assert remote._probe(cfg, "host-b") == first and calls == ["host-b"]  # second one: no hop
    remote._probe(cfg, "mac")
    assert calls == ["host-b", "mac"]  # per host
    stale = _cfg(iso, CCT_REMOTE_PROBE_TTL="0.01")
    time.sleep(0.05)
    remote._probe(stale, "host-b")
    assert calls == ["host-b", "mac", "host-b"]  # expired -> probed again


def test_rf_09_probe_cache_off_negative_and_corrupt(iso, monkeypatch):
    calls = _count_probe(monkeypatch)
    remote._probe(iso.cfg, "host-b")
    remote._probe(iso.cfg, "host-b")
    assert calls == ["host-b", "host-b"]  # test-mode default: always probe
    assert remote._probe_ttl(_cfg(iso, CCT_REMOTE_PROBE_TTL="junk")) == 0.0
    assert remote._probe_ttl(dataclasses.replace(iso.cfg, test_mode=False)) == remote._PROBE_TTL
    cfg = _cfg(iso, CCT_REMOTE_PROBE_TTL="60")
    nope = _count_probe(monkeypatch, ours=False)
    remote._probe(cfg, "imposter")
    remote._probe(cfg, "imposter")
    assert nope == ["imposter", "imposter"]  # a non-cct answer is never cached
    path = remote._probe_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("{not json")
    ok = _count_probe(monkeypatch)
    remote._probe(cfg, "host-b")
    remote._probe(cfg, "host-b")
    assert ok == ["host-b"]  # a corrupt cache is an empty one, then repaired


def test_rf_10_cached_contract_mismatch_still_refuses(iso, monkeypatch):
    cfg = _cfg(iso, CCT_REMOTE_PROBE_TTL="60")
    _count_probe(monkeypatch, contract="v999")
    with pytest.raises(CctError, match="integration contract"):
        remote.version_handshake(cfg, "host-b")
    with pytest.raises(CctError, match="integration contract"):
        remote.version_handshake(cfg, "host-b")


def test_rf_11_unwritable_probe_cache_is_not_an_error(iso, monkeypatch):
    cfg = _cfg(iso, CCT_REMOTE_PROBE_TTL="60")
    _count_probe(monkeypatch)
    monkeypatch.setattr(
        remote, "write_json_atomic", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    assert remote._probe(cfg, "host-b")[2] is True


# ── one overall send deadline (#20) ─────────────────────────────────────────
def test_rf_12_send_budget_is_shared_with_the_handshake(iso, monkeypatch):
    cfg = dataclasses.replace(iso.cfg, remote_deadline=30.0)
    seen = {}

    def slow_handshake(c, h, **kw):
        time.sleep(0.2)
        return "9.9.9"

    def fake_run(c, h, args, *, env=None, deadline=None):
        seen["deadline"] = deadline
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(remote, "version_handshake", slow_handshake)
    monkeypatch.setattr(remote, "run", fake_run)
    assert remote.send(cfg, "host-b", "a", "hi") == 0
    assert 1.0 <= seen["deadline"] <= 29.85  # the 0.2 s the probe spent is no longer available
    unbounded = dataclasses.replace(cfg, remote_deadline=0.0)
    remote.send(unbounded, "host-b", "a", "hi")
    assert seen["deadline"] == 0.0  # 0 stays "unbounded"
    spent = dataclasses.replace(cfg, remote_deadline=0.05)
    remote.send(spent, "host-b", "a", "hi")
    assert seen["deadline"] == 1.0  # never a zero/negative budget for the second hop


def test_rf_13_unusable_socket_dir_means_no_multiplexing(iso, tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "_MUX_PATH_MAX", 10_000)  # never the /tmp fallback here
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cfg = dataclasses.replace(_cfg(iso, CCT_SSH_MUX="on"), cct_dir=str(blocker))
    assert remote._mux_path(cfg, "host-b") == ""  # cannot create <file>/ssh
    assert remote._control_path(cfg, "host-b") == "none"
    remote.ensure_master(cfg, "host-b")  # silently nothing


def test_rf_01b_mux_knob_takes_the_usual_spellings_and_warns_once_on_junk(iso, capsys):
    prod = dataclasses.replace(iso.cfg, test_mode=False)

    def on(v):
        return remote._mux_enabled(dataclasses.replace(prod, env={"CCT_SSH_MUX": v}))

    assert [on(v) for v in ("1", "true", "YES", " on ")] == [True] * 4
    assert [on(v) for v in ("0", "false", "No", "off")] == [False] * 4
    assert capsys.readouterr().err == ""
    remote._mux_warned.clear()
    assert on("maybe") is True  # unknown: the production default, but never silently
    assert on("maybe") is True
    err = capsys.readouterr().err
    assert err.count("CCT_SSH_MUX='maybe'") == 1  # once
    assert remote._mux_enabled(dataclasses.replace(iso.cfg, env={"CCT_SSH_MUX": "x"})) is False


def test_rf_20_drop_master_waits_for_the_old_master_to_take_its_own_socket(iso, monkeypatch):
    """VERIFY-M30: `-O exit` only asks. Unlinking at once let the late-exiting old master delete
    the NEW master's socket after a re-arm (two masters, one path, one socketless)."""
    import threading

    cfg = _cfg(iso, CCT_SSH_MUX="on")
    sock = remote._mux_path(cfg, "host-b")
    open(sock, "w").close()  # the old master's socket
    threading.Timer(0.3, lambda: os.path.exists(sock) and os.unlink(sock)).start()
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)  # the `-O exit` request
    t0 = time.monotonic()
    remote.drop_master(cfg, "host-b")
    assert time.monotonic() - t0 >= 0.25, "returned before the old master let go of its socket"
    open(sock, "w").close()  # the re-armed master binds the same path right after
    time.sleep(0.4)
    assert os.path.exists(sock), "a late unlink from the old side removed the new socket"
    os.unlink(sock)


def test_rf_21_a_socket_the_old_master_never_removes_is_stale_and_removed_after_the_grace(
    iso, monkeypatch
):
    cfg = _cfg(iso, CCT_SSH_MUX="on")
    sock = remote._mux_path(cfg, "host-b")
    open(sock, "w").close()
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)
    monkeypatch.setattr(remote, "_MUX_DROP_WAIT", 0.1)
    remote.drop_master(cfg, "host-b")
    assert not os.path.exists(sock)
