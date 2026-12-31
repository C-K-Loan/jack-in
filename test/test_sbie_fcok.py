"""P0 sbie: a marker `<item>.<sha>.fc-ok` accepts a first contact whose ONLY fault is a timeout
Fakes only."""

import hashlib
import json

import pytest
from test_sbie_fcwhy import LimFC, _clock
from test_sbie_w2 import FIX, IID, ITEM, Checker, mk

from plugins.sbie import sbieflow, sbieitems
from plugins.sbie.sbiebox import Boxd
from plugins.sbie.sbieflow import FileApprovals

FILES = {"setup.exe": FIX["inno"], "readme.txt": b"hi"}  # what `mk` puts in the item
SHA = sbieitems.manifest_sha(
    {r: {"size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for r, b in FILES.items()}
)
MARKER = f"{IID}.{SHA}.fc-ok"
# the Some Big Item reply: reason timed_out, survivors 0, the setup waiting at a GUI page
TIMED_OUT = {"timed_out": True, "exit_code": -1}


def _inst(tmp_path, marker=None, **over):
    ap = tmp_path / "ap"
    ap.mkdir(parents=True, exist_ok=True)
    if marker:
        (ap / marker).write_text("ok")
    over.setdefault("first_contact", LimFC(**TIMED_OUT))
    return mk(tmp_path, approvals=FileApprovals(str(ap)), **over)[0]


def test_marker_and_only_timed_out_proceeds_and_says_who_accepted(tmp_path):
    inst = _inst(tmp_path, MARKER)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["ok"] is True
    assert (
        got["first_contact"] == f"first_contact: timed_out, accepted by the human's marker {MARKER}"
    )


def test_manual_mode_proceeds_past_an_accepted_timeout(tmp_path):
    got = _inst(tmp_path, MARKER).install(ITEM, "Cell_01", "manual")
    assert got["verdict"] == "manual_started" and got["first_contact"].endswith(MARKER)


def test_marker_plus_a_survivor_stays_dirty(tmp_path):
    inst = _inst(tmp_path, MARKER, first_contact=LimFC(survivors=1, **TIMED_OUT))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty" and "hint" not in got


@pytest.mark.parametrize(
    "over",
    [{"defender_detections": 1}, {"new_drivers": ["d"]}, {"autoruns": ["a"]}, {"new_tasks": ["t"]}],
)
def test_marker_plus_any_other_fault_stays_dirty(tmp_path, over):
    inst = _inst(tmp_path, MARKER, first_contact=LimFC(**over, **TIMED_OUT))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty" and "hint" not in got


def test_a_marker_for_another_sha_does_not_count(tmp_path):
    inst = _inst(tmp_path, f"{IID}.{'b' * 64}.fc-ok")
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty"
    assert got["hint"] == f"only timed_out: the human can approve with marker {MARKER}"


def test_a_review_ok_marker_is_not_a_first_contact_marker(tmp_path):
    got = _inst(tmp_path, f"{IID}.{SHA}.ok").install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty"


def test_no_marker_is_dirty_with_the_hint_and_the_numbers(tmp_path):
    inst = _inst(tmp_path, now=_clock(857))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty"
    assert got["hint"] == f"only timed_out: the human can approve with marker {MARKER}"
    r = got["report"]
    assert (r["reason"], r["elapsed_s"], r["survivors"], r["valid"]) == ("timed_out", 857, 0, True)


def test_a_missing_report_is_dirty_without_a_hint(tmp_path):
    got = _inst(tmp_path, MARKER, first_contact=LimFC(none=True)).install(ITEM, "Cell_01", "auto")
    assert got["error"] == "first_contact_dirty" and "hint" not in got


def test_an_unreadable_approvals_dir_approves_nothing(tmp_path):
    assert not FileApprovals(str(tmp_path / "none")).fc_approved(IID, SHA)


def test_the_audit_line_says_the_timeout_was_accepted(tmp_path):
    inst = _inst(tmp_path, MARKER)

    class Api:
        def boxes(self):
            return ["Cell_01"]

    class Locks:
        def locked(self, box):
            return False

    log: list = []
    boxd = Boxd(Api(), Locks(), [], log.append, installer=inst)
    rep = json.loads(boxd.handle(json.dumps({"verb": "install", "item": ITEM, "box": "Cell_01"})))
    assert rep["ok"]
    done = [r for r in log if r.get("verb") == "install" and "phase" not in r][0]
    assert (
        done["first_contact"]
        == f"first_contact: timed_out, accepted by the human's marker {MARKER}"
    )


def test_the_fake_marker_helper_agrees_with_the_real_name():
    assert sbieflow.Installer._fc_marker("i", "s", None) is None


@pytest.mark.parametrize("kind", ["ok", "fc-ok"])
def test_an_ok_covers_every_file_of_the_item_not_only_the_installer(tmp_path, kind):
    # S8: the payload beside an unchanged setup.exe changes after the user's OK
    over = {"checker": Checker("REVIEW"), "first_contact": LimFC()} if kind == "ok" else {}
    marker = f"{IID}.{SHA}.{kind}"
    assert _inst(tmp_path / "a", marker, files=FILES, **over).install(ITEM, "Cell_01", "auto")["ok"]
    changed = {**FILES, "readme.txt": b"HI"}
    got = _inst(tmp_path / "b", marker, files=changed, **over).install(ITEM, "Cell_01", "auto")
    assert got["error"] == ("needs_review_ok" if kind == "ok" else "first_contact_dirty")
    # nor does a marker named after the installer alone (the old form) count
    old = f"{IID}.{hashlib.sha256(FIX['inno']).hexdigest()}.{kind}"
    assert not _inst(tmp_path / "c", old, files=FILES, **over).install(ITEM, "Cell_01", "auto")[
        "ok"
    ]


def test_the_item_hash_sees_names_sizes_and_content_but_not_the_order():
    a, b = {"size": 1, "sha256": "x"}, {"size": 2, "sha256": "y"}
    base = sbieitems.manifest_sha({"a": a, "b": b})
    assert base == sbieitems.manifest_sha({"b": b, "a": a}) and len(base) == 64
    for other in ({"a": a}, {"a": b, "b": a}, {"a": a, "c": b}, {"a": a, "b": {**b, "size": 3}}):
        assert sbieitems.manifest_sha(other) != base
