"""cct/procutil.py: the shared process and file helpers, each arm run directly (WO-E2)."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess

from cct import boxstuck, heartbeat, netoutbox, procutil, ptyholder, runs
from cct.config import Config


def _dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def test_pu_01_proc_start_reads_field_22_after_the_comm(monkeypatch):
    mine = procutil.proc_start(os.getpid())
    assert mine.isdigit()
    assert procutil.proc_start(os.getpid()) == mine  # stable for the life of the process
    assert procutil.proc_start(_dead_pid()) == ""  # gone: no /proc entry
    short = io.BytesIO(b"1 (a b) S 0")  # a stat line cut short: no field 22
    monkeypatch.setattr(procutil, "open", lambda *a, **k: short, raising=False)
    assert procutil.proc_start(1) == ""


def test_pu_02_same_inode_tells_a_replaced_or_unlinked_file(tmp_path):
    p = tmp_path / "q"
    p.write_text("a")
    with open(p, "a") as fh:
        assert procutil.same_inode(fh.fileno(), str(p)) is True
        os.replace(_other(tmp_path), p)  # a compactor replaced the inode
        assert procutil.same_inode(fh.fileno(), str(p)) is False
        os.unlink(p)
        assert procutil.same_inode(fh.fileno(), str(p)) is False  # and now it is gone


def _other(tmp_path):
    q = tmp_path / "other"
    q.write_text("b")
    return q


def test_pu_03_pid_alive_is_kill_zero_with_no_pid_not_alive():
    assert procutil.pid_alive(os.getpid()) is True
    assert procutil.pid_alive(_dead_pid()) is False
    assert procutil.pid_alive(0) is False and procutil.pid_alive(-5) is False
    assert procutil.pid_alive(None) is False  # type: ignore[arg-type]


def test_pu_04_read_json_dict_answers_only_an_object(tmp_path):
    ok, lst, torn = tmp_path / "ok", tmp_path / "lst", tmp_path / "torn"
    ok.write_text('{"a": 1}')
    lst.write_text("[1]")
    torn.write_text("{")
    assert procutil.read_json_dict(str(ok)) == {"a": 1}
    assert procutil.read_json_dict(str(lst)) is None
    assert procutil.read_json_dict(str(torn)) is None
    assert procutil.read_json_dict(str(tmp_path / "missing")) is None


def test_pu_05_write_json_tmp_makes_the_folder_and_replaces_atomically(tmp_path):
    p = str(tmp_path / "d" / "sub" / "r.json")
    procutil.write_json_tmp(p, {"x": 1})
    procutil.write_json_tmp(p, {"x": 2})
    assert procutil.read_json_dict(p) == {"x": 2}
    assert os.listdir(os.path.dirname(p)) == ["r.json"]  # no tmp left behind


def test_pu_06_sha256_file_hashes_the_bytes_or_says_none(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc")
    assert procutil.sha256_file(str(p)) == hashlib.sha256(b"abc").hexdigest()
    assert procutil.sha256_file(str(tmp_path / "nope")) is None


def test_pu_07_the_modules_that_used_to_carry_a_copy_share_the_helpers(tmp_path):
    assert heartbeat._pid_alive is procutil.pid_alive
    assert runs._proc_start is procutil.proc_start
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_DIR": str(tmp_path / ".cct")}
    )
    assert boxstuck._read(cfg, "w1") is None
    boxstuck._write(cfg, "w1", {"n": 1})
    assert boxstuck._read(cfg, "w1") == {"n": 1}


def test_pu_08_a_comm_that_is_not_utf8_still_has_a_start_time(monkeypatch):
    line = b"1 (sl\xffp) S " + b" ".join(str(i).encode() for i in range(4, 30))
    for mod in (procutil, ptyholder):
        monkeypatch.setattr(mod, "open", lambda *a, **k: io.BytesIO(line), raising=False)
        read = mod._proc_start if mod is ptyholder else mod.proc_start
        assert read(1) == "22"
    stopped = line.replace(b" S ", b" T ")
    monkeypatch.setattr(netoutbox, "open", lambda *a, **k: io.BytesIO(stopped), raising=False)
    monkeypatch.setattr(netoutbox, "_stamp_of", lambda lock: "1 22")
    monkeypatch.setattr(netoutbox, "_STOPPED", set())
    assert netoutbox._holder_stopped(0) is True
