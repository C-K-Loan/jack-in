"""P2 sbie: identical setup exes count once; the picked exe is never in skipped_installers, and the
install answer names it (`installer`). Fakes only."""

from __future__ import annotations

from test_sbie_w2 import FIX, IID
from test_sbie_w2 import mk as mk_installer

from plugins.sbie import sbieitems

NAME = "setup_example_1.0_(22222).exe"
INNER = f"Example Golden Edition/{NAME}"


def man(files):
    return {k: dict(v) for k, v in files.items()}


def test_same_size_and_sha_at_two_depths_is_one_candidate_the_shallow_one():
    got = sbieitems.pick_installer(
        man({NAME: {"size": 9, "sha256": "aa"}, INNER: {"size": 9, "sha256": "aa"}})
    )
    assert (got.rel, got.kind, got.skipped) == (NAME, "installer", ())


def test_without_hashes_same_name_and_size_is_a_duplicate():
    got = sbieitems.pick_installer(man({NAME: {"size": 9}, INNER.upper(): {"size": 9}}))
    assert got.rel == NAME and got.skipped == ()


def test_same_name_but_other_sha_is_a_different_setup_and_stays_skipped():
    got = sbieitems.pick_installer(
        man({NAME: {"size": 9, "sha256": "aa"}, INNER: {"size": 9, "sha256": "bb"}})
    )
    assert got.rel == NAME and got.skipped == (INNER,)


def test_duplicate_only_inside_a_folder_is_picked_there_and_skips_nothing():
    got = sbieitems.pick_installer(man({"a/setup.exe": {"size": 5}, "b/setup.exe": {"size": 5}}))
    assert got.rel == "a/setup.exe" and got.skipped == ()


def test_install_answer_names_the_picked_exe_and_skips_only_the_others(tmp_path):
    files = {
        "setup_base.exe": FIX["inno"],
        "sub/setup_base.exe": FIX["inno"],
        "setup_dlc.exe": FIX["inno"] + b"\0" * 5000,
    }
    inst, *_ = mk_installer(tmp_path, files)
    rep = inst.install("2026-12-16-app", "Cell_01", "auto")
    assert rep["ok"] and IID in rep["target"]
    assert rep["installer"] == "setup_dlc.exe"  # no bins anywhere: the largest top-level setup
    assert rep["skipped_installers"] == ["setup_base.exe"]  # the sub/ copy is a duplicate, once
