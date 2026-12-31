"""The Sandboxie wrapper's pure parts: schema, boxd, busy gate, flag table, etc lint."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from plugins.sbie import sbieflow, sbieinstall, sbienames, sbieschema
from plugins.sbie.sbiebox import AuditLog, Boxd
from plugins.sbie.sbiebusy import InputEvent, busy_reason, real_idle_seconds

ROOT = Path(__file__).resolve().parent.parent
SBIE = ROOT / "plugins" / "sbie" / "etc"


class FakeSbie:
    """procs: pid -> (box, ppid). The driver puts every child of a boxed process in the same box."""

    def __init__(self) -> None:
        self.pool = ["Cell_01", "Cell_02", "Desktop", "Desktop2"]
        self.proc = {
            10: ("Cell_01", 1),
            11: ("Cell_01", 10),
            12: ("Cell_01", 11),
            20: ("Cell_02", 1),
            30: ("Desktop", 1),
        }
        self.wiped: list[str] = []

    def boxes(self):
        return self.pool

    def procs(self, box):
        return [
            {"pid": p, "ppid": pp, "image": "x.exe"}
            for p, (b, pp) in sorted(self.proc.items())
            if b == box
        ]

    def kill_pid(self, box, pid):
        if self.proc.get(pid, (None, 0))[0] != box:
            return False
        del self.proc[pid]
        return True

    def terminate_box(self, box):
        gone = [p for p, (b, _) in self.proc.items() if b == box]
        for p in gone:
            del self.proc[p]
        return gone

    def delete_sandbox(self, box):
        self.wiped.append(box)


class Locks:
    def __init__(self, *boxes):
        self.boxes = set(boxes)

    def locked(self, box):
        return box in self.boxes


class Sig:
    def __init__(self, name, state=False):
        self.name, self.state = name, state

    def busy(self):
        if self.state == "raise":
            raise OSError("no answer")
        return bool(self.state)


def mk(signals=(), locks=("Cell_02",)):
    log: list[dict] = []
    api = FakeSbie()
    return Boxd(api, Locks(*locks), list(signals), log.append), api, log


def call(boxd, **req):
    return json.loads(boxd.handle(json.dumps(req)))


def test_status_procs_and_kill_tree():
    boxd, api, log = mk()
    assert call(boxd, verb="status") == {"ok": True, "version": "0.1", "busy": "", "boxes": 2}
    assert [p["pid"] for p in call(boxd, verb="procs", box="Cell_01")["procs"]] == [10, 11, 12]
    assert call(boxd, verb="kill", box="Cell_01", pid=11) == {"ok": True, "killed": [11]}
    assert call(boxd, verb="kill", box="Cell_01") == {
        "ok": True,
        "killed": [10, 12],
    }  # the whole rest of the tree
    assert api.procs("Cell_01") == []
    assert log[-1] == {"verb": "kill", "box": "Cell_01", "ok": True, "error": "", "reason": ""}


def test_kill_refuses_a_foreign_pid():
    boxd, api, _ = mk()
    for pid in (20, 30, 999):  # other cell box, Desktop, unknown
        assert call(boxd, verb="kill", box="Cell_01", pid=pid)["error"] == "foreign_pid"
    assert 30 in api.proc


@pytest.mark.parametrize(
    "box", ["Desktop", "Desktop2", "Desktop3", "desktop", "C:\\Sandbox\\Desktop3", "Cell_1"]
)
def test_non_cell_boxes_are_invisible(box):
    boxd, api, _ = mk()
    rep = json.loads(boxd.handle(json.dumps({"verb": "procs", "box": box})))
    assert rep["error"] in ("bad_request", "box_refused")
    assert api.proc[30] == ("Desktop", 1)


def test_never_names_are_refused_even_past_the_schema(monkeypatch):
    boxd, _, _ = mk()
    assert boxd._box_refusal("Desktop") == {
        "ok": False,
        "error": "box_refused",
    }  # the dispatcher's own check
    assert boxd._box_refusal("Cell_09") == {"ok": False, "error": "no_such_box"}


def test_play_locked_box_refuses_every_verb():
    boxd, api, _ = mk()
    for req in ({"verb": "procs"}, {"verb": "kill"}, {"verb": "reset"}, {"verb": "ui"}):
        assert call(boxd, box="Cell_02", **req)["error"] == "play_locked"
    assert 20 in api.proc and api.wiped == []


def test_reset_terminates_then_wipes():
    boxd, api, _ = mk()
    assert call(boxd, verb="reset", box="Cell_01") == {"ok": True}
    assert api.procs("Cell_01") == [] and api.wiped == ["Cell_01"]


@pytest.mark.parametrize(
    "verb", ["items", "install", "launch", "ui", "act", "key", "click_xy", "shot", "playnite_add"]
)
def test_windows_only_verbs_are_stubs(verb):
    fields = {
        "items": {},
        "install": {"item": "x", "box": "Cell_01"},
        "launch": {"box": "Cell_01", "relpath": "a.exe"},
        "ui": {"box": "Cell_01"},
        "act": {"box": "Cell_01", "element": "e1", "action": "invoke"},
        "key": {"box": "Cell_01", "hwnd": 1, "combo": "enter"},
        "click_xy": {"box": "Cell_01", "hwnd": 1, "x": 1, "y": 1},
        "shot": {"box": "Cell_01", "hwnd": 1},
        "playnite_add": {"box": "Cell_01", "relpath": "a.exe", "name": "n"},
    }[verb]
    boxd, _, _ = mk()
    assert call(boxd, verb=verb, **fields) == {
        "ok": False,
        "error": "not_implemented",
        "verb": verb,
    }


def test_bad_lines_are_bad_requests_and_audited():
    boxd, _, log = mk()
    assert call(boxd, verb="format_c")["error"] == "bad_request"
    assert json.loads(boxd.handle("not json"))["error"] == "bad_request"
    assert log[-1] == {"verb": "?", "ok": False, "error": "bad_request"}


def test_busy_gate_refuses_all_but_status_kill_and_procs():
    boxd, api, log = mk([Sig("input"), Sig("pad", True)])
    assert call(boxd, verb="reset", box="Cell_01") == {
        "ok": False,
        "error": sbienames.code("user_busy"),
        "reason": "pad",
    }
    assert 10 in api.proc  # the refused reset touched nothing
    assert call(boxd, verb="status")["busy"] == "pad"
    assert any(r.get("reason") == "pad" for r in log)


def test_kill_and_procs_are_never_busy_gated():
    boxd, api, _ = mk([Sig("pad", True)])
    assert call(boxd, verb="procs", box="Cell_01")["ok"] is True  # read-only
    assert call(boxd, verb="kill", box="Cell_01")["ok"] is True  # the safety action
    assert 10 not in api.proc
    assert call(boxd, verb="kill", box="Cell_99")["error"] == "no_such_box"  # the other gates stay


@pytest.mark.parametrize("name", ["input", "pad", "app", "stream", "gpu_hold"])
def test_each_signal_alone_makes_the_gate_busy(name):
    sigs = [Sig(n, n == name) for n in ("input", "pad", "app", "stream", "gpu_hold")]
    assert busy_reason(sigs) == name


def test_idle_and_failing_signals():
    assert busy_reason([Sig("input"), Sig("pad")]) == ""
    assert busy_reason([Sig("pad", "raise")]) == "pad_unknown"  # fail closed


def test_injected_and_vigem_input_is_not_the_users():
    ev = [InputEvent(100.0), InputEvent(900.0, injected=True), InputEvent(950.0, source="vigem")]
    assert real_idle_seconds(ev, 1000.0) == 900.0
    assert real_idle_seconds([], 1000.0) == float("inf")


def test_audit_log_appends_json_lines(tmp_path):
    p = tmp_path / "a.log"
    log = AuditLog(str(p), clock=lambda: 5.0)
    log.write({"verb": "status"})
    log.write({"verb": "kill"})
    assert [json.loads(x) for x in p.read_text().splitlines()] == [
        {"ts": 5.0, "verb": "status"},
        {"ts": 5.0, "verb": "kill"},
    ]


def test_thirteen_verbs_and_error_codes():
    assert len(sbieschema.VERBS) == 13
    assert {"user_busy", "play_locked", "box_refused"} <= set(sbieschema.ERRORS)


@pytest.mark.parametrize(
    ("req", "ok"),
    [
        (
            {
                "verb": "act",
                "box": "Cell_01",
                "element": "e1",
                "action": "set_text",
                "value": "hello",
            },
            True,
        ),
        (
            {"verb": "act", "box": "Cell_01", "element": "e1", "action": "invoke", "value": "x"},
            False,
        ),
        ({"verb": "act", "box": "Cell_01", "element": "e1", "action": "set_text"}, False),
        ({"verb": "launch", "box": "Cell_01", "relpath": "..\\a.exe"}, False),
        ({"verb": "launch", "box": "Cell_01", "relpath": "a/b.exe"}, True),
        ({"verb": "launch", "box": "Cell_01", "relpath": "C:\\a.exe"}, False),
        ({"verb": "launch", "box": "Cell_01", "relpath": "a.bat"}, False),
        ({"verb": "launch", "box": "Cell_01", "relpath": 5}, False),
        ({"verb": "kill", "box": "Cell_01", "pid": True}, False),
        ({"verb": "kill", "box": "Cell_01", "extra": 1}, False),
        ({"verb": "install", "box": "Cell_01"}, False),
        ({"verb": "status"}, True),
    ],
)
def test_schema_cases(req, ok):
    assert (sbieschema.check_request(json.dumps(req))[1] == "") is ok


def test_schema_rejects_non_objects_and_secret_text():
    assert sbieschema.check_request("[1]")[1]
    assert sbieschema.check_request(b"{")[1]
    assert sbieschema.check_request('{"verb": 3}')[1]
    for bad in (
        "",
        "x" * 257,
        "caf\u00e9",
        "sk-abcdefghijkl",
        "A" * 30,
        "aB3$kL9#mQ2!xZ7&pR5^tY1*uW8(vN4)",
    ):
        assert not sbieschema.text_ok(bad)
    assert not sbieschema.text_ok(5)


# --- flag table + type detection: golden tests on byte fixtures ---
FIX = {
    "inno": (b"MZ" + b"\0" * 64 + b"Inno Setup Setup Data (6.2.0)", "s.exe"),
    "nsis": (b"MZ" + b"\0" * 64 + b"Nullsoft Install System v3", "s.exe"),
    "msi": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64, "s.msi"),
    "burn": (b"MZ" + b"\0" * 8 + b".wixburn" + b"\0" * 8, "s.exe"),
    "installshield": (b"MZ" + b"InstallShield Setup Launcher", "s.exe"),
    # RC7 log H: the 7-Zip setup .exe has the 7z signature: an INSTALLER (/S /D=), not an archive
    "sfx7z": (b"MZ" + b"\0" * 8 + b"7z\xbc\xaf\x27\x1c\x00\x04", "7z2606-x64.exe"),
    "archive": (b"MZ" + b"\0" * 8 + b"7z\xbc\xaf\x27\x1c\x00\x04", "s.bin"),
    "manual": (b"MZ" + b"\0" * 64, "s.exe"),
}


@pytest.mark.parametrize("kind", sorted(FIX))
def test_detect_from_bytes(kind):
    data, name = FIX[kind]
    assert sbieinstall.detect(data, name=name) == kind


def test_detect_looks_in_the_overlay_and_not_past_the_head():
    assert sbieinstall.detect(b"MZ" + b"\0" * 10, b"xx Nullsoft yy") == "nsis"
    big = b"\0" * sbieinstall.HEAD_BYTES + b"Nullsoft"
    assert sbieinstall.detect(big) == "manual"
    assert (
        sbieinstall.detect(b"\xd0\xcf\x11\xe0", name="doc.doc") == "manual"
    )  # OLE but not an .msi


GOLDEN = {
    "inno": [
        "I.exe",
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/SP-",
        "/NORESTART",
        "/NOCANCEL",
        "/DIR=T",
    ],
    "nsis": ["I.exe", "/S", "/D=T"],
    "sfx7z": ["I.exe", "/S", "/D=T"],
    "msi": ["msiexec", "/a", "I.exe", "/qn", "TARGETDIR=T"],
    "msi_fallback": [
        "msiexec",
        "/i",
        "I.exe",
        "/qn",
        "/norestart",
        "ALLUSERS=2",
        "MSIINSTALLPERUSER=1",
        "INSTALLDIR=T",
    ],
    "installshield": ["I.exe", "/s", '/v"/qn INSTALLDIR=\\"T\\""'],
    "burn": ["I.exe", "/quiet", "/norestart"],
    "manual": ["I.exe"],
}


@pytest.mark.parametrize("kind", sorted(GOLDEN))
def test_flag_table_golden(kind):
    assert sbieinstall.command(kind, "I.exe", "T") == GOLDEN[kind]


def test_nsis_dir_flag_is_last():
    for kind in ("nsis", "sfx7z"):
        assert sbieinstall.command(kind, "I.exe", "D:\\CellApps\\x")[-1].startswith("/D=")


# --- plugins/sbie/etc lint ---
def _directives(name):
    out = []
    for raw in (SBIE / name).read_text().splitlines():
        s = raw.strip()
        if s and not s.startswith(("#", ";")):
            out.append(s)
    return out


def test_sshd_block_is_only_a_match_user_block_with_all_limits():
    d = _directives("sshd_boxrpc.conf")
    assert d[0] == "Match User boxrpc"  # nothing global before it
    assert [x for x in d if x.startswith("Match ")] == ["Match User boxrpc"]
    assert not [
        x for x in d if x.split()[0] in ("AllowUsers", "DenyUsers", "AllowGroups", "DenyGroups")
    ]
    opts = dict(x.split(None, 1) for x in d[1:])
    for key in (
        "PermitTTY",
        "AllowTcpForwarding",
        "AllowStreamLocalForwarding",
        "X11Forwarding",
        "AllowAgentForwarding",
        "PermitTunnel",
        "GatewayPorts",
        "PermitUserRC",
        "PasswordAuthentication",
        "KbdInteractiveAuthentication",
    ):
        assert opts[key] == "no", key
    assert opts["AuthenticationMethods"] == "publickey"
    assert opts["ForceCommand"].endswith("rpc.cmd")


def test_authorized_keys_line_is_restricted_and_pinned_to_the_cell_host():
    line = next(x for x in _directives("authorized_keys.example"))
    assert line.startswith('from="192.0.2.14,100.64.0.14",restrict,command="')
    assert "rpc.cmd" in line
    assert "0.0.0" + ".0" not in line


def test_rpc_script_knows_exactly_the_13_verbs_and_no_forwarding_or_exec():
    text = (SBIE / "rpc.ps1").read_text()
    m = re.search(r"\$Verbs = (.*)", text)
    assert m
    assert set(re.findall(r"'(\w+)'", m.group(1))) == set(sbieschema.VERBS)
    assert ".Read()" in text and "@PIPE@" in text
    assert not re.search(r"Invoke-Expression|\biex\b|Start-Process|SSH_ORIGINAL_COMMAND\s*\|", text)


def test_box_ini_template_is_classic_hardening_on_d_without_open_paths():
    d = _directives("Cell.ini.template")
    keys = [x.split("=")[0] for x in d[1:]]
    assert not [k for k in keys if k.startswith("Open") and k != "OpenClipboard"]
    assert "OpenClipboard=n" in d
    for k in (
        "UseSecurityMode",
        "UsePrivacyMode",
        "UseRuleSpecificity",
        "NetworkUseProxy",
    ):  # certificate-only
        assert k not in keys
    for need in (
        "DropAdminRights=y",
        "FakeAdminRights=y",
        "BlockNetworkFiles=y",
        "AllowNetworkAccess=*,n",
        "ClosePrintSpooler=y",
    ):
        assert need in d
    assert "FileRootPath=@BOXROOT@\\Cell_@NN@" in d  # roots by config: docs/SBIE-ROOTS.md
    assert "ForceFolder=@APPS@" in d and "ReadFilePath=@STAGE@" in d
    assert any("ViGEm" in x and x.startswith("ClosedIpcPath") for x in d)
    assert any("ViGEm" in x and x.startswith("ClosedFilePath") for x in d)
    assert any("@PIPE@" in x for x in d)
    assert d[0] == "[Cell_@NN@]"


def test_global_fragment_is_admin_only_and_filters_the_network():
    assert {"EditAdminOnly=y", "NetworkEnableWFP=y"} <= set(_directives("Global.ini.fragment"))


def test_the_operator_word_in_messages_is_neutral_unless_configured(monkeypatch):
    monkeypatch.delenv("CCT_HUMAN_NAME", raising=False)
    assert sbieflow._human() == "the human"
    monkeypatch.setenv("CCT_HUMAN_NAME", " Ann ")
    assert sbieflow._human() == "Ann"


def test_boxd_runs_from_a_copy_holding_only_the_plugin(tmp_path):
    """The Windows host copies `plugins/sbie/` alone: the new entry must not need `cct`."""
    shutil.copytree(ROOT / "plugins" / "sbie", tmp_path / "plugins" / "sbie")
    code = (
        "import sys, plugins.sbie.sbiemain, plugins.sbie.sbiewin, plugins.sbie.sbiewinui;"
        "print(sorted(m for m in sys.modules if m.split('.')[0] == 'cct'))"
    )
    env = {"PATH": os.environ["PATH"]}
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert (r.returncode, r.stdout.strip()) == (0, "[]"), r.stderr
