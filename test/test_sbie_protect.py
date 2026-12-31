"""protected_boxes: `reset` of a shared box is refused before anything runs."""

from __future__ import annotations

import json

import pytest
from test_sbie import FakeSbie, Locks, Sig, call

from plugins.sbie import sbiecfg, sbiemain, sbieschema
from plugins.sbie.sbiebox import Boxd


def mk(signals=(), protected=("Cell_01",)):
    log: list[dict] = []
    api = FakeSbie()
    return Boxd(api, Locks(), list(signals), log.append, protected=protected), api, log


def test_reset_of_a_protected_box_is_refused_and_touches_nothing():
    boxd, api, log = mk()
    assert call(boxd, verb="reset", box="Cell_01") == {"ok": False, "error": "box_protected"}
    assert api.wiped == [] and 10 in api.proc  # no delete, no terminate
    assert log[-1]["error"] == "box_protected" and log[0]["phase"] == "intent"


def test_protected_refusal_comes_before_the_busy_gate():
    boxd, api, _ = mk([Sig("input", True)])
    assert call(boxd, verb="reset", box="Cell_01")["error"] == "box_protected"


def test_kill_procs_and_other_boxes_are_unchanged():
    boxd, api, _ = mk()
    assert call(boxd, verb="procs", box="Cell_01")["ok"]
    assert call(boxd, verb="kill", box="Cell_01")["ok"]
    assert call(boxd, verb="reset", box="Cell_03") == {"ok": False, "error": "no_such_box"}
    assert "box_protected" in sbieschema.ERRORS


def test_default_protects_nothing():
    boxd = Boxd(FakeSbie(), Locks(), [], lambda r: None)
    assert call(boxd, verb="reset", box="Cell_01") == {"ok": True}


@pytest.mark.parametrize(
    ("raw", "names", "bad"),
    [
        (None, (), False),
        (["Cell_28", "Cell_46", "Cell_28"], ("Cell_28", "Cell_46"), False),
        ("Cell_28", (), True),
        (["Cell_28", 5], (), True),
        (["Desktop"], (), True),
    ],
)
def test_parse_protected(raw, names, bad):
    got, why = sbiecfg.parse_protected(raw)
    assert got == names and bool(why) is bad


def test_config_default_and_loaded(tmp_path):
    assert sbiecfg.load_config(str(tmp_path / "none.json")).protected_boxes == ()
    p = tmp_path / "config.json"
    p.write_text('{"protected_boxes": ["Cell_28", "Cell_46"]}')
    assert sbiecfg.load_config(str(p)).protected_boxes == ("Cell_28", "Cell_46")


def test_start_audits_the_list_and_a_bad_list_refuses_to_start(tmp_path, capsys):
    cfg = sbiecfg.load_config(str(tmp_path / "x.json"))
    assert "protected_boxes" not in sbiemain._start_record(cfg, False)
    cfg = sbiecfg.BoxdConfig(protected_boxes=("Cell_28",))
    assert sbiemain._start_record(cfg, False)["protected_boxes"] == ["Cell_28"]
    (tmp_path / "config.json").write_text('{"protected_boxes": "Cell_28"}')
    rc = sbiemain.main(
        ["--allow-sid", "S-1-5-21-9", "--data", str(tmp_path)],
        make_api=lambda: 1 / 0,
        make_ops=lambda s: 1 / 0,
    )
    assert rc == 7 and "protected_boxes must be a list" in capsys.readouterr().err
    rec = json.loads((tmp_path / "audit.log").read_text().splitlines()[0])
    assert rec["error"] == "bad_config"
