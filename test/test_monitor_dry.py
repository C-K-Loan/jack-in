"""`cct monitor --dry` only PRINTS; and title-drift never renames to a name the check refuses."""

import io
import os

import pytest
from test_reaper import NOW, UUID, _Tmux, _World

from cct import monitor as M
from cct import ttl
from cct.errors import CctError

pytestmark = pytest.mark.integration


def _boom(what):  # pragma: no cover  # defensive-unreachable: fires only if --dry regresses
    def f(*a, **k):
        raise AssertionError(f"--dry must not call {what}")

    return f


def test_mdr_01_preview_prints_and_touches_nothing(iso, monkeypatch):
    name = iso.name("dry")
    iso.write_mapping(name, uuid=UUID, engine="claude")
    tmux = _Tmux(name)  # idle for three days
    # an expired TTL record, a parked outbox, a drifting title, a DB queue, a cache refresh
    os.makedirs(ttl._dir(iso.cfg), exist_ok=True)
    rec = ttl.record(iso.cfg, "qa-bench-m23", "", 60, "bench", now=NOW - 3600)
    monkeypatch.setattr(M.codexid, "backstop", _boom("codexid.backstop"))
    for fn in ("check_title_drift", "_visit_parked", "_db_sweep", "_net_replay", "_ttl_sweep"):
        monkeypatch.setattr(M, fn, _boom(fn))
    monkeypatch.setattr(M.budget_mod, "sweep", _boom("budget.sweep"))
    monkeypatch.setattr(M.reaper, "note_human", _boom("reaper.note_human"))
    monkeypatch.setattr("cct.remotels.refresh_names_if_stale", _boom("names refresh"))
    out = io.StringIO()
    res = M.monitor_pass(
        iso.cfg, _World(iso.cfg, tmux), reap="dry", after=3600, now=NOW, out=out, preview=True,
        ask_window=600.0, auto=True,
    )  # fmt: skip
    text = out.getvalue()
    assert res == {name: "idle"} and tmux.killed == []
    assert f"would act on '{name}' (idle 3d)" in text
    assert "would reap (ttl expired) 'qa-bench-m23'" in text
    assert os.path.exists(rec)  # the record is still there: nothing was reaped


def test_mdr_02_preview_names_a_spared_session_and_skips_a_fresh_one(iso):
    name = iso.name("drs")
    iso.write_mapping(name, uuid=UUID, engine="claude")
    tmux = _Tmux(name, attached=True)
    out = io.StringIO()
    M.monitor_pass(iso.cfg, _World(iso.cfg, tmux), reap="dry", after=3600, now=NOW, out=out,
                   preview=True)  # fmt: skip
    assert f"spared '{name}' (idle 3d): a client is attached" in out.getvalue()
    tmux.act = NOW - 60  # not idle long enough: nothing said but the row
    out = io.StringIO()
    M.monitor_pass(iso.cfg, _World(iso.cfg, tmux), reap="dry", after=3600, now=NOW, out=out,
                   preview=True)  # fmt: skip
    assert "spared" not in out.getvalue() and "would act" not in out.getvalue()
    out = io.StringIO()  # reap off: the row only
    M.monitor_pass(iso.cfg, _World(iso.cfg, tmux), reap="off", after=3600, now=NOW, out=out,
                   preview=True)  # fmt: skip
    assert name in out.getvalue()


def test_mdr_03_ttl_expired_lists_only_expired_named_records(iso):
    assert ttl.expired(iso.cfg) == []  # no directory yet
    ttl.record(iso.cfg, "old-one", "", 60, "t", now=NOW - 3600)
    ttl.record(iso.cfg, "fresh-one", "", 3600, "t", now=NOW)
    with open(os.path.join(ttl._dir(iso.cfg), "junk.txt"), "w") as fh:
        fh.write("x")
    with open(os.path.join(ttl._dir(iso.cfg), "noname.json"), "w") as fh:
        fh.write('{"expires": 1}')
    assert [r["name"] for r in ttl.expired(iso.cfg, NOW)] == ["old-one"]
    ttl_off = iso.cfg.__class__(**{**iso.cfg.__dict__, "env": {**iso.cfg.env, "CCT_TTL": "off"}})
    assert ttl.expired(ttl_off, NOW) == []


def test_mdr_04_the_dry_flag_makes_a_preview_run_but_ccts_reap_dry_does_not(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(M, "monitor_pass", lambda *a, **k: seen.append(k["preview"]))
    monkeypatch.setattr(M, "_acquire_monitor_lock", lambda cfg: open(os.devnull))
    w = _World(iso.cfg, None)
    M.run(iso.cfg, w, once=True, reap="dry")  # --dry
    M.run(iso.cfg, w, once=True)  # the default sweep (CCT_REAP unset = dry reaper, FULL sweep)
    assert seen == [True, False]


def test_mdr_05_title_drift_never_targets_a_name_the_check_refuses(iso, monkeypatch):
    name = iso.name("drift")
    iso.write_mapping(name, uuid=UUID, engine="claude")
    calls = []
    monkeypatch.setattr(M, "rename_session", lambda *a, **k: calls.append(a))
    for bad in ("cct-architect (2)", "has space", "x:y"):  # the 'old title (N)' shape
        monkeypatch.setattr(M, "_latest_title", lambda cfg, m, bad=bad: bad)
        for t in (NOW, NOW + 600):
            M.check_title_drift(iso.cfg, _World(iso.cfg, _Tmux(name)), name, t)
    assert calls == []  # never even attempted, no "refused" noise either
    assert M._valid_name("good-name") and not M._valid_name("cct-architect (2)")
    with pytest.raises(CctError, match="invalid session name"):
        M.names_mod.validate_name("cct-architect (2)")
