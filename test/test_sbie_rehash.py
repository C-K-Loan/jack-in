"""The staged copy is hashed again right before it runs: a change after the OK refuses."""

import stat
from pathlib import Path

import pytest
from test_sbie_w2 import ITEM, Appr, Checker, mk
from test_sbie_w2b import FCX, Run
from test_sbie_w2b import mk as mk_arch
from test_sbie_w2b import run as run_arch

from plugins.sbie import sbieitems

SETUP = {"setup.exe": b"MZ one", "bin/core.dll": b"dll"}


def _after_ok(change):
    """An OK that is followed by `change(stage_dir)`: the gap between approval and run."""

    class Late(Appr):
        def __init__(self, stage):
            super().__init__(ok=True)
            self.stage = stage

        def approved(self, item, sha):
            change(self.stage / item)
            return True

    return Late


def _install(tmp_path, change):
    approvals = _after_ok(change)(tmp_path / "stage")
    inst, parts = mk(tmp_path, dict(SETUP), checker=Checker("REVIEW"), approvals=approvals)
    return inst.install(ITEM, "Cell_01", "auto"), parts["runner"].calls


def test_an_unchanged_stage_runs(tmp_path):
    got, calls = _install(tmp_path, lambda _d: None)
    assert got.get("error") is None and got["ok"] is True
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        (lambda d: (d / "bin/core.dll").write_bytes(b"DLL"), "changed: bin/core.dll"),
        (lambda d: (d / "setup.exe").write_bytes(b"MZ other"), "changed: setup.exe"),
        (lambda d: (d / "version.dll").write_bytes(b"x"), "added: version.dll"),
        (lambda d: (d / "bin/core.dll").unlink(), "removed: bin/core.dll"),
        (
            lambda d: (d / "bin/core.dll").rename(d / "core.dll"),
            "added: core.dll; removed: bin/core.dll",
        ),
        (lambda d: (d / "link").symlink_to("setup.exe"), "reparse_point"),
    ],
)
def test_a_change_after_the_ok_refuses_the_run(tmp_path, change, detail):
    got, calls = _install(tmp_path, change)
    assert (got["ok"], got["error"], got["detail"]) == (False, "staged_changed", detail)
    assert calls == []


def test_staged_changes_edges(tmp_path, monkeypatch):
    root = tmp_path / "s"
    root.mkdir()
    (root / "a").write_bytes(b"1")
    man = sbieitems.manifest_of(str(root))
    assert sbieitems.staged_changes(str(root), man) == ""
    for i in range(sbieitems.CHANGED_MAX + 2):
        (root / f"n{i}").write_bytes(b"")
    assert sbieitems.staged_changes(str(root), man) == "added: n0, n1, n2, n3, n4 (+2 more)"
    (tmp_path / "ln").symlink_to(root)
    assert sbieitems.staged_changes(str(tmp_path / "ln"), man) == "reparse_point"
    assert sbieitems.staged_changes(str(tmp_path / "gone"), man) == "unreadable"

    def blocked(path):
        raise OSError(path)

    monkeypatch.setattr(sbieitems, "_sha_of", blocked)
    assert sbieitems.staged_changes(str(root), man).startswith("unreadable: ")


@pytest.mark.parametrize(("when", "extracts"), [("first_contact", 0), ("extract", 1)])
def test_an_archive_changed_around_the_unpack_refuses(tmp_path, when, extracts):
    archive = tmp_path / "stage" / sbieitems.item_id("2026-12-17-g") / "g.zip"

    class Late(FCX):
        def extract(self, *args):
            if when == "first_contact":
                archive.write_bytes(b"PKother")
            return super().extract(*args)

    inst, parts, unp = mk_arch(
        tmp_path, {"g.zip": b"PKzip"}, fcx=Late(tmp_path, [{}]), levels=[{"a.exe": b"MZ"}]
    )
    real = unp.extract

    def extract(*args):
        code = real(*args)
        archive.write_bytes(b"PKother")  # not reached when first contact already changed it
        return code

    unp.extract = extract
    got = run_arch(inst)
    assert (got["error"], got["detail"]) == ("staged_changed", "changed: g.zip")
    assert sum(c[0] == "x" for c in unp.calls) == extracts
    assert parts["runner"].calls == []


def test_a_new_stage_root_and_item_folder_are_private(tmp_path):
    src = tmp_path / "src"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f").write_bytes(b"1")
    dst = tmp_path / "stage" / "item"
    sbieitems.stage(str(src), str(dst))
    for path in (dst, dst.parent):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


TREE_FILES = {
    "setup.exe": b"MZ" + b"\0" * 64 + b"Inno Setup",
    "bin/a.dll": b"dll",
    "d/e/f/g/h.pak": b"p",
}


class Hooked(FCX):
    """First contact that runs `during(box_tree)` while the sandbox runs the installer."""

    during = staticmethod(lambda _box: None)
    box: Path

    def run(self, staged, exe_rel, argv, nonce):
        if argv and "7z" not in argv[0] and self.xcalls:
            self.during(self.box)
        return super().run(staged, exe_rel, argv, nonce)


def _archive(tmp_path, guest, box, during=lambda _b: None):
    iid = sbieitems.item_id("2026-12-17-g")
    fc = Hooked(tmp_path, [guest])
    fc.box = tmp_path / "br" / "drive" / "D" / "CellApps" / iid / "_x1"
    fc.during = during
    inst, parts, _ = mk_arch(tmp_path, {"g.zip": b"PKzip"}, fcx=fc, levels=[box])
    return inst, parts, fc.box


def test_an_identical_unpacked_tree_runs(tmp_path):
    inst, parts, _ = _archive(tmp_path, TREE_FILES, TREE_FILES)
    assert run_arch(inst)["ok"] is True
    assert len(parts["runner"].calls) == 1


@pytest.mark.parametrize(
    ("during", "detail"),
    [
        (lambda b: (b / "bin/a.dll").write_bytes(b"DLL"), "changed: bin/a.dll"),
        (lambda b: (b / "d/e/f/g/h.pak").write_bytes(b"q"), "changed: d/e/f/g/h.pak"),
        (lambda b: (b / "bin/a.dll").unlink(), "removed: bin/a.dll"),
        (lambda b: (b / "l").symlink_to("setup.exe"), "reparse_point: l"),
    ],
)
def test_an_unpacked_tree_changed_during_first_contact_refuses(tmp_path, during, detail):
    inst, parts, _ = _archive(tmp_path, TREE_FILES, TREE_FILES, during)
    got = run_arch(inst)
    assert (got["ok"], got["error"], got["detail"]) == (False, "extract_mismatch", detail)
    assert parts["runner"].calls == []


def test_a_dll_left_by_an_earlier_try_refuses(tmp_path):
    inst, parts, box = _archive(tmp_path, TREE_FILES, TREE_FILES)
    box.mkdir(parents=True)
    (box / "version.dll").write_bytes(b"old")
    got = run_arch(inst)
    assert (got["error"], got["detail"]) == ("extract_mismatch", "added: version.dll")
    assert parts["runner"].calls == []


def test_a_portable_app_with_a_left_over_file_is_not_answered_as_extracted(tmp_path):
    app = {"App.exe": b"MZ app"}
    inst, _, box = _archive(tmp_path, app, app)
    box.mkdir(parents=True)
    (box / "version.dll").write_bytes(b"old")
    got = run_arch(inst)
    assert (got["ok"], got["error"]) == (False, "extract_mismatch")


def test_a_runner_that_cannot_read_fails_the_install_with_the_reason(tmp_path):
    class Denied(Run):
        def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
            raise PermissionError(13, "Access is denied", argv[0])

    inst, _ = mk(tmp_path, dict(SETUP), runner=Denied(tmp_path / "boxroot"))
    got = inst.install(ITEM, "Cell_01", "auto")
    assert (got["ok"], got["error"]) == (False, "start_failed")
    assert got["detail"] == "the box could not run it: Access is denied"


def test_unpacked_changes_edges(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        (d / "Caf\u00e9.txt").write_bytes(b"1")
    assert sbieitems.unpacked_changes(str(a), str(b)) == ""
    assert sbieitems.unpacked_changes(str(a), str(tmp_path / "gone")) == "unreadable"
    (tmp_path / "ln").symlink_to(a)
    assert sbieitems.unpacked_changes(str(tmp_path / "ln"), str(b)) == "reparse_point"

    def blocked(path):
        raise PermissionError(path)

    with monkeypatch.context() as m:
        m.setattr(sbieitems.os, "scandir", blocked)  # a folder that cannot be listed
        assert sbieitems.unpacked_changes(str(a), str(b)) == "unreadable"
    monkeypatch.setattr(sbieitems, "MAX_ENTRIES", 0)
    assert sbieitems.unpacked_changes(str(a), str(b)) == "too_many_files"
