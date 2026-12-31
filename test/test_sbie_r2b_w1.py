"""Round 2, W1: driver IN/OUT count, the real rpc.cmd, boxproxy<->rpc framing, the boxd logon task.

Constants come from BOXD_RC12_LIVE_TEST_2026-12-17.md (Bug W1-A2 probe: count_in 0 -> 0 pids,
512 -> 4 pids [34596, 11788, 26384, 26260], 1 -> 1 pid). Nothing here runs on Windows."""

from __future__ import annotations

import json
import re
from pathlib import Path
from xml.dom import minidom

import pytest
from test_boxproxy import VALID, _post, env, only_loopback  # noqa: F401  (fixtures)

from plugins.sbie import boxproxy, sbiepipe, sbieschema, sbiewin
from plugins.sbie.sbiebox import Boxd

SBIE = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
LIVE_BOX_PIDS = [34596, 11788, 26384, 26260]  # the live probe's box 'Cell_01' (boxed notepad 11788)
NOTEPAD = 11788


class CapacityDll:
    """The real driver: `*count` is the buffer CAPACITY on input, the number written on output."""

    def __init__(self):
        self.capacity_in = []

    def SbieApi_EnumBoxes(self, idx, buf):  # noqa: N802
        if idx >= 0:
            return -1
        buf.value = "Cell_01"
        return 0

    def SbieApi_EnumProcessEx(self, box, all_sessions, which_session, pids, count):  # noqa: N802
        cap = count._obj.value
        self.capacity_in.append(cap)
        got = LIVE_BOX_PIDS[: min(cap, len(LIVE_BOX_PIDS))] if box == "Cell_01" else []
        for i, p in enumerate(got):
            pids[i] = p
        count._obj.value = len(got)
        return 0

    def SbieApi_QueryProcess(self, pid, box, image, sid, session):  # noqa: N802
        box.value, image.value = "Cell_01", "notepad.exe" if pid.value == NOTEPAD else "x.exe"
        return 0


def _api(dll, runs=None):
    a = sbiewin.WinSbieApi(
        dll,
        start="Start.exe",
        run=lambda cmd, **kw: (runs if runs is not None else []).append(cmd),
        sleep=lambda s: None,
    )
    a._ppids = dict  # Toolhelp32 is Windows-only
    a._start = lambda pid: 0
    return a


def test_enum_process_starts_the_in_out_count_at_the_buffer_capacity():
    """RC12 W1-A2: count 0 -> the driver wrote nothing, so `procs` and `kill` said []."""
    dll = CapacityDll()
    assert _api(dll)._pids("Cell_01") == LIVE_BOX_PIDS
    assert dll.capacity_in == [sbiewin.MAX_PIDS] == [512]
    assert _api(dll)._pids("Cell_02") == []  # an empty box stays an honest empty list


def test_procs_and_whole_box_kill_list_the_real_pids_not_empty():
    dll = CapacityDll()
    state = {"alive": True}
    a = _api(dll)
    real = dll.SbieApi_EnumProcessEx

    def enum(box, s, w, pids, count):
        if not state["alive"]:
            count._obj.value = 0
            return 0
        return real(box, s, w, pids, count)

    dll.SbieApi_EnumProcessEx = enum
    a.run = lambda cmd, **kw: state.update(alive=False)

    class Unlocked:
        def locked(self, box):
            return False

    boxd = Boxd(a, Unlocked(), [], lambda r: None)
    procs = json.loads(boxd.handle('{"verb": "procs", "box": "Cell_01"}'))
    assert procs["ok"] and [p["pid"] for p in procs["procs"]] == LIVE_BOX_PIDS
    kill = json.loads(boxd.handle('{"verb": "kill", "box": "Cell_01"}'))
    assert kill["ok"] and sorted(kill["killed"]) == sorted(LIVE_BOX_PIDS)


# --- rpc.cmd: the real ForceCommand target -----------------------------------------------
def _cmd_bytes():
    return (SBIE / "rpc.cmd").read_bytes()


def test_rpc_cmd_is_crlf_ascii_and_hands_stdin_untouched_to_rpc_ps1():
    raw = _cmd_bytes()
    assert raw.isascii() and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    code = [ln for ln in raw.decode().split("\r\n") if ln and not ln.lower().startswith("rem")]
    assert code[0] == "@echo off"  # no other line may print before rpc.ps1's ONE reply line
    assert code[1] == (
        r'"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive'
        r" -ExecutionPolicy Bypass"
        r' -File "@DATA@\boxd\rpc.ps1"'
    )
    assert code[2] == "exit /b %ERRORLEVEL%" and len(code) == 3  # exit codes are rpc.ps1's


def test_rpc_cmd_never_reads_or_expands_the_request():
    text = "\n".join(
        ln for ln in _cmd_bytes().decode().lower().split("\r\n") if not ln.startswith("rem")
    )
    for bad in (
        "%1",
        "%*",
        "%~",
        "set /p",
        "ssh_original_command",
        "for /f",
        "call ",
        "start ",
        "!",
    ):
        assert bad not in text, bad
    assert text.count("%") == 2  # only %ERRORLEVEL%


def test_sshd_and_authorized_keys_both_point_at_rpc_cmd():
    conf = (SBIE / "sshd_boxrpc.conf").read_text()
    assert re.search(r"^\s+ForceCommand @DATA@\\boxd\\rpc\.cmd\s*$", conf, re.MULTILINE)
    keys = (SBIE / "authorized_keys.example").read_text()
    assert r'command="@DATA@\boxd\rpc.cmd"' in keys and "rpc.ps1" not in keys


def _rpc_ps1():
    return (SBIE / "rpc.ps1").read_text()


def test_rpc_ps1_bounds_the_line_before_keeping_it_and_reads_only_the_first():
    text = _rpc_ps1()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "ReadLine()" in code.split("$w.WriteLine")[1]  # only boxd's reply is read as a line
    assert "[Console]::In.ReadLine()" not in code  # an unbounded buffer for the request
    assert "$in.Read()" in code and "$sb.Length -gt $MaxLine" in code
    assert int(re.search(r"\$MaxLine = (\d+)", text).group(1)) == sbiepipe.MAX_LINE == 4096


# --- framing: cct-boxproxy (cct host) <-> rpc.cmd/rpc.ps1 (box host) <-> boxd's pipe --------------
def _rpc_verbs():
    return re.findall(r"'(\w+)'", re.search(r"\$Verbs = (.*)", _rpc_ps1()).group(1))


def test_proxy_sends_one_json_object_line_that_rpc_accepts(env):  # noqa: F811
    """Every request the proxy FORWARDS is one LF-terminated JSON line rpc.ps1 accepts.

    Whether a verb reaches rpc at all is the proxy's own business (slots, marks, step limits, a
    refused reply): a request answered locally sends no line, so it is not in the framing contract.
    """
    verbs = set(_rpc_verbs())
    reached = set()
    for req in VALID:
        before = len(env.fake.calls())  # one server each: a session is one box
        _post(env.start(), req)
        sent = env.fake.calls()[before:]
        assert len(sent) <= 1, req  # never two ssh calls for one request
        for call in sent:
            line = call["stdin"]
            assert line.endswith("\n") and line.count("\n") == 1  # exactly ONE LF-terminated line
            body = line[:-1]
            assert 0 < len(body) <= sbiepipe.MAX_LINE  # rpc.ps1: "bad line" above 4096
            obj = json.loads(body)
            assert obj.pop("v") == 1 and obj["verb"] in verbs and obj == req | {"verb": req["verb"]}
            reached.add(obj["verb"])
    assert {"status", "procs", "kill", "launch"} <= reached  # the framing really was exercised
    assert verbs == set(boxproxy.VERBS)


def test_the_largest_valid_request_still_fits_one_rpc_line():
    longest = {
        "verb": "act",
        "box": "Cell_08",
        "element": "e:" + "1" * 60,
        "action": "set_text",
        "value": "word " * 51,
    }
    for req in (longest, {"verb": "launch", "box": "Cell_08", "relpath": "a" * 256 + ".exe"}):
        got, why = sbieschema.check_request(json.dumps(req))
        assert why == "", (why, req)
        assert len(json.dumps({"v": 1, **got}).encode()) <= sbiepipe.MAX_LINE


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_proxy_takes_the_first_reply_line_whatever_rpc_ps1_ends_it_with(env, eol):  # noqa: F811
    """rpc.ps1 prints with Console.WriteLine: CRLF on Windows. Only line one counts."""
    env.fake.set(reply='{"ok": true, "procs": []}' + eol + "ignored trailing line" + eol)
    status, body = _post(env.start(), {"verb": "procs", "box": "Cell_01"})
    assert status == 200 and body["ok"] is True and body["procs"] == []


def test_proxy_refuses_an_rpc_failure_line_and_its_exit_code(env):  # noqa: F811
    """rpc.cmd exits 1 with `{"ok": false, "error": "rpc_failed", ...}`: a refusal, never a pass."""
    env.fake.set(
        rc=1, reply='{"ok": false, "error": "rpc_failed", "detail": "pipe: TimeoutException"}\n'
    )
    status, body = _post(env.start(), {"verb": "status"})
    assert status == 502 and body["error"] == "rpc_failed"


# --- the persistent boxd task -------------------------------------------------------------------
def test_boxd_logon_task_is_ascii_and_declares_utf16_for_the_task_service():
    raw = (SBIE / "Boxd.task.xml").read_bytes()
    text = raw.decode("ascii")  # read with -Encoding UTF8, handed over as a UTF-16 string
    assert "\r" not in text
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')  # RC12 0.8: UTF-8 fails
    dom = minidom.parseString(text.split("?>", 1)[1].encode())  # noqa: S318
    one = lambda tag: dom.getElementsByTagName(tag)[0]  # noqa: E731
    assert one("LogonTrigger").getElementsByTagName("UserId")[0].firstChild.data == "<USER_SID>"
    pr = one("Principal")
    assert (
        pr.getElementsByTagName("RunLevel")[0].firstChild.data == "LeastPrivilege"
    )  # not elevated
    assert pr.getElementsByTagName("LogonType")[0].firstChild.data == "InteractiveToken"
    ex = one("Exec")
    args = ex.getElementsByTagName("Arguments")[0].firstChild.data
    assert args == "-m plugins.sbie.sbiemain --allow-sid <BOXRPC_SID> --allow-sid <USER_SID>"
    assert "probe-without-gate" not in args  # the real idle gate
    assert ex.getElementsByTagName("WorkingDirectory")[0].firstChild.data == "<SRC_DIR>"
    assert one("ExecutionTimeLimit").firstChild.data == "PT0S"
    assert one("MultipleInstancesPolicy").firstChild.data == "IgnoreNew"
    placeholders = set(re.findall(r"&lt;([A-Z_]+)&gt;", text.split("-->", 1)[1]))
    assert placeholders == {"USER_SID", "BOXRPC_SID", "PYTHONW_EXE", "SRC_DIR"}
    assert "Get-Content -Raw -Encoding UTF8" in text and "-Encoding Unicode" not in text
