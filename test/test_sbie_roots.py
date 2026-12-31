r"""P0: stage/apps/box roots by config (a C: layout) + the template render. Fakes only."""

from __future__ import annotations

import json
import re
import string
from pathlib import Path

import pytest
from test_sbie_w2 import IID, ITEM, Run, mk

from plugins.sbie import sbiecfg, sbieflow, sbieiso, sbiemain, sbienames, sbieroots

ETC = Path(__file__).resolve().parent.parent / "plugins" / "sbie" / "etc"
TEMPLATE = (ETC / "Cell.ini.template").read_text()
C = sbieroots.from_mapping(
    {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps", "box_root": "C:\\Sandbox"}
)


SID = "S-1-5-21-1-2-3-1001"


def ini(roots=sbieroots.DEFAULT_ROOTS, count=2):
    return sbieiso.render(TEMPLATE, roots, count, SID)


# ---- defaults == today's paths, byte for byte ---------------------------------------------------


def old_closed_files():
    """The pre-roots definition of the D: layout, spelled out (what boxd required until now)."""
    first = (*(c for c in string.ascii_lowercase + string.digits if c != "c"), *"$_.-~#@(!")
    others = tuple(c for c in string.ascii_uppercase if c not in "CD")
    secrets = (
        r".ssh\*", r".aws\*", r".config\*", r"AppData\Local\Google\*", r"AppData\Local\Mozilla\*",
        r"AppData\Local\Microsoft\Edge\*", r"AppData\Local\BraveSoftware\*",
        r"AppData\Local\Steam\*", r"AppData\Local\Playnite\*", r"AppData\Local\Tailscale\*",
        r"AppData\Roaming\Mozilla\*", r"AppData\Roaming\discord\*", r"AppData\Roaming\Playnite\*",
        r"AppData\Roaming\Tailscale\*",
    )  # fmt: skip
    return (
        sbienames.load().data_root + "\\", r"C:\ProgramData\Tailscale", r"C:\ProgramData\ssh",
        r"C:\ProgramData\Sunshine", r"C:\ProgramData\Playnite", r"C:\ProgramData\Sandboxie-Plus",
        r"C:\Program Files\Sunshine", r"C:\Program Files\Steam", r"C:\Program Files\Playnite",
        r"C:\Program Files (x86)\Steam", r"C:\Windows\Sandboxie.ini", r"C:\Windows.old",
        r"C:\Sandbox", "D:\\Sandbox\\",
        *(f"D:\\{n}" for n in sbienames.load().closed_drive_names.get("c", ())),
        r"\Device\ViGEmBus", r"\\.\ViGEmBus",
        *(f"C:\\Users\\*\\{p}" for p in secrets),
        *(f"D:\\{c}*" for c in first),
        *(f"{d}:\\" for d in others),
    )  # fmt: skip


def test_the_default_roots_are_todays_d_paths():
    r = sbieroots.DEFAULT_ROOTS
    assert (r.stage_root, r.apps_root, r.box_root) == (
        "D:\\CellStage",
        "D:\\CellApps",
        "D:\\Sandbox",
    )
    assert r.wsb == "D:\\CellStage\\_wsb" and r.box("Cell_01") == "D:\\Sandbox\\Cell_01"
    assert r.log_dir("D:\\CellApps\\ab") == "D:\\CellApps\\ab\\_log"
    assert r == sbieroots.Roots("D:\\CellStage", "D:\\CellApps", "D:\\Sandbox")
    assert sbiecfg.BoxdConfig().roots is None and sbiecfg.load_config("/nope").roots is None


def test_a_config_without_a_roots_block_is_not_configured():
    # no built-in layout: boxd refuses to start and says so, instead of adopting somebody's disks
    with pytest.raises(sbieroots.RootsError, match="not configured"):
        sbieroots.from_mapping(None)
    cfg = sbiecfg.BoxdConfig()
    assert cfg.roots is None and cfg.roots_error == sbieroots.NO_ROOTS
    assert sbiemain.ini_problems("/nope", sbienames.load().boxd_dir) == [
        f"config.json {sbieroots.NO_ROOTS}"
    ]


@pytest.mark.parametrize("raw", [{}, {"stage_root": r"C:\Stage"}, {"box_root": r"C:\Boxes"}])
def test_a_block_must_name_all_three_roots(raw):
    with pytest.raises(sbieroots.RootsError, match="is missing"):
        sbieroots.from_mapping(raw)


def test_a_block_naming_all_three_is_taken_as_is():
    got = sbieroots.from_mapping(
        {"stage_root": r"C:\Stage", "apps_root": r"C:\Apps", "box_root": r"C:\Boxes"}
    )
    assert got == sbieroots.Roots(r"C:\Stage", r"C:\Apps", r"C:\Boxes")


def test_the_quarantine_source_comes_from_config_and_is_unset_by_default():
    # it used to be a hard-coded lab UNC path (and then an env var): now boxd's own `config.json`
    assert not hasattr(sbieroots, "QUARANTINE") and not hasattr(sbieroots, "quarantine")
    assert sbieroots.check_quarantine(None) == ""
    assert sbiecfg.BoxdConfig().quarantine == ""
    assert sbiecfg.load_config("/nope").quarantine == ""
    unc = r"\\host-a\drop\quarantine"
    assert sbieroots.check_quarantine(unc) == unc  # the only UNC path boxd reads
    assert sbieroots.check_quarantine(r"D:\Drop") == r"D:\Drop"


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (7, "not a path string"),
        ("D:\\" + "a" * 120, "not a path string"),
        (r"drop\quarantine", "must be"),
        (r"\\host-a", "must be"),
        (r"\\host-a\drop\..\x", "part is empty"),
        (r"\\host-a\drop\name.", "part is empty"),
        (r"\\host-a\\drop", "part is empty"),
        (r"\\host-a\dr/op", "part is empty"),
    ],
)
def test_a_quarantine_that_is_not_a_host_dir_is_refused(raw, why):
    with pytest.raises(sbieroots.RootsError, match=why):
        sbieroots.check_quarantine(raw)


@pytest.mark.parametrize(
    "raw",
    [
        r"\\?\C:\Windows",  # a Win32 device namespace is not a share: `?` is not a host
        r"\\.\pipe\quarantine",  # nor is `.`
        r"\\?\UNC\host-a\drop",
        r"C:\Windows",  # the trees the boxes close or hide, same rule as the roots
        r"C:\Windows\System32",
        r"C:\ProgramData",
        r"C:\Users\dropper",
    ],
)
def test_a_quarantine_inside_a_closed_tree_or_a_device_path_is_refused(raw):
    with pytest.raises(sbieroots.RootsError, match=r"device path|inside a tree"):
        sbieroots.check_quarantine(raw)


def test_config_json_names_the_quarantine_dir(tmp_path):
    path = tmp_path / "config.json"
    unc = r"\\host-a\drop\quarantine"
    path.write_text(json.dumps({"quarantine": unc}))
    cfg = sbiecfg.load_config(str(path))
    assert cfg.quarantine == unc and cfg.quarantine_error == ""
    path.write_text(json.dumps({"quarantine": 5}))
    cfg = sbiecfg.load_config(str(path))
    assert cfg.quarantine == "" and "not a path string" in cfg.quarantine_error


def test_default_closed_lines_and_needed_paths_are_unchanged():
    assert sbieiso.closed_files() == old_closed_files()
    assert sbieiso.needed_readable()[-2:] == (
        "D:\\CellStage\\item\\setup.exe",
        "D:\\CellApps\\slug\\app.exe",
    )


def test_the_default_render_is_the_old_template_with_nn_replaced():
    text = ini(count=1)
    assert "FileRootPath=D:\\Sandbox\\Cell_01\n" in text and "[Cell_01]" in text
    assert "ForceFolder=D:\\CellApps\n" in text and "ReadFilePath=D:\\CellStage\n" in text
    got = [x.split("=", 1)[1] for x in text.splitlines() if x.startswith("ClosedFilePath=")]
    old = [x for x in old_closed_files() if not x.startswith(("C:\\Users", "C:\\P", "C:\\W"))]
    assert [x for x in got if not x.startswith("C:")] == [x for x in old if not x.startswith("C:")]
    assert not re.search(r"@[A-Z_]+@", "\n".join(x for x in text.splitlines() if x[:1] != ";"))
    assert sbieiso.check_ini_text(text) == []
    assert sbieiso.check_ini_text(TEMPLATE.replace("@NN@", "01")) != []  # unrendered: refused


def test_render_makes_every_box_once_and_no_header_unless_asked():
    text = ini(count=48)
    assert text.count("[Cell_") == 48 and text.count("; RENDER") == 0
    assert sbieiso.render(TEMPLATE, count=2, header=True).count("; RENDER") == 1
    assert "[Cell_01]" in text and "[Cell_48]" in text and "[Cell_49]" not in text
    assert sbieiso.check_ini_text(text) == []


# ---- a full C: layout ---------------------------------------------------------------------------


def closed(path, text):
    items = sbieiso.parse_sections(text)["Cell_01"]
    return any(sbieiso._glob(v, path) for k, v in items if k in {"closedfilepath", "writefilepath"})


def test_a_c_layout_passes_the_iso_check_and_d_is_closed_whole():
    text = ini(C)
    assert sbieiso.check_ini_text(text, C) == []
    assert "FileRootPath=C:\\Sandbox\\Cell_01\n" in text
    assert "ForceFolder=C:\\CellApps\n" in text and "ReadFilePath=C:\\CellStage\n" in text
    for p in ("D:\\", "D:\\Things\\x", "D:\\Backups", "D:\\CellStage\\x", "D:\\Ckx", "E:\\a"):
        assert closed(p, text), p
    assert "ClosedFilePath=D:\\a*" not in text and "ClosedFilePath=D:\\Ck" not in text
    assert "ClosedFilePath=C:\\Sandbox\\\n" in text
    for p in ("C:\\CellStage\\item\\setup.exe", "C:\\CellApps\\slug\\app.exe"):
        assert not closed(p, text), p
    for p in sbieiso.needed_readable(C):
        assert not closed(p, text), p
    assert closed("C:\\Users\\alice\\.ssh\\id_ed25519", text)
    assert closed(sbienames.load().boxd_dir + "\\config.json", text)
    assert closed("C:\\Sandbox\\Cell_02\\x", text)


def test_wrong_or_mixed_layouts_fail_the_check_both_ways():
    d_ini, c_ini = ini(), ini(C)
    assert "missing ClosedFilePath=D:\\" in "\n".join(sbieiso.check_ini_text(c_ini))  # default cfg
    assert any("D:\\Sandbox\\" in p for p in sbieiso.check_ini_text(c_ini))
    assert any("ClosedFilePath=D:\\a*" in p for p in sbieiso.check_ini_text(c_ini))
    assert any("ReadFilePath=C:\\CellStage" in p for p in sbieiso.check_ini_text(d_ini, C))
    assert any("ForceFolder=C:\\CellApps" in p for p in sbieiso.check_ini_text(d_ini, C))
    assert any("FileRootPath=C:\\Sandbox\\Cell_01" in p for p in sbieiso.check_ini_text(d_ini, C))
    assert any("ClosedFilePath=D:\\" in p for p in sbieiso.check_ini_text(d_ini, C))
    mixed = c_ini.replace("ForceFolder=C:\\CellApps", "ForceFolder=D:\\CellApps")
    assert any("ForceFolder=C:\\CellApps" in p for p in sbieiso.check_ini_text(mixed, C))
    missing = c_ini.replace("ReadFilePath=C:\\CellStage\n", "")
    assert any("missing ReadFilePath" in p for p in sbieiso.check_ini_text(missing, C))
    no_d = c_ini.replace("ClosedFilePath=D:\\\n", "")
    assert sbieiso.check_ini_text(no_d, C)[0].endswith("ClosedFilePath=D:\\")


def test_stage_on_c_and_apps_on_d_closes_d_by_first_character_but_the_named_ones():
    m = sbieroots.from_mapping(
        {"stage_root": "C:\\CellStage", "apps_root": "D:\\Apps2", "box_root": "C:\\Sandbox"}
    )
    text = ini(m)
    assert sbieiso.check_ini_text(text, m) == []
    assert not closed("D:\\Apps2\\g\\x.exe", text) and closed("D:\\Things\\x", text)
    assert (
        closed("D:\\Cx", text) and "ClosedFilePath=D:\\a*" not in text
    )  # `a` stays open, `c` is closed
    named = sbienames.load().closed_drive_names.get("c", ())
    # a name under `c` has a rule of its own only while the first character `c` is open
    assert not any(f"ClosedFilePath=D:\\{n}\n" in text for n in named)
    two = sbieroots.from_mapping(
        {"stage_root": "D:\\Cx\\a", "apps_root": "D:\\Cy\\b", "box_root": "C:\\Sandbox"}
    )
    assert all(f"ClosedFilePath=D:\\{n}\n" in ini(two) for n in named)
    assert "ClosedFilePath=D:\\c*" not in ini(two)


# ---- validation ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "CellStage",
        "\\CellStage",
        "C:",
        "C:\\",
        "C:/CellStage",
        "C:\\a\\..\\b",
        "C:\\a\\.\\b",
        "C:\\a\\\\b",
        "\\\\srv\\share\\x",
        "\\\\100.64.0.9\\items\\_quarantine",
        "A:\\CellStage",
        "B:\\CellStage",
        "1:\\CellStage",
        "C:\\CellStage\\",
        "C:\\Cell*",
        "C:\\Cell Stage.",
        "C:\\ ",
        "C:\\a b \\c",
        "C:\\Users\\alice\\CellStage",
        "c:\\users",
        "C:\\Windows\\Temp\\x",
        "C:\\Program Files (x86)\\Cell",
        "C:\\ProgramData\\cct-box\\boxd",
        "C:\\" + "a" * 130,
        5,
        None,
        ["C:\\x"],
    ],
)
def test_a_bad_root_is_refused(bad):
    raw = {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps", "box_root": "C:\\Sandbox"}
    raw["stage_root" if bad is not None else "apps_root"] = bad
    with pytest.raises(sbieroots.RootsError):
        sbieroots.from_mapping(raw)


@pytest.mark.parametrize(
    "raw",
    [
        [],
        "C:\\x",
        {"stage_root": "C:\\a", "apps_root": "C:\\a"},
        {"stage_root": "C:\\a", "apps_root": "C:\\a\\b"},
        {"stage_root": "C:\\A\\b", "apps_root": "C:\\a"},
        {"apps_root": "D:\\Sandbox\\x"},
        {"stage_root": "D:\\Sandbox", "box_root": "D:\\Sandbox"},
        {"stage_root": "C:\\a", "evil_root": "C:\\b"},
        {"stage_root": "C:\\a", 5: "C:\\b"},
    ],
)
def test_overlapping_unknown_or_malformed_blocks_are_refused(raw):
    with pytest.raises(sbieroots.RootsError):
        sbieroots.from_mapping(raw)


def test_the_config_file_carries_the_block_and_refuses_a_bad_one(tmp_path):
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"roots": {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps",
                                       "box_root": "C:\\Sandbox"}}))  # fmt: skip
    cfg = sbiecfg.load_config(str(f))
    assert cfg.roots == C and cfg.roots_error == ""
    bad_block = {"stage_root": "\\\\srv\\x", "apps_root": "C:\\CellApps", "box_root": "C:\\Boxes"}
    f.write_text(json.dumps({"roots": bad_block, "stage_cap": 5 << 30}))
    bad = sbiecfg.load_config(str(f))
    assert bad.roots is None and "stage_root" in bad.roots_error  # no layout to fall back to
    assert bad.stage_cap == 5 << 30  # the other fields still load
    f.write_text("{}")
    assert sbiecfg.load_config(str(f)).roots is None and "not configured" in (
        sbiecfg.load_config(str(f)).roots_error
    )


# ---- the startup check uses the same config -----------------------------------------------------


def test_the_startup_check_follows_config_json(tmp_path, monkeypatch):
    monkeypatch.setattr(sbienames.Names, "same_dir", lambda _self, _path: True)
    data = tmp_path / "data"
    data.mkdir()
    sb = tmp_path / "Sandboxie.ini"
    sb.write_text(ini(count=3), encoding="utf-16")
    got = sbiemain.ini_problems(str(sb), str(data))
    assert got and got[0].startswith("config.json roots: not configured")  # no block: no layout
    (data / "config.json").write_text(
        json.dumps(
            {
                "roots": {
                    "stage_root": "C:\\CellStage",
                    "apps_root": "C:\\CellApps",
                    "box_root": "C:\\Sandbox",
                }
            }
        )
    )
    assert any("missing" in p for p in sbiemain.ini_problems(str(sb), str(data)))  # D: ini, C: cfg
    sb.write_text(ini(C, 3), encoding="utf-16")
    assert sbiemain.ini_problems(str(sb), str(data)) == []
    (data / "config.json").write_text(json.dumps({"roots": {"box_root": "C:\\Windows\\Sb"}}))
    got = sbiemain.ini_problems(str(sb), str(data))
    assert got == ["config.json roots: stage_root is missing (a block names all three)"]


# ---- the flow, the launch and the firewall follow the roots -------------------------------------


def test_install_and_launch_use_the_c_layout(tmp_path):
    cfg = sbiecfg.BoxdConfig(roots=C)
    runner = Run(tmp_path / "boxroot", write=[f"drive/C/CellApps/{IID}/a.exe"])
    inst, p = mk(tmp_path, config=cfg, runner=runner)
    got = inst.install(ITEM, "Cell_01", "auto")
    assert got["ok"] is True, got
    assert got["target"] == f"C:\\CellApps\\{IID}"
    assert any(f"C:\\CellStage\\{IID}" in " ".join(c[1]) for c in runner.calls)
    base = tmp_path / "boxroot" / "drive" / "C" / "CellApps" / IID
    assert (base / "a.exe").is_file()
    sub = tmp_path / "boxroot" / "drive" / "C" / "CellApps" / "g" / "bin"
    sub.mkdir(parents=True)
    (sub / "app.exe").write_bytes(b"x")
    assert inst.launch("Cell_01", "g/bin/app.exe") == {"ok": True, "pids": [7]}
    assert runner.calls[-1][1] == ["C:\\CellApps\\g\\bin\\app.exe"]
    assert p["firewall"].rules[-2][1] == "C:\\CellApps\\g\\bin\\app.exe"


@pytest.mark.parametrize(
    ("exe", "why_c", "why_d"),
    [
        ("C:\\Sandbox\\Cell_01\\drive\\C\\CellApps\\g\\a.exe", None, "outside_cell_roots"),
        ("C:\\CellStage\\ab\\a.exe", None, "outside_cell_roots"),
        ("C:\\CellApps\\g\\a.exe", None, "outside_cell_roots"),
        ("D:\\Sandbox\\Cell_01\\a.exe", "outside_cell_roots", None),
        ("D:\\CellApps\\g\\a.exe", "outside_cell_roots", None),
        ("C:\\Sandbox\\Cell_02\\a.exe", "outside_cell_roots", "outside_cell_roots"),
        ("C:\\CellAppsX\\a.exe", "outside_cell_roots", "outside_cell_roots"),
        ("C:\\CellApps", "outside_cell_roots", "outside_cell_roots"),
    ],
)
def test_the_firewall_request_rule_follows_the_roots(exe, why_c, why_d):
    assert sbieflow.fw_request_refusal("Cell_01", exe, C) == why_c
    assert sbieflow.fw_request_refusal("Cell_01", exe, sbieroots.DEFAULT_ROOTS) == why_d
    with pytest.raises(TypeError):  # roots is required: no built-in layout to fall back to
        sbieflow.fw_request_refusal("Cell_01", exe)  # type: ignore[call-arg]


def test_the_spool_firewall_uses_its_roots(tmp_path):
    fw = sbieflow.SpoolFirewall(str(tmp_path), lambda: None, roots=C)
    with pytest.raises(OSError, match="outside_cell_roots"):
        fw.block("Cell_01", "D:\\CellApps\\g\\a.exe")


# ---- the render CLI -----------------------------------------------------------------------------


def run_cli(*argv):
    out = []
    return sbieiso.main(list(argv), out.append), "".join(out)


def test_the_render_cli_prints_the_ini_for_given_roots():
    tpl = str(ETC / "Cell.ini.template")
    rc, text = run_cli("render", tpl, "--stage", "C:\\CellStage", "--apps", "C:\\CellApps",
                       "--box", "C:\\Sandbox", "--count", "3", "--sid", SID)  # fmt: skip
    assert rc == 0 and text == ini(C, 3)
    rc, text = run_cli("render", tpl, "--count", "1", "--sid", SID)
    assert rc == 0 and text == ini(count=1)
    rc, text = run_cli("render", tpl, "--count", "1")  # no sid: nothing half filled comes out
    assert rc == 2 and text == "render: not filled in: @USERSID@ (@USERSID@ needs --sid)"


def test_the_render_cli_refuses_bad_roots_templates_and_verbs(tmp_path):
    tpl = str(ETC / "Cell.ini.template")
    rc, text = run_cli("render", tpl, "--stage", "C:\\CellStage")
    assert rc == 2 and text.startswith("render: --stage, --apps and --box go together")
    rc, text = run_cli("render", tpl, "--stage", "\\\\srv\\x", "--apps", "C:\\CellApps",
                       "--box", "C:\\Boxes")  # fmt: skip
    assert rc == 2 and text.startswith("render: stage_root")
    assert run_cli("render", tpl, "--sid", "S-1-5-21-1")[1].startswith("render: sid")
    rc, text = run_cli("render", str(tmp_path / "none"))
    assert rc == 2 and text.startswith("render: ")
    rc, text = run_cli("delete", tpl)
    assert rc == 2 and text.startswith("render: ")


# ---- the firewall helper and the docs -----------------------------------------------------------


def test_the_helper_reads_its_roots_from_a_file_next_to_it_not_from_the_request():
    text = (ETC / "CellFirewall-helper.ps1").read_text()
    code = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    assert "Join-Path $PSScriptRoot 'CellFirewall-roots.json'" in code
    # no built-in layout: a missing file refuses every request and fails the task (boxd's own rule)
    assert "'D:\\CellStage'" not in code and "'D:\\Sandbox'" not in code
    assert "return 'no_roots_file'" in code and "$roots -eq 'no_roots_file'" in code
    assert "exit 1" in code and "[Console]::Error.WriteLine" in code and "fwroots --config" in code
    assert "return $null" in code and "'bad_roots_config'" in code
    assert "D:\\\\Sandbox" not in code and "$r.stage" not in code and "$r.roots" not in code
    for key in ("box_root", "stage_root", "apps_root"):
        assert f"$esc.{key}" in code
    assert "[regex]::Escape" in code and "-contains '..'" in code
    doc = (Path(__file__).resolve().parent.parent / "docs" / "SBIE-ROOTS.md").read_text()
    for needle in (
        "config.json", "CellFirewall-roots.json", "python -m plugins.sbie.sbieiso render",
                   "C:\\CellStage", "C:\\CellApps", "C:\\Sandbox", "box_config_open"):  # fmt: skip
        assert needle in doc, needle
