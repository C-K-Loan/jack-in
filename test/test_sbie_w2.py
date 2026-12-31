"""W2: items, staging, installer detection fixtures, the install flow with fakes, launch."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from plugins.sbie import sbiecfg, sbieflow, sbieinstall, sbieitems, sbieroots, sbieschema
from plugins.sbie.sbiebox import Boxd
from plugins.sbie.sbieflow import FileApprovals, Installer, RunResult, ScriptChecker

ITEM = "2026-12-16-app"
IID = sbieitems.item_id(ITEM)
FIX = {  # a byte fixture per installer type, signature placed inside a plausible PE-ish blob
    "inno": b"MZ" + b"\0" * 5000 + b"Inno Setup Setup Data (6.2.0)" + b"\0" * 100,
    "nsis": b"MZ" + b"\0" * 300 + b"Nullsoft Install System v3" + b"\0" * 100,
    "burn": b"MZ" + b"\0" * 64 + b".wixburn" + b"\0" * 64,
    "installshield": b"MZ" + b"\0" * 64 + b"InstallShield Setup Launcher" + b"\0" * 8,
}


def tree(root: Path | str, files: dict[str, bytes]) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)  # an empty tree is still a folder
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


class Checker:
    def __init__(self, v="PASS"):
        self.v = v

    def verdict(self, staged):
        if self.v == "raise":
            raise OSError
        return (self.v, "") if self.v in ("PASS", "REVIEW", "FAIL") else ("FAIL", self.v)


class Appr:
    def __init__(self, ok=False, fc=False):
        self.ok, self.fc = ok, fc

    def approved(self, item, sha):
        return self.ok

    def fc_approved(self, item, sha):
        return self.fc

    def write_review(self, item, sha, text):
        return f"AP\\{item}.{sha}.review.txt"


class FC:
    def __init__(self, **over):
        self.over, self.calls = over, []

    def run(self, staged, exe_rel, argv, nonce):
        self.calls.append((exe_rel, argv))
        if self.over.get("none"):
            return None
        rep = {
            "nonce": nonce,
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
        rep.update({k: v for k, v in self.over.items() if k != "none"})
        if self.over.get("badnonce"):
            rep["nonce"] = "x"
        return json.dumps(rep)


class FCX(FC):
    """First contact that also unpacks: `levels` = files of the guest's extracted tree per call."""

    def __init__(self, base, levels, out=True, **over):
        super().__init__(**over)
        self.base, self.levels, self.out, self.xcalls = base, list(levels), out, []

    def extract(self, staged, archive_rel, nonce, sevenzip_dir):
        self.xcalls.append((staged, archive_rel, sevenzip_dir))
        files = self.levels.pop(0) if self.levels else {}
        out = self.base / f"fc{len(self.xcalls)}"
        tree(out, files)
        text = self.run(staged, archive_rel, [], nonce)
        return text, (str(out) if self.out else None)


class FW:
    def __init__(self, fail=False):
        self.rules, self.fail = [], fail

    def block(self, box, exe_path):
        if self.fail:
            raise OSError("outside the cell roots")
        self.rules.append((box, exe_path))


class Run:
    def __init__(self, root, code=0, timed_out=False, write=None):
        self.root, self.code, self.timed_out, self.write = root, code, timed_out, write
        self.calls = []

    def box_root(self, box):
        return str(self.root)

    def run(self, box, argv, timeout, *, wait, capture=None, tmp=None):
        self.calls.append((box, argv, timeout, wait))
        if self.write:
            for rel in self.write:
                tree(self.root, {rel: b"x"})
        return RunResult(self.code, self.timed_out, [7])


def mk(tmp_path, files=None, source=None, **kw):
    src = tmp_path / "q"
    tree(src / "2026-12-16-app", files or {"setup.exe": FIX["inno"], "readme.txt": b"hi"})
    parts = {
        "checker": Checker(),
        "approvals": Appr(),
        "first_contact": FC(),
        "firewall": FW(),
        "runner": Run(tmp_path / "boxroot", write=[f"drive/D/CellApps/{IID}/a.exe"]),
    }
    parts.update(kw)
    parts.setdefault("free_of", lambda _p: 10**15)
    parts.setdefault("config", sbiecfg.BoxdConfig(roots=sbieroots.DEFAULT_ROOTS))
    inst = Installer(
        source=str(src) if source is None else source,
        stage_root=str(tmp_path / "stage"),
        out_root=str(tmp_path / "out"),
        **parts,
    )
    return inst, parts


@pytest.mark.parametrize(("kind", "name"), [(k, "setup.exe") for k in FIX])
def test_detect_per_installer_type_byte_fixtures(kind, name):
    assert sbieinstall.detect(FIX[kind], b"", name) == kind


def test_detect_msi_archives_and_unknown():
    assert sbieinstall.detect(sbieinstall.OLE + b"\0" * 9, b"", "a.MSI") == "msi"
    for n in ("a.7z", "a.ZIP", "a.iso"):
        assert sbieinstall.detect(b"PK", b"", n) == "archive"
    assert sbieinstall.detect(b"MZ" + b"\0" * 50, b"", "x.exe") == "manual"


def test_items_lists_plain_dirs_only(tmp_path):
    inst, _ = mk(tmp_path)
    (tmp_path / "q" / "a file.txt").write_text("x")
    (tmp_path / "q" / "bad:name").mkdir()
    (tmp_path / "q" / "link").symlink_to(tmp_path / "q" / ITEM)
    assert inst.items() == {
        "ok": True,
        "items": [
            {"id": IID, "name": ITEM, "size": len(FIX["inno"]) + 2},
            {"id": sbieitems.item_id("bad:name"), "name": "bad_name", "size": 0},
        ],
    }
    # an item holding a link is still listed (staging refuses it later)
    (tmp_path / "q" / ITEM / "ln").symlink_to(tmp_path / "q" / ITEM / "readme.txt")
    assert [i["name"] for i in inst.items()["items"]] == [ITEM, "bad_name"]


def test_an_unset_quarantine_refuses_items_and_install(tmp_path):
    # boxd with no `quarantine` in config.json: not configured, so nothing is listed or installed
    inst, parts = mk(tmp_path, source="")
    assert inst.items() == {"ok": False, "error": "quarantine_unset"}
    assert inst.install(IID, "Cell_01", "auto") == {"ok": False, "error": "quarantine_unset"}
    assert parts["runner"].calls == [] and inst.running() is None  # nothing was started
    assert "quarantine_unset" in sbieschema.ERRORS


def test_a_config_with_no_roots_block_answers_no_such_box_instead_of_raising(tmp_path):
    # boxd refuses to start on such a config (ini_problems); a verb that is reached anyway says so
    inst, parts = mk(tmp_path, config=sbiecfg.BoxdConfig())
    assert inst.launch("Cell_01", "g/bin/a.exe") == {
        "ok": False,
        "error": "no_such_box",
        "detail": "Cell_01: config.json names no roots",
    }
    assert parts["runner"].calls == []


def test_stage_hashes_copies_and_refuses_the_hostile(tmp_path):
    src = tree(tmp_path / "s", {"a/b.exe": b"abc", "c.txt": b"d"})
    man = sbieitems.stage(str(src), str(tmp_path / "d"))
    assert man["a/b.exe"]["sha256"] == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert (tmp_path / "d" / "a" / "b.exe").read_bytes() == b"abc"
    assert (
        sbieitems.stage(str(src), str(tmp_path / "d")) == man
    )  # same bytes: reused (REVIEW retry)
    (src / "c.txt").write_bytes(b"changed")
    with pytest.raises(sbieitems.StageError, match="stage_exists"):
        sbieitems.stage(str(src), str(tmp_path / "d"))
    (src / "c.txt").write_bytes(b"d")
    (src / "ln").symlink_to(src / "c.txt")
    with pytest.raises(sbieitems.StageError, match="reparse_point"):
        sbieitems.stage(str(src), str(tmp_path / "d2"))
    (src / "ln").unlink()
    (src / "x:ads").write_text("")
    with pytest.raises(sbieitems.StageError, match="odd_name"):
        sbieitems.stage(str(src), str(tmp_path / "d3"))
    (src / "x:ads").unlink()
    with pytest.raises(sbieitems.StageError, match="too_big"):
        sbieitems.stage(str(src), str(tmp_path / "d4"), cap=2)


def test_stage_cap_is_enforced_while_copying_too(tmp_path, monkeypatch):
    src = tree(tmp_path / "s", {"a.bin": b"abcd"})
    monkeypatch.setattr(
        sbieitems, "_walk", lambda s, **kw: iter([("a.bin", str(src / "a.bin"), 1)])
    )
    with pytest.raises(sbieitems.StageError, match="too_big"):
        sbieitems.stage(str(src), str(tmp_path / "d"), cap=2)


def test_read_probe_head_and_overlay(tmp_path):
    n = sbieinstall.HEAD_BYTES
    small = tmp_path / "s"
    small.write_bytes(b"abc")
    assert sbieitems.read_probe(str(small)) == (b"abc", b"")
    big = tmp_path / "b"
    big.write_bytes(b"h" * n + b"o" * 10 + b"Nullsoft")
    head, tail = sbieitems.read_probe(str(big))
    assert len(head) == n and tail.endswith(b"Nullsoft") and len(tail) == 18


def test_written_paths_maps_the_sandboxie_layout_and_outside_diff(tmp_path):
    root = tree(
        tmp_path / "box",
        {
            "drive/D/CellApps/g/a.exe": b"1",
            "drive/C/Windows/System32/drivers/evil.sys": b"1",
            "user/current/AppData/x.cfg": b"1",
            "user/all/y.dat": b"1",
            "user/other/z": b"1",
            "RegHive": b"1",
            "share/q": b"1",
            "drive/Dx": b"1",
        },
    )
    got = sbieitems.written_paths(str(root))
    assert got == {
        "D:\\CellApps\\g\\a.exe",
        "C:\\Windows\\System32\\drivers\\evil.sys",
        "%USERPROFILE%\\AppData\\x.cfg",
        "%ProgramData%\\y.dat",
        "other\\z",
        "box:\\share\\q",
        "box:\\drive\\Dx",
    }
    out = sbieitems.outside_dir_diff({"D:\\CellApps\\g\\old"}, got, "D:\\cellapps\\G")
    assert "D:\\CellApps\\g\\a.exe" not in out and "%ProgramData%\\y.dat" in out
    assert len(sbieitems.outside_dir_diff(set(), got, "D:\\none", limit=2)) == 2


@pytest.mark.parametrize(
    ("kw", "want"),
    [
        ({"exit_code": 0}, "installed"),
        ({"exit_code": None}, "installed"),
        ({"exit_code": 0, "timed_out": True}, "timeout"),
        ({"exit_code": 0, "outside": ["C:\\x\\Drivers\\a.dll"]}, "needs_driver"),
        ({"exit_code": 0, "outside": ["C:\\a.SYS"]}, "needs_driver"),
        ({"exit_code": 3010}, "needs_reboot"),
        ({"exit_code": 1603, "net": 2}, "needs_internet"),
        ({"exit_code": 1603}, "silent_failed"),
    ],
)
def test_classify(kw, want):
    base = {"exit_code": 0, "timed_out": False, "outside": [], "net": 0}
    assert sbieitems.classify(**{**base, **kw}) == want


def test_install_happy_path_runs_in_the_box_after_a_clean_windows_sandbox(tmp_path):
    inst, p = mk(tmp_path)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["ok"] and rep["verdict"] == "installed" and rep["kind"] == "inno"
    assert rep["target"] == "D:\\CellApps\\" + IID
    assert rep["outside"] == [] and rep["pids"] == [7]
    # Windows Sandbox saw the guest paths; the box saw the real ones, flags from the golden table
    assert p["first_contact"].calls[0][1][0] == "C:\\In\\setup.exe"
    box, argv, timeout, wait = p["runner"].calls[0]
    assert argv[0] == "D:\\CellStage\\" + IID + "\\setup.exe" and "/VERYSILENT" in argv
    assert timeout == 1800 and wait is True
    # a firewall rule per exact exe path: the view path AND the copy under the box root
    paths = [r[1] for r in p["firewall"].rules]
    assert paths[0] == argv[0] and paths[1].endswith(
        "\\drive\\D\\CellStage\\" + IID + "\\setup.exe"
    )


def test_manual_mode_starts_the_installer_without_flags_and_does_not_wait(tmp_path):
    inst, p = mk(tmp_path)
    rep = inst.install(ITEM, "Cell_01", "manual")
    assert rep["verdict"] == "manual_started" and rep["kind"] == "manual"
    assert p["runner"].calls[0][1] == ["D:\\CellStage\\" + IID + "\\setup.exe"]
    assert p["runner"].calls[0][3] is False


def test_install_reports_outside_writes_driver_and_timeout(tmp_path):
    run = Run(tmp_path / "br", code=0, write=["drive/C/Windows/System32/drivers/x.sys"])
    inst, _ = mk(tmp_path, runner=run)
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["verdict"] == "needs_driver"
    assert rep["outside"] == ["C:\\Windows\\System32\\drivers\\x.sys"]


def test_unknown_item_stage_refusal_and_no_installer(tmp_path):
    inst, _ = mk(tmp_path)
    assert inst.install("nope", "Cell_01", "auto")["error"] == "no_such_item"
    (tmp_path / "stage").mkdir()
    (tmp_path / "stage" / IID).mkdir()  # already staged: refused, never overwritten
    assert inst.install(ITEM, "Cell_01", "auto") == {
        "ok": False,
        "error": "stage_refused",
        "detail": "stage_exists",
    }
    inst2, _ = mk(tmp_path / "two", files={"readme.txt": b"x"})
    assert inst2.install(ITEM, "Cell_01", "auto")["error"] == "no_installer"


@pytest.mark.parametrize(
    ("verdict", "approved", "want"),
    [
        ("PASS", False, None),
        ("FAIL", False, "check_failed"),
        ("raise", False, "check_failed"),
        ("REVIEW", False, "needs_review_ok"),
        ("REVIEW", True, None),
    ],
)
def test_check_untrusted_gate(tmp_path, verdict, approved, want):
    inst, p = mk(tmp_path, checker=Checker(verdict), approvals=Appr(approved))
    rep = inst.install(ITEM, "Cell_01", "auto")
    if want:
        assert rep["error"] == want and p["runner"].calls == [] and p["first_contact"].calls == []
    else:
        assert rep["ok"]


@pytest.mark.parametrize(
    "over",
    [
        {"none": True},
        {"badnonce": True},
        {"timed_out": True},
        {"new_drivers": ["evil"]},
        {"new_services": ["s"]},
        {"new_tasks": ["t"]},
        {"autoruns": ["r"]},
        {"defender_detections": 1},
        {"survivors": 2},
    ],
)
def test_only_a_clean_windows_sandbox_unlocks_the_box(tmp_path, over):
    inst, p = mk(tmp_path, first_contact=FC(**over))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["error"] == "first_contact_dirty"
    assert p["runner"].calls == [] and p["firewall"].rules == []


def test_dirty_report_is_summarised_but_an_invalid_one_says_so(tmp_path):
    inst, _ = mk(tmp_path, first_contact=FC(new_drivers=["evil"]))
    assert inst.install(ITEM, "Cell_01", "auto")["report"]["new_drivers"] == ["evil"]
    inst, _ = mk(tmp_path / "x", first_contact=FC(none=True))
    bad = inst.install(ITEM, "Cell_01", "auto")["report"]
    assert bad["valid"] is False and bad["reason"] == "no_report"


def test_net_attempts_make_a_failed_install_needs_internet(tmp_path):
    inst, _ = mk(tmp_path, first_contact=FC(net_attempts=3), runner=Run(tmp_path / "r", code=1603))
    assert inst.install(ITEM, "Cell_01", "auto")["verdict"] == "needs_internet"


def test_firewall_refusal_stops_before_anything_runs(tmp_path):
    inst, p = mk(tmp_path, firewall=FW(fail=True))
    rep = inst.install(ITEM, "Cell_01", "auto")
    assert rep["error"] == "firewall_failed" and p["runner"].calls == []


def test_one_install_at_a_time(tmp_path):
    inst, _ = mk(tmp_path)
    assert inst.lock.acquire(blocking=False)
    assert inst.install(ITEM, "Cell_01", "auto") == {"ok": False, "error": "busy"}


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[1]",
        json.dumps({"nonce": "n", "new_services": "x"}),
        json.dumps(
            {"nonce": "n", "new_services": [1], "new_drivers": [], "new_tasks": [], "autoruns": []}
        ),
        json.dumps(
            {
                "nonce": "n",
                "new_services": [],
                "new_drivers": [],
                "new_tasks": [],
                "autoruns": [],
                "net_attempts": True,
            }
        ),
        json.dumps(
            {
                "nonce": "n",
                "new_services": [],
                "new_drivers": [],
                "new_tasks": [],
                "autoruns": [],
                "net_attempts": 0,
                "defender_detections": 0,
                "survivors": 0,
                "timed_out": "no",
            }
        ),
        None,
    ],
)
def test_parse_report_rejects_anything_off(bad):
    assert sbieflow.parse_report(bad, "n") is None
    assert sbieflow.first_contact_verdict(None) == "dirty"


def test_wsb_config_has_no_network_and_a_read_only_stage():
    x = sbieflow.wsb_config("D:\\CellStage\\a&b", "D:\\o", "D:\\g")
    assert "<Networking>Disable</Networking>" in x and "a&amp;b" in x
    assert x.count("<ReadOnly>true</ReadOnly>") == 2 and x.count("<ReadOnly>false</ReadOnly>") == 1
    for off in ("Clipboard", "AudioInput", "VideoInput", "PrinterRedirection"):
        assert f"<{off}" in x and "Disable" in x
    assert "<VGpu>Disable</VGpu>" in x


def test_approvals_and_script_checker(tmp_path):
    d = tmp_path / "ap"
    d.mkdir()
    (d / "it.abc.ok").write_text("")
    a = FileApprovals(str(d))
    assert a.approved("it", "abc") and not a.approved("it", "abd")
    assert not FileApprovals(str(tmp_path / "none")).approved("it", "abc")
    assert ScriptChecker(lambda s: (0, "x\nreview\n")).verdict("s") == ("REVIEW", "x")
    assert ScriptChecker(lambda s: (0, "PASS")).verdict("s") == ("PASS", "")
    assert ScriptChecker(lambda s: (1, "PASS")).verdict("s") == ("FAIL", "exit 1: PASS")
    assert ScriptChecker(lambda s: (0, "weird")).verdict("s") == ("FAIL", "weird")
    assert ScriptChecker(lambda s: (0, "")).verdict("s") == ("FAIL", "no output (exit 0)")

    def boom(s):
        raise OSError

    assert ScriptChecker(boom).verdict("s") == ("FAIL", "checker did not run: OSError")


def test_launch_stays_inside_the_box_install_dir(tmp_path):
    root = tmp_path / "br"
    tree(root, {"drive/D/CellApps/g/bin/app.exe": b"x", "drive/D/outside.exe": b"x"})
    inst, p = mk(tmp_path, runner=Run(root))
    assert inst.launch("Cell_01", "g/bin/app.exe") == {"ok": True, "pids": [7]}
    assert p["runner"].calls[-1] == ("Cell_01", ["D:\\CellApps\\g\\bin\\app.exe"], 0, False)
    assert len(p["firewall"].rules) == 2
    for bad in ("../outside.exe", "g/missing.exe"):
        assert inst.launch("Cell_01", bad)["detail"] == "relpath"
    link = root / "drive/D/CellApps/g/lnk"
    link.symlink_to(root / "drive/D/CellApps/g/bin")
    assert inst.launch("Cell_01", "g/lnk/app.exe")["detail"] == "reparse_point"
    inst2, _ = mk(tmp_path / "f", firewall=FW(fail=True), runner=Run(root))
    assert inst2.launch("Cell_01", "g/bin/app.exe")["error"] == "firewall_failed"


def test_boxd_routes_w2_verbs_and_keeps_the_gates(tmp_path):
    inst, p = mk(tmp_path)

    class Api:
        def boxes(self):
            return ["Cell_01", "Cell_02", "Desktop"]

    class Locks:
        def locked(self, box):
            return box == "Cell_02"

    log: list = []
    boxd = Boxd(Api(), Locks(), [], log.append, installer=inst)

    def call(**r):
        return json.loads(boxd.handle(json.dumps(r)))

    assert call(verb="items")["items"][0]["name"] == ITEM
    assert call(verb="install", item=ITEM, box="Cell_02")["error"] == "play_locked"
    assert call(verb="install", item=ITEM, box="Desktop")["error"] == "bad_request"
    assert call(verb="install", item=ITEM, box="Cell_01")["verdict"] == "installed"
    assert call(verb="launch", box="Cell_01", relpath="a.exe")["error"] == "bad_request"
    assert [r.get("phase") for r in log if r.get("verb") == "install"][0] == "intent"
    assert os.path.isdir(tmp_path / "stage" / IID)
