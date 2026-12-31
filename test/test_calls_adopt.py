"""`cct calls adopt` (plugins/calls/adopt.py): the Call press makes the pane-less call master.

A throwaway HOME and CCT_DIR, a tmux socket with no server. Nothing here starts an engine.
"""

import io
import json
import os

import pytest
from conftest import OLD_NAMES

from cct import (
    dashproof,
    display,
    headless,
    isolation,
    legacy,
    orgs,
    privacy,
    registry,
    rename,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World
from plugins.calls import adopt, switch

NAME = display.DEFAULT_CALL
STANDIN = NAME + "-standin"


def _config(tmp_path, **extra):
    return Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": str(tmp_path / "profile"),
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-calls-adopt-no-server",
            **extra,
        }
    )


@pytest.fixture
def cfg(tmp_path, own, old_names, monkeypatch):
    own(CCT_HUMAN="alex")
    c = _config(tmp_path)
    os.makedirs(os.path.join(c.agent_root, "proj-a"))
    orgs.add_fleet(c, "Org", "web", create_org=True)
    orgs.add_fleet(c, "Org", "hush")
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg, _proof=None: "")
    _keys(c)
    privacy.reset()
    yield c
    privacy.reset()


def _keys(cfg, project="proj-a", fleet="web"):
    with open(cfg.env["CCT_PROFILE"], "w", encoding="utf-8") as fh:
        fh.write(f"CCT_PLUGIN_CALLS_PROJECT={project}\nCCT_PLUGIN_CALLS_FLEET={fleet}\n")


def _paned(cfg, name=NAME, fleet="web", project="proj-a", **more):
    rec = {"name": name, "fleet": fleet, "uuid": "u-" + name, "cwd": "", "project": project, **more}
    write_json_atomic(mapping_mod.path(cfg, name), rec)
    registry.upsert(cfg, "proj-a", name, fleet=fleet, project="proj-a", session_id="u-" + name)


def _audit(cfg):
    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [r for r in map(json.loads, fh) if r["verb"] == "calls-adopt"]


def test_the_press_moves_the_stand_in_aside_and_registers(cfg):
    _paned(cfg)
    assert switch.command(cfg, ["adopt"]) == 0
    m = mapping_mod.load(cfg, NAME)
    assert headless.is_headless(m) and m["fleet"] == "web" and m["project"] == "proj-a"
    old = mapping_mod.load(cfg, STANDIN)
    assert old["uuid"] == "u-" + NAME and not headless.is_headless(old)
    assert {NAME, STANDIN} <= set(registry.all_agent_names(cfg))
    [row] = _audit(cfg)
    assert row["verdict"] == "ok" and row["to"]["moved_to"] == STANDIN
    assert adopt.command(cfg, []) == 0  # a second press does nothing
    assert len(_audit(cfg)) == 1 and mapping_mod.load(cfg, STANDIN + "-2") is None


def test_with_no_stand_in_the_keys_say_where(cfg):
    assert adopt.command(cfg, []) == 0
    m = mapping_mod.load(cfg, NAME)
    assert headless.is_headless(m) and (m["project"], m["fleet"]) == ("proj-a", "web")
    assert "moved_to" not in _audit(cfg)[0]["to"]


def test_the_stand_ins_project_and_fleet_are_never_taken(cfg):
    _paned(cfg, fleet="hush", project="proj-b")
    cfg.env["CCT_PLUGIN_CALLS_FLEET"] = "hush"  # nor the environment's
    assert adopt.command(cfg, []) == 0
    m = mapping_mod.load(cfg, NAME)
    assert (m["project"], m["fleet"]) == ("proj-a", "web")


@pytest.mark.parametrize(
    ("project", "fleet", "said"),
    [
        ("", "web", "set CCT_PLUGIN_CALLS_PROJECT in"),
        ("proj-a", "", "set CCT_PLUGIN_CALLS_FLEET in"),
        ("", "", "set CCT_PLUGIN_CALLS_PROJECT and CCT_PLUGIN_CALLS_FLEET in"),
        ("proj-a", "wbe", "fleet 'wbe' is in no org"),
    ],
)
def test_unusable_keys_say_which_and_change_nothing(cfg, project, fleet, said):
    cfg.env["CCT_PLUGIN_CALLS_PROJECT"] = "proj-a"  # the environment does not count
    cfg.env["CCT_PLUGIN_CALLS_FLEET"] = "web"
    _keys(cfg, project=project, fleet=fleet)
    _paned(cfg)
    with pytest.raises(CctError, match=said):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME
    assert mapping_mod.load(cfg, STANDIN) is None and not _audit(cfg)


def test_a_press_after_the_human_archived_it_registers_nothing(cfg, capsys):
    assert adopt.command(cfg, []) == 0
    assert "cct calls: registered in fleet web" in capsys.readouterr().out
    assert adopt.command(cfg, []) == 0
    assert "registered in" not in capsys.readouterr().out  # said once
    mapping_mod.archive_mapping(cfg, NAME, check=lambda *a, **k: None)
    headless.purge_roster(cfg, NAME)
    with pytest.raises(CctError, match="was archived: use cct unarchive"):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME) is None and len(_audit(cfg)) == 1


def test_a_later_press_spends_its_token(cfg, monkeypatch):
    assert adopt.command(cfg, []) == 0
    token = dashproof.mint(cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    assert adopt.command(cfg, ["--dash-proof"]) == 0
    assert not dashproof.verify_and_consume(cfg, token)


def test_a_taken_stand_in_name_gets_a_number(cfg):
    _paned(cfg)
    _paned(cfg, name=STANDIN)
    assert adopt.command(cfg, []) == 0
    assert mapping_mod.load(cfg, STANDIN + "-2")["uuid"] == "u-" + NAME
    assert mapping_mod.load(cfg, STANDIN)["uuid"] == "u-" + STANDIN


@pytest.mark.parametrize("argv", [[], ["--dash-proof"]])
def test_an_agent_is_refused_and_nothing_changes(cfg, monkeypatch, argv):
    _paned(cfg)
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg, _proof=None: "an agent")
    monkeypatch.setattr("sys.stdin", io.StringIO("forged\n"))
    with pytest.raises(CctError) as e:
        adopt.command(cfg, argv)
    assert e.value.exit_code == EXIT_BLOCKED
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME
    assert mapping_mod.load(cfg, STANDIN) is None
    assert _audit(cfg)[0]["verdict"] == "refused"


def test_the_dash_token_on_stdin_reaches_the_human_check(cfg, monkeypatch):
    _paned(cfg)
    token = dashproof.mint(cfg)
    monkeypatch.setattr(
        isolation,
        "not_human_typed",
        lambda c, proof=None: "" if proof and dashproof.verify_and_consume(c, proof) else "no",
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    assert adopt.command(cfg, ["--dash-proof"]) == 0
    assert headless.is_headless_name(cfg, NAME)
    assert not dashproof.verify_and_consume(cfg, token)  # spent


def test_a_call_tool_registers_nothing(cfg, capsys):
    _paned(cfg)
    assert switch.command(cfg, ["tool", "replies", "{}"]) == 0
    assert "not set up" in capsys.readouterr().out
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME and not _audit(cfg)


def test_a_running_stand_in_is_not_touched(cfg, monkeypatch):
    _paned(cfg)
    monkeypatch.setattr(World, "has_live", lambda _self, name: name == NAME)
    with pytest.raises(CctError, match="stop the stand-in first"):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME
    assert mapping_mod.load(cfg, STANDIN) is None


def test_a_private_stand_in_is_not_touched(cfg):
    _paned(cfg, fleet="hush")
    assert privacy.command(cfg, ["Org", "on"], "hush") == 0
    with pytest.raises(CctError) as e:
        adopt.command(cfg, [])
    assert e.value.exit_code == privacy.EXIT_PRIVATE
    assert mapping_mod.load(cfg, STANDIN) is None


def _broken(*_a, **_k):
    raise CctError("disk full", 1)


def test_a_failed_registration_puts_the_stand_in_back(cfg, monkeypatch):
    _paned(cfg)
    with monkeypatch.context() as m:
        m.setattr(headless, "register", _broken)
        with pytest.raises(CctError, match="disk full"):
            adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME
    assert mapping_mod.load(cfg, STANDIN) is None
    assert _audit(cfg)[0]["verdict"] == "failed"
    assert adopt.command(cfg, []) == 0


def test_a_stand_in_that_cannot_go_back_is_named(cfg, monkeypatch):
    _paned(cfg)
    real = rename.rename_session

    def one_way(c, world, old, new, **kw):
        if new == NAME:
            raise CctError("busy", 1)
        return real(c, world, old, new, **kw)

    with monkeypatch.context() as m:
        m.setattr(headless, "register", _broken)
        m.setattr(rename, "rename_session", one_way)
        with pytest.raises(CctError, match="free until the next press"):
            adopt.command(cfg, [])
    assert mapping_mod.load(cfg, STANDIN)["uuid"] == "u-" + NAME
    assert adopt.command(cfg, []) == 0
    assert headless.is_headless_name(cfg, NAME)


def test_usage(cfg):
    with pytest.raises(CctError) as e:
        adopt.command(cfg, ["now"])
    assert e.value.exit_code == EXIT_USAGE


def test_a_failed_registration_with_no_stand_in_says_why(cfg, monkeypatch):
    monkeypatch.setattr(headless, "register", _broken)
    with pytest.raises(CctError, match="disk full"):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME) is None and _audit(cfg)[0]["verdict"] == "failed"


# ---- the move from the old name to call-master, in fleet calls ----

OLD = OLD_NAMES["call_names"][0]


def _legacy(cfg, fleet="hush"):
    """The old call agent as the human registered it, with one message in its inbox."""
    headless.register(cfg, OLD, desc="calls", project="proj-a", fleet=fleet, who="")
    headless.store(cfg, OLD, "web-master", "hello")


def _roster_fleet(cfg, name):
    rows = [
        v
        for p in registry.all_paths(cfg)
        for v in (json.load(open(p, encoding="utf-8")).get("agents") or {}).values()
        if v.get("name") == name
    ]
    return [r.get("fleet") for r in rows]


def _unmoved(cfg):
    assert headless.is_headless_name(cfg, OLD) and mapping_mod.load(cfg, NAME) is None
    assert mapping_mod.load(cfg, OLD)["fleet"] == "hush"
    assert [r["text"] for r in headless.messages(cfg, OLD)] == ["hello"]


def test_the_press_moves_the_old_name_into_the_fleet(cfg, capsys):
    _legacy(cfg)
    _paned(cfg, name="bystander")  # another roster row is left as it is
    assert adopt.command(cfg, []) == 0
    assert f"cct calls: {OLD} is now {NAME}, in fleet web" in capsys.readouterr().out
    m = mapping_mod.load(cfg, NAME)
    assert headless.is_headless(m) and (m["fleet"], m["project"]) == ("web", "proj-a")
    assert mapping_mod.load(cfg, OLD) is None and not headless.is_headless_name(cfg, OLD)
    assert [r["text"] for r in headless.messages(cfg, NAME)] == ["hello"]  # history kept
    assert headless.messages(cfg, OLD) == []
    assert _roster_fleet(cfg, NAME) == ["web"] and _roster_fleet(cfg, OLD) == []
    assert _roster_fleet(cfg, "bystander") == ["web"]
    [row] = _audit(cfg)
    assert row["verdict"] == "ok" and row["to"] == {"moved_from": OLD, "fleet": "web"}
    assert adopt.command(cfg, []) == 0  # a second press does nothing
    assert len(_audit(cfg)) == 1 and capsys.readouterr().out == ""


def test_an_agent_cannot_move_it(cfg, monkeypatch):
    _legacy(cfg)
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg, _proof=None: "a timer")
    with pytest.raises(CctError, match=f"only the human may move {OLD}") as e:
        adopt.command(cfg, [])
    assert e.value.exit_code == EXIT_BLOCKED
    _unmoved(cfg)
    assert _audit(cfg)[0]["verdict"] == "refused" and _roster_fleet(cfg, OLD) == ["hush"]


@pytest.mark.parametrize(
    ("fleet", "said"),
    [("", "set CCT_PLUGIN_CALLS_FLEET in"), ("calls", "fleet 'calls' is in no org")],
)
def test_no_fleet_means_nothing_changes(cfg, fleet, said):
    _legacy(cfg)
    _keys(cfg, fleet=fleet)
    with pytest.raises(CctError, match=said):
        adopt.command(cfg, [])
    _unmoved(cfg)
    assert not _audit(cfg)


def test_a_taken_new_name_changes_nothing(cfg):
    _legacy(cfg)
    _paned(cfg, name=NAME)
    with pytest.raises(CctError, match="call-master is taken"):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME)["uuid"] == "u-" + NAME and mapping_mod.load(cfg, OLD)


def test_a_private_old_agent_is_not_moved(cfg):
    _legacy(cfg, fleet="hush")
    assert privacy.command(cfg, ["Org", "on"], "hush") == 0
    with pytest.raises(CctError) as e:
        adopt.command(cfg, [])
    assert e.value.exit_code == privacy.EXIT_PRIVATE
    assert mapping_mod.load(cfg, NAME) is None


def test_a_move_that_stopped_half_way_is_finished_by_the_next_press(cfg, capsys):
    _legacy(cfg)
    mapping_mod.rename_mapping(cfg, OLD, NAME)
    mapping_mod.set_fields(cfg, NAME, fleet="web")  # the roster row and the inbox are still old
    assert adopt.command(cfg, []) == 0
    assert f"{OLD} is now {NAME}" in capsys.readouterr().out
    assert _roster_fleet(cfg, NAME) == ["web"] and _roster_fleet(cfg, OLD) == []
    assert [r["text"] for r in headless.messages(cfg, NAME)] == ["hello"]
    assert adopt.command(cfg, []) == 0 and len(_audit(cfg)) == 1


def test_an_inbox_already_under_the_new_name_is_not_overwritten(cfg, capsys):
    _legacy(cfg)
    headless.store(cfg, NAME, "someone", "mine")
    assert adopt.command(cfg, []) == 0
    assert "not moved" in capsys.readouterr().err
    assert [r["text"] for r in headless.messages(cfg, NAME)] == ["mine"]
    assert [r["text"] for r in headless.messages(cfg, OLD)] == ["hello"]  # left, nothing deleted


# ---- rev-sec FIX 4 ----


def test_the_old_name_stays_reserved_after_the_move(cfg):
    _legacy(cfg)
    headless.refuse_moved_name(cfg, OLD)  # not before the move: it is still the identity's own
    assert adopt.command(cfg, []) == 0
    assert _reserved(cfg) == [True, True, True]
    headless.refuse_moved_name(cfg, "other-agent")
    assert mapping_mod.load(cfg, OLD) is None and not headless.messages(cfg, OLD)


def test_the_old_name_is_not_reserved_while_a_mapping_holds_it(cfg):
    _legacy(cfg)
    headless.register(cfg, NAME, desc="calls", project="proj-a", fleet="web", who="")
    headless.refuse_moved_name(cfg, OLD)  # both exist: nothing is free to take


def _reserved(cfg):
    def taken(call):
        with pytest.raises(CctError) as e:  # a call that goes through fails the test here
            call()
        return "former name of the call agent" in str(e.value) and e.value.exit_code == EXIT_BLOCKED

    return [
        taken(lambda: mapping_mod.upsert(cfg, OLD, cwd="/nowhere")),
        taken(lambda: mapping_mod.refuse_archived(cfg, OLD, force_new=True)),
        taken(lambda: rename.rename_session(cfg, World(cfg), "x-agent", OLD)),
    ]


def test_a_half_done_move_is_judged_again(cfg):
    _legacy(cfg)
    mapping_mod.rename_mapping(cfg, OLD, NAME)
    mapping_mod.set_fields(cfg, NAME, fleet="web")
    seen = []
    real = rename.membership.check_agent if hasattr(rename, "membership") else None
    from cct import membership

    real = membership.check_agent

    def spy(c, cmd, name, old, new, new_name=""):
        seen.append((name, old, new, new_name))
        return real(c, cmd, name, old, new, new_name)

    membership.check_agent = spy
    try:
        assert adopt.command(cfg, []) == 0
    finally:
        membership.check_agent = real
    assert seen == [(NAME, "web", "web", NAME)]  # asked, with the new mapping's fleet


def test_an_archived_old_name_is_not_brought_back_under_the_new_one(cfg):
    _legacy(cfg)
    mapping_mod.archive_mapping(cfg, OLD, check=lambda *a, **k: None)
    headless.purge_roster(cfg, OLD)
    with pytest.raises(CctError, match=f"{OLD} was archived"):
        adopt.command(cfg, [])
    assert mapping_mod.load(cfg, NAME) is None and not _audit(cfg)


def test_a_stop_before_the_roster_row_is_written_leaves_it_whole(cfg, monkeypatch):
    _legacy(cfg)

    def stop(*_a, **_k):
        raise CctError("stopped", 1)

    monkeypatch.setattr(headless, "enroll", stop)
    with pytest.raises(CctError, match="stopped"):
        adopt.command(cfg, [])
    assert _roster_fleet(cfg, NAME) == ["web"] and _roster_fleet(cfg, OLD) == []


# ---- where the old name comes from
@pytest.fixture
def packed(monkeypatch):
    """Set the packed bytes of the file of old names (None = no file)."""

    def put(raw):
        monkeypatch.setattr(legacy, "_read", lambda: raw)
        legacy._load.cache_clear()

    yield put
    monkeypatch.undo()
    legacy._load.cache_clear()


def test_the_move_reads_the_old_name_from_the_file(cfg, own, capsys):
    """Our hosts: CCT_CALL_NAME is the new name, the old identity is still registered."""
    own(CCT_HUMAN="alex", CCT_CALL_NAME="call-master", CCT_LEGACY_NAMES="required")
    headless.register(cfg, OLD, desc="calls", project="proj-a", fleet="hush", who="")
    headless.store(cfg, OLD, "web-master", "hello")
    assert adopt.command(cfg, []) == 0
    assert f"{OLD} is now call-master, in fleet web" in capsys.readouterr().out
    assert headless.is_headless_name(cfg, "call-master")
    assert not mapping_mod.exists(cfg, OLD)
    assert [r["text"] for r in headless.messages(cfg, "call-master")] == ["hello"]
    assert headless.pin_call_sender(cfg) == "call-master"


def test_another_call_name_is_where_it_moves_to(cfg, own):
    _legacy(cfg)
    own(CCT_HUMAN="alex", CCT_CALL_NAME="desk")
    assert adopt.command(cfg, []) == 0
    assert headless.is_headless_name(cfg, "desk") and not mapping_mod.exists(cfg, OLD)
    with pytest.raises(CctError, match="which is now 'desk'"):
        headless.refuse_moved_name(cfg, OLD)


def test_a_former_name_that_is_the_setting_is_not_moved(cfg, own):
    _legacy(cfg)
    own(CCT_HUMAN="alex", CCT_CALL_NAME=OLD)
    assert adopt.command(cfg, []) == 0
    _unmoved(cfg)
    headless.refuse_moved_name(cfg, OLD)


def test_without_the_file_nothing_is_moved(cfg, packed):
    _legacy(cfg)
    packed(None)
    assert adopt.command(cfg, []) == 0
    assert headless.is_headless_name(cfg, NAME) and headless.is_headless_name(cfg, OLD)


def test_a_broken_file_gives_no_new_agent_a_name(cfg, packed):
    _legacy(cfg)
    packed(b"{")
    with pytest.raises(legacy.LegacyError):
        adopt.command(cfg, [])
    with pytest.raises(legacy.LegacyError):
        headless.refuse_moved_name(cfg, "new-agent")
    headless.refuse_moved_name(cfg, OLD)  # it has a mapping: it goes on
    packed(None)
    _unmoved(cfg)
