"""RNP: `cct rename-fleet` takes the fleet's box, privacy and limits along, or refuses.

File mode and DB mode (a local primary) side by side. Fakes only: a throwaway CCT_DIR, a fake
tmux, made-up names, the one human check stubbed.
"""

import io
import json
import os
import sys
import types

import pytest
from conftest import REPO, FakeWorld

from cct import (
    backupflag,
    db,
    dbq,
    fleetcarry,
    headless,
    isolation,
    mapping,
    orgs,
    privacy,
    rename,
    settings,
)
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

ROWS = {
    "isolation": {"state": "on", "allow": ["host-a:443"]},
    "isolation@web-dev": {"model": "off"},
    "isolation@solo": {"model": "off"},
    "runner": {"kind": "container"},
    "limits": {"pids": 100},
    "net": {"mode": "none"},
    "sandbox": {"mode": "on"},
    "private": {"on": True},
    "backup": {"on": False},
}


@pytest.fixture(params=["file", "db", "shared"])
def cfg(request, tmp_path, monkeypatch):
    env = {
        "HOME": str(tmp_path),
        "CCT_ROOT": str(tmp_path / "Agent"),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_TEST_MODE": "1",
        "CCT_TMUX_SOCKET": "cct-test-rnp",
        "PATH": os.environ["PATH"],
    }
    if request.param != "file":  # shared: the agents of every host are in the DB too
        stores = "orgs,settings" + (",mappings" if request.param == "shared" else "")
        env |= {"CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": stores}
    cfg = Config.from_env(env)
    if request.param != "file":
        db.init(cfg)
    orgs.add_fleet(cfg, "acme", "web", create_org=True)
    orgs.add_fleet(cfg, "other", "free", create_org=True)
    for name, fleet in (("web-dev", "web"), ("solo", "web"), ("free-dev", "free")):
        mapping.upsert(cfg, name, cwd=str(tmp_path), uuid=f"u-{name}", fleet=fleet)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    monkeypatch.setattr(isolation, "CELLS_ROOT", str(tmp_path / "cells"))
    monkeypatch.setattr(rename, "rename_session", lambda c, w, a, b, **k: None)
    privacy.reset()
    yield cfg
    privacy.reset()


def _put(cfg, rows=ROWS, fleet="web"):
    for key, value in rows.items():
        settings.set_value(cfg, "fleet", fleet, key, value)


def _blind(cfg):
    """DB mode that cannot see other hosts' agents: the old name always stays in the org."""
    return db.enabled(cfg, "orgs") and not db.enabled(cfg, "mappings")


def _rows(cfg, fleet, kind="fleet"):
    return {
        r["key"]: r["value"]
        for r in settings.rows(cfg)
        if (r["scope_kind"], r["scope"]) == (kind, fleet) and r["key"] != backupflag.IDENT_KEY
    }


def _rename(cfg, new="shop", **kw):
    out = io.StringIO()
    world = FakeWorld(cfg)
    assert rename.rename_fleet(cfg, world, "web", new, out=out, **kw) == 0
    return out.getvalue()


def _audit(cfg):
    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as fh:
        return [json.loads(x) for x in fh]


def _state(cfg):
    fleets = {n: mapping.load(cfg, n)["fleet"] for n in mapping.all_names(cfg)}
    homes = {f: orgs.org_of_fleet(cfg, f) for f in ("web", "shop", "free")}
    return settings.rows(cfg), fleets, homes


def _refused(cfg, why, new="shop"):
    before = _state(cfg)
    with pytest.raises(CctError, match=why):
        _rename(cfg, new)
    assert _state(cfg) == before


def test_rnp_01_every_protecting_row_follows_and_the_old_name_keeps_its_own(cfg):
    _put(cfg)
    settings.set_value(cfg, "fleet", "web", "color", "blue")  # protects nothing: not carried
    out = _rename(cfg)
    assert "protection: backup, isolation, " in out and "in org acme" in out
    agent = {"model": "off"}
    assert _rows(cfg, "shop") == {
        **ROWS,
        "isolation": {**ROWS["isolation"], "project": "web"},  # still the same folder
        "isolation@shop-dev": agent,  # the member's new name, beside the old one
    }
    assert _rows(cfg, "web") == {**ROWS, "color": "blue"}
    old = "acme" if _blind(cfg) else None
    assert _state(cfg)[2] == {"web": old, "shop": "acme", "free": "other"}
    assert ("web stays in its org beside shop: agents of other hosts" in out) is _blind(cfg)
    assert privacy.is_private(cfg, "solo")
    row, box = _audit(cfg)[-2:]
    assert (row["scope"], row["verb"], row["verdict"]) == ("acme/web", "rename-fleet", "ok")
    assert box["scope"] == "shop" and box["to"] == {"sandbox": {"mode": "on"}, "from": "web"}
    assert row["to"]["fleet"] == "shop" and "private" in row["to"]["keys"]


def test_rnp_02_a_project_the_human_chose_stays(cfg):
    _put(cfg, {"isolation": {"state": "on", "project": "site"}})
    _rename(cfg)
    assert _rows(cfg, "shop") == {"isolation": {"state": "on", "project": "site"}}


def test_rnp_03_a_dry_run_says_it_and_writes_nothing(cfg):
    _put(cfg)
    before = _state(cfg)
    assert "would carry protection: backup" in _rename(cfg, dry_run=True)
    assert _state(cfg) == before and _audit(cfg) == []


def test_rnp_04_an_unprotected_fleet_is_renamed_as_before(cfg):
    settings.set_value(cfg, "fleet", "web", "limits", {})  # cleared: no row
    assert "protection" not in _rename(cfg)
    assert _audit(cfg) == [] and orgs.org_of_fleet(cfg, "shop") == "acme"
    assert fleetcarry.plan(cfg, "free", "free", {}) is None


def test_rnp_05_other_settings_on_the_new_name_refuse_the_rename(cfg):
    _put(cfg, {"private": {"on": True}})
    _put(cfg, {"private": {"on": False}}, "shop")
    _refused(cfg, r"already has other settings of its own \(private\)")
    _put(cfg, {"private": {"on": True}, "runner": {"kind": "scope"}}, "shop")
    _refused(cfg, r"other settings of its own \(runner\)")  # one the old fleet does not have


def test_rnp_06_another_org_refuses_the_rename(cfg):
    _put(cfg, {"private": {"on": True}})
    _refused(cfg, "'free' would be in org other, not acme", "free")


def test_rnp_07_protection_of_the_org_alone_keeps_the_fleet_in_that_org(cfg):
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "on"})
    _refused(cfg, "would be in org other", "free")
    off = Config.from_env({**cfg.env, "CCT_RENAME_CARRY": "off"})
    _refused(off, "would be in no org")
    assert "protection: no setting left to write; in org acme" in _rename(cfg)
    assert orgs.org_of_fleet(cfg, "shop") == "acme" and _rows(cfg, "shop") == {}


def test_rnp_08_a_box_already_set_up_on_this_host_refuses(cfg, monkeypatch):
    _put(cfg, {"isolation": {"state": "on"}})
    root = isolation.cell_root(cfg, "acme", "web")
    os.makedirs(root)
    _refused(cfg, "its own box is set up on this host")
    os.rmdir(root)
    user = types.SimpleNamespace(pw_name="cct-org-acme--web")
    monkeypatch.setattr(fleetcarry.pwd, "getpwnam", lambda n: {user.pw_name: user}[n])
    _refused(cfg, "cct-org-acme--web")


def test_rnp_09_a_failed_write_renames_nobody_and_a_second_try_works(cfg, monkeypatch):
    _put(cfg)
    real = settings.set_rows

    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(settings, "set_rows", boom)
    before = _state(cfg)
    with pytest.raises(OSError, match="disk full"):
        _rename(cfg)
    assert _state(cfg) == before
    monkeypatch.setattr(settings, "set_rows", real)
    # cut off after the write, before the members: the same command again finishes it
    names = {"web-dev": "shop-dev", "solo": "solo"}
    fleetcarry.plan(cfg, "web", "shop", names).apply(cfg)
    assert mapping.load(cfg, "solo")["fleet"] == "web"
    assert "protection: no setting left to write; in org acme" in _rename(cfg)
    assert mapping.load(cfg, "solo")["fleet"] == "shop"


def test_rnp_10_an_agent_cannot_put_rows_on_a_fleet_that_has_members(cfg, monkeypatch):
    mapping.upsert(cfg, "shop-old", cwd=cfg.home, uuid="u-shop", fleet="shop")
    _put(cfg, {"limits": {"pids": 9000}})
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    before = _state(cfg)
    with pytest.raises(CctError, match=r"the 1 agent.s. already in fleet shop") as e:
        _rename(cfg)
    assert e.value.exit_code == EXIT_BLOCKED and _state(cfg) == before
    assert _audit(cfg)[-1]["verdict"] == "refused"
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    _rename(cfg)
    assert _rows(cfg, "shop") == {"limits": {"pids": 9000}}


def test_rnp_11_a_protected_fleet_in_no_org_keeps_its_rows(cfg):
    mapping.upsert(cfg, "lone-dev", cwd=cfg.home, uuid="u-lone", fleet="lone")
    _put(cfg, {"private": {"on": True}}, "lone")
    assert rename.rename_fleet(cfg, FakeWorld(cfg), "lone", "sole", out=io.StringIO()) == 0
    assert _rows(cfg, "sole") == {"private": {"on": True}}
    assert _audit(cfg)[-1]["scope"] == "lone"


def test_rnp_12_a_refusal_of_the_org_step_comes_before_the_rows(cfg, monkeypatch):
    if not db.enabled(cfg, "settings"):
        pytest.skip("DB mode only")
    _put(cfg)
    real = db.preflight
    no = {"outcome": db.REFUSED, "detail": "the primary says no"}
    monkeypatch.setattr(db, "preflight", lambda c, ops: [no])
    _refused(cfg, "the primary says no")
    monkeypatch.setattr(db, "preflight", real)
    orgs.add_fleet(cfg, "acme", "web-bench", parent="web", kind="bench")
    _rename(cfg)  # a parent cannot leave its org: it stays beside the new name
    assert _state(cfg)[2] == {"web": "acme", "shop": "acme", "free": "other"}


def test_rnp_13_only_the_registry_in_the_db_still_carries_both(cfg):
    if not db.enabled(cfg, "settings"):
        pytest.skip("DB mode only")
    split = Config.from_env({**cfg.env, "CCT_DB_STORES": "orgs"})
    _put(split, {"private": {"on": True}})
    _rename(split)
    assert _rows(split, "shop") == {"private": {"on": True}}
    assert orgs.org_of_fleet(split, "shop") == "acme"


def _dash_private(cfg, monkeypatch):
    """The fleets the dash hides, by its own reader of the file cct writes for it."""
    monkeypatch.setenv("CCT_DASH_PRIVATE", os.path.join(cfg.cct_dir, privacy.MIRROR))
    monkeypatch.syspath_prepend(os.path.join(REPO, "dash"))
    monkeypatch.delitem(sys.modules, "private", raising=False)
    import private

    monkeypatch.delitem(sys.modules, "private")
    return set(private.fleets())


def test_rnp_14_the_dash_hides_the_new_name_too(cfg, monkeypatch):
    _put(cfg, {"private": {"on": True}})
    _put(cfg, {"private": {"on": True}}, "free")
    _rename(cfg)
    assert _dash_private(cfg, monkeypatch) == {"web", "shop", "free"}


def test_rnp_15_a_fleet_that_is_not_private_leaves_the_dash_file_alone(cfg):
    _put(cfg, {"private": {"on": False}, "limits": {"pids": 100}})
    _rename(cfg)
    assert _rows(cfg, "shop") == {"private": {"on": False}, "limits": {"pids": 100}}
    assert not os.path.exists(os.path.join(cfg.cct_dir, privacy.MIRROR))


def _boxed(cfg):
    """Is every member of the renamed fleet, whatever name it has now, in acme's box?"""
    got = {}
    for name in mapping.all_names(cfg):
        fleet = mapping.load(cfg, name)["fleet"]
        if name != "free-dev":
            org = orgs.org_of_fleet(cfg, fleet) or ""
            got[name] = isolation.resolve(cfg, isolation.load(cfg), org, fleet, name)
    return {n: (r["cell"], r["tools"]) for n, r in got.items()}


@pytest.mark.parametrize("at", ["mirror", "org", "members", "retag"])
def test_rnp_16_cut_off_anywhere_nobody_is_unprotected_and_a_second_try_finishes(
    cfg, monkeypatch, at
):
    """The box is the ORG's: a member whose fleet is in no org would start on the host."""
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "on", "tools": ["bash"]})
    _put(cfg, {"isolation": {"tools": []}, "private": {"on": True}})
    monkeypatch.setattr(rename, "rename_session", _really_rename)
    assert _boxed(cfg) == {"web-dev": ("acme", []), "solo": ("acme", [])}

    class CutError(BaseException):
        """Not an Exception: the steps that survive a failure must not survive this."""

    def cut(*_a, **_k):
        raise CutError

    where = {
        "mirror": (privacy, "mirror_carried"),
        "org": (fleetcarry, "_write_org"),
        "members": (rename, "_retag_fleet"),
        "retag": (fleetcarry, "carry"),
    }[at]
    with monkeypatch.context() as m:
        m.setattr(*where, cut)
        with pytest.raises(CutError):
            _rename(cfg)
    dev = "web-dev" if at in ("mirror", "org") else "shop-dev"
    assert _boxed(cfg) == {dev: ("acme", []), "solo": ("acme", [])}
    assert privacy.is_private(cfg, dev) and privacy.is_private(cfg, "solo")
    if at == "retag":  # every member has the new fleet: nothing left to rename
        return
    _rename(cfg)
    assert _boxed(cfg) == {"shop-dev": ("acme", []), "solo": ("acme", [])}
    assert mapping.load(cfg, "solo")["fleet"] == mapping.load(cfg, "shop-dev")["fleet"] == "shop"
    assert (orgs.org_of_fleet(cfg, "web") is None) is not _blind(cfg)


def _really_rename(cfg, _world, old, new, **_kw):
    mapping.rename_mapping(cfg, old, new)


def test_rnp_19_the_dash_file_is_right_before_the_first_member_is_renamed(cfg, monkeypatch):
    _put(cfg, {"private": {"on": True}})
    _put(cfg, {"private": {"on": True}}, "shop")  # carried by a try cut off before the file
    seen = []
    monkeypatch.setattr(
        rename, "rename_session", lambda *a, **k: seen.append(_dash_private(cfg, monkeypatch))
    )
    _rename(cfg)
    assert seen == [{"web", "shop"}]


@pytest.mark.parametrize("who", ["pane-less", "archived", "other host", "nobody"])
def test_rnp_20_the_old_name_stays_in_the_org_while_someone_carries_it(cfg, monkeypatch, who):
    _put(cfg, {"limits": {"pids": 100}})
    if who == "pane-less":
        mapping.upsert(cfg, "web-voice", cwd=cfg.home, uuid="u-voice", fleet="web")
        monkeypatch.setattr(headless, "is_headless", lambda m: (m or {}).get("uuid") == "u-voice")
    elif who == "archived":
        archived = ("old-dev", {"fleet": "web"})
        monkeypatch.setattr(backupflag, "_records", lambda c: [archived])
    elif who == "other host":
        monkeypatch.setattr(
            backupflag, "_other_hosts", lambda c: [("far", {"name": "w1", "fleet": "web"})]
        )
    out = _rename(cfg)
    kept = who != "nobody" or _blind(cfg)
    assert orgs.org_of_fleet(cfg, "web") == ("acme" if kept else None)
    assert orgs.org_of_fleet(cfg, "shop") == "acme" and ("web stays in its org" in out) is kept
    if kept and not _blind(cfg):
        names = {"pane-less": "web-voice", "archived": "old-dev", "other host": "far:w1"}
        assert f"still carried by {names[who]}" in out


def test_rnp_21_a_replica_looks_again_before_it_takes_the_old_name_out(cfg, monkeypatch):
    if not db.enabled(cfg, "mappings"):
        pytest.skip("the agents of every host in the DB only")
    order, real = [], rename._fleet_members
    monkeypatch.setattr(rename, "_fleet_members", lambda c, f: order.append("read") or real(c, f))
    monkeypatch.setattr(db, "pull", lambda c: order.append("pull"))
    monkeypatch.setattr(db, "is_primary", lambda c: "pull" in order)  # a replica, until it pulled
    assert "still carried by solo, web-dev" in fleetcarry._still_used(cfg, "web")
    assert order == ["pull", "read"]


def test_rnp_22_agents_of_another_host_in_the_new_fleet_count_as_joined(cfg, monkeypatch):
    _put(cfg, {"limits": {"pids": 9000}})
    monkeypatch.setattr(
        backupflag, "_other_hosts", lambda c: [("far", {"name": "s1", "fleet": "shop"})]
    )
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    _refused(cfg, r"the 1 agent.s. already in fleet shop")


def test_rnp_23_a_box_left_under_the_new_name_refuses(cfg):
    root = isolation.cell_root(cfg, "acme", "shop")
    os.makedirs(root)
    _put(cfg, {"limits": {"pids": 100}})
    _rename(cfg, dry_run=True)  # no box of its own: the agents would not enter that one
    _put(cfg, {"isolation": {"state": "on"}})
    _refused(cfg, "a box of an earlier fleet 'shop' is still on this host")


def test_rnp_24_a_row_of_transcript_ids_alone_protects_nothing(cfg):
    settings.set_value(cfg, "fleet", "web", backupflag.IDENT_KEY, {"now": "f-1"})
    assert fleetcarry.plan(cfg, "web", "free", {}) is None  # nor is another org a reason to refuse


def test_rnp_17_the_transcript_ids_are_not_copied_as_protection(cfg):
    """`fleet_id` says whose transcripts a purge deletes: `note_rename` moves it, no plain copy."""
    ident = {"now": "f-1", "gone": [5]}
    settings.set_value(cfg, "fleet", "web", backupflag.IDENT_KEY, ident)
    settings.set_value(cfg, "fleet", "shop", backupflag.IDENT_KEY, {"now": "f-2"})
    _put(cfg, {"limits": {"pids": 100}})
    plan = fleetcarry.plan(cfg, "web", "shop", {})  # a different one on `shop` is no conflict
    assert [r["key"] for r in plan.rows] == ["limits"]


def test_rnp_18_in_db_mode_each_store_gets_its_own_whole_batch(cfg, monkeypatch):
    if not db.enabled(cfg, "settings"):
        pytest.skip("DB mode only")
    _put(cfg)
    sent, real = [], dbq.write_through

    def spy(c, ops, *, atomic=False, out=None):
        sent.append(({op["store"] for op in ops}, len(ops), atomic))
        return real(c, ops, atomic=atomic, out=out)

    monkeypatch.setattr(dbq, "write_through", spy)
    fleetcarry.plan(cfg, "web", "shop", {"web-dev": "shop-dev", "solo": "solo"}).apply(cfg)
    # every row but the sandbox's (`sandbox.carry` has it), and the member's one more under its new
    # name; then only the new name joins
    assert sent == [({"settings"}, len(ROWS), True), ({"orgs"}, 1, True)]


def test_rnp_25_a_fleet_with_only_a_sandbox_joins_the_org_before_any_member_moves(cfg, monkeypatch):
    """Main's `sandbox.carry` copies that row; the org is this PR's, and it must come first."""
    _put(cfg, {"sandbox": {"mode": "on"}})
    seen = []

    def cut(c, w, old, new, **kw):
        seen.append((_rows(c, "shop"), orgs.org_of_fleet(c, "shop"), orgs.org_of_fleet(c, "web")))
        raise KeyboardInterrupt

    monkeypatch.setattr(rename, "rename_session", cut)
    with pytest.raises(KeyboardInterrupt):
        _rename(cfg)
    assert seen == [({"sandbox": {"mode": "on"}}, "acme", "acme")]


def test_rnp_26_a_replica_that_does_not_show_the_org_write_stops_the_rename(cfg, monkeypatch):
    if not db.enabled(cfg, "orgs"):
        pytest.skip("DB mode only")
    _put(cfg, {"limits": {"pids": 100}})
    real = orgs.write_ops

    def behind(c, verb, ops, **kw):
        results = real(c, verb, ops, **kw)
        if verb == "org rename-fleet":
            monkeypatch.setattr(db, "is_primary", lambda c: False)
            monkeypatch.setattr(db, "replica_meta", lambda c: {"seq": 0})
            monkeypatch.setattr(db, "pull", down)
        return results

    def down(c):
        raise CctError("primary unreachable")

    monkeypatch.setattr(orgs, "write_ops", behind)
    monkeypatch.setattr(rename, "rename_session", lambda *a, **k: pytest.fail("a member renamed"))
    with pytest.raises(CctError, match="replica refresh failed: primary unreachable"):
        _rename(cfg)


def test_rnp_27_an_unprotected_fleet_renamed_inside_its_org_keeps_the_old_name_there(
    cfg, monkeypatch
):
    orgs.add_fleet(cfg, "acme", "shop")
    mapping.upsert(cfg, "web-voice", cwd=cfg.home, uuid="u-voice", fleet="web")
    monkeypatch.setattr(headless, "is_headless", lambda m: (m or {}).get("uuid") == "u-voice")
    assert "shop already belongs to an org (left alone)" in _rename(cfg)
    assert orgs.org_of_fleet(cfg, "web") == orgs.org_of_fleet(cfg, "shop") == "acme"
