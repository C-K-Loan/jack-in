"""P0 sbie: the installer pick prefers the base setup with `-N.bin` parts over a bigger DLC exe,
and the install answer names the setup exes it skipped. Fakes only."""

from __future__ import annotations

from test_sbie_w2 import FIX, IID
from test_sbie_w2 import mk as mk_installer

from plugins.sbie import sbieitems

BASE = "setup_example_city_4_v08g-(11111).exe"
DLC = "setup_dr._y_shadow_v08g-(11111).exe"


def pick(files):
    return sbieitems.pick_installer({k: {"size": v} for k, v in files.items()})


LAYOUT = {
    BASE: 917_608,
    "setup_example_city_4_v08g-(11111)-1.bin": 4_290_000_000,
    "setup_example_city_4_v08g-(11111)-2.bin": 2_200_000_000,
    DLC: 6_278_504,
}


def test_a_base_and_dlc_layout_picks_the_base_stub_not_the_bigger_dlc_exe():
    got = pick(LAYOUT)
    assert (got.rel, got.kind, got.skipped) == (BASE, "installer", (DLC,))


def test_a_lone_setup_exe_is_unchanged_and_skips_nothing():
    got = pick({"setup.exe": 5, "x.txt": 9})
    assert got == sbieitems.Pick("setup.exe", "installer")


def test_two_bases_with_bins_the_larger_total_wins():
    files = {"setup_a.exe": 10, "setup_a-1.bin": 100, "setup_b.exe": 5, "setup_b-1.bin": 500}
    assert pick(files).rel == "setup_b.exe"
    assert pick({**files, "setup_a-2.bin": 900}).rel == "setup_a.exe"


def test_mixed_a_setup_without_bins_never_beats_one_with_bins_even_nested_or_bigger():
    files = {"setup_big.exe": 9999, "disc/setup_base.exe": 1, "disc/setup_base-1.bin": 2}
    got = pick(files)
    assert got.rel == "disc/setup_base.exe" and got.skipped == ("setup_big.exe",)
    # bins in another folder or of another stem do not count
    assert pick(
        {"setup_a.exe": 5, "x/setup_a-1.bin": 9, "setup_b.exe": 7, "setup_b.bin": 9}
    ).rel == ("setup_b.exe")


def test_no_bins_anywhere_keeps_the_old_rule_and_still_lists_the_others():
    got = pick({"setup.exe": 5, "setup_extras.exe": 99, "sub/install.msi": 500})
    assert got.rel == "setup_extras.exe" and got.skipped == ("setup.exe", "sub/install.msi")


def test_install_answer_reports_skipped_installers_by_name(tmp_path):
    files = {
        "setup_base.exe": FIX["inno"],
        "setup_base-1.bin": b"b" * 10,
        "setup_dlc.exe": FIX["inno"] + b"\0" * 5000,
    }
    inst, *_ = mk_installer(tmp_path, files)
    rep = inst.install("2026-12-16-app", "Cell_01", "auto")
    assert rep["ok"] and rep["skipped_installers"] == ["setup_dlc.exe"]
    assert IID in rep["target"]


def test_install_answer_has_no_skipped_key_when_there_is_one_setup(tmp_path):
    inst, *_ = mk_installer(tmp_path)
    assert "skipped_installers" not in inst.install("2026-12-16-app", "Cell_01", "auto")
