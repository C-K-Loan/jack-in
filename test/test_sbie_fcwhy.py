"""P0 sbie: the first-contact limit scales on the UNPACKED size; a dirty verdict says WHY; the audit
line names the item. Fakes only."""

import json
import re
from pathlib import Path

import pytest
from test_sbie_fc import rep as rep_json
from test_sbie_fix2 import NONCE, Ops, RawFC, boot
from test_sbie_w2 import FC, FCX, ITEM
from test_sbie_w2 import mk as mk_flat
from test_sbie_w2b import LISTING, PINS, SETUP, Unp, run
from test_sbie_w2b import mk as mk_arc

from plugins.sbie import sbiecfg, sbieflow
from plugins.sbie.sbiebox import Boxd

GB = 1 << 30
PS1 = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc" / "firstcontact.ps1"


class LimFC(FC):
    """A first contact that has the `limit_s` knob (the real WindowsFirstContact does)."""

    limit_s = 600


class LimFCX(FCX):
    limit_s = 600


def parsed(**over):
    return sbieflow.parse_report(rep_json(**over), NONCE)


# ---- the reason ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "want"),
    [
        ({"timed_out": True, "exit_code": -1}, "timed_out"),
        ({"new_drivers": ["d"]}, "lists"),
        ({"autoruns": ["a"]}, "lists"),
        ({"defender_detections": 1}, "defender"),
        ({"survivors": 2}, "survivors"),
        ({}, ""),
    ],
)
def test_dirty_reason_names_the_condition_that_tripped(over, want):
    assert sbieflow.dirty_reason(parsed(**over)) == want


def test_dirty_reason_without_a_report_or_an_out_dir_is_no_report():
    assert sbieflow.dirty_reason(None) == "no_report"
    assert sbieflow.dirty_reason(parsed(), out_ok=False) == "no_report"
    assert sbieflow.dirty_reason(parsed(timed_out=True), out_ok=False) == "timed_out"


def test_brief_always_carries_the_numbers_even_without_a_report():
    got = sbieflow._brief(None, limit_s=1260, elapsed_s=1300, report_seen=False)
    assert got == {
        "valid": False,
        "reason": "no_report",
        "timed_out": None,
        "exit_code": None,
        "elapsed_s": 1300,
        "limit_s": 1260,
        "report_seen": False,
        "out_dir": None,
    }
    full = sbieflow._brief(parsed(timed_out=True, exit_code=-1), limit_s=60, elapsed_s=61)
    assert full["valid"] and full["reason"] == "timed_out" and full["exit_code"] == -1
    assert full["survivors"] == 0 and full["survivor_paths"] == [] and full["new_drivers"] == []


# ---- the answer ----------------------------------------------------------------------------------


def _clock(step):
    t = [0.0]

    def now():
        t[0] += step
        return t[0]

    return now


def test_an_installer_timeout_says_timed_out_with_limit_elapsed_and_exit_code(tmp_path):
    fc = LimFC(timed_out=True, exit_code=-1)
    inst, _ = mk_flat(tmp_path, first_contact=fc, now=_clock(100))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty"
    r = got["report"]
    assert (r["reason"], r["timed_out"], r["exit_code"]) == ("timed_out", True, -1)
    assert r["limit_s"] == 660 and r["elapsed_s"] == 100 and r["report_seen"] is True
    assert r["out_dir"] is None


def test_a_missing_report_and_a_rejected_report_are_told_apart(tmp_path):
    inst, _ = mk_flat(tmp_path, first_contact=LimFC(none=True))
    r = inst.install(ITEM, "Cell_01", "auto")["report"]
    assert (r["valid"], r["reason"], r["report_seen"]) == (False, "no_report", False)
    inst, _ = mk_flat(tmp_path / "b", first_contact=LimFC(badnonce=True))
    r = inst.install(ITEM, "Cell_01", "auto")["report"]
    assert (r["valid"], r["reason"], r["report_seen"]) == (False, "no_report", True)


def test_a_fake_without_the_limit_knob_still_reports_the_default_limit(tmp_path):
    inst, _ = mk_flat(tmp_path, first_contact=RawFC(rep_json(survivors=1)))
    r = inst.install(ITEM, "Cell_01", "auto")["report"]
    assert (r["reason"], r["limit_s"]) == ("survivors", sbieflow.FC_DEFAULT_S)


def test_an_extraction_without_an_out_dir_says_no_report_and_out_dir_false(tmp_path):
    fcx = LimFCX(tmp_path, [{"setup.exe": SETUP}], out=False)
    inst, _, _ = mk_arc(tmp_path, {"g.zip": b"PK"}, fcx=fcx)
    r = run(inst)["report"]
    assert (r["reason"], r["out_dir"], r["report_seen"], r["timed_out"]) == (
        "no_report",
        False,
        True,
        False,
    )


def test_an_extraction_timeout_names_the_limit_it_ran_under(tmp_path):
    fcx = LimFCX(tmp_path, [{"setup.exe": SETUP}], timed_out=True, exit_code=-1)
    unp = Unp(tmp_path, listing=(0, LISTING + f"Size = {int(14.6 * GB)}\n"))
    inst, _, _ = mk_arc(tmp_path, {"g.zip": b"PK"}, fcx=fcx, unpacker=unp, now=_clock(7))
    r = run(inst)["report"]
    assert (r["reason"], r["out_dir"], r["limit_s"], r["elapsed_s"]) == ("timed_out", True, 1500, 7)


# ---- the limit follows the UNPACKED size ---------------------------------------------------------


def test_the_limit_scales_on_the_larger_of_staged_and_unpacked(tmp_path):
    """SBR2: ~11 GB staged, 14.6 GB unpacked: 21 min was too short for the sandbox's extraction."""
    big = Unp(tmp_path, listing=(0, LISTING + f"Size = {int(14.6 * GB)}\n"))
    fcx = LimFCX(tmp_path, [{"setup.exe": SETUP}])
    inst, _, _ = mk_arc(
        tmp_path, {"g.zip": b"PK"}, fcx=fcx, unpacker=big, levels=[{"setup.exe": SETUP}]
    )
    run(inst)
    assert fcx.limit_s == 1500  # 10 min + 15 (14.6 GB rounded up), not the staged archive's 10 min


def test_a_larger_staged_size_is_never_lowered_by_a_small_unpacked_one(tmp_path):
    small = Unp(tmp_path, listing=(0, LISTING + "Size = 10\n"))
    fcx = LimFCX(tmp_path, [{"setup.exe": SETUP}])
    inst, _, _ = mk_arc(
        tmp_path, {"g.zip": b"PK"}, fcx=fcx, unpacker=small, levels=[{"setup.exe": SETUP}]
    )

    # the staged size sets 2400 (40 min flat); a small unpacked size must not lower it
    inst.cfg = sbiecfg.BoxdConfig(
        sevenzip_sha256=PINS, fc_base_min=40, fc_per_gb_min=0, fc_cap_min=40, roots=inst.cfg.roots
    )
    run(inst)
    assert fcx.limit_s == 2400


# ---- units: seconds on both sides ----------------------------------------------------------------


def test_the_guest_reads_the_limit_in_the_unit_boxd_writes(tmp_path):
    ops = Ops(report=None)
    boot(tmp_path, ops, limit_s=1500)
    written = (tmp_path / "work" / "n1" / "guest" / "limit.txt").read_text()
    assert written == "1500"  # SECONDS
    text = PS1.read_text(encoding="utf-8")
    assert (
        "$limitS = [int](Get-Content C:\\Guest\\limit.txt" not in text
    )  # the guard is the n check
    assert re.search(r"\$n -ge 60 -and \$n -le (\d+)", text)
    assert "$limitS = $n" in text and "WaitForExit($limitS * 1000)" in text  # s -> ms, once
    top = int(re.search(r"\$n -le (\d+)", text).group(1))
    cfg = sbiecfg.BoxdConfig(fc_cap_min=240)
    assert cfg.fc_limit_s(10**15) <= top  # the largest configurable limit fits the guest's range
    assert cfg.fc_limit_s(0) >= 60  # and the smallest


# ---- the audit line names the item ---------------------------------------------------------------


def test_the_install_audit_line_always_carries_the_item_and_why(tmp_path):
    inst, _ = mk_flat(tmp_path, first_contact=LimFC(timed_out=True, exit_code=-1))

    class Api:
        def boxes(self):
            return ["Cell_01"]

    class Locks:
        def locked(self, box):
            return False

    log: list = []
    boxd = Boxd(Api(), Locks(), [], log.append, installer=inst)
    rep = json.loads(boxd.handle(json.dumps({"verb": "install", "item": ITEM, "box": "Cell_01"})))
    assert rep["error"] == "first_contact_dirty"
    done = [r for r in log if r.get("verb") == "install" and "phase" not in r][0]
    assert done["item"] == ITEM
    assert (
        done["first_contact"]["reason"] == "timed_out" and done["first_contact"]["limit_s"] == 660
    )
    assert log[0]["verb"] == "install" and log[0]["phase"] == "intent"
    json.loads(boxd.handle('{"verb": "items"}'))
    assert "item" not in [r for r in log if r.get("verb") == "items"][-1]
