"""P1 sbie: staging maps odd inner names (e.g. `™`) to safe names instead of refusing the item.

Fakes only (a tmp_path tree, the W2 fake installer parts).
"""

from __future__ import annotations

import hashlib

import pytest
from test_sbie_w2 import FIX, mk, tree

from plugins.sbie import sbiearch, sbieitems

TM = "Example\u2122 Golden Edition 1.0 (22222) + DLC Mira the Gardener Pack[v2]"
SAFE = "ExampleTM Golden Edition 1.0 (22222) + DLC Mira the Gardener Pack[v2]"
OUTER = "Example Golden Edition (2001)[v2]"


def stage(tmp_path, files):
    src = tree(tmp_path / "s", files)
    pairs: list[tuple[str, str]] = []
    man = sbieitems.stage(str(src), str(tmp_path / "d"), renames=pairs)
    return src, man, pairs


def test_example_layout_stages_under_the_safe_inner_folder(tmp_path):
    src, man, pairs = stage(tmp_path, {f"{TM}/setup_example.exe": b"MZ", f"{TM}/readme.txt": b"r"})
    assert sorted(man) == [f"{SAFE}/readme.txt", f"{SAFE}/setup_example.exe"]
    assert (tmp_path / "d" / SAFE / "readme.txt").read_bytes() == b"r"
    assert pairs == [(f"{TM}/", f"{SAFE}/")]
    assert all(sbieitems.PART.fullmatch(p) for r in man for p in r.split("/"))
    assert sbieitems.pick_installer(man).rel == f"{SAFE}/setup_example.exe"
    # a retry re-uses the staged copy (the source still has the odd name)
    assert sbieitems.stage(str(src), str(tmp_path / "d")) == man


def test_gog_pair_with_tm_keeps_its_shared_stem(tmp_path):
    stem = "setup_example\u2122_1.0"
    _src, man, pairs = stage(
        tmp_path, {f"{stem}.exe": b"MZ", f"{stem}-1.bin": b"b" * 50, f"{stem}-2.bin": b"b" * 50}
    )
    safe = "setup_exampleTM_1.0"
    assert sorted(man) == [f"{safe}-1.bin", f"{safe}-2.bin", f"{safe}.exe"]
    assert sbieitems._safe_name(f"{stem}.exe")[:-4] == sbieitems._safe_name(f"{stem}-1.bin")[:-6]
    got = sbieitems.pick_installer(man)
    assert (got.rel, got.kind) == (f"{safe}.exe", "installer")
    assert sbieitems._bin_total(f"{safe}.exe", dict.fromkeys(man, 1)) == 2
    assert len(pairs) == 3


def test_archive_volumes_with_odd_names_stay_a_set_and_pass_the_console_check(tmp_path):
    names = [f"Tool\u00e9\u2122.part{i}.rar" for i in (1, 2)]
    _src, man, _ = stage(tmp_path, dict.fromkeys(names, b"R"))
    got = sbieitems.pick_installer(man)
    assert (got.kind, got.rel, got.volumes) == (
        "archive",
        "TooleTM.part1.rar",
        ("TooleTM.part1.rar", "TooleTM.part2.rar"),
    )
    assert all(sbiearch.safe_arg("C:\\Stage\\item\\" + v) for v in got.volumes)


def test_mapping_rules():
    f = sbieitems._safe_name
    assert f("caf\u00e9.txt") == "cafe.txt"  # accents are dropped
    assert f("\u65e5\u672c.exe") == "__.exe"  # nothing to transliterate: `_`
    assert f("a\\b\u2122") == "a_bTM"
    assert f("x\u2122.") == "xTM"  # trailing dot/space are not kept
    assert f(".hid\u2122") == ".hidTM"  # a leading dot is a name, not an extension
    assert f("a.b\u2122c") == "a.bTMc"
    assert f("a." + "e" * 17 + "\u2122") == "a." + "e" * 17 + "TM"  # a long "extension" is stem
    long = "x" * 200 + "\u2122.exe"
    assert len(f(long)) == 120 and f(long).endswith(".exe") and f(long) == f(long)
    assert len(f(long, 4)) == 120 and f(long, 4).endswith(
        "-" + sbieitems._tag(long, 4)[1:] + ".exe"
    )


def test_collision_with_a_sibling_gets_a_hash_suffix_and_stays_deterministic(tmp_path):
    tag = hashlib.sha256("a\u2122.txt".encode()).hexdigest()[:4]
    _src, man, pairs = stage(tmp_path, {"aTM.txt": b"1", "a\u2122.txt": b"2", "plain.txt": b"3"})
    assert sorted(man) == sorted(["aTM.txt", f"aTM-{tag}.txt", "plain.txt"])
    assert pairs == [("a\u2122.txt", f"aTM-{tag}.txt")]
    # two odd names landing on one safe name: both get a suffix, none overwrites the other
    got = sbieitems._safe_names(["a\u2122", "a\u2122\u0301"])
    assert got["a\u2122"] != got["a\u2122\u0301"] and all(
        v.startswith("aTM-") for v in got.values()
    )
    assert sbieitems._safe_names(["a\u2122", "a\u2122\u0301"]) == got  # same on every call
    # the suffix is case-insensitive-aware too (Windows)
    assert sbieitems._safe_names(["atm", "a\u2122"])["a\u2122"].startswith("aTM-")


def test_a_suffix_that_still_collides_grows(monkeypatch):
    real = sbieitems._tag
    monkeypatch.setattr(sbieitems, "_tag", lambda n, size: "-ab" if size == 4 else real(n, size))
    got = sbieitems._safe_names(["a\u2122", "a\u2122\u0301"])
    assert got["a\u2122"] != got["a\u2122\u0301"] and all(
        len(v) == len("aTM-") + 8 for v in got.values()
    )


def test_folder_and_file_collide_in_one_folder_too(tmp_path):
    _src, man, pairs = stage(tmp_path, {"d\u2122/x": b"1", "dTM": b"2"})
    assert len(man) == 2 and len({r.split("/")[0] for r in man}) == 2 and len(pairs) == 1


def test_nested_renames_record_original_and_staged_paths(tmp_path):
    _src, man, pairs = stage(
        tmp_path, {"a\u2122/b\u00e9/c\u2122.bin": b"1", "a\u2122/ok.txt": b"2"}
    )
    assert sorted(man) == ["aTM/be/cTM.bin", "aTM/ok.txt"]
    assert pairs == [
        ("a\u2122/", "aTM/"),
        ("a\u2122/b\u00e9/", "aTM/be/"),
        ("a\u2122/b\u00e9/c\u2122.bin", "aTM/be/cTM.bin"),
    ]
    shown = sbieitems.renamed_pairs(pairs)
    assert shown[0] == {"from": "a_/", "to": "aTM/"}
    assert len(sbieitems.renamed_pairs([("a\u2122", "aTM")] * 30)) == sbieitems.RENAMED_MAX


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("x:ads", "odd_name"),
        ("tab\tname", "odd_name"),
        ("nl\n\u2122", "odd_name"),
        ("\u0301", "odd_name"),
    ],
)
def test_still_refused_names(tmp_path, name, code):
    src = tree(tmp_path / "s", {"ok.txt": b"1", f"sub/{name}": b"2"})
    with pytest.raises(sbieitems.StageError, match=code):
        sbieitems.stage(str(src), str(tmp_path / "d"))
    assert not (tmp_path / "d").exists()


def test_dot_names_and_links_are_still_refused(tmp_path):
    for name in (".", ".."):
        with pytest.raises(sbieitems.StageError, match="odd_name"):
            sbieitems._safe_names([name])
    src = tree(tmp_path / "s", {"odd\u2122/f": b"1"})
    (src / "odd\u2122" / "ln").symlink_to(src / "odd\u2122" / "f")
    with pytest.raises(sbieitems.StageError, match="reparse_point"):
        sbieitems.stage(str(src), str(tmp_path / "d"))
    (src / "odd\u2122" / "ln").unlink()
    (src / "dirln").symlink_to(src / "odd\u2122")
    with pytest.raises(sbieitems.StageError, match="reparse_point"):
        sbieitems.stage(str(src), str(tmp_path / "d2"))


def test_scan_tree_of_an_extracted_tree_still_refuses_odd_names(tmp_path):
    root = tree(tmp_path / "x", {"a\u2122.exe": b"1"})
    with pytest.raises(sbieitems.StageError, match="odd_name"):
        sbieitems.scan_tree(str(root))
    (root / "a\u2122.exe").rename(root / "a:b")
    with pytest.raises(sbieitems.StageError, match="odd_name"):
        sbieitems.scan_tree(str(root))
    (root / "a:b").rename(root / "ok.exe")
    assert sbieitems.scan_tree(str(root)) == {"ok.exe": {"size": 1}}


def test_item_listing_counts_the_whole_item_and_names_it_by_display_name(tmp_path):
    inst, _ = mk(tmp_path)
    tree(tmp_path / "q" / OUTER, {f"{TM}/setup.exe": b"MZMZ", "x.txt": b"1"})
    got = {i["name"]: i["size"] for i in inst.items()["items"]}
    assert got[OUTER] == 5


def test_install_of_the_example_item_runs_and_reports_the_renames(tmp_path):
    inst, parts = mk(tmp_path, {f"{TM}/setup.exe": FIX["inno"], f"{TM}/readme.txt": b"hi"})
    rep = inst.install("2026-12-16-app", "Cell_01", "auto")
    assert rep["ok"], rep
    assert rep["renamed"] == [
        {
            "from": "Example_ Golden Edition 1.0 (22222) + DLC Mira the Gardener Pack[v2]/",
            "to": SAFE + "/",
        }
    ]
    assert rep["target"].endswith(sbieitems.item_id("2026-12-16-app"))
    assert (tmp_path / "stage" / sbieitems.item_id("2026-12-16-app") / SAFE / "setup.exe").exists()


def test_install_answer_has_no_renamed_key_for_plain_names(tmp_path):
    inst, _ = mk(tmp_path)
    assert "renamed" not in inst.install("2026-12-16-app", "Cell_01", "auto")


def test_a_still_refused_item_answers_stage_refused_without_renamed(tmp_path):
    inst, _ = mk(tmp_path, {"odd\u2122/a:b": b"1", "setup.exe": b"MZ"})
    assert inst.install("2026-12-16-app", "Cell_01", "auto") == {
        "ok": False,
        "error": "stage_refused",
        "detail": "odd_name",
    }
