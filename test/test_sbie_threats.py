"""P1: Check-Untrusted counts Defender threats from MpCmdRun's text; boxd names them.

The fixtures are MpCmdRun lines in their real shape and padding, for a made-up item, and the
report.txt the fixed script writes for them. CI-untestable: the PowerShell itself (no pwsh here);
it is covered by static checks on its text and by running its three parse patterns over that
MpCmdRun output."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_sbie_w2 import ITEM, mk

from plugins.sbie.sbieflow import REASON_MAX, ScriptChecker

HERE = Path(__file__).resolve().parent
PS1 = (HERE.parent / "plugins" / "sbie" / "etc" / "Check-Untrusted.ps1").read_text()
MPRUN = (HERE / "fixtures" / "sbie" / "threat-mpcmdrun.txt").read_text()
HOLE = (HERE / "fixtures" / "sbie" / "hole-report.txt").read_text()
REPORT = (HERE / "fixtures" / "sbie" / "threat-report.txt").read_text()
POMAL = r"defender: Trojan:Win32/Pomal!rfn in group-paper.harbor.iso->\SETUP.exe"


def test_the_threat_report_leads_with_the_threat_name():
    word, reason = ScriptChecker(lambda _s: (0, REPORT)).verdict("s")
    assert word == "FAIL" and reason.startswith(POMAL + " | ")
    assert "detections: 1" in reason and "DETECTION:" not in reason  # no second copy of the line


def test_install_stops_at_check_failed_naming_pomal(tmp_path):
    """boxd's whole check entry: install -> _check -> ScriptChecker -> check_failed."""
    inst, p = mk(tmp_path, checker=ScriptChecker(lambda _s: (0, REPORT)))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] is False and rep["error"] == "check_failed"
    assert rep["detail"].startswith(POMAL)
    assert p["runner"].calls == [] and p["first_contact"].calls == []


def det(name, file):
    return f"  DETECTION: {name} :: {file}"


@pytest.mark.parametrize(
    ("lines", "lead"),
    [
        (
            [det("EICAR_Test_File", r"\\h\s\e.zip->eicar.com")],
            "defender: EICAR_Test_File in e.zip->eicar.com",
        ),
        # two files of one threat share the name; a repeat is listed once
        (
            [
                det("T", r"C:\q\a.iso->\x.exe"),
                det("T", r"C:\q\a.iso->\y.exe"),
                det("T", r"C:\q\a.iso->\y.exe"),
            ],
            r"defender: T in a.iso->\x.exe, a.iso->\y.exe",
        ),
        ([det("T", r"C:\q\plain.exe")], "defender: T in plain.exe"),
        (
            ["  EARLIER DETECTION of the missing file: T2 :: C:\\q\\SETUP.exe"],
            "defender: T2 in SETUP.exe",
        ),
        (
            [det("unknown (MpCmdRun reported 2 threats)", "C:\\q")],
            "defender: unknown (MpCmdRun reported 2 threats) in q",
        ),
    ],
)
def test_lead_names_each_threat(lines, lead):
    out = "files: 1\n" + "\n".join(lines) + "\nVERDICT: FAIL\n"
    word, reason = ScriptChecker(lambda _s: (2, out)).verdict("s")
    assert word == "FAIL" and reason == lead + " | files: 1"


def test_lead_caps_names_and_never_crowds_out_the_findings():
    many = [det(f"T{i}", f"C:\\q\\f{i}.exe") for i in range(7)]
    _, reason = ScriptChecker(
        lambda _s: (0, "\n".join([*many, "x" * 700, "VERDICT: FAIL"]))
    ).verdict("s")
    assert reason.startswith("defender: T0 in f0.exe; T1 in f1.exe") and "; +2 more" in reason
    assert "T5" not in reason and len(reason) == REASON_MAX and reason.endswith("x" * 50)
    huge = [det("T", "C:\\q\\" + "n" * 900)]
    _, reason = ScriptChecker(lambda _s: (0, "\n".join([*huge, "why", "VERDICT: FAIL"]))).verdict(
        "s"
    )
    assert reason.endswith("| why") and reason.startswith("defender: T in nnn")


def test_no_detection_reason_is_unchanged():
    word, reason = ScriptChecker(lambda _s: (0, "a\nb\nVERDICT: REVIEW")).verdict("s")
    assert (word, reason) == ("REVIEW", "a | b")
    assert ScriptChecker(lambda _s: (0, "VERDICT: PASS")).verdict("s") == ("PASS", "")


# --- the PowerShell: static checks + its parse patterns over the real MpCmdRun text ---


def _patterns():
    """The three `-match '<regex>'` patterns of Get-MpCmdRunThreats, in order."""
    body = PS1[PS1.index("function Get-MpCmdRunThreats") : PS1.index("function Add-MpDetections")]
    return re.findall(r"-match '([^']+)'", body)


def test_ps1_patterns_read_the_real_mpcmdrun_text():
    found, threat, file = (re.compile(x) for x in _patterns())
    lines = MPRUN.splitlines()
    assert [m.group(1) for ln in lines if (m := found.match(ln))] == ["0", "1"]
    assert [m.group(1) for ln in lines if (m := threat.match(ln))] == ["Trojan:Win32/Pomal!rfn"]
    got = [m.group(1) for ln in lines if (m := file.match(ln))]
    assert got == [
        r"\\<cell-host>\items\_quarantine\2026-01-05-paper-harbor\group-paper.harbor.iso->\SETUP.exe"
    ]
    assert not file.match("    containerfile       : x")  # only `file :`, never `containerfile :`


def test_ps1_is_fail_closed_and_keeps_the_full_output():
    assert "Select-Object -Last 4" not in PS1  # the old 4-line tail is gone
    assert "mpcmdrun.txt" in PS1 and "$script:mpAll" in PS1
    assert (
        "$code -eq 2 -or $script:detections -gt 0" in PS1
        and "elseif ($code -ne 0) { 'FAIL' }" in PS1
    )
    assert "elseif ($flags.Count -gt 0) { 'REVIEW' }" in PS1 and "iso not scanned" in PS1
    assert "Get-MpThreatDetection" in PS1  # still an extra source
    assert PS1.isascii() and "192.168." not in PS1  # PS 5.1 reads BOM-less files as ANSI
    assert "  DETECTION: $($i.Name) :: " in PS1


# --- the fail-open hole: main scan exit 0, inside-ISO scan exit 2, enrichment throwing ---


def test_hole_report_is_a_fail_naming_the_threat(tmp_path):
    """No 'could not mount' / 'iso not scanned' flag, enrichment note only: still FAIL + named."""
    word, reason = ScriptChecker(lambda _s: (0, HOLE)).verdict("s")
    assert word == "FAIL" and reason.startswith(POMAL + " | ")
    assert "enrichment failed" in reason and "REVIEW" not in reason
    inst, _ = mk(tmp_path, checker=ScriptChecker(lambda _s: (0, HOLE)))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["error"] == "check_failed" and rep["detail"].startswith(POMAL)


def _between(start, end, text=PS1):
    return text[text.index(start) : text.index(end, text.index(start))]


def test_ps1_records_exit_and_count_before_any_enrichment():
    iso = _between("# 2b)", "# 2c)")
    assert iso.index("$code = $c") < iso.index("Add-ExtraDetections")
    assert iso.index("$script:detections += $n") < iso.index("Add-ExtraDetections")
    main = _between("$scan = &", "# 2b)")
    assert main.index("$code = $LASTEXITCODE") < main.index("$script:detections += $n")
    assert main.index("$script:detections += $n") < main.index("Add-ExtraDetections")


def test_ps1_try_around_mount_only_and_enrichment_is_contained():
    mount = _between("try {   # ONLY the mount", "} catch { Add-Line")
    assert "Mount-DiskImage" in mount and "Get-Volume" in mount
    assert not any(x in mount for x in ("$mp", "Get-MpThreat", "detections", "$code"))
    enrich = _between("function Add-ExtraDetections", "$script:detections = 0")
    assert enrich.index("try {") < enrich.index("Get-MpThreatDetection") < enrich.index("catch")
    assert "detection enrichment failed" in enrich and "$script:detections" not in enrich
    assert "[string]" in enrich  # a null name can no longer be a hashtable key


def test_ps1_any_exception_after_a_scan_started_is_fail_not_review():
    assert "} catch { $script:crashed = $_.Exception.Message" in PS1
    assert PS1.index("$script:crashed = $null") < PS1.index("-ScanType 3")
    verdict = _between("$verdict = if", "foreach ($x in $flags)")
    assert verdict.index("$script:crashed") < verdict.index("'REVIEW'")
