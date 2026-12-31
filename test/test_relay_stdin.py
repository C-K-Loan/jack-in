"""RELAY-STDIN: a message too big for an ssh command line crosses the relay over stdin.

One argv element tops out at ~128 KB (`ssh` itself fails with "Argument list too long" at 140 000
characters), so a body over STDIN_BODY_BYTES streams over the ssh STDIN into a 0600 temp file on
the far side, `cct send --file` reads it, and the file is removed. The loopback "ssh" below runs the
hop's command string through `sh -c` exactly as a remote login shell would (one side of the path
only: it is one host, see sandbox-crosshost caveat).
"""

import json
import os
from pathlib import Path

import pytest
from test_snd import arrivals, send, spawn_ready

from cct import errors, netoutbox, remote

CCT_BIN = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "cct"))


def _shell_link(iso):
    """A loopback ssh: the command string goes to `sh -c` (stdin passed through), logged."""
    d = Path(iso.state_dir, "relay-bin")
    d.mkdir(exist_ok=True)
    (d / "cct").write_text(f'#!/bin/sh\nexec {CCT_BIN} "$@"\n')
    (d / "cct").chmod(0o755)
    log = Path(iso.state_dir, "relay-cmds.jsonl")
    tmp = Path(iso.state_dir, "relay-tmp")
    tmp.mkdir(exist_ok=True)
    script = Path(iso.state_dir, "shell-ssh")
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        f"with open({str(log)!r}, 'a') as f: f.write(json.dumps(sys.argv[-1]) + '\\n')\n"
        f"env = {{**os.environ, 'TMPDIR': {str(tmp)!r}}}\n"
        f"env['PATH'] = {str(d)!r} + ':' + env['PATH']\n"
        "os.execve('/bin/sh', ['sh', '-c', sys.argv[-1]], env)\n"
    )
    script.chmod(0o755)
    return {"CCT_SSH": str(script)}, log, tmp


def _body(n):
    return ("line é ünï 0123456789 " * 12000)[: n - 4] + " END"


@pytest.mark.integration
@pytest.mark.parametrize("size", [70000])
def test_rst_01_a_long_body_crosses_the_relay_over_stdin_whole_and_once(iso, size):
    name, uuid = spawn_ready(iso, f"rst{size}", DUMMY_PASTE_COLLAPSE="1")
    env, log, tmp = _shell_link(iso)
    env["CCT_SEND_VERIFY_TIMEOUT"] = "30"
    body = _body(size)
    path = Path(iso.cct_dir, f"rst{size}.txt")
    path.write_text(body, encoding="utf-8")
    r = send(iso, "--file", str(path), f"peer:{name}", env=env, timeout=150)
    assert r.returncode in (0, errors.EXIT_UNCONFIRMED), r.stderr[-400:]
    got = arrivals(iso, uuid, " END")
    assert len(got) == 1 and got[0]["text"].endswith(body)  # byte-exact, once
    cmds = [json.loads(line) for line in log.read_text().splitlines()]
    assert max(len(c) for c in cmds) < 5000  # the body was NEVER on a command line
    assert list(tmp.iterdir()) == []  # the far-side temp file is gone
    assert netoutbox.pending(iso.cfg, "peer") == []


@pytest.mark.integration
def test_rst_02_a_short_body_still_rides_the_command_line(iso):
    name, uuid = spawn_ready(iso, "rstshort")
    env, log, _tmp = _shell_link(iso)
    r = send(iso, f"peer:{name}", "short relayed text", env=env)
    assert r.returncode == 0, r.stderr[-400:]
    assert len(arrivals(iso, uuid, "short relayed text")) == 1
    assert any("short relayed text" in json.loads(line) for line in log.read_text().splitlines())
    assert not any("cat >" in json.loads(line) for line in log.read_text().splitlines())


def test_rst_03_a_big_row_never_joins_a_batch_script(iso):
    big = {
        "id": "a1b2c3d4e5f607180000000000000000",
        "name": "x",
        "msg": "y" * (remote.STDIN_BODY_BYTES + 1),
    }
    small = {"id": "b1b2c3d4e5f607180000000000000000", "name": "x", "msg": "hi"}
    assert netoutbox.valid_id(big["id"]) and remote._big(big) and not remote._big(small)
    assert remote._batch_script(iso.cfg, [small, big], "1.1.0", "n") is None
    assert remote._batch_script(iso.cfg, [small], "1.1.0", "n") is not None


def test_rst_04_the_stdin_line_reads_the_body_then_sends_by_file_and_cleans_up(iso):
    row = {
        "id": "c1b2c3d4e5f607180000000000000000",
        "name": "tgt",
        "msg": "z" * (remote.STDIN_BODY_BYTES + 1),
        "fast": True,
    }
    line = remote._send_cmd_stdin(iso.cfg, row, "1.1.0")
    assert 'cat > "$f"' in line and "trap 'rm -f \"$f\"' EXIT" in line
    assert '--file "$f" tgt' in line and "zzzz" not in line
    assert "CCT_SEND_FAST=1" in line  # the fast-mode env prefix survives
    parked = remote._send_cmd_stdin(iso.cfg, {**row, "on_wake": True}, "1.1.0")
    assert "on-wake-send" in parked and "--on-wake" in parked and 'cat > "$f"' in parked


def test_rst_05_an_old_peer_is_refused_clearly_not_sent_a_flag_it_cannot_read(iso):
    row = {
        "id": "d1b2c3d4e5f607180000000000000000",
        "name": "tgt",
        "msg": "z" * (remote.STDIN_BODY_BYTES + 1),
    }
    with pytest.raises(errors.CctError) as e:
        remote._send_cmd_stdin(iso.cfg, row, "0.9.0")
    assert "too old" in str(e.value)


@pytest.mark.integration
@pytest.mark.parametrize("size", [150000, 200000, 600000])
def test_rst_06_huge_bodies_cross_the_relay_byte_exact_via_a_recording_cct(iso, size):
    """The dummy engine repaints per character (O(n^2)), so it cannot take 150 KB+ in test time:
    the far side here is a recording `cct send` that keeps the file it was handed, which proves the
    transport (stdin -> temp file -> `--file`) byte for byte, at sizes no command line carries."""
    env, log, tmp = _shell_link(iso)
    cap = Path(iso.state_dir, "relay-captured")
    stub = Path(iso.state_dir, "relay-bin", "cct")
    stub.write_text(
        "#!/bin/sh\n"
        f'[ "$1" = send ] || exec {CCT_BIN} "$@"\n'
        'while [ $# -gt 0 ]; do [ "$1" = --file ] && f=$2; shift; done\n'
        f'cp "$f" {cap}; exit 0\n'
    )
    body = _body(size)
    path = Path(iso.state_dir, f"rst6-{size}.txt")
    path.write_text(body, encoding="utf-8")
    r = send(iso, "--file", str(path), "peer:whoever", env=env, timeout=150)
    assert r.returncode == 0, r.stderr[-400:]
    assert cap.read_text(encoding="utf-8") == body  # byte-exact
    cmds = [json.loads(line) for line in log.read_text().splitlines()]
    assert max(len(c) for c in cmds) < 5000
    assert list(tmp.iterdir()) == []
