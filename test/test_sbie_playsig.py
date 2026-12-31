"""P1: the Playnite hook is a helper; the user running a boxed program is busy 'app'."""

from __future__ import annotations

from plugins.sbie.sbiebusy import busy_reason
from plugins.sbie.sbiesignals import (
    BoxdOwn,
    CachedSignal,
    CellPlaySignal,
    InputTracker,
    OwnRunner,
    PlayniteAppSignal,
    build_signals,
)

HOOK = r'powershell.exe -NoProfile -File "C:\Playnite\Scripts\aw-playnite.ps1" -Event started'
BASE = [
    (1, 0, "System"),
    (4, 1, "Playnite.DesktopApp.exe"),
    (5, 4, "CefSharp.BrowserSubprocess.exe"),
]


def cmds(table):
    return lambda pid: table.get(pid, "")


def app(rows, table=None):
    return PlayniteAppSignal(lambda: rows, cmds(table or {}))


def test_the_playnite_hook_is_a_helper_but_another_powershell_is_a_game():
    hook = [*BASE, (9, 4, "powershell.exe")]
    assert app(hook, {9: HOOK}).busy() is False  # the hook alone
    assert app(hook, {9: HOOK.upper()}).busy() is False  # case-insensitive
    assert app([*BASE, (9, 4, "pwsh.exe")], {9: HOOK}).busy() is False
    assert app(hook, {9: "powershell.exe -File other.ps1"}).busy() is True  # another script
    assert app(hook, {}).busy() is True  # command line unreadable: counts as an app
    assert PlayniteAppSignal(lambda: hook).busy() is True  # no cmdline source: as before


def test_whatever_runs_below_the_hook_is_not_an_app_either_but_a_sibling_is():
    rows = [*BASE, (9, 4, "powershell.exe"), (10, 9, "conhost.exe"), (11, 10, "child.exe")]
    assert app(rows, {9: HOOK}).busy() is False
    assert app([*rows, (12, 4, "app.exe")], {9: HOOK}).busy() is True


def test_only_shells_have_their_command_line_read():
    read = []

    def cmdline(pid):
        read.append(pid)
        return HOOK

    sig = PlayniteAppSignal(lambda: [*BASE, (9, 4, "powershell.exe"), (10, 9, "x.exe")], cmdline)
    assert sig.busy() is False
    assert read == [9]  # once for the hook, never for the others, never twice


def procs_of(table):
    return lambda box: table[box]


def row(pid, ppid, image):
    return {"pid": pid, "ppid": ppid, "image": image}


SVC = [
    row(2, 0, "SandboxieRpcSs.exe"),
    row(3, 0, r"C:\Sandboxie\SandboxieDcomLaunch.exe"),
    row(4, 0, "sandboxiecrypto.exe"),
]


def cells(table, own=None, boxes=None):
    own = own or BoxdOwn(procs_of(table))
    return CellPlaySignal(lambda: boxes or list(table), procs_of(table), own), own


def test_a_boxed_app_boxd_did_not_launch_is_the_user_using_it():
    sig, _ = cells({"Cell_01": [*SVC, row(20, 3, "app.exe")], "Cell_02": SVC})
    assert sig.name == "app" and sig.busy() is True


def test_sandboxie_service_processes_alone_are_idle():
    sig, _ = cells({"Cell_01": SVC, "Cell_02": []})
    assert sig.busy() is False


def test_what_boxd_launched_and_everything_below_it_is_not_busy():
    table = {"Cell_01": [*SVC, row(20, 3, "app.exe"), row(21, 20, "helper.exe")]}
    sig, own = cells(table)
    own.mine.add(20)
    assert sig.busy() is False
    assert own.mine >= {20, 21}  # the descendant is remembered
    table["Cell_01"] = [
        row(20, 3, "app.exe"),
        row(30, 21, "late.exe"),
    ]  # parent gone: still boxd's
    own.mine.add(21)
    assert sig.busy() is False
    table["Cell_01"].append(row(40, 3, "stranger.exe"))  # a stranger beside it
    assert sig.busy() is True


def test_a_dead_pid_is_forgotten_so_a_reused_number_is_the_user_using_it():
    table = {"Cell_01": [row(20, 0, "app.exe")]}
    sig, own = cells(table)
    own.mine.add(20)
    assert sig.busy() is False
    table["Cell_01"] = []
    assert sig.busy() is False and own.mine == set()
    table["Cell_01"] = [row(20, 0, "stranger.exe")]
    assert sig.busy() is True


def test_a_ppid_cycle_ends():
    sig, _ = cells({"Cell_01": [row(7, 8, "a.exe"), row(8, 7, "b.exe")]})
    assert sig.busy() is True


def test_a_box_boxd_is_running_in_is_skipped_and_a_failure_is_unknown():
    table = {"Cell_01": [row(20, 0, "setup.exe")], "Cell_02": [row(21, 0, "g.exe")]}
    sig, own = cells(table, boxes=["Cell_01"])
    with own.running("Cell_01"):
        assert sig.busy() is False  # an install runs there
    assert own.mine == set()  # nothing new appeared during the run
    assert sig.busy() is True  # the run is over: the setup it left (it was already there)
    bad, _ = cells({}, boxes=["Cell_09"])
    assert busy_reason([bad]) == "app_unknown"  # no such box in the table: raises -> unknown


def test_running_adopts_what_is_new_and_survives_an_unreadable_box():
    table = {"Cell_01": [row(1, 0, "old.exe")]}
    own = BoxdOwn(procs_of(table))
    with own.running("Cell_01"):
        table["Cell_01"].append(row(2, 0, "setup.exe"))
        with own.running("Cell_01"):  # nested: still held
            assert own.active["Cell_01"] == 2
    assert own.mine == {2} and own.active["Cell_01"] == 0
    with own.running("Cell_09"):  # procs_of raises KeyError: nothing to record
        pass
    assert own.mine == {2}


def test_ownrunner_holds_the_box_only_for_a_run_that_waits():
    seen = []

    class Inner:
        def box_root(self, box):
            return "D:\\Sandbox\\" + box

        def run(self, box, argv, timeout, *, wait, **kw):
            seen.append((wait, kw, own.active.get(box, 0)))
            return "res"

    own = BoxdOwn(lambda _box: ())
    runner = OwnRunner(Inner(), own)
    assert runner.box_root("Cell_01") == "D:\\Sandbox\\Cell_01"
    assert runner.run("Cell_01", ["x"], 5, wait=True, tmp="t") == "res"
    assert runner.run("Cell_01", ["x"], 0, wait=False) == "res"
    assert seen == [(True, {"tmp": "t"}, 1), (False, {}, 0)]


def test_launch_holds_the_box_across_the_start_and_adopts_the_app(tmp_path):
    from test_sbie_grace import Procs, launcher

    table = {"Cell_01": []}
    own = BoxdOwn(procs_of(table))
    inst, p, _ = launcher(tmp_path, Procs(after=0), holding=own.running)
    real = p["runner"].run

    def run(*a, **k):
        assert own.active["Cell_01"] == 1  # held while the exe starts
        table["Cell_01"] = Procs(after=0)("Cell_01")
        return real(*a, **k)

    p["runner"].run = run
    assert inst.launch("Cell_01", "g/bin/app.exe")["pids"] == [42]
    assert own.active["Cell_01"] == 0 and own.mine == {3, 42}
    sig = CellPlaySignal(lambda: ["Cell_01"], procs_of(table), own)
    assert sig.busy() is False  # boxd's own launch


def test_build_signals_adds_the_cell_source_cached_and_after_the_playnite_one():
    t = [0.0]
    tr = InputTracker(lambda: 1.0, lambda: t[0])
    table = {"Cell_01": [row(20, 0, "app.exe")]}
    sig, _ = cells(table)
    sigs = build_signals(
        tr,
        lambda: t[0],
        pad=lambda: ("x", 0.0),
        gopher=lambda: ("", True),
        sunshine=lambda: ("", True),
        gpu=dict,
        procs=list,
        wall=lambda: t[0],
        cmdline=lambda pid: "",
        cells=sig,
    )
    names = [s.name for s in sigs]
    assert names == ["input", "pad", "gopher", "app", "app", "stream", "hold"]
    cell = sigs[4]
    assert isinstance(cell, CachedSignal) and cell.busy() is True
    table["Cell_01"] = []
    assert cell.busy() is True  # cached for 10 s
    t[0] = 11.0
    assert cell.busy() is False
