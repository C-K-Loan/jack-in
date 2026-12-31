r"""P0 sbie: roots per cell range (small items on D:, big items on C:) + `size_wrong_disk`.

Fakes only: config parse, render per box, ini + loaded checks per box, firewall refusal across sets,
the placement rule before any copy, `status`/`items` showing the sets, the helper text contract."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_sbie_live import conf_of
from test_sbie_w2 import FIX, IID, ITEM, mk

from plugins.sbie import (
    sbiecfg,
    sbieflow,
    sbieiso,
    sbielive,
    sbiemain,
    sbienames,
    sbienet,
    sbieroots,
    sbieschema,
)
from plugins.sbie.sbiebox import Boxd

ETC = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = (ETC / "Cell.ini.template").read_text()
SID = "S-1-5-21-1-2-3-1001"
# a layout with two sets: cells 01-40 on D:, 41-48 on C:, split at 20 GB
LIVE = [
    {"cells": "01-40", "stage": "D:\\CellStage", "apps": "D:\\CellApps", "box": "D:\\Sandbox",
     "max_item_gb": 20},
    {"cells": "41-48", "stage": "C:\\CellStage", "apps": "C:\\CellApps", "box": "C:\\Sandbox",
     "min_item_gb": 20},
]  # fmt: skip
SETS = sbieroots.from_mapping(LIVE)
C1 = sbieroots.from_mapping(
    {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps", "box_root": "C:\\Sandbox"}
)
GIB = 1 << 30


# ---- the single object keeps working, byte for byte ---------------------------------------------


def sieso(roots, count=48):
    return sbieiso.render(TEMPLATE, roots, count, SID)


def test_a_single_object_answers_for_every_box_and_has_no_sets_or_size_rule():
    r = sbieroots.DEFAULT_ROOTS
    assert r.for_box("Cell_07") is r and r.closed_extra == ()
    assert r.size_refusal("Cell_07", 500.0) is None and r.info() == []
    with pytest.raises(sbieroots.RootsError, match="is missing"):  # a block names all three
        sbieroots.from_mapping({"stage_root": "C:\\a"})


# ---- the list form: validation ------------------------------------------------------------------


def test_the_live_layout_parses_into_two_ranges():
    a, b = SETS.sets
    assert (a.cells, a.roots.stage_root, a.roots.apps_root, a.roots.box_root) == (
        "01-40", "D:\\CellStage", "D:\\CellApps", "D:\\Sandbox")  # fmt: skip
    assert (a.min_gb, a.max_gb, b.min_gb, b.max_gb) == (None, 20.0, 20.0, None)
    assert (b.cells, b.roots.apps_root, b.roots.wsb, a.roots.wsb) == (
        "41-48", "C:\\CellApps", "C:\\CellStage\\_wsb", "D:\\CellStage\\_wsb")  # fmt: skip
    assert SETS.for_box("Cell_40").stage_root == "D:\\CellStage"
    assert SETS.for_box("Cell_41").stage_root == "C:\\CellStage"
    assert SETS.get("Cell_49") is None and SETS.get("Desktop") is None


def test_the_long_key_names_and_a_single_cell_and_unsorted_sets_are_accepted():
    sets = sbieroots.from_mapping(
        [
            {"cells": "5", "stage_root": "C:\\s", "apps_root": "C:\\g", "box_root": "C:\\b"},
            {"cells": "01-04", "stage": "D:\\s", "apps": "D:\\g", "box": "D:\\b"},
        ]
    )
    assert [s.cells for s in sets.sets] == ["01-04", "05"]
    assert sets.for_box("Cell_05").box_root == "C:\\b"


def good(**over):
    return {**LIVE[0], **over}


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        ([], "a list of 1 to 8 sets"),
        ([good()] * 9, "a list of 1 to 8 sets"),
        (["x"], "roots[0]: not an object"),
        ([good(evil="x")], "unknown key"),
        ([good(cells=None)], "cells must be NN or NN-MM"),
        ([good(cells="a-b")], "cells must be NN or NN-MM"),
        ([good(cells="40-01")], "cells must run 01..99"),
        ([good(cells="00-03")], "cells must run 01..99"),
        ([good(stage_root="D:\\x")], "stage and stage_root both given"),
        ([{k: v for k, v in LIVE[0].items() if k != "apps"}], "apps is missing"),
        ([good(stage="\\\\srv\\x")], "roots[0]: stage_root: must be an absolute local path"),
        ([good(stage="D:\\Sandbox")], "roots[0]: stage_root and box_root overlap"),
        ([good(max_item_gb=0)], "max_item_gb must be a number of GB above 0"),
        ([good(max_item_gb=True)], "max_item_gb must be a number of GB above 0"),
        ([good(min_item_gb="5")], "min_item_gb must be a number of GB above 0"),
        ([good(min_item_gb=30)], "min_item_gb must be below max_item_gb"),
        ([good(), good(cells="40-41", stage="C:\\S", apps="C:\\G", box="C:\\B")], "overlap"),
        ([good(), good(cells="41-48", stage="D:\\CellStage\\x")], "overlapping roots"),
        ([good(), good(cells="41-48", box="D:")], "roots[1]: box_root: must be"),
        ("D:\\CellStage", "not an object or a list of sets"),
    ],
)
def test_a_bad_list_is_refused_with_the_reason(raw, why):
    with pytest.raises(sbieroots.RootsError, match=re.escape(why)):
        sbieroots.from_mapping(raw)


def test_sets_may_share_a_root_exactly_but_not_nest():
    shared = [
        good(),
        good(cells="41-48", stage="D:\\CellStage", apps="D:\\CellApps", box="D:\\Sb2"),
    ]
    sets = sbieroots.from_mapping(shared)
    assert sets.for_box("Cell_41").closed_extra == ("D:\\Sandbox\\",)  # only the box root differs


# ---- what a box of each set may see -------------------------------------------------------------


def test_a_box_closes_the_other_sets_paths_on_c_and_its_own_drives():
    d = SETS.for_box("Cell_01")
    assert d.closed_extra == ("C:\\CellStage", "C:\\CellApps", "C:\\Sandbox\\")
    c = SETS.for_box("Cell_41")
    assert c.closed_extra == ()  # D: is closed whole for a box whose roots are all on C:
    assert "D:\\" in sbieiso.drive_closures(c) and "D:\\" not in sbieiso.drive_closures(d)
    assert sbieiso.drive_closures(d)[-3:] == ("C:\\CellStage", "C:\\CellApps", "C:\\Sandbox\\")
    d2 = sbieroots.from_mapping(
        [good(), good(cells="41-48", stage="D:\\Other", apps="D:\\OtherG", box="D:\\OtherB")]
    )
    assert d2.for_box("Cell_01").closed_extra == ("D:\\Other", "D:\\OtherG", "D:\\OtherB\\")
    assert sbieroots.RootSets(()).uncovered(["Cell_01"]) == ["Cell_01"]
    assert SETS.uncovered(["Cell_01", "Cell_49"]) == ["Cell_49"]
    with pytest.raises(sbieroots.RootsError, match="no root set covers Cell_49"):
        SETS.for_box("Cell_49")


def section(text, n):
    return sbieiso.parse_sections(text)[f"Cell_{n:02d}"]


def values(items, key):
    return [v for k, v in items if k == key]


def test_two_sets_render_each_cell_from_its_own_set():
    text = sieso(SETS)
    low, high = section(text, 1), section(text, 41)
    assert values(low, "filerootpath") == ["D:\\Sandbox\\Cell_01"]
    assert values(high, "filerootpath") == ["C:\\Sandbox\\Cell_41"]
    assert values(low, "readfilepath")[0] == "D:\\CellStage"
    assert values(high, "readfilepath")[0] == "C:\\CellStage"
    assert values(low, "forcefolder") == ["D:\\CellApps"]
    assert values(high, "forcefolder") == ["C:\\CellApps"]
    closed_low, closed_high = values(low, "closedfilepath"), values(high, "closedfilepath")
    for p in ("C:\\CellStage", "C:\\CellApps", "C:\\Sandbox\\"):  # a D: box never reads C:'s sets
        assert p in closed_low
    assert "D:\\" in closed_high and "D:\\CellStage" not in closed_high  # a C: box: D: whole shut
    assert "D:\\c*" not in closed_low and "D:\\a*" in closed_low  # its own D:\c... stays readable
    assert "C:\\CellStage" not in closed_high  # its own roots are not closed
    for n in range(1, 49):
        want = "D:" if n <= 40 else "C:"
        assert values(section(text, n), "filerootpath") == [f"{want}\\Sandbox\\Cell_{n:02d}"]
    assert sbieiso.check_ini_text(text, SETS) == []  # the startup check agrees, per box
    assert len(re.findall(r"^\[Cell_\d\d\]$", text, re.MULTILINE)) == 48


def test_each_section_is_checked_against_its_own_set_only():
    text = sieso(SETS)
    c_ini = sieso(C1)  # a C: layout rendered for everybody
    low = text.replace(text[text.index("[Cell_01]") : text.index("[Cell_02]")], "")
    swapped = low + c_ini[c_ini.index("[Cell_01]") : c_ini.index("[Cell_02]")]
    problems = sbieiso.check_ini_text(swapped, SETS)
    assert problems and all(p.startswith("Cell_01:") for p in problems)
    assert "Cell_01: missing ReadFilePath=D:\\CellStage" in problems
    assert any("missing ClosedFilePath=C:\\CellStage" in p for p in problems)
    # the other direction: a D: section where a C: one is wanted
    d_ini = sieso(sbieroots.DEFAULT_ROOTS)
    bad41 = text.replace(
        text[text.index("[Cell_41]") : text.index("[Cell_42]")],
        d_ini[d_ini.index("[Cell_01]") : d_ini.index("[Cell_02]")].replace("Cell_01", "Cell_41"),
    )
    got = sbieiso.check_ini_text(bad41, SETS)
    assert got and all(p.startswith("Cell_41:") for p in got)
    assert "Cell_41: missing FileRootPath=C:\\Sandbox\\Cell_41" in got


def test_a_cell_no_set_covers_is_refused_by_the_check_and_the_render():
    only = sbieroots.from_mapping([LIVE[0]])
    text = sieso(only, 40)
    assert sbieiso.check_ini_text(text, only) == []
    extra = text + "[Cell_41]\nEnabled=y\n"
    assert sbieiso.check_ini_text(extra, only) == ["Cell_41: no root set covers Cell_41"]
    with pytest.raises(sbieroots.RootsError):
        sieso(only, 41)


def test_the_two_set_ini_has_no_comment_and_no_open_placeholder():
    text = sieso(SETS)
    assert sbieiso.syntax_problems(text) == []
    for ph in ("@NN@", "@STAGE@", "@APPS@", "@BOXROOT@", "@DRIVE_", "@NETEXC@"):
        assert ph not in text


def test_network_exceptions_still_land_on_their_own_box_with_sets():
    exc = (sbienet.NetExc("Cell_44", r"C:\CellApps\jb\The Example Party App 3.exe", "0" * 64),)
    text = sbieiso.render(TEMPLATE, SETS, 48, SID, False, exc)
    for n in range(1, 49):
        has = [v for v in values(section(text, n), "allownetworkaccess") if v.endswith(",y")]
        assert bool(has) == (n == 44)
    assert sbieiso.check_ini_text(text, SETS, exc) == []


# ---- the loaded-config check, per box -----------------------------------------------------------


def loaded_for(box, root):
    return conf_of(
        {
            (box, "FileRootPath"): [root],
            (box, "ClosedKeyPath"): [sbielive.PROBE_KEY],
            (box, "WriteKeyPath"): [f"\\REGISTRY\\USER\\{SID}_classes"],
        }
    )


def test_the_loaded_check_wants_each_boxs_own_root():
    assert (
        sbielive.live_problems(loaded_for("Cell_01", "D:\\Sandbox\\Cell_01"), "Cell_01", SETS) == []
    )
    assert (
        sbielive.live_problems(loaded_for("Cell_41", "C:\\Sandbox\\Cell_41"), "Cell_41", SETS) == []
    )
    wrong = sbielive.live_problems(loaded_for("Cell_41", "D:\\Sandbox\\Cell_41"), "Cell_41", SETS)
    assert wrong == ["Cell_41: loaded FileRootPath=D:\\Sandbox\\Cell_41 want C:\\Sandbox\\Cell_41"]
    wrong = sbielive.live_problems(loaded_for("Cell_01", "C:\\Sandbox\\Cell_01"), "Cell_01", SETS)
    assert wrong == ["Cell_01: loaded FileRootPath=C:\\Sandbox\\Cell_01 want D:\\Sandbox\\Cell_01"]
    assert sbielive.live_problems(conf_of({}), "Cell_49", SETS) == [
        "Cell_49: no root set covers Cell_49"
    ]
    both = sbielive.not_loaded(conf_of({}), ["Cell_01", "Cell_41"], list, SETS)
    assert [p.split(":")[0] for p in both if "FileRootPath" in p] == ["Cell_01", "Cell_41"]
    assert "want D:\\Sandbox\\Cell_01" in both[0]
    assert any("Cell_41" in p and "want C:\\Sandbox\\Cell_41" in p for p in both)


# ---- the firewall: the union is allowed, but a request is checked against ITS box's set ---------


def test_a_firewall_request_is_checked_against_that_boxs_set_only():
    ref = sbieflow.fw_request_refusal
    assert ref("Cell_01", "D:\\CellApps\\g\\a.exe", SETS) is None
    assert ref("Cell_41", "C:\\CellApps\\g\\a.exe", SETS) is None
    assert ref("Cell_01", "D:\\Sandbox\\Cell_01\\x.exe", SETS) is None
    assert ref("Cell_41", "C:\\Sandbox\\Cell_41\\x.exe", SETS) is None
    assert ref("Cell_01", "C:\\CellApps\\g\\a.exe", SETS) == "outside_cell_roots"  # C: set's games
    assert ref("Cell_41", "D:\\CellApps\\g\\a.exe", SETS) == "outside_cell_roots"
    assert ref("Cell_41", "D:\\Sandbox\\Cell_41\\x.exe", SETS) == "outside_cell_roots"
    assert (
        ref("Cell_01", "D:\\Sandbox\\Cell_02\\x.exe", SETS) == "outside_cell_roots"
    )  # same nn only
    assert ref("Cell_49", "D:\\CellApps\\g\\a.exe", SETS) == "outside_cell_roots"  # no set
    assert ref("Cell_01", "D:\\CellApps\\g\\a.exe", SETS) is None
    assert ref("Cell_01", "D:\\CellApps\\g\\a.exe", sbieroots.DEFAULT_ROOTS) is None
    with pytest.raises(TypeError):  # roots is required, never a built-in layout
        ref("Cell_01", "D:\\CellApps\\g\\a.exe")  # type: ignore[call-arg]


def test_the_spool_firewall_refuses_across_sets_before_it_writes_anything(tmp_path):
    fw = sbieflow.SpoolFirewall(str(tmp_path), lambda: None, roots=SETS)
    with pytest.raises(OSError, match="outside_cell_roots"):
        fw.block("Cell_41", "D:\\CellApps\\g\\a.exe")
    with pytest.raises(OSError, match="outside_cell_roots"):
        fw.internet_only("Cell_01", "C:\\CellApps\\g\\a.exe")
    assert not list(tmp_path.rglob("req-*"))


def test_the_helper_roots_json_has_a_per_range_form_and_the_old_flat_one():
    flat = sbieroots.firewall_json(sbieroots.DEFAULT_ROOTS)
    assert flat == {
        "stage_root": "D:\\CellStage",
        "apps_root": "D:\\CellApps",
        "box_root": "D:\\Sandbox",
    }
    per = sbieroots.firewall_json(SETS)
    assert per == {
        "sets": [
            {"cells": "01-40", "stage_root": "D:\\CellStage", "apps_root": "D:\\CellApps",
             "box_root": "D:\\Sandbox"},
            {"cells": "41-48", "stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps",
             "box_root": "C:\\Sandbox"},
        ]
    }  # fmt: skip


def test_the_helper_script_resolves_roots_per_cell_and_keeps_the_flat_form():
    text = (ETC / "CellFirewall-helper.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "function Get-Roots([string]$nn)" in code and "$roots = Get-Roots $nn" in code
    assert "$null -ne $j.sets" in code and "'no_set'" in code and "$src = $s" in code
    assert code.index("$null -ne $j.sets") < code.index("$src.$k")  # the set is chosen first
    assert "'D:\\CellStage'" not in code and "'bad_roots_config'" in code  # no built-in layout
    # a missing roots file refuses every request and fails the task
    assert "$roots -eq 'no_roots_file'" in code and "exit 1" in code
    assert "Test-RootPath $v" in code and "-contains '..'" in code
    assert "return 'outside_cell_roots'" in code and "$roots -is [string]" in code
    for key in ("box_root", "stage_root", "apps_root"):
        assert f"$esc.{key}" in code  # still the per-key regex of the chosen set, never the union
    assert "fwroots" in text  # the comment says which command writes the file


# ---- config.json --------------------------------------------------------------------------------


def test_load_config_reads_a_list_and_a_bad_list_falls_back_with_the_reason(tmp_path):
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"roots": LIVE, "stage_cap": 5 << 30}))
    cfg = sbiecfg.load_config(str(f))
    assert cfg.roots == SETS and cfg.roots_error == "" and cfg.stage_cap == 5 << 30
    f.write_text(json.dumps({"roots": [good(cells="9-1")]}))
    bad = sbiecfg.load_config(str(f))
    assert bad.roots is None and "cells must run" in bad.roots_error  # no layout to fall back to


def test_the_startup_check_uses_the_sets_of_config_json(tmp_path, monkeypatch):
    monkeypatch.setattr(sbienames.Names, "same_dir", lambda _self, _path: True)
    data = tmp_path / "data"
    data.mkdir()
    ini = tmp_path / "Sandboxie.ini"
    ini.write_text(sieso(SETS), encoding="utf-16")
    (data / "config.json").write_text(json.dumps({"roots": LIVE}))
    assert sbiemain.ini_problems(str(ini), str(data)) == []
    (data / "config.json").write_text(json.dumps({"roots": {"box_root": "C:\\Sandbox"}}))
    assert sbiemain.ini_problems(str(ini), str(data))  # one C: set for all: the D: cells differ
    (data / "config.json").write_text(json.dumps({"roots": [LIVE[0]]}))
    assert any(
        "Cell_41: no root set covers" in p for p in sbiemain.ini_problems(str(ini), str(data))
    )


# ---- the render CLI -----------------------------------------------------------------------------


def run_cli(*argv):
    out = []
    return sbieiso.main(list(argv), out.append), "".join(out)


def test_the_render_cli_takes_the_sets_from_config_json(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"roots": LIVE}))
    tpl = str(ETC / "Cell.ini.template")
    rc, text = run_cli("render", tpl, "--config", str(cfg), "--sid", SID)
    assert rc == 0 and text == sieso(SETS)
    rc, text = run_cli("fwroots", "--config", str(cfg))
    assert rc == 0 and json.loads(text) == sbieroots.firewall_json(SETS)
    rc, text = run_cli("fwroots", "--stage", "C:\\a", "--apps", "C:\\g", "--box", "C:\\b")
    assert rc == 0 and json.loads(text)["stage_root"] == "C:\\a"
    rc, text = run_cli("render", tpl, "--config", str(cfg), "--stage", "C:\\a")
    assert rc == 2 and "cannot override the sets" in text
    rc, text = run_cli("render", tpl, "--config", str(cfg), "--count", "49")
    assert rc == 2 and "no root set covers Cell_49" in text
    rc, text = run_cli("render")
    assert rc == 2 and text.startswith("render: ")


def test_the_render_cli_with_a_single_object_config_and_a_bad_one(tmp_path):
    cfg = tmp_path / "config.json"
    tpl = str(ETC / "Cell.ini.template")
    single = {
        "stage_root": "C:\\CellStage",
        "apps_root": "C:\\CellApps",
        "box_root": "C:\\Sandbox",
    }
    cfg.write_text(json.dumps({"roots": single}))
    rc, text = run_cli("render", tpl, "--config", str(cfg), "--sid", SID, "--count", "2")
    assert rc == 0 and text == sieso(C1, 2)
    rc, text = run_cli(
        "render", tpl, "--config", str(cfg), "--box", "D:\\Sb", "--count", "1", "--sid", SID
    )
    assert rc == 0 and "FileRootPath=D:\\Sb\\Cell_01" in text  # an explicit flag still wins
    cfg.write_text(json.dumps({"roots": [{"cells": "x"}]}))
    rc, text = run_cli("render", tpl, "--config", str(cfg))
    assert rc == 2 and text.startswith("render: config.json roots refused: roots[0]: cells")


def test_three_sets_with_identical_d_roots_cover_80_cells():
    d = {"stage": "D:\\CellStage", "apps": "D:\\CellApps", "box": "D:\\Sandbox"}
    c = {"stage": "C:\\CellStage", "apps": "C:\\CellApps", "box": "C:\\Sandbox"}
    sets = sbieroots.from_mapping(
        [
            {"cells": "01-40", **d, "max_item_gb": 20},
            {"cells": "41-56", **c, "min_item_gb": 20},
            {"cells": "57-80", **d, "max_item_gb": 20},
        ]
    )
    assert [s.cells for s in sets.sets] == ["01-40", "41-56", "57-80"]
    assert sets.for_box("Cell_57") == sets.for_box("Cell_01")  # identical D: roots
    text = sieso(sets, 80)
    assert sbieiso.check_ini_text(text, sets) == []
    for n in range(1, 81):
        want = "C:" if 41 <= n <= 56 else "D:"
        assert values(section(text, n), "filerootpath") == [f"{want}\\Sandbox\\Cell_{n:02d}"]
    with pytest.raises(sbieroots.RootsError, match="no root set covers Cell_81"):
        sieso(sets, 81)


# ---- placement by size, before any copy ---------------------------------------------------------


def test_the_bounds_are_max_inclusive_and_min_exclusive():
    a, b = SETS.sets
    assert a.accepts(0.0) and a.accepts(20.0) and not a.accepts(20.01)
    assert not b.accepts(20.0) and b.accepts(20.01) and b.accepts(400)
    assert SETS.size_refusal("Cell_01", 20.0) is None and SETS.size_refusal("Cell_41", 21.0) is None
    assert SETS.size_refusal("Cell_01", 21.5) == (
        "item 21.5 GB does not belong in Cell_01: use cells 41-48"
    )
    assert SETS.size_refusal("Cell_41", 3.0) == (
        "item 3.0 GB does not belong in Cell_41: use cells 01-40"
    )
    assert SETS.size_refusal("Cell_49", 3.0).endswith("use cells 01-40")  # no set: the right range
    assert SETS.use_cells(3) == "01-40" and SETS.use_cells(30) == "41-48"
    gap = sbieroots.from_mapping([good(max_item_gb=5), good(cells="41-48", stage="C:\\S",
                                  apps="C:\\G", box="C:\\B", min_item_gb=10)])  # fmt: skip
    assert gap.size_refusal("Cell_01", 7).endswith("no cell range takes this size")
    assert gap.use_cells(7) == "none"
    assert SETS.info() == [
        {"cells": "01-40", "disk": "D:", "max_item_gb": 20.0},
        {"cells": "41-48", "disk": "C:", "min_item_gb": 20.0},
    ]  # no host path ever


def tiny_sets(tmp_path):
    """Two sets on tmp dirs with a ~10 KB boundary, so a real tree stands in for the 20 GB one."""

    def r(name):
        return sbieroots.Roots(str(tmp_path / f"{name}s"), str(tmp_path / f"{name}g"),
                               str(tmp_path / f"{name}b"))  # fmt: skip

    return sbieroots.RootSets(
        (
            sbieroots.RootSet(1, 40, r("d"), None, 1e-5),
            sbieroots.RootSet(41, 48, r("c"), 1e-5, None),
        )
    )


BIG = {"setup.exe": FIX["inno"], "pad.bin": b"x" * 20000}


def mk_sets(tmp_path, files=None, **kw):
    cfg = sbiecfg.BoxdConfig(roots=tiny_sets(tmp_path))
    return mk(tmp_path, files, config=cfg, **kw)


def test_a_big_item_into_a_d_cell_is_refused_before_anything_is_copied(tmp_path):
    seen = []
    inst, p = mk_sets(tmp_path, BIG, free_of=lambda path: seen.append(path) or 10**15)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["ok"] is False and got["error"] == "size_wrong_disk"
    assert "does not belong in Cell_01: use cells 41-48" in got["detail"]
    assert seen == [] and p["first_contact"].calls == [] and p["runner"].calls == []
    assert not (tmp_path / "ds").exists()  # not even the stage dir


def test_a_small_item_into_a_c_cell_is_refused_the_same_way(tmp_path):
    inst, p = mk_sets(tmp_path)
    got = inst.install(ITEM, "Cell_41", "auto")
    assert got["error"] == "size_wrong_disk" and "use cells 01-40" in got["detail"]
    assert not (tmp_path / "cs").exists() and p["first_contact"].calls == []


def test_a_small_item_into_a_d_cell_and_a_big_one_into_a_c_cell_install(tmp_path):
    asked = []
    inst, p = mk_sets(tmp_path, free_of=lambda path: asked.append(path) or 10**15)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["target"] == f"{tmp_path}/dg\\{IID}"
    assert (tmp_path / "ds" / IID / "setup.exe").is_file() and not (tmp_path / "cs").exists()
    assert asked == [str(tmp_path / "ds")]  # the floor is read on THIS set's disk
    inst, p = mk_sets(tmp_path / "x", BIG, free_of=lambda path: asked.append(path) or 10**15)
    got = inst.install(ITEM, "Cell_44", "auto")
    assert got["target"] == f"{tmp_path}/x/cg\\{IID}"
    assert (tmp_path / "x" / "cs" / IID / "pad.bin").is_file()
    assert not (tmp_path / "x" / "ds").exists() and asked[-1] == str(tmp_path / "x" / "cs")
    assert "error" not in got


def test_a_cell_no_set_covers_is_no_such_box_for_install_and_launch(tmp_path):
    cfg = sbiecfg.BoxdConfig(roots=sbieroots.RootSets((tiny_sets(tmp_path).sets[0],)))
    inst, _ = mk(tmp_path, config=cfg)
    for got in (inst.install(ITEM, "Cell_45", "auto"), inst.launch("Cell_45", "g/a.exe")):
        assert got == {"ok": False, "error": "no_such_box", "detail": "no root set covers Cell_45"}
    assert not (tmp_path / "ds").exists()


def test_size_wrong_disk_is_a_documented_error_and_detail_holds_no_path():
    assert "size_wrong_disk" in sbieschema.ERRORS
    for refusal in (SETS.size_refusal("Cell_01", 99), SETS.size_refusal("Cell_41", 1)):
        assert "\\" not in refusal and "CellStage" not in refusal


def test_items_say_which_cells_each_item_belongs_in(tmp_path):
    inst, _ = mk_sets(tmp_path)
    got = inst.items()
    assert (
        got["items"][0]["use_cells"] == "01-40" and got["root_sets"] == tiny_sets(tmp_path).info()
    )
    inst, _ = mk_sets(tmp_path / "b", BIG)
    assert inst.items()["items"][0]["use_cells"] == "41-48"
    plain, _ = mk(tmp_path / "p")
    assert "root_sets" not in plain.items() and "use_cells" not in plain.items()["items"][0]


def test_the_scrub_hides_the_stage_and_work_dir_of_the_boxs_own_set(tmp_path):
    inst, _ = mk_sets(tmp_path)
    c_set = tiny_sets(tmp_path).sets[1].roots
    reply = {"ok": False, "error": "check_failed", "detail": f"see {c_set.stage_root}/x/r.txt"}
    assert inst._scrub(reply, "Cell_41")["detail"] == "see <path>"
    reply = {"ok": False, "error": "check_failed", "detail": f"in {c_set.wsb}/run1/out"}
    assert inst._scrub(reply, "Cell_41")["detail"] == "in <path>"


# ---- status shows the sets ----------------------------------------------------------------------


class Api:
    def boxes(self):
        return ["Cell_01", "Cell_41"]


class Locks:
    locked = staticmethod(lambda _box: False)


def call(boxd, **req):
    return json.loads(boxd.handle(json.dumps(req)))


def test_status_lists_the_sets_without_host_paths_and_only_when_there_are_sets():
    boxd = Boxd(Api(), Locks(), [], lambda _r: None, root_sets=SETS.info())
    got = call(boxd, verb="status")
    assert got["root_sets"] == [
        {"cells": "01-40", "disk": "D:", "max_item_gb": 20.0},
        {"cells": "41-48", "disk": "C:", "min_item_gb": 20.0},
    ]
    assert "CellStage" not in json.dumps(got)
    plain = call(
        Boxd(Api(), Locks(), [], lambda _r: None, root_sets=sbieroots.DEFAULT_ROOTS.info()),
        verb="status",
    )
    assert "root_sets" not in plain
    assert "root_sets" not in call(Boxd(Api(), Locks(), [], lambda _r: None), verb="status")


# ---- the WSB work dir is per set ----------------------------------------------------------------


def test_the_wsb_work_dir_follows_the_cells_set():
    assert SETS.for_box("Cell_01").wsb == "D:\\CellStage\\_wsb"
    assert SETS.for_box("Cell_44").wsb == "C:\\CellStage\\_wsb"
    assert sbieroots.DEFAULT_ROOTS.for_box("Cell_44").wsb == "D:\\CellStage\\_wsb"


# ---- docs ---------------------------------------------------------------------------------------


def test_docs_and_the_cell_tool_say_how_to_pick_a_cell():
    doc = (ROOT / "docs" / "SBIE-ROOTS.md").read_text()
    for needle in ("max_item_gb", "min_item_gb", "size_wrong_disk", "fwroots", "root_sets",
                   "CellFirewall-roots.json", "01-40", "41-48"):  # fmt: skip
        assert needle in doc, needle
    js = (ROOT / "etc" / "org-agent" / "cct-box.js").read_text()
    assert "root_sets" in js and "size_wrong_disk" in js and "use_cells" in js
