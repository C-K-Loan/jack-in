"""W2b: downloaded archives (pinned 7-Zip in the box), multi-part sets, two-pass install, odd names,
caps, and the `deps` block of `status`. Fakes only; nothing runs 7-Zip or Windows."""

from __future__ import annotations

import json
import os

import pytest
from test_sbie_w2 import FC, FCX, FIX, FW, Appr, Checker, tree

from plugins.sbie import sbiearch, sbiecfg, sbieflow, sbieinstall, sbieitems, sbieroots
from plugins.sbie.sbiebox import Boxd
from plugins.sbie.sbieflow import Installer, RunResult

GiB = 1 << 30
PINS = {"7z.exe": "a" * 64, "7z.dll": "b" * 64}
SETUP = FIX["inno"]
APP_EXE = b"MZ" + b"\0" * 64  # no installer signature: a portable program's exe


# the real head of a `7z l -slt` log (RC12 log, step 4, 26.06): `Type = ` proves a listing
LISTING = (
    "7-Zip 26.06 (x64)\n\nScanning the drive for archives:\n--\nPath = C:\\x\\app.7z\nType = 7z\n"
)

UNEXPECTED_END = (
    "ERROR: x.7z.001\nOpen ERROR: Cannot open the file as [7z] archive\nUnexpected end of archive"
)


class Unp:
    """Fake boxed 7-Zip: `levels[i]` = files the i-th extract writes into the box."""

    def __init__(self, root, levels=(), listing=(0, LISTING + "Size = 10\n"), x_code=0):
        self.root, self.levels, self.listing, self.x_code = root, list(levels), listing, x_code
        self.calls: list[tuple] = []

    def list(self, box, view, tag):
        self.calls.append(("l", view, tag))
        return self.listing

    def extract(self, box, view, dest, tag):
        self.calls.append(("x", view, dest, tag))
        files = self.levels.pop(0) if self.levels else {}
        tree(sbiearch.box_host_path(str(self.root), dest), files)
        return self.x_code


class Run:
    def __init__(self, root, code=0):
        self.root, self.code, self.calls = root, code, []

    def box_root(self, box):
        return str(self.root)

    def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
        self.calls.append((argv, wait))
        return RunResult(self.code, False, [7])


def boxd(**kw):
    """A config with a roots block (boxd refuses to start without one)."""
    return sbiecfg.BoxdConfig(roots=sbieroots.DEFAULT_ROOTS, **kw)


def sha_fake(path):
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return PINS.get(name) or "h:" + str(hash(open(path, "rb").read()))


def mk(tmp_path, files, *, unp=True, levels=(), fcx=None, free=10**15, cfg=None, **kw):
    src = tmp_path / "q"
    tree(src / "2026-12-17-g", files)
    root = tmp_path / "br"
    parts = {
        "checker": Checker(),
        "approvals": Appr(),
        "first_contact": fcx or FCX(tmp_path, list(levels)),
        "firewall": FW(),
        "runner": Run(root),
    }
    unpacker = kw.pop("unpacker", None) or Unp(root, levels)
    sha_of = kw.pop("sha_of", sha_fake)
    parts.update(kw)
    inst = Installer(
        source=str(src),
        stage_root=str(tmp_path / "stage"),
        out_root=str(tmp_path / "out"),
        config=cfg or sbiecfg.BoxdConfig(sevenzip_sha256=PINS, roots=sbieroots.DEFAULT_ROOTS),
        make_unpacker=(lambda log: unpacker) if unp else None,
        sha_of=sha_of,
        free_of=lambda _p: free,
        **parts,
    )
    return inst, parts, unpacker


IID = sbieitems.item_id("2026-12-17-g")


def run(inst, mode="auto"):
    return inst.install("2026-12-17-g", "Cell_01", mode)


# ---- archive names and volume sets --------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["a.7z", "a.ZIP", "a.iso", "a.rar", "a.7z.001", "a.zip.002", "a.r00", "a.R12"]
)
def test_every_archive_kind_is_detected_as_archive(name):
    assert sbiearch.is_archive_name(name)
    assert sbieinstall.detect(b"x", b"", name) == "archive"


def test_non_archives_and_the_7z_self_extractor():
    assert not sbiearch.is_archive_name("setup.exe") and not sbiearch.is_archive_name("a.r1")
    assert sbieinstall.detect(b"MZ" + b"7z\xbc\xaf\x27\x1c", b"", "x.exe") == "sfx7z"
    assert sbieinstall.detect(b"MZ" + b"7z\xbc\xaf\x27\x1c", b"", "x.bin") == "archive"
    assert "archive" not in sbieinstall.FLAGS  # no 7z argv from the table: the boxed console only


def sets(**files):
    return {s.first: s for s in sbiearch.archive_sets(files)}


def test_single_archives_and_part_sets():
    got = sbiearch.archive_sets({"a.zip": 3, "b.iso": 4, "d/c.rar": 5})
    assert [(s.first, s.complete, s.size) for s in got] == [
        ("a.zip", True, 3),
        ("b.iso", True, 4),
        ("d/c.rar", True, 5),
    ]
    for fmt in ("g.part{}.rar", "g.part0{}.rar", "g.part00{}.rar"):
        got = sbiearch.archive_sets({fmt.format(n): 10 for n in (3, 1, 2)})
        assert [(s.first, s.volumes, s.complete, s.size) for s in got] == [
            (fmt.format(1), tuple(fmt.format(n) for n in (1, 2, 3)), True, 30)
        ]


def test_old_style_rar_and_split_sets():
    got = sbiearch.archive_sets({"x.rar": 1, "x.r00": 2, "x.r01": 4, "x.7z.002": 8, "x.7z.001": 16})
    by = {s.first: s for s in got}
    assert by["x.rar"].volumes == ("x.rar", "x.r00", "x.r01") and by["x.rar"].complete
    assert by["x.7z.001"].volumes == ("x.7z.001", "x.7z.002") and by["x.7z.001"].complete
    assert len(got) == 2  # x.rar is NOT also listed on its own
    assert sets(**{"d/a.zip.001": 1, "d/a.zip.002": 1})["d/a.zip.001"].complete


@pytest.mark.parametrize(
    "files",
    [
        {"g.part1.rar": 1, "g.part3.rar": 1},  # gap
        {"g.part2.rar": 1, "g.part3.rar": 1},  # first volume missing
        {"x.rar": 1, "x.r01": 1},  # .r00 missing
        {"x.r00": 1, "x.r01": 1},  # x.rar missing
        {"x.7z.001": 1, "x.7z.003": 1},
        {"x.zip.002": 1},
        {"a/g.part1.rar": 1, "b/g.part2.rar": 1},  # volumes in different folders
    ],
)
def test_a_missing_volume_makes_the_set_incomplete(files):
    assert not all(s.complete for s in sbiearch.archive_sets(files))
    with pytest.raises(sbieitems.StageError, match="archive_incomplete"):
        sbieitems.pick_installer({k: {"size": v} for k, v in files.items()})


# ---- where the installer is (lanes: nesting) ----------------------------------------------------


def test_pick_order_top_setup_then_nested_setup_then_largest_then_archive():
    pick = sbieitems.pick_installer
    flat = {"setup.exe": 5, "Goodies/setup_extras.exe": 99, "app.exe": 50, "x.zip": 500}
    assert pick({k: {"size": v} for k, v in flat.items()}).rel == "setup.exe"
    nested = {"Goodies/Setup2.exe": 9, "a/b/install.msi": 3, "big.exe": 90}
    assert pick({k: {"size": v} for k, v in nested.items()}).rel == "Goodies/Setup2.exe"
    only_deep = {"a/b/install.msi": 3, "a/setup.exe": 3, "big.exe": 90}
    assert pick({k: {"size": v} for k, v in only_deep.items()}).rel == "a/setup.exe"  # shallowest
    assert pick({"b.exe": {"size": 1}, "c.msi": {"size": 7}}).rel == "c.msi"


def test_gog_installer_with_a_goodies_folder():
    m = {
        "setup_app_1.0_(1234).exe": {"size": 5000},
        "Goodies/soundtrack/readme.exe": {"size": 99999},
        "Goodies/manual.zip": {"size": 77777},
    }
    got = sbieitems.pick_installer(m)
    assert (got.rel, got.kind) == ("setup_app_1.0_(1234).exe", "installer")


def test_setup_inside_a_folder_beats_a_larger_top_level_exe_and_archives():
    m = {"launcher.exe": {"size": 900}, "disc/Setup.exe": {"size": 5}, "a.zip": {"size": 9000}}
    assert sbieitems.pick_installer(m).rel == "disc/Setup.exe"


def test_multipart_rar_under_disc_app_rar_picks_the_first_volume_only():
    base = "disc/app/rar/"
    m = {f"{base}g.part{n}.rar": {"size": 100} for n in (3, 1, 2)}
    m["disc/readme.txt"] = {"size": 1}
    got = sbieitems.pick_installer(m)
    assert got.kind == "archive" and got.rel == base + "g.part1.rar"
    assert got.volumes == tuple(f"{base}g.part{n}.rar" for n in (1, 2, 3))


def test_top_level_exe_beats_archives_and_deeper_exes_are_not_installers():
    m = {"a/b/launcher.exe": {"size": 9}, "app.exe": {"size": 5}, "x.7z": {"size": 50}}
    assert sbieitems.pick_installer(m) == sbieitems.Pick("app.exe", "fallback")
    m = {"a/b/launcher.exe": {"size": 9}, "x.7z": {"size": 50}}
    assert sbieitems.pick_installer(m).rel == "x.7z"  # an exe below the top is not an installer


def test_depth_is_bounded_at_three_folders_and_empty_means_none():
    assert sbieitems.pick_installer({"a/b/c/d/setup.exe": {"size": 9}}) is None
    assert sbieitems.pick_installer({"a/b/c/setup.exe": {"size": 9}}).rel == "a/b/c/setup.exe"
    assert sbieitems.pick_installer({"readme.txt": {"size": 9}}) is None


def test_the_nearest_largest_archive_set_wins():
    m = {"big.zip": {"size": 1000}, "sub/huge.zip": {"size": 9999}, "small.zip": {"size": 1}}
    assert sbieitems.pick_installer(m).rel == "big.zip"  # shallowest, then largest


def test_portable_tree_picks_setup_then_msi_then_largest_exe_then_archive():
    pick = sbieitems.pick_installer
    base = {"data/a.exe": {"size": 7}, "app.exe": {"size": 3}}
    assert pick(base, portable=True) == sbieitems.Pick("data/a.exe", "fallback")
    assert pick({**base, "x/p.msi": {"size": 1}}, portable=True) == sbieitems.Pick(
        "x/p.msi", "installer"
    )
    assert pick({**base, "x/Install.exe": {"size": 1}}, portable=True).kind == "installer"
    assert pick({"in.zip": {"size": 1}}, portable=True).kind == "archive"


# ---- 7-Zip listing verdicts and the boxed console ------------------------------------------------


@pytest.mark.parametrize(
    ("code", "text", "want"),
    [
        (0, LISTING + "Size = 5\nSize = 7\nPhysical Size = 99\n", ("", 12)),
        # the REAL RC12 strings (live log step 4 diag, pinned 26.06, boxd's cmd form)
        (
            255,
            "Enter password (will not be echoed):",
            ("archive_password", 0),
        ),  # pw7z, encrypted headers
        (0, "Path = a.zip\nType = zip\nEncrypted = +\n", ("archive_password", 0)),  # pwzip
        (
            0,
            UNEXPECTED_END,
            ("archive_incomplete", 0),
        ),
        (
            2,
            UNEXPECTED_END,
            ("archive_incomplete", 0),
        ),
        (0, "Type = Split\nVolumes = 3\nSize = 1636329\nEncrypted = -\n", ("", 1636329)),  # 7zsplit
        (2, "ERROR: Wrong password", ("archive_password", 0)),
        (2, "Missing volume : g.part2.rar", ("archive_incomplete", 0)),
        (2, "Cannot find volume g.part3.rar", ("archive_incomplete", 0)),
        # FAIL CLOSED (log W2b-Y): the redirect that never ran (exit 1, no log), cmd's own text, a
        # timeout, a warning exit, an empty or Type-less log are all `listing_failed`, never OK
        (1, "", ("listing_failed", 0)),
        (1, "Access is denied.\n", ("listing_failed", 0)),
        (1, LISTING, ("listing_failed", 0)),
        (2, "Headers Error", ("listing_failed", 0)),
        (None, "", ("listing_failed", 0)),
        (None, LISTING, ("listing_failed", 0)),
        (0, "", ("listing_failed", 0)),
        (0, "   \n", ("listing_failed", 0)),
        (0, "Size = 5\n", ("listing_failed", 0)),
    ],
)
def test_parse_listing(code, text, want):
    assert sbiearch.parse_listing(code, text) == want


def test_safe_arg_refuses_what_cmd_would_interpret():
    assert sbiearch.safe_arg("D:\\CellStage\\x\\a b (1)\\g.part1.rar")
    for bad in ("a&b", "a%PATH%", "a^b", "a!b", 'a"b', "a\nb", ""):
        assert not sbiearch.safe_arg(bad)


def test_box_host_path_and_unpacker_builds_boxed_argv(tmp_path):
    assert sbiearch.box_host_path("/r", "D:\\CellApps\\g\\x.txt") == "/r/drive/D/CellApps/g/x.txt"

    class R:
        def __init__(self, timed_out=False, text="Type = 7z\nSize = 3"):
            self.calls, self.timed_out, self.text = [], timed_out, text

        def box_root(self, box):
            return str(tmp_path)

        def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
            self.calls.append((box, argv, timeout, wait, capture))
            if self.text is not None:
                p = sbiearch.box_host_path(str(tmp_path), capture)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as fh:
                    fh.write(self.text)
            return RunResult(0, self.timed_out, [])

    r = R()
    u = sbiearch.BoxUnpacker(r, "C:\\7z\\7z.exe", "D:\\CellApps\\g\\_log", 99)
    assert u.list("Cell_01", "D:\\a.zip", "l1") == (0, "Type = 7z\nSize = 3")
    assert r.calls[0] == (
        "Cell_01",
        ["C:\\7z\\7z.exe", "l", "-slt", "-y", "-bd", "D:\\a.zip"],
        99,
        True,
        "D:\\CellApps\\g\\_log\\l1-list.txt",
    )
    assert u.extract("Cell_01", "D:\\a.zip", "D:\\o", "x1") == 0
    assert r.calls[1][1][1:] == ["x", "-y", "-bd", "-aoa", "-oD:\\o", "D:\\a.zip"]
    assert r.calls[1][4].endswith("x1-x.txt")
    r2 = R(timed_out=True, text=None)  # a timeout, and a log that never appeared
    u2 = sbiearch.BoxUnpacker(r2, "7z", "D:\\l", 1)
    assert u2.list("Cell_01", "D:\\a.zip", "t") == (None, "")


# ---- the flow: archives, two passes ------------------------------------------------------------


def test_zip_with_setup_exe_is_unpacked_in_the_box_then_installed(tmp_path):
    inst, p, unp = mk(
        tmp_path,
        {"app.zip": b"PK", "readme.txt": b"x"},
        levels=[{"disc/setup.exe": SETUP, "disc/data.bin": b"d"}],
    )
    rep = run(inst)
    assert rep["ok"] and rep["verdict"] == "installed" and rep["kind"] == "inno"
    assert [c[0] for c in unp.calls] == ["l", "x"]
    assert unp.calls[0][1] == f"D:\\CellStage\\{IID}\\app.zip"
    assert unp.calls[1][2] == f"D:\\CellApps\\{IID}\\_x1"
    # first contact: the guest unpacks with the pinned console (read-only), then runs the setup
    assert p["first_contact"].xcalls == [
        (str(tmp_path / "stage" / IID), "app.zip", sbiecfg.DEFAULT_SEVENZIP_DIR)
    ]
    assert p["first_contact"].calls[-1][0] == "disc/setup.exe"
    argv = p["runner"].calls[0][0]
    assert argv[0] == f"D:\\CellApps\\{IID}\\_x1\\disc\\setup.exe" and "/VERYSILENT" in argv
    assert rep["target"] == f"D:\\CellApps\\{IID}"
    assert any(r[1].endswith("\\_x1\\disc\\setup.exe") for r in p["firewall"].rules)


@pytest.mark.parametrize("name", ["g.7z", "g.iso", "g.rar", "g.7z.001"])
def test_every_archive_kind_runs_through_the_same_path(tmp_path, name):
    files = {name: b"x"}
    if name.endswith(".001"):
        files = {"g.7z.001": b"x", "g.7z.002": b"y"}
    inst, p, unp = mk(tmp_path, files, levels=[{"setup.exe": SETUP}])
    rep = run(inst)
    assert rep["verdict"] == "installed"
    assert unp.calls[0][1].endswith("\\" + sorted(files)[0])  # the first volume only


def test_multipart_rar_under_disc_app_rar_only_the_first_volume_goes_to_7zip(tmp_path):
    files = {f"disc/app/rar/g.part{n}.rar": b"r" for n in (1, 2, 3)}
    inst, p, unp = mk(tmp_path, files, levels=[{"setup.exe": SETUP}])
    assert run(inst)["verdict"] == "installed"
    assert unp.calls[0][1] == f"D:\\CellStage\\{IID}\\disc\\app\\rar\\g.part1.rar"
    assert p["first_contact"].xcalls[0][1] == "disc/app/rar/g.part1.rar"


def test_missing_volume_is_archive_incomplete_before_anything_runs(tmp_path):
    files = {"g.part1.rar": b"r", "g.part3.rar": b"r"}
    inst, p, unp = mk(tmp_path, files)
    assert run(inst) == {"ok": False, "error": "archive_incomplete"}
    assert unp.calls == [] and p["runner"].calls == []


def test_a_volume_that_7zip_says_is_missing_is_incomplete_too(tmp_path):
    inst, _, unp = mk(
        tmp_path, {"g.part1.rar": b"r"}, unpacker=Unp(tmp_path, listing=(2, "Missing volume"))
    )
    assert run(inst)["error"] == "archive_incomplete"


def test_password_protected_archive_is_refused_and_never_extracted(tmp_path):
    unp = Unp(tmp_path / "br", listing=(2, "Wrong password"))
    inst, p, _ = mk(tmp_path, {"g.zip": b"PK"}, unpacker=unp)
    assert run(inst) == {"ok": False, "error": "archive_password"}
    assert [c[0] for c in unp.calls] == ["l"] and p["first_contact"].xcalls == []


def test_unreadable_archive_and_failed_extraction(tmp_path):
    inst, _, _ = mk(tmp_path, {"g.zip": b"x"}, unpacker=Unp(tmp_path, listing=(2, "Headers Error")))
    assert run(inst)["error"] == "listing_failed"
    inst, _, _ = mk(tmp_path / "b", {"g.zip": b"x"}, unpacker=Unp(tmp_path / "b", x_code=2))
    assert run(inst)["error"] == "extract_failed"


def test_portable_app_is_reported_as_extracted_with_a_listing(tmp_path):
    files = {"g.zip": b"PK"}
    inst, p, _ = mk(
        tmp_path,
        files,
        levels=[{"App/app.exe": APP_EXE, "App/data/a.pak": b"x" * 40, "App/readme.txt": b"r"}],
    )
    rep = run(inst)
    assert rep["verdict"] == "extracted" and rep["kind"] == "extracted" and rep["ok"]
    assert rep["files"][0] == f"{IID}/_x1/App/app.exe"  # exes first; relative to the install root
    assert rep["files"][1] == f"{IID}/_x1/App/data/a.pak" and not rep["truncated"]
    assert rep["target"] == f"D:\\CellApps\\{IID}" and rep["sha256"]
    assert p["runner"].calls == []  # nothing was started: the agent launches it


def test_extracted_listing_is_capped(tmp_path):
    many = {f"d/f{n:04}.dat": b"x" for n in range(sbieflow.LIST_FILES_MAX + 5)}
    inst, _, _ = mk(tmp_path, {"g.zip": b"PK"}, levels=[many])
    rep = run(inst)
    assert len(rep["files"]) == sbieflow.LIST_FILES_MAX and rep["truncated"]


def test_nothing_runnable_inside_is_extracted_with_the_folder_listing(tmp_path):
    inst, _, _ = mk(tmp_path, {"g.zip": b"PK"}, levels=[{"a.txt": b"x"}])
    assert run(inst)["files"] == [f"{IID}/_x1/a.txt"]
    inst, _, _ = mk(tmp_path / "e", {"g.zip": b"PK"}, levels=[{}])
    assert run(inst)["files"] == []


def test_a_zip_inside_a_zip_is_followed_one_more_level(tmp_path):
    inst, p, unp = mk(
        tmp_path,
        {"outer.zip": b"PK"},
        levels=[{"inner.zip": b"PK2"}, {"setup.exe": SETUP}],
    )
    rep = run(inst)
    assert rep["verdict"] == "installed"
    assert [c[0] for c in unp.calls] == ["l", "x", "l", "x"]
    assert unp.calls[2][1] == f"D:\\CellApps\\{IID}\\_x1\\inner.zip"
    assert unp.calls[3][2] == f"D:\\CellApps\\{IID}\\_x2"
    # the guest's second pass worked on the guest's own first-pass tree
    assert p["first_contact"].xcalls[1][0] == str(tmp_path / "fc1")
    assert p["first_contact"].calls[-1][0] == "setup.exe"


def test_a_third_archive_level_is_not_followed(tmp_path):
    inst, _, unp = mk(
        tmp_path,
        {"a.zip": b"PK"},
        levels=[{"b.zip": b"PK"}, {"c.zip": b"PK"}],
    )
    rep = run(inst)
    assert rep["verdict"] == "extracted" and rep["files"] == [f"{IID}/_x2/c.zip"]
    assert [c[0] for c in unp.calls] == ["l", "x", "l", "x"]


def test_nested_multipart_with_a_missing_volume_refuses(tmp_path):
    inst, _, _ = mk(tmp_path, {"a.zip": b"PK"}, levels=[{"g.part1.rar": b"1", "g.part3.rar": b"3"}])
    assert run(inst)["error"] == "archive_incomplete"


def test_a_7z_self_extractor_exe_is_an_installer_with_silent_flags_not_an_archive(tmp_path):
    # RC7 live log H: 7z2606-x64.exe (7z signature) was unpacked with a `7z` that WSB does not have
    sfx = b"MZ" + b"\0" * 8 + b"7z\xbc\xaf\x27\x1c"
    inst, p, unp = mk(tmp_path, {"7z2606-x64.exe": sfx})
    rep = run(inst)
    assert rep["verdict"] == "installed" and rep["kind"] == "sfx7z" and unp.calls == []
    target = f"D:\\CellApps\\{IID}"
    assert p["runner"].calls[0][0] == [
        f"D:\\CellStage\\{IID}\\7z2606-x64.exe",
        "/S",
        f"/D={target}",
    ]
    assert p["first_contact"].calls == [
        ("7z2606-x64.exe", ["C:\\In\\7z2606-x64.exe", "/S", "/D=C:\\Target"])
    ]  # the WSB guest command carries the same flags


def test_a_nested_7z_sfx_fallback_exe_is_the_extracted_portable_app(tmp_path):
    sfx = b"MZ" + b"\0" * 8 + b"7z\xbc\xaf\x27\x1c"
    inst, p, _ = mk(tmp_path, {"g.zip": b"PK"}, levels=[{"data/big.exe": sfx}])
    rep = run(inst)
    assert rep["verdict"] == "extracted" and p["runner"].calls == []


def test_fallback_exe_with_an_installer_signature_runs_and_manual_mode_does_not_wait(tmp_path):
    inst, p, _ = mk(tmp_path, {"g.zip": b"PK"}, levels=[{"data/big.exe": SETUP}])
    assert run(inst)["kind"] == "inno"
    inst, p, _ = mk(tmp_path / "m", {"g.zip": b"PK"}, levels=[{"setup.exe": APP_EXE}])
    rep = run(inst, "manual")
    assert rep["verdict"] == "manual_started" and p["runner"].calls[0][1] is False


@pytest.mark.parametrize(
    ("kw", "err", "detail"),
    [
        ({"unp": False}, "sevenzip_untrusted", "unpinned"),
        ({"cfg": boxd()}, "sevenzip_untrusted", "unpinned"),
        (
            {"cfg": boxd(sevenzip_sha256={"7z.exe": "a" * 64})},
            "sevenzip_untrusted",
            "unpinned",
        ),
        (
            {"cfg": boxd(sevenzip_sha256={**PINS, "7z.dll": "c" * 64})},
            "sevenzip_untrusted",
            "mismatch",
        ),
    ],
)
def test_the_7zip_console_must_be_pinned_and_match(tmp_path, kw, err, detail):
    inst, p, _ = mk(tmp_path, {"g.zip": b"PK"}, **kw)
    assert run(inst) == {"ok": False, "error": err, "detail": detail}
    assert p["runner"].calls == [] and p["first_contact"].xcalls == []


def test_a_missing_7zip_file_is_refused(tmp_path):
    def gone(path):
        if path.endswith("7z.dll"):
            raise OSError
        return sha_fake(path)

    inst, _, _ = mk(tmp_path, {"g.zip": b"PK"}, sha_of=gone)
    assert run(inst) == {"ok": False, "error": "sevenzip_untrusted", "detail": "missing"}


def test_odd_volume_names_that_cmd_would_interpret_are_refused(tmp_path):
    inst, _, unp = mk(tmp_path, {"a&b.zip": b"PK"})
    assert run(inst) == {"ok": False, "error": "archive_odd_name"}
    assert unp.calls == []


def test_unpacking_needs_room_on_d_and_respects_the_cap(tmp_path):
    cfg = boxd(sevenzip_sha256=PINS)
    inst, _, unp = mk(
        tmp_path,
        {"g.zip": b"PK"},
        unpacker=Unp(tmp_path, listing=(0, LISTING + f"Size = {cfg.min_free}\n")),
        free=cfg.min_free * 2 + 4,
    )
    assert run(inst)["error"] == "disk_low"  # 2 copies of the unpacked bytes would leave < floor
    inst, _, _ = mk(
        tmp_path / "c",
        {"g.zip": b"PK"},
        unpacker=Unp(tmp_path / "c", listing=(0, LISTING + f"Size = {cfg.stage_cap + 1}\n")),
    )
    assert run(inst) == {"ok": False, "error": "stage_refused", "detail": "too_big"}


def test_guest_extraction_must_be_clean_and_produce_a_tree(tmp_path):
    for over in ({"out": False}, {"new_drivers": ["evil"]}, {"none": True}):
        out = over.pop("out", True)
        fcx = FCX(tmp_path / str(len(over)), [{"setup.exe": SETUP}], out=out, **over)
        inst, p, unp = mk(tmp_path / ("t" + str(id(over))), {"g.zip": b"PK"}, fcx=fcx)
        rep = run(inst)
        assert rep["error"] == "first_contact_dirty"
        assert [c[0] for c in unp.calls] == ["l"] and p["runner"].calls == []


def test_the_guest_and_the_box_must_have_unpacked_the_same_installer(tmp_path):
    fcx = FCX(tmp_path, [{"setup.exe": SETUP + b"EVIL"}])
    inst, p, _ = mk(tmp_path, {"g.zip": b"PK"}, levels=[{"setup.exe": SETUP}], fcx=fcx)
    assert run(inst) == {"ok": False, "error": "extract_mismatch"}
    assert p["runner"].calls == []


def test_the_unpacked_tree_gets_the_same_link_and_name_refusals(tmp_path):
    class LinkUnp(Unp):
        def extract(self, box, view, dest, tag):
            host = sbiearch.box_host_path(str(self.root), dest)
            tree(host, {"a.txt": b"x"})
            os.symlink(os.path.join(host, "a.txt"), os.path.join(host, "ln"))
            return 0

    inst, _, _ = mk(tmp_path, {"g.zip": b"PK"}, unpacker=LinkUnp(tmp_path / "br"))
    assert run(inst) == {"ok": False, "error": "stage_refused", "detail": "reparse_point"}


def test_the_dirty_gate_still_comes_before_any_unpacking(tmp_path):
    inst, _, unp = mk(tmp_path, {"g.zip": b"PK"}, checker=Checker("FAIL"))
    assert run(inst)["error"] == "check_failed" and unp.calls == []


# ---- scan depth, item ids and names, caps -------------------------------------------------------


def test_scan_tree_is_depth_bounded_but_still_checks_names_and_links(tmp_path):
    root = tree(tmp_path / "t", {"a/b/c/ok.exe": b"1", "a/b/c/d/deep.exe": b"2", "top.exe": b"3"})
    assert set(sbieitems.scan_tree(str(root))) == {"a/b/c/ok.exe", "top.exe"}
    (root / "a" / "b" / "c" / "ln").symlink_to(root / "top.exe")
    with pytest.raises(sbieitems.StageError, match="reparse_point"):
        sbieitems.scan_tree(str(root))


def test_too_many_entries_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(sbieitems, "MAX_ENTRIES", 2)
    root = tree(tmp_path / "t", {"a": b"1", "b": b"2", "c": b"3"})
    with pytest.raises(sbieitems.StageError, match="too_many_files"):
        sbieitems.scan_tree(str(root))


def test_odd_names_get_a_safe_display_name_and_a_stable_id(tmp_path):
    q = tmp_path / "q"
    odd = "2026-12-17-Kit (Deluxe) [v2] +DLC, Don't & Co!"
    uni = "2026-12-17-Café"
    tree(q / odd, {"setup.exe": SETUP})
    tree(q / uni, {"setup.exe": SETUP})
    (q / "2026-12-17-ctl\x01x").mkdir()
    (q / ".hidden").mkdir()
    (q / "2026-12-17-link").symlink_to(q / odd)
    (q / "file.txt").write_text("x")
    items = sbieitems.list_items(str(q))
    names = {i["name"]: i for i in items}
    assert set(names) == {odd, "2026-12-17-Caf_"}
    i = names[odd]
    assert i["id"] == sbieitems.item_id(odd) and sbieitems.item_id(odd) == i["id"]
    assert all(c.isalnum() or c in "._-" for c in str(i["id"])) and len(str(i["id"])) <= 49
    assert "dir" not in i
    assert sbieitems.item_id(uni) != sbieitems.item_id("2026-12-17-Caf_")  # same slug, other hash
    assert sbieitems.resolve_item(str(q), str(i["id"]))["dir"] == odd
    assert sbieitems.resolve_item(str(q), odd)["dir"] == odd  # the plain name still works
    assert sbieitems.resolve_item(str(q), "nope") is None
    assert sbieitems.item_id("&&&").startswith("item-")
    assert [i["name"] for i in sbieitems.list_items(str(q), limit=1)] == [odd]


def test_install_by_id_for_an_odd_name_with_odd_characters(tmp_path):
    odd = "2026-12-17-Kit (Deluxe) [v2] +DLC, Don't & Co!"
    src = tmp_path / "q"
    tree(src / odd, {"setup.exe": SETUP})
    root = tmp_path / "br"
    inst = Installer(
        source=str(src),
        stage_root=str(tmp_path / "stage"),
        out_root="o",
        checker=Checker(),
        approvals=Appr(),
        first_contact=FC(),
        firewall=FW(),
        runner=Run(root),
        free_of=lambda _p: 10**15,
        config=boxd(),
    )
    iid = sbieitems.item_id(odd)
    rep = inst.install(iid, "Cell_01", "auto")
    assert rep["verdict"] == "installed" and rep["target"] == f"D:\\CellApps\\{iid}"
    assert os.path.isdir(
        tmp_path / "stage" / iid
    )  # the staged dir carries the safe id, not the name
    assert Installer.install(inst, "nope", "Cell_01", "auto")["error"] == "no_such_item"


def test_boxd_schema_takes_the_id(tmp_path):
    from plugins.sbie import sbieschema

    assert (
        sbieschema.check_request(
            json.dumps({"verb": "install", "item": "app-ab12cd34", "box": "Cell_01"})
        )[1]
        == ""
    )
    for e in ("archive_incomplete", "archive_password", "disk_low", "sevenzip_untrusted"):
        assert e in sbieschema.ERRORS


def test_stage_cap_defaults_to_64_gib_and_the_floor_to_20_gib(tmp_path):
    assert sbieitems.STAGE_CAP == 64 * GiB == sbiecfg.DEFAULT_STAGE_CAP
    assert sbiecfg.DEFAULT_MIN_FREE == 20 * GiB == sbiecfg.BoxdConfig().min_free


def test_the_configured_cap_is_what_staging_enforces(tmp_path):
    cfg = boxd(stage_cap=1)
    inst, _, _ = mk(tmp_path, {"setup.exe": SETUP}, cfg=cfg)
    assert run(inst) == {"ok": False, "error": "stage_refused", "detail": "too_big"}


@pytest.mark.parametrize(("free", "ok"), [(20 * GiB + 5133, True), (20 * GiB + 5132, False)])
def test_disk_low_when_staging_would_leave_under_the_floor(tmp_path, free, ok):
    inst, p, _ = mk(tmp_path, {"setup.exe": SETUP, "readme.txt": b"hi"}, free=free)
    got = run(inst)
    assert got["ok"] is ok
    if not ok:
        assert got["error"] == "disk_low" and not (tmp_path / "stage").exists()


def test_free_bytes_and_sha_helpers_are_real(tmp_path):
    assert sbieflow.free_bytes(str(tmp_path / "not" / "there")) > 0
    f = tmp_path / "f"
    f.write_bytes(b"abc")
    assert sbieflow._sha256_file(str(f)).startswith("ba7816bf")


# ---- config and deps files ---------------------------------------------------------------------


def write(path, obj):
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return str(path)


def test_load_config_takes_good_fields_and_defaults_the_rest(tmp_path):
    good = {
        "stage_cap": 100 * GiB,
        "min_free": 30 * GiB,
        "sevenzip_dir": "C:\\x\\7zip",
        "sevenzip_sha256": {"7z.exe": "a" * 64, "7z.dll": "b" * 64, "evil.exe": "c" * 64},
    }
    cfg = sbiecfg.load_config(write(tmp_path / "c.json", good))
    assert (cfg.stage_cap, cfg.min_free, cfg.sevenzip_dir) == (100 * GiB, 30 * GiB, "C:\\x\\7zip")
    assert cfg.sevenzip_sha256 == PINS  # only the two pinned names
    bad = {
        "stage_cap": True,
        "min_free": 5,
        "sevenzip_dir": 3,
        "sevenzip_sha256": {"7z.exe": "no"},
    }
    got = sbiecfg.load_config(write(tmp_path / "b.json", bad))
    plain = sbiecfg.BoxdConfig()
    assert (got.stage_cap, got.min_free, got.sevenzip_dir, got.sevenzip_sha256) == (
        plain.stage_cap,
        sbiecfg.DEFAULT_MIN_FREE,
        plain.sevenzip_dir,
        {},
    )  # every junk field fell back to its default; the missing roots block only says so
    assert (
        sbiecfg.load_config(write(tmp_path / "n.json", {"sevenzip_sha256": 5})).sevenzip_sha256
        == {}
    )
    for junk in ("not json", "[1]"):
        assert sbiecfg.load_config(write(tmp_path / "j.json", junk)) == sbiecfg.BoxdConfig()
    assert sbiecfg.load_config(str(tmp_path / "missing.json")) == sbiecfg.BoxdConfig()


def test_deps_flat_object_and_list_forms(tmp_path):
    flat = {"vcredist_x64_2015_2022": "14.4x", "directx_jun2010": "9.29"}
    assert sbiecfg.read_deps(write(tmp_path / "a.json", flat)) == (flat, "")
    lst = [{"name": "net", "version": "4.8"}, {"name": "net", "version": "9"}, {"name": "x"}, 5]
    assert sbiecfg.read_deps(write(tmp_path / "b.json", lst)) == ({"net": "4.8"}, "")


def test_deps_drops_anything_unprintable_or_too_long_and_bounds_the_count(tmp_path):
    messy = {
        "ok": "1.0",
        "": "empty name",
        "long" + "x" * 64: "1",
        "v": "9" * 65,
        "uni\u00e9": "1",
        "ctl\x01": "1",
        "num": 5,
        "none": None,
        "tab": "a\tb",
    }
    assert sbiecfg.read_deps(write(tmp_path / "m.json", messy)) == ({"ok": "1.0"}, "")
    many = {f"d{i}": "1" for i in range(100)}
    got, err = sbiecfg.read_deps(write(tmp_path / "many.json", many))
    assert err == "" and len(got) == sbiecfg.DEPS_MAX == 64


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("not json", "deps_invalid"),
        ("42", "deps_invalid"),
        ('"s"', "deps_invalid"),
        ("x" * (sbiecfg.DEPS_FILE_MAX + 1), "deps_invalid"),
    ],
)
def test_deps_invalid_files_never_crash(tmp_path, content, code):
    assert sbiecfg.read_deps(write(tmp_path / "d.json", content)) == (None, code)


def test_deps_missing_and_unreadable(tmp_path):
    assert sbiecfg.read_deps(str(tmp_path / "nope.json")) == (None, "deps_missing")
    assert sbiecfg.read_deps(str(tmp_path)) == (None, "deps_unreadable")  # a directory
    bad = tmp_path / "bin.json"
    bad.write_bytes(b"\xff\xfe\xfa")
    assert sbiecfg.read_deps(str(bad)) == (None, "deps_unreadable")


def test_status_reports_deps_and_keeps_working_without_the_file(tmp_path):
    class Api:
        def boxes(self):
            return ["Cell_01", "Desktop"]

    class Locks:
        locked = staticmethod(lambda _box: False)

    def status(deps_path):
        boxd = Boxd(Api(), Locks(), [], lambda _r: None, deps_path=deps_path)
        return json.loads(boxd.handle('{"verb": "status"}'))

    good = write(tmp_path / "deps.json", {"vcredist_x64_2015_2022": "14.4x"})
    assert status(good) == {
        "ok": True,
        "version": "0.1",
        "busy": "",
        "boxes": 1,
        "deps": {"vcredist_x64_2015_2022": "14.4x"},
    }
    assert status(str(tmp_path / "gone.json"))["deps"] is None
    assert status(str(tmp_path / "gone.json"))["deps_error"] == "deps_missing"
    assert status(write(tmp_path / "bad.json", "{"))["deps_error"] == "deps_invalid"
    assert "deps" not in status(None)  # an old wiring that passes no path
