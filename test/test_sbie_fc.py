"""P0 sbie: survivor_paths in the report, check_failed / needs_review_ok always say why."""

import json
import subprocess
from pathlib import Path

import pytest
from test_sbie_fix2 import NONCE, RawFC
from test_sbie_w2 import FC, IID, ITEM, Appr, Checker, mk

from plugins.sbie import sbieflow
from plugins.sbie.sbieflow import FileApprovals, ScriptChecker

SBIE = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
SHA = "a" * 64


def rep(**over):
    base = {
        "nonce": NONCE,
        "exit_code": 0,
        "timed_out": False,
        "new_services": [],
        "new_drivers": [],
        "new_tasks": [],
        "autoruns": [],
        "net_attempts": 0,
        "defender_detections": 0,
        "survivors": 0,
    }
    base.update(over)
    return json.dumps(base)


# --- survivor_paths ---


def test_survivor_paths_default_empty_and_are_cleaned_and_carried_in_the_answer(tmp_path):
    parsed = sbieflow.parse_report(rep(), NONCE)
    assert parsed is not None and parsed["survivor_paths"] == []
    assert sbieflow.parse_report(rep(survivor_paths={}), NONCE)["survivor_paths"] == []
    paths = ["descendant: C:\\Windows\\System32\\rundll32.exe", "started after: C:\\x\\\u00e9.exe"]
    inst, p = mk(tmp_path, first_contact=FC(survivors=2, survivor_paths=paths))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty"
    assert got["report"]["survivor_paths"] == [paths[0], "started after: C:\\x\\?.exe"]
    assert p["runner"].calls == []
    inst, _ = mk(tmp_path / "n", first_contact=FC(none=True))
    assert inst.install(ITEM, "Cell_01", "auto")["report"]["reason"] == "no_report"


@pytest.mark.parametrize("bad", ["x", [1], ["a"] * 21, {"a": 1}])
def test_a_bad_survivor_paths_makes_the_report_invalid(bad):
    assert sbieflow.parse_report(rep(survivor_paths=bad), NONCE) is None


def test_a_clean_report_with_paths_still_unlocks_the_box(tmp_path):
    inst, _ = mk(tmp_path, first_contact=RawFC(rep(survivor_paths=[])))
    assert inst.install(ITEM, "Cell_01", "auto")["verdict"] == "installed"


# --- the checker reason ---


def test_script_checker_gives_the_lines_before_the_verdict_as_the_reason():
    out = "scan: bad\n\n  unsigned exe  \nVERDICT: FAIL\n"
    assert ScriptChecker(lambda _s: (1, out)).verdict("s") == ("FAIL", "scan: bad | unsigned exe")
    assert ScriptChecker(lambda _s: (0, "a\nREVIEW")).verdict("s") == ("REVIEW", "a")
    long = (
        "\n".join(["x" * 100] * 20)
        + "\ndefender: exit 2 Resources: file:_C:\\g\\SomeExtra64.dll\nFAIL"
    )
    reason = ScriptChecker(lambda _s: (1, long)).verdict("s")[1]
    assert len(reason) == sbieflow.REASON_MAX and reason.endswith("SomeExtra64.dll")
    assert ScriptChecker(lambda _s: (4, "PASS")).verdict("s") == ("FAIL", "exit 4: PASS")


def test_a_runner_crash_is_check_failed_with_the_error_text(tmp_path):
    def boom(_s):
        raise OSError("[WinError 5] Access is denied")

    inst, _ = mk(tmp_path, checker=ScriptChecker(boom))
    assert inst.install(ITEM, "Cell_01", "auto") == {
        "ok": False,
        "error": "check_failed",
        "detail": "checker did not run: [WinError 5] Access is denied",
    }

    def slow(_s):
        raise subprocess.TimeoutExpired("powershell", 600)

    assert ScriptChecker(slow).verdict("s")[1].startswith("checker did not run: Command")

    def mute(_s):
        raise OSError

    assert ScriptChecker(mute).verdict("s") == ("FAIL", "checker did not run: OSError")


def test_a_checker_that_itself_raises_is_check_failed_with_a_detail(tmp_path):
    inst, _ = mk(tmp_path, checker=Checker("raise"))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "check_failed" and got["detail"] == "checker did not run: OSError"
    inst, _ = mk(tmp_path / "b", checker=Checker(""))
    assert inst.install(ITEM, "Cell_01", "auto")["detail"] == "FAIL"


def test_a_fail_verdict_carries_the_reason_lines(tmp_path):
    chk = ScriptChecker(lambda _s: (1, "unsigned driver found\nVERDICT: FAIL"))
    inst, p = mk(tmp_path, checker=chk)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got == {"ok": False, "error": "check_failed", "detail": "unsigned driver found"}
    assert p["first_contact"].calls == []


# --- needs_review_ok ---


def test_needs_review_says_why_and_names_the_marker_and_the_review_file(tmp_path):
    chk = ScriptChecker(lambda _s: (0, "unknown publisher\nVERDICT: REVIEW"))
    inst, _ = mk(tmp_path, checker=chk)
    got = inst.install(ITEM, "Cell_01", "auto")
    sha = got["item_sha256"]
    assert got["sha256"] != sha and got["error"] == "needs_review_ok" and len(sha) == 64
    assert f"create marker {IID}.{sha}.ok" in got["detail"]
    assert "why: unknown publisher" in got["detail"]
    assert f"review file AP\\{IID}.{sha}.review.txt" in got["detail"]


def test_needs_review_with_no_reason_and_an_unwritable_review_file(tmp_path):
    class NoWrite(Appr):
        def write_review(self, item, sha, text):
            raise OSError("disk")

    inst, _ = mk(tmp_path, checker=Checker("REVIEW"), approvals=NoWrite())
    got = inst.install(ITEM, "Cell_01", "auto")
    assert "review file not written" in got["detail"] and "why: none given" in got["detail"]
    assert got["detail"].startswith("REVIEW: to approve create marker ")


def test_file_approvals_write_the_review_file_next_to_the_markers_never_the_marker(tmp_path):
    ap = FileApprovals(str(tmp_path / "approved"))
    path = ap.write_review("it", SHA, "because")
    assert Path(path) == tmp_path / "approved" / f"it.{SHA}.review.txt"
    assert Path(path).read_text() == "because\n"
    assert not ap.approved("it", SHA)  # a review file is not an OK


def test_review_file_path_lands_in_the_answer_with_a_real_file_approvals(tmp_path):
    ap = FileApprovals(str(tmp_path / "approved"))
    inst, _ = mk(
        tmp_path, checker=ScriptChecker(lambda _s: (0, "odd\nVERDICT: REVIEW")), approvals=ap
    )
    got = inst.install(ITEM, "Cell_01", "auto")
    review = tmp_path / "approved" / f"{IID}.{got['item_sha256']}.review.txt"
    assert review.read_text() == "odd\n"
    assert review.name in got["detail"]


# --- the PowerShell side: lint (nothing here runs PowerShell) ---


def test_firstcontact_survivors_walk_descendants_and_allowlist_by_path_and_signature():
    text = (SBIE / "firstcontact.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    head = code.split("$nonce", 1)[0]
    for pat in (
        "OneDrive\\*",
        "MsMpEng.exe",
        "NisSrv.exe",
        "MpDefenderCoreService.exe",
        "EdgeUpdate\\*",
    ):
        assert pat in head  # the allowlist lives in ONE place, at the top
    assert "extend only from real wsb runs" in text.lower()
    assert "ParentProcessId" in code and "Win32_Process" in code
    assert "Get-AuthenticodeSignature" in code and "O=Microsoft Corporation" in code
    assert "'Valid'" in code
    assert '"survivor_paths":' in code and "Select-Object -First 20" in code
    assert "descendant: " in code and "started after: " in code
    assert "rundll32" not in head.replace("# ", "")  # no LOLBin in the allowlist itself


def test_firstcontact_settles_and_ignores_only_an_orphan_exact_signed_conhost():
    text = (SBIE / "firstcontact.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    # settle: poll each second, max 10 s, stop when empty or the same pids twice
    assert "Start-Sleep -Seconds 1" in code
    assert "TotalSeconds -ge 10" in code and "$key -eq $prevKey" in code
    assert "$sv.left -eq 0" in code
    assert "$left = $sv.left" in code and "@($sv.paths) + @($sv.ignored)" in code
    # orphan rule: exact path, MS signature, no living child, parent dead or reused
    body = code.split("function Test-OrphanConhost")[1].split("function Get-Survivors")[0]
    assert "-ne 'C:\\Windows\\System32\\conhost.exe'" in body and "-like" not in body
    assert "Test-MsSigned $c.ExecutablePath" in body
    assert "$_.ParentProcessId -eq $c.ProcessId" in body
    assert "CreationDate -le $c.CreationDate" in body
    assert "ignored: orphan conhost " in code
    # no blanket exemption: descendants count whatever their path
    assert "Test-OrphanConhost $c $all" in code and "'descendant: '" in code
    assert "conhost" not in text.split("$WsbLateStarters", 1)[1].split("$nonce", 1)[0]


def test_an_ignored_orphan_conhost_entry_does_not_make_the_report_dirty():
    ign = "ignored: orphan conhost C:\\Windows\\System32\\conhost.exe"
    parsed = sbieflow.parse_report(rep(survivor_paths=[ign]), NONCE)
    assert parsed["survivor_paths"] == [ign] and parsed["survivors"] == 0
    assert sbieflow.first_contact_verdict(parsed) == "clean"
    both = sbieflow.parse_report(
        rep(survivors=1, survivor_paths=["descendant: C:\\x.exe", ign]), NONCE
    )
    assert sbieflow.first_contact_verdict(both) == "dirty"


def test_the_audit_line_carries_the_detail_only_when_there_is_one():
    from test_sbie import call
    from test_sbie import mk as mkboxd

    boxd, _api, log = mkboxd()
    boxd.installer = type(
        "I",
        (),
        {
            "install": lambda *_a: {"ok": False, "error": "check_failed", "detail": "why " * 100},
            "running": lambda *_a: None,
        },
    )()
    call(boxd, verb="install", box="Cell_01", item="x")
    assert log[-1]["error"] == "check_failed" and log[-1]["detail"] == ("why " * 100)[:300]
    call(boxd, verb="status")
    assert "detail" not in log[-1]
