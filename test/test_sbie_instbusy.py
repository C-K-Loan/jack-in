"""P0 sbie: boxd's own manual-install processes never count as the user's own (busy 'app').

Fakes only: a box table of `{pid, ppid, image, start}` rows, a fake runner, no sleeping."""

from __future__ import annotations

from test_sbie_w2 import ITEM, Run, mk

from plugins.sbie import sbienames
from plugins.sbie.sbiebusy import busy_reason, busy_why
from plugins.sbie.sbiesignals import (
    BoxdOwn,
    CachedSignal,
    CellPlaySignal,
    OwnRunner,
    PlayniteAppSignal,
)

BOX = "Cell_28"
SVC = {"pid": 2, "ppid": 0, "image": "SandboxieRpcSs.exe", "start": 1}


def row(pid, ppid, image, start):
    return {"pid": pid, "ppid": ppid, "image": image, "start": start}


def rig(table):
    own = BoxdOwn(lambda box: table[box])
    sig = CellPlaySignal(lambda: [BOX], lambda box: table[box], own)
    return own, sig


class StartingRunner:
    """A runner whose no-wait start adds `rows` to the box (after `delay` empty polls)."""

    def __init__(self, table, rows, root):
        self.table, self.rows, self.inner = table, rows, Run(root)

    def box_root(self, box):
        return self.inner.box_root(box)

    def run(self, box, argv, timeout, *, wait, **kw):
        self.table[box] = [*self.table[box], *self.rows]
        return self.inner.run(box, argv, timeout, wait=wait, **kw)


def test_a_manual_install_and_its_tree_are_not_busy_but_a_playnite_game_beside_it_is(tmp_path):
    table = {BOX: [SVC]}
    own, sig = rig(table)
    runner = OwnRunner(
        StartingRunner(table, [row(100, 9, "setup.exe", 500)], tmp_path / "br"), own, lambda s: None
    )
    inst, _ = mk(tmp_path, runner=runner)
    assert inst.install(ITEM, BOX, "manual")["verdict"] == "manual_started"
    assert sig.busy() is False and busy_reason([sig]) == ""
    # setup.exe spawns the unpacker, which spawns a child (a descendant, even much later)
    table[BOX] += [row(101, 100, "unpack.exe", 510), row(102, 101, "child.exe", 520)]
    assert sig.busy() is False and set(own.installs) == {100, 101, 102}
    # a app Playnite launched into the same box is nobody's child here: busy 'app'
    table[BOX].append(row(300, 4, "app.exe", 900))
    assert busy_reason([sig]) == "app"
    assert sig.why == f"{BOX}: pid 300 app.exe is not boxd's"
    assert busy_why([CachedSignal(sig, 0.0, lambda: 0.0)], "app") == ""  # not run yet: no why
    assert busy_why([sig], "app") == sig.why and busy_why([sig], "hold") == ""


def test_a_reused_pid_with_another_start_time_is_unknown_so_busy():
    table = {BOX: [SVC, row(100, 9, "setup.exe", 500)]}
    own, sig = rig(table)
    own.install_started(BOX, {2: 1})
    assert sig.busy() is False
    table[BOX] = [SVC, row(100, 9, "other-app.exe", 777)]  # same pid number, another process
    assert sig.busy() is True and own.installs == {}
    assert "pid 100 other-app.exe" in sig.why


def test_a_child_of_a_reused_pid_is_not_boxds_either():
    table = {BOX: [row(100, 9, "setup.exe", 500)]}
    own, sig = rig(table)
    own.install_started(BOX, {})
    table[BOX] = [row(100, 9, "other.exe", 777), row(101, 100, "kid.exe", 778)]
    assert sig.busy() is True


def test_the_install_waits_for_its_process_to_show_up_and_gives_up(tmp_path):
    table = {BOX: []}
    own, _ = rig(table)
    sleeps = []

    class Late:
        def run(self, box, argv, timeout, *, wait, **kw):
            return "res"

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 3:
            table[BOX].append(row(5, 0, "setup.exe", 50))

    assert OwnRunner(Late(), own, sleep).run(BOX, ["x"], 0, wait=False) == "res"
    assert sleeps == [0.5] * 3 and own.installs == {5: 50}
    nothing = []
    OwnRunner(Late(), BoxdOwn(lambda b: ()), nothing.append).run(BOX, ["x"], 0, wait=False)
    assert nothing == [0.5] * 10  # never appeared: gives up after INSTALL_SEEN_S


def test_a_dead_install_pid_is_forgotten():
    table = {BOX: [row(100, 9, "setup.exe", 500)]}
    own, sig = rig(table)
    own.install_started(BOX, {})
    assert sig.busy() is False
    table[BOX] = []
    assert sig.busy() is False and own.installs == {}
    assert own.starts("Cell_99") == {}  # unreadable box: nothing


def test_the_playnite_signal_says_which_process_it_saw():
    rows = [(4, 1, "Playnite.DesktopApp.exe"), (8, 4, "App.exe")]
    sig = PlayniteAppSignal(lambda: rows)
    assert sig.busy() is True and sig.why == "pid 8 app.exe below Playnite pid 4"
    cached = CachedSignal(sig, 10.0, lambda: 0.0)
    assert cached.busy() is True and cached.why == sig.why
    assert busy_why([cached], "app") == sig.why
    rows.clear()
    assert sig.busy() is False and sig.why == ""


def test_the_busy_refusal_carries_the_pid_and_image_as_detail():
    import json

    from test_sbie import FakeSbie, Locks

    from plugins.sbie.sbiebox import Boxd

    table = {BOX: [row(300, 4, "app.exe", 900)]}
    _, sig = rig(table)
    boxd = Boxd(FakeSbie(), Locks("Cell_02"), [sig], lambda rec: None)
    rep = json.loads(boxd.handle(json.dumps({"verb": "reset", "box": "Cell_01"})))
    assert rep["error"] == sbienames.code("user_busy") and rep["reason"] == "app"
    assert rep["detail"] == f"{BOX}: pid 300 app.exe is not boxd's"
    boxd2 = Boxd(
        FakeSbie(),
        Locks("Cell_02"),
        [type("S", (), {"name": "hold", "busy": lambda s: True})()],
        lambda rec: None,
    )
    rep2 = json.loads(boxd2.handle(json.dumps({"verb": "reset", "box": "Cell_01"})))
    assert rep2 == {
        "ok": False,
        "error": sbienames.code("user_busy"),
        "reason": "hold",
    }  # no why: no detail
