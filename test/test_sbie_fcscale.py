"""P1 sbie: the first-contact limit scales for EVERY item kind (Some Big Item, 3.0 GB, ran
under the 10-min base: `first_contact_dirty {timed_out, elapsed_s 615, limit_s 600}`).

Cause: boxd hands the Installer the `ExcusedFirstContact` wrapper, which had no `limit_s`; the
Installer's `hasattr(self.fc, "limit_s")` guards were False, so the scaling never ran live (the
fakes of #1289 had the knob, the wrapper did not). Fakes only; every case runs through the wrapper
the live boxd builds."""

import json

import pytest
from test_sbie_fcwhy import GB, LimFCX
from test_sbie_r2c import Fg
from test_sbie_r2c import mk as mk_tracker
from test_sbie_w2b import APP_EXE, LISTING, SETUP, Unp, run
from test_sbie_w2b import mk as mk_arc

from plugins.sbie import sbieitems
from plugins.sbie.sbiebox import Boxd
from plugins.sbie.sbiesignals import ExcusedFirstContact

SEVENZ = b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\0" * 24  # the real 7z signature header
ISO = b"\0" * 0x8000 + b"\x01CD001\x01\0"  # a real ISO 9660 primary volume descriptor at 0x8000


def wrapped(inner):
    _clock, _raw, tr = mk_tracker()
    return ExcusedFirstContact(inner, tr, Fg(True))


def staged_as(monkeypatch, nbytes):
    """The item listing reports `nbytes` (the fixtures stay tiny: nothing copies 3 GB)."""
    real = sbieitems.resolve_item

    def big(source, ident):
        entry = real(source, ident)
        return None if entry is None else {**entry, "size": nbytes}

    monkeypatch.setattr(sbieitems, "resolve_item", big)


def listing(nbytes):
    return (0, LISTING + f"Size = {nbytes}\n")


# ---- the wrapper hands the limit to the real first contact ---------------------------------------


def test_the_wrapper_passes_the_limit_to_the_inner_first_contact(tmp_path):
    inner = LimFCX(tmp_path, [])
    fc = wrapped(inner)
    assert fc.limit_s == 600  # reads the inner's
    fc.limit_s = 780
    assert inner.limit_s == 780 and fc.limit_s == 780


def test_a_wrapper_over_a_first_contact_without_the_knob_has_none_either(tmp_path):
    fc = wrapped(object())
    assert not hasattr(fc, "limit_s")  # `hasattr` stays the Installer's question


# ---- per item kind: staged size ------------------------------------------------------------------

STAGED = {
    "single exe": {"setup.exe": SETUP},
    "folder": {
        "Some Big Item/setup.exe": SETUP,
        "Some Big Item/data/data.pak": b"PAK" + b"\0" * 40,
        "readme.txt": b"hi",
    },
    "archive": {"app.7z": SEVENZ},
    "iso": {"app.iso": ISO},
}


@pytest.mark.parametrize("kind", sorted(STAGED))
def test_every_item_kind_gets_base_plus_a_minute_per_staged_gb(tmp_path, monkeypatch, kind):
    staged_as(monkeypatch, 3 * GB)  # Some Big Item: 3.0 GB -> 10 + 3 = 13 min
    inner = LimFCX(tmp_path, [{"setup.exe": SETUP}])
    levels = [{"setup.exe": SETUP}]
    inst, _, _ = mk_arc(
        tmp_path, STAGED[kind], fcx=wrapped(inner), unpacker=Unp(tmp_path / "br", levels)
    )
    run(inst)
    assert inner.limit_s == 13 * 60


@pytest.mark.parametrize("kind", ["archive", "iso"])
def test_archive_and_iso_follow_the_unpacked_size_when_it_is_larger(tmp_path, monkeypatch, kind):
    staged_as(monkeypatch, 1 * GB)
    inner = LimFCX(tmp_path, [{"setup.exe": SETUP}])
    unp = Unp(tmp_path / "br", [{"setup.exe": SETUP}], listing=listing(5 * GB))
    inst, _, _ = mk_arc(tmp_path, STAGED[kind], fcx=wrapped(inner), unpacker=unp)
    run(inst)
    assert inner.limit_s == 15 * 60  # max(staged 1 GB, unpacked 5 GB) -> 10 + 5


def test_a_folder_items_size_is_the_sum_of_every_file_in_it(tmp_path):
    """The listing size the limit scales on covers the WHOLE folder, subfolders included."""
    files = {"App/App.exe": APP_EXE, "App/a.pak": b"x" * 3000, "App/sub/b.pak": b"y" * 2000}
    inst, _, _ = mk_arc(tmp_path, files)
    assert inst.items()["items"][0]["size"] == len(APP_EXE) + 5000


def test_the_limit_never_carries_over_from_a_bigger_item(tmp_path, monkeypatch):
    inner = LimFCX(tmp_path, [])
    inner.limit_s = 3000  # the previous, huge item
    staged_as(monkeypatch, 3)  # 3 bytes: the base
    inst, _, _ = mk_arc(tmp_path, {"setup.exe": SETUP}, fcx=wrapped(inner))
    run(inst)
    assert inner.limit_s == 11 * 60  # a started GB counts


# ---- end to end: the real entry point to the verdict ---------------------------------------------


def test_end_to_end_a_3gb_timeout_reports_the_scaled_limit(tmp_path, monkeypatch):
    """boxd `install` JSON -> Installer -> the wrapper -> first contact times out -> the verdict."""
    staged_as(monkeypatch, 3 * GB)
    t = [0.0]

    def now():
        t[0] += 790
        return t[0]

    inner = LimFCX(tmp_path, [], timed_out=True, exit_code=-1)
    inst, _, _ = mk_arc(tmp_path, {"setup.exe": SETUP}, fcx=wrapped(inner), now=now)

    class Api:
        def boxes(self):
            return ["Cell_01"]

    class Locks:
        def locked(self, box):
            return False

    log: list = []
    boxd = Boxd(Api(), Locks(), [], log.append, installer=inst)
    rep = json.loads(
        boxd.handle(json.dumps({"verb": "install", "item": "2026-12-17-g", "box": "Cell_01"}))
    )
    assert rep["error"] == "first_contact_dirty"
    r = rep["report"]
    assert (r["reason"], r["timed_out"], r["limit_s"]) == ("timed_out", True, 780)
    assert r["limit_s"] > 600  # not the 10-min base of the live failure
    done = [x for x in log if x.get("verb") == "install" and "phase" not in x][0]
    assert done["first_contact"]["limit_s"] == 780
