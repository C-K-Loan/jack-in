"""W2 live fixes from the RC7 live test (BOXD_RC7_LIVE_TEST_2026-12-17.md).

Every fix is tested against the REAL strings and errors that log captured. Fakes only."""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from test_sbie_w2 import FC, FCX, IID, ITEM, Appr, Checker, Run, mk, tree
from test_sbie_w2b import SETUP
from test_sbie_w2b import mk as mk_w2b
from test_sbie_w2b import run as run_w2b

from plugins.sbie import sbieflow, sbieitems, sbieroots, sbieschema
from plugins.sbie.sbieflow import ScriptChecker, SpoolFirewall, WsbBusy

SBIE = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
NONCE = "86760bb07b8e5ac1"
# Log J, verbatim: what Windows PowerShell 5.1 wrote for a run whose installer never started
LOG_J = (
    '{"nonce":"86760bb07b8e5ac1","autoruns":{},"net_attempts":0,"new_drivers":{},'
    '"new_services":{},"new_tasks":{},"timed_out":false,"defender_detections":0,'
    '"exit_code":null,"survivors":1}'
)
# Log 2a: Check-Untrusted ends with exactly this line (exit 0); the lines above it are invented
CHECK_PASS = "VERDICT: PASS\n"  # noqa: S105 - a verdict line, not a password
CHECK_OUT = "scan: custom scan exit 0\nreport: C:\\x\n" + CHECK_PASS


class RawFC(FC):
    """First contact that answers with a fixed raw report text (nonce substituted)."""

    def __init__(self, text):
        super().__init__()
        self.text = text

    def run(self, staged, exe_rel, argv, nonce):
        self.calls.append((exe_rel, argv))
        return self.text.replace(NONCE, nonce)


# --- (1) Check-Untrusted's verdict line ---


@pytest.mark.parametrize(
    ("code", "out", "want"),
    [
        (0, CHECK_PASS, "PASS"),
        (0, CHECK_OUT, "PASS"),
        (0, "x\nVERDICT: REVIEW", "REVIEW"),
        (1, "VERDICT: FAIL\n", "FAIL"),
        (0, "verdict:fail", "FAIL"),
        (0, "PASS", "PASS"),
        (0, "x\n  review  \n", "REVIEW"),
        (3, "VERDICT: PASS", "FAIL"),
        (0, "VERDICT: MAYBE", "FAIL"),
        (0, "", "FAIL"),
    ],
)
def test_check_untrusted_last_line_is_parsed(code, out, want):
    assert ScriptChecker(lambda _s: (code, out)).verdict("s")[0] == want


def test_install_passes_with_the_real_verdict_line_and_shows_any_other_line(tmp_path):
    inst, _ = mk(tmp_path, checker=ScriptChecker(lambda _s: (0, CHECK_PASS)))
    assert inst.install(ITEM, "Cell_01", "auto")["ok"] is True
    inst, p = mk(
        tmp_path / "b", checker=ScriptChecker(lambda _s: (0, "scan\nVERDICT: PASS-ish\u00e9"))
    )
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep == {"ok": False, "error": "check_failed", "detail": "VERDICT: PASS-ish?"}
    assert p["first_contact"].calls == []
    inst, _ = mk(tmp_path / "c", checker=ScriptChecker(lambda _s: (1, "VERDICT: FAIL")))
    assert inst.install(ITEM, "Cell_01", "auto") == {
        "ok": False,
        "error": "check_failed",
        "detail": "FAIL",
    }


# --- (3) + (4) the guest report: `{}` lists and a failed start ---


def test_log_j_report_parses_with_empty_lists_and_means_the_start_failed(tmp_path):
    rep = sbieflow.parse_report(LOG_J, NONCE)
    assert rep is not None and all(rep[k] == [] for k in sbieflow.LIST_KEYS)
    assert (
        sbieflow.parse_report(LOG_J.replace('"autoruns":{}', '"autoruns":{"a":1}'), NONCE) is None
    )
    inst, p = mk(tmp_path, first_contact=RawFC(LOG_J))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {"ok": False, "error": "start_failed", "detail": ""}
    assert p["runner"].calls == [] and p["firewall"].rules == []


def test_same_report_with_a_real_run_is_clean_and_the_flag_and_error_are_shown(tmp_path):
    clean = LOG_J.replace('"exit_code":null', '"exit_code":0').replace(
        '"survivors":1', '"survivors":0'
    )
    inst, p = mk(tmp_path, first_contact=RawFC(clean))
    assert inst.install(ITEM, "Cell_01", "auto")["verdict"] == "installed"
    flagged = clean.replace(
        '"timed_out":false',
        '"timed_out":false,"start_failed":true,"start_error":"No such\\nfile \\u00e9"',
    )
    inst, _ = mk(tmp_path / "f", first_contact=RawFC(flagged))
    assert inst.install(ITEM, "Cell_01", "auto") == {
        "ok": False,
        "error": "start_failed",
        "detail": "No such?file ?",
    }
    timed = LOG_J.replace(
        '"timed_out":false', '"timed_out":true'
    )  # a timeout is dirty, not a start failure
    inst, _ = mk(tmp_path / "t", first_contact=RawFC(timed))
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "first_contact_dirty"


@pytest.mark.parametrize(
    "bad",
    [
        ('"exit_code":null', '"exit_code":"0"'),
        ('"exit_code":null', '"exit_code":true'),
        ('"timed_out":false', '"timed_out":false,"start_error":5'),
    ],
)
def test_report_fields_are_validated(bad):
    assert sbieflow.parse_report(LOG_J.replace(*bad), NONCE) is None


def test_a_failed_start_while_unpacking_is_start_failed_too(tmp_path):
    fcx = FCX(tmp_path, [{"setup.exe": SETUP}], exit_code=None)
    inst, p, _ = mk_w2b(tmp_path, {"g.zip": b"PK"}, fcx=fcx)
    assert run_w2b(inst)["error"] == "start_failed"


# --- (2) the 7-Zip setup is an installer: covered in test_sbie / test_sbie_w2b ---


# --- (5) Windows Sandbox: close what we started, refuse while an old one is up ---


class Ops:
    """Fake WSB host calls. `appear` = pids that show up once the sandbox is launched."""

    def __init__(self, up=(), appear=(), report_after=1, report='{"nonce":"n"}', out=None):
        self.up, self.appear, self.report_after = set(up), set(appear), report_after
        self.report, self.out, self.t, self.sleeps, self.killed, self.launched = (
            report,
            out,
            0.0,
            0,
            [],
            [],
        )

    def running(self):
        return set(self.up)

    def launch(self, wsb):
        self.launched.append(wsb)
        self.up |= self.appear
        outer = self

        class H:
            terminated = False

            def terminate(self):
                H.terminated = True
                outer.handle = H

        self.handle = H
        return H()

    def kill(self, pid):
        self.killed.append(pid)
        self.up.discard(pid)

    def sleep(self, s):
        self.sleeps += 1
        self.t += s
        if self.report and self.sleeps == self.report_after:
            wsb = self.launched[0]
            out = Path(wsb).parent / "out"
            (out / "report.json").write_text(self.report, encoding="utf-8-sig")

    def now(self):
        return self.t


def boot(tmp_path, ops, **kw):
    script = tmp_path / "firstcontact.ps1"
    script.write_text("# guest")
    return sbieflow.wsb_boot(
        ops,
        str(tmp_path / "work"),
        str(script),
        "D:\\CellStage\\a",
        ["C:\\In\\a.exe", "/S"],
        "n1",
        **kw,
    )


def test_wsb_boot_reads_the_report_then_closes_every_sandbox_process_it_started(tmp_path):
    ops = Ops(appear={101, 102, 103})
    text, out = boot(tmp_path, ops, sevenzip="D:\\7z", nostdin=True)
    assert text == '{"nonce":"n"}' and out.endswith(os.path.join("n1", "out"))
    assert ops.killed == [101, 102, 103] and ops.handle.terminated
    guest = tmp_path / "work" / "n1" / "guest"
    assert json.loads((guest / "argv.json").read_text()) == ["C:\\In\\a.exe", "/S"]
    assert (guest / "nonce.txt").read_text() == "n1" and (guest / "nostdin").exists()
    assert "C:\\SevenZip" in (tmp_path / "work" / "n1" / "fc.wsb").read_text()


def test_wsb_boot_without_a_report_times_out_and_still_closes_the_client(tmp_path):
    ops = Ops(appear={7}, report=None)
    text, _ = boot(tmp_path, ops)
    assert text is None and ops.killed == [7] and ops.t >= sbieflow.WSB_WAIT_S
    assert not (tmp_path / "work" / "n1" / "guest" / "nostdin").exists()


def test_wsb_boot_refuses_while_an_old_instance_is_up_and_launches_nothing(tmp_path):
    # RC7 log K: the lost-connection window of the previous run was still open
    ops = Ops(up={55, 9})
    with pytest.raises(WsbBusy, match="9,55"):
        boot(tmp_path, ops)
    assert ops.launched == [] and ops.killed == []


def test_wsb_busy_is_a_clean_refusal_for_install_and_for_unpacking(tmp_path):
    class Busy(FC):
        def run(self, *a):
            raise WsbBusy("12")

    inst, p = mk(tmp_path, first_contact=Busy())
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {"ok": False, "error": "wsb_busy", "detail": "12"} and p["runner"].calls == []

    class BusyX(FCX):
        def extract(self, *a):
            raise WsbBusy("13")

    fcx = BusyX(tmp_path, [])
    inst, _, _ = mk_w2b(tmp_path / "x", {"g.zip": b"PK"}, fcx=fcx)
    assert run_w2b(inst) == {"ok": False, "error": "wsb_busy", "detail": "13"}


# --- (6) AV-blocked staging (EICAR) and (7) REVIEW retry ---


def test_av_blocked_read_mid_copy_is_a_clean_refusal_and_removes_the_half_staged_dir(
    tmp_path, monkeypatch
):
    # RC7 log 5/FAIL: Defender blocked the read of eicar-test.zip; the reply was empty (rpc_failed)
    # in a subfolder: a walk lists a folder's own files before it goes down, so setup.exe is
    # always copied first, whatever order the file system lists names in (tmpfs differs)
    files = {"setup.exe": SETUP, "extras/eicar-test.zip": b"X5O!P%@AP"}
    inst, p = mk(tmp_path, files)
    real_open = open
    passed = []

    def av_open(path, *a, **k):
        if str(path).endswith("eicar-test.zip"):
            raise OSError(
                22, "Invalid argument", str(path)
            )  # RC12 log 5: no virus text, the full path
        passed.append(os.path.basename(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr(sbieitems, "open", av_open, raising=False)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["ok"] is False and got["error"] == "stage_av_blocked"
    assert got["detail"] == "blocked by antivirus while staging extras/eicar-test.zip"
    assert "setup.exe" in passed  # MID copy: a file before it was staged
    assert not (tmp_path / "stage" / IID).exists()  # nothing half-staged is left behind
    assert p["first_contact"].calls == [] and p["runner"].calls == []
    monkeypatch.undo()
    assert inst.install(ITEM, "Cell_01", "auto")["ok"] is True  # the retry stages from scratch


def test_av_blocked_read_while_reusing_does_not_delete_the_existing_stage_dir(
    tmp_path, monkeypatch
):
    inst, _ = mk(tmp_path, checker=Checker("REVIEW"))
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "needs_review_ok"
    staged = tmp_path / "stage" / IID
    assert staged.is_dir()

    def boom(_root):
        raise OSError("blocked")

    monkeypatch.setattr(sbieitems, "manifest_of", boom)
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "stage_av_blocked"
    assert staged.is_dir()


def test_too_big_mid_copy_also_removes_its_half_dir(tmp_path, monkeypatch):
    src = tree(tmp_path / "s", {"a.bin": b"abcd", "b.bin": b"efgh"})
    # the sizes on the listing lie (a file grew while being copied): the byte count catches it
    walked = [("a.bin", str(src / "a.bin"), 1), ("b.bin", str(src / "b.bin"), 1)]
    monkeypatch.setattr(sbieitems, "_walk", lambda _s, **_kw: iter(walked))
    with pytest.raises(sbieitems.StageError, match="too_big"):
        sbieitems.stage(str(src), str(tmp_path / "d"), cap=7)
    assert not (tmp_path / "d").exists()


def test_review_retry_reuses_the_stage_dir_when_the_manifest_matches(tmp_path):
    # RC7 log M: after `needs_review_ok` every retry was stage_exists
    appr = Appr(ok=False)
    inst, p = mk(tmp_path, checker=Checker("REVIEW"), approvals=appr)
    first = inst.install(ITEM, "Cell_01", "auto")
    assert first["error"] == "needs_review_ok" and len(first["sha256"]) == 64
    appr.ok = True  # The user wrote the marker
    again = inst.install(ITEM, "Cell_01", "auto")
    assert again["ok"] is True and again["sha256"] == first["sha256"]


def test_review_retry_refuses_when_the_source_or_the_stage_dir_changed(tmp_path):
    inst, _ = mk(tmp_path, checker=Checker("REVIEW"))
    inst.install(ITEM, "Cell_01", "auto")
    staged = tmp_path / "stage" / IID
    (staged / "readme.txt").write_bytes(b"tampered")  # the stage dir no longer matches the source
    refused = {"ok": False, "error": "stage_refused", "detail": "stage_exists"}
    assert inst.install(ITEM, "Cell_01", "auto") == refused
    (staged / "readme.txt").write_bytes(b"hi")
    (tmp_path / "q" / ITEM / "readme.txt").write_bytes(b"new source")  # the source changed
    assert inst.install(ITEM, "Cell_01", "auto") == refused
    assert staged.is_dir()  # a refusal never removes the dir it did not create


def test_stage_dir_that_is_a_file_or_a_link_is_never_reused(tmp_path):
    src = tree(tmp_path / "s", {"a.exe": b"abc"})
    (tmp_path / "f").write_bytes(b"x")
    with pytest.raises(sbieitems.StageError, match="stage_exists"):
        sbieitems.stage(str(src), str(tmp_path / "f"))
    real = tree(tmp_path / "real", {"a.exe": b"abc"})
    (tmp_path / "lnk").symlink_to(real, target_is_directory=True)
    with pytest.raises(sbieitems.StageError, match="stage_exists"):
        sbieitems.stage(str(src), str(tmp_path / "lnk"))


# --- (8) the firewall goes through the SYSTEM helper's spool ---

VIEW = "D:\\CellStage\\app-ab12cd34\\setup.exe"
COPY = "D:\\Sandbox\\Cell_01\\drive\\D\\CellApps\\app-ab12cd34\\a.exe"


@pytest.mark.parametrize(
    ("box", "exe", "why"),
    [
        ("Cell_01", VIEW, None),
        ("Cell_01", COPY, None),
        ("Cell_01", "d:\\cellapps\\g\\a.exe", None),
        ("Cell_1", VIEW, "bad_box"),
        ("Desktop", VIEW, "bad_box"),
        ("Cell_01", "D:\\CellStage\\..\\Windows\\cmd.exe", "bad_path"),
        ("Cell_01", "D:\\CellStage\\a\\..\\..\\x.exe", "bad_path"),
        ("Cell_01", "D:/CellStage/a.exe", "bad_path"),
        ("Cell_01", "D:\\CellStage\\\\a.exe", "bad_path"),
        ("Cell_01", "D:\\CellStage\\a&b.exe\x00", "bad_path"),
        ("Cell_01", "D:\\CellStage\\.\\a.exe", "bad_path"),
        ("Cell_01", "C:\\Windows\\System32\\cmd.exe", "outside_cell_roots"),
        ("Cell_01", "D:\\Apps\\a.exe", "outside_cell_roots"),
        ("Cell_01", "D:\\CellStage\\", "bad_path"),
        ("Cell_01", "D:\\CellStage", "outside_cell_roots"),
        ("Cell_01", "D:\\Sandbox\\Cell_02\\drive\\D\\a.exe", "outside_cell_roots"),
        ("Cell_01", "D:\\Sandbox\\Cell_011\\a.exe", "outside_cell_roots"),
    ],
)
def test_the_request_rules_are_the_helpers_rules(box, exe, why):
    # the D: block is passed explicitly: boxd reads it from config.json, there is no built-in layout
    assert sbieflow.fw_request_refusal(box, exe, sbieroots.DEFAULT_ROOTS) == why


class Helper:
    """Fake SYSTEM task: when triggered it answers every request in req/ like the real helper."""

    def __init__(self, spool, mode="ok"):
        self.spool, self.mode, self.triggers = spool, mode, 0

    def trigger(self):
        self.triggers += 1
        if self.mode == "trigger_fails":
            raise OSError("ERROR: Access is denied.")
        for f in sorted((self.spool / "req").glob("req-*.json")):
            req = json.loads(f.read_text())
            if self.mode == "silent":
                continue
            res = {
                "id": req["id"],
                "ok": True,
                "detail": "blocked",
                "box": req["box"],
                "exe": req["exe"],
            }
            if self.mode == "no":
                res.update(ok=False, detail="refusing path outside cell roots\u00e9")
            elif self.mode == "other_id":
                res["id"] = "0" * 16
            elif self.mode == "other_exe":
                res["exe"] = COPY
            text = {"junk": "{nope", "list": "[1]"}.get(self.mode) or json.dumps(res)
            (self.spool / "res" / f"res-{req['id']}.json").write_text(text)


def spool_fw(tmp_path, mode="ok", wait=3.0):
    spool = tmp_path / "spool"
    (spool / "req").mkdir(parents=True)
    (spool / "res").mkdir()
    h = Helper(spool, mode)
    clock = {"t": 0.0}

    def sleep(s):
        clock["t"] += s

    fw = SpoolFirewall(
        str(spool),
        h.trigger,
        wait_s=wait,
        sleep=sleep,
        now=lambda: clock["t"],
        new_id=lambda: "ab" * 8,
        roots=sbieroots.DEFAULT_ROOTS,  # required: the layout boxd read from config.json
    )
    return fw, h, spool


def test_the_helper_makes_the_rule_and_the_request_is_cleaned_up(tmp_path):
    fw, h, spool = spool_fw(tmp_path)
    fw.block("Cell_01", VIEW)
    assert h.triggers == 1 and list((spool / "req").iterdir()) == []
    assert json.loads((spool / "res" / ("res-" + "ab" * 8 + ".json")).read_text())["ok"] is True


@pytest.mark.parametrize(
    ("mode", "msg"),
    [
        ("silent", "no answer"),  # no result: fail closed
        ("no", "helper: refusing path outside cell roots?"),
        ("other_id", "another request"),
        ("other_exe", "another request"),
        ("junk", "unreadable"),
        ("list", "unreadable"),
        ("trigger_fails", "Access is denied"),
    ],
)
def test_no_result_or_a_bad_one_refuses_fail_closed(tmp_path, mode, msg):
    fw, _, spool = spool_fw(tmp_path, mode)
    with pytest.raises(OSError, match=re.escape(msg)):
        fw.block("Cell_01", VIEW)
    assert list((spool / "req").iterdir()) == []  # the request never lingers


def test_a_request_outside_the_rules_never_reaches_the_spool(tmp_path):
    fw, h, spool = spool_fw(tmp_path)
    with pytest.raises(OSError, match="outside_cell_roots"):
        fw.block("Cell_01", "C:\\Windows\\cmd.exe")
    assert h.triggers == 0 and list((spool / "req").iterdir()) == []


def test_install_and_launch_refuse_firewall_failed_when_the_helper_is_silent(tmp_path):
    fw, _, _ = spool_fw(tmp_path / "sp", "silent")
    inst, p = mk(tmp_path, firewall=fw)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["error"] == "firewall_failed" and p["runner"].calls == []
    root = tmp_path / "br"
    tree(root, {"drive/D/CellApps/g/bin/app.exe": b"x"})
    fw2, _, _ = spool_fw(tmp_path / "sp2", "silent")
    inst2, _ = mk(tmp_path / "l", firewall=fw2, runner=Run(root))
    assert inst2.launch("Cell_01", "g/bin/app.exe")["error"] == "firewall_failed"


def test_install_with_a_working_helper_blocks_both_paths(tmp_path, monkeypatch):
    fw, h, _ = spool_fw(tmp_path / "sp")
    inst, p = mk(tmp_path, firewall=fw)
    # on the box host the box root is a Windows path; the fake runner's root is a tmp dir
    monkeypatch.setattr(
        sbieflow.Installer,
        "_paths",
        lambda _s, _b, v: [v, "D:\\Sandbox\\Cell_01\\drive\\D\\" + v[3:]],
    )
    assert inst.install(ITEM, "Cell_01", "auto")["verdict"] == "installed"
    assert h.triggers == 2  # the exact exe path and the copy under the box root


def test_new_error_codes_are_in_the_schema():
    for e in ("stage_av_blocked", "wsb_busy", "start_failed", "firewall_failed", "check_failed"):
        assert e in sbieschema.ERRORS


# --- the PowerShell side: lint (nothing here runs PowerShell) ---


def test_firstcontact_reports_real_arrays_notices_a_failed_start_and_does_not_shut_down():
    text = (SBIE / "firstcontact.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "Stop-Computer" not in code  # RC7 log K
    assert (
        "ConvertTo-Json" in code and "-InputObject ([string]$t)" in code
    )  # scalars only, lists by hand
    for key in sbieflow.LIST_KEYS:
        assert re.search(rf'"{key}":\' \+ \(Jl ', code), (
            key
        )  # every list goes through Jl (always [..])
    assert "$null -ne $_" in code  # @($null) is one item: empty lists must stay []
    assert "ErrorAction = 'Stop'" in code and "start_failed" in code and "start_error" in code
    assert "Select-Object -Skip 1" in code  # a lone exe has no ArgumentList (1..0 would be 1,0)


def test_helper_script_validates_like_boxd_and_never_executes_request_text():
    text = (SBIE / "CellFirewall-helper.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    for needle in (
        r"^Cell_(\d{2})$",
        r'("^$($esc.box_root)\\Cell_$nn\\[^\\]")',
        r'("^$($esc.stage_root)\\[^\\]")',
        r'("^$($esc.apps_root)\\[^\\]")',
        "ReparsePoint",
        "-contains '..'",
        "GetFullPath",
        r"^req-([0-9a-f]{16})\.json$",
        "$f.Length -gt 4096",
        "Move-Item",
    ):
        assert needle in code, needle
    assert not re.search(r"Invoke-Expression|\biex\b|Start-Process|Add-Type", code)
    assert code.count("& $Rule") == 1  # the one call: New-CellFirewallRule.ps1 -Box -ExePath
    assert "New-NetFirewallRule" not in code  # the rule script makes the rules


def test_the_task_xml_is_a_system_on_demand_task_only_the_boxd_user_may_start():
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.fromstring(  # noqa: S314
        (SBIE / "CellFirewall.task.xml").read_bytes().decode().encode("utf-16")
    )
    assert root.find("t:Principals/t:Principal/t:UserId", ns).text == "S-1-5-18"
    assert list(root.find("t:Triggers", ns)) == []  # no trigger: only a deliberate start runs it
    sd = root.find("t:RegistrationInfo/t:SecurityDescriptor", ns).text
    assert sd.startswith("D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;") and sd.count("(A;") == 3
    assert "CellFirewall-helper.ps1" in root.find("t:Actions/t:Exec/t:Arguments", ns).text


def test_boxd_wiring_has_no_direct_firewall_call():
    root = Path(__file__).resolve().parent.parent / "plugins" / "sbie"
    for f in ("sbiewin.py", "sbiemain.py", "sbieflow.py"):
        code = [x for x in (root / f).read_text().splitlines() if "New-NetFirewallRule" in x]
        assert all(x.lstrip().startswith(("#", "boxd", "It")) or "NEVER" in x for x in code), f


def test_a_non_exe_with_the_7z_signature_is_still_opened_as_an_archive(tmp_path):
    sig = b"MZ" + b"\0" * 8 + b"7z\xbc\xaf\x27\x1c"
    inst, _, unp = mk_w2b(tmp_path, {"setup.msi": sig}, levels=[{"setup.exe": SETUP}])
    assert run_w2b(inst)["verdict"] == "installed"
    assert unp.calls[0][1].endswith("\\setup.msi")


def test_a_full_disk_while_staging_is_not_reported_as_the_antivirus(tmp_path, monkeypatch):
    """B12: a failed WRITE says `stage_failed` (and what failed), never `stage_av_blocked`."""
    inst, p = mk(tmp_path, {"eicar-test.zip": b"PK" * 64})
    real_open = open

    def full_open(path, mode="r", *a, **k):
        if "w" in mode and str(path).endswith("eicar-test.zip"):
            raise OSError(28, "No space left on device", str(path))
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(sbieitems, "open", full_open, raising=False)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {
        "ok": False,
        "error": "stage_failed",
        "detail": "could not write eicar-test.zip (OSError)",
    }
    assert not (tmp_path / "stage" / IID).exists()
    assert p["first_contact"].calls == []


def test_a_failing_write_halfway_is_a_stage_failure_too(tmp_path, monkeypatch):
    inst, _ = mk(tmp_path, {"eicar-test.zip": b"PK" * 64})
    real_open = open

    class Short:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, data):
            raise OSError(28, "No space left on device")

    def short_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        return Short(fh) if "w" in mode else fh

    monkeypatch.setattr(sbieitems, "open", short_open, raising=False)
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "stage_failed"


def test_a_failing_flush_on_close_and_a_failing_makedirs_are_write_failures(tmp_path, monkeypatch):
    """B12 (review): disk full at close, and a target folder that cannot be made, are not the AV."""
    inst, _ = mk(tmp_path, {"eicar-test.zip": b"PK" * 64})
    real_open = open

    class Flush:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()
            raise OSError(28, "No space left on device")  # the buffered data fails on close

        def write(self, data):
            self.fh.write(data)

    def flush_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        return Flush(fh) if "w" in mode else fh

    monkeypatch.setattr(sbieitems, "open", flush_open, raising=False)
    assert inst.install(ITEM, "Cell_01", "auto")["error"] == "stage_failed"
    monkeypatch.undo()

    src = tmp_path / "src.bin"
    src.write_bytes(b"data")

    def too_long(path, *a, **k):
        raise OSError(36, "File name too long")

    monkeypatch.setattr(sbieitems.os, "makedirs", too_long)
    with pytest.raises(sbieitems.StageWriteError) as e:
        sbieitems._copy([("sub/a.bin", str(src), 4)], str(tmp_path / "dst"), 1 << 20)
    assert e.value.rel == "sub/a.bin" and e.value.why == "OSError"
