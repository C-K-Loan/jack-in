"""Spawn role profiles (`cct <name> --role r`): profiles, kickoff line, role tag, ls filter."""

from __future__ import annotations

import io
import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from conftest import wait_for

from cct import (
    cli,
    containerrunner,
    fleetreport,
    humanproof,
    isolation,
    lifecycle,
    lsfilter,
    mapping,
    mcp,
    messaging,
    registry,
    roles,
    sandboxmodel,
)
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, CctError
from cct.resolve import Resolution, SpawnArgs, World

_SITE_DEV = ["~/Agent/docs/INFRA.md", "~/Agent/cct/main/dash/CCT-AGENT-PROMPT.md"]
SITE_ROLES = {  # what USER's ~/.cct/roles.json holds: the lists that used to be the code defaults
    "dev": _SITE_DEV,
    "master": [
        *_SITE_DEV,
        "~/Agent/docs/BURN-STATS.md",
        "~/Agent/docs/QUOTA.md",
    ],
    "empty": [],
}


def make_cfg(tmp_path, site=True, **env):
    home = tmp_path / "home"
    (home / ".cct").mkdir(parents=True)
    if site:
        (home / ".cct" / "roles.json").write_text(json.dumps(SITE_ROLES))
    return Config.from_env({"HOME": str(home), "CCT_DIR": str(home / ".cct"), **env})


def put(cfg, rel):
    path = os.path.join(cfg.home, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("x")
    return path


def all_docs(cfg):
    return [put(cfg, d[2:]) for docs in SITE_ROLES.values() for d in docs]


def test_rol_01_the_shipped_profiles_are_neutral(tmp_path):
    """A blank install names only the doc that ships with cct, never a site's private paths."""
    p = roles.profiles(make_cfg(tmp_path, site=False))
    assert p["empty"] == []
    assert p["dev"] == p["master"] == [roles._SHIPPED]
    assert os.path.exists(roles._SHIPPED)
    assert "Agent" not in open(roles._SHIPPED).read().split("~/.cct")[0].replace("```", "")
    p["dev"].append("x")  # a caller's copy never edits the shipped table
    assert roles.DEFAULTS["dev"] == [roles._SHIPPED]


def test_rol_01b_a_site_roles_json_brings_back_its_own_lists(tmp_path):
    p = roles.profiles(make_cfg(tmp_path))
    assert len(p["dev"]) == 2 and len(p["master"]) == 4 and p["master"][:2] == p["dev"]


def test_rol_02_roles_json_overrides_and_adds(tmp_path):
    cfg = make_cfg(tmp_path, site=False)
    with open(os.path.join(cfg.cct_dir, "roles.json"), "w") as fh:
        json.dump({"dev": ["~/a.md"], "qa": ["~/q.md"], "bad": "nope"}, fh)
    p = roles.profiles(cfg)
    assert p["dev"] == ["~/a.md"] and p["qa"] == ["~/q.md"] and "bad" not in p
    assert p["master"] == roles.DEFAULTS["master"]
    with open(os.path.join(cfg.cct_dir, "roles.json"), "w") as fh:
        fh.write("not json")
    assert roles.profiles(cfg)["dev"] == roles.DEFAULTS["dev"]  # a broken file adds nothing


def test_rol_03_validate_names_the_set(tmp_path):
    cfg = make_cfg(tmp_path)
    roles.validate(cfg, "")
    roles.validate(cfg, "master")
    with pytest.raises(CctError, match="dev, empty, fix-a-bug, master, "):
        roles.validate(cfg, "boss")


def test_rol_04_kickoff_lists_paths_and_skips_missing(tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    first = put(cfg, "Agent/docs/INFRA.md")
    line = roles.kickoff(cfg, "master")
    assert line == f"Read these first (your role: master): {first}"
    err = capsys.readouterr().err
    assert err.count("WARN") == 3 and "QUOTA.md is missing here" in err
    assert roles.kickoff(cfg, "empty") == "" and roles.kickoff(cfg, "nope") == ""
    assert roles.kickoff(make_cfg(tmp_path / "x"), "dev") == ""  # nothing exists: no line


def test_rol_05_apply_default_explicit_and_throwaway(tmp_path):
    cfg = make_cfg(tmp_path)
    docs = all_docs(cfg)
    sa = SpawnArgs(brief="do it", tags=["t"])
    roles.apply(cfg, sa, throwaway=False)
    assert sa.tags == ["t"]  # the default is not tagged
    assert sa.brief == f"Read these first (your role: dev): {docs[0]}, {docs[1]}\n\ndo it"
    sa = SpawnArgs(role="master")
    roles.apply(cfg, sa, throwaway=True)  # an explicit role wins over the throwaway default
    assert sa.tags == ["role-master"] and sa.brief.count(", ") == 3 and "\n\n" not in sa.brief
    sa = SpawnArgs(brief="b")
    roles.apply(cfg, sa, throwaway=True)
    assert sa.tags == [] and sa.brief == "b"  # empty injects nothing


def test_rol_06_the_kill_switch(tmp_path):
    cfg = make_cfg(tmp_path, CCT_ROLE_PROFILES="off")
    all_docs(cfg)
    sa = SpawnArgs(brief="b")
    roles.apply(cfg, sa, throwaway=False)
    assert sa.tags == [] and sa.brief == "b" and not roles.enabled(cfg)
    buf = io.StringIO()
    roles.show(cfg, buf)
    assert "OFF" in buf.getvalue()


def test_rol_07_show_lists_profiles_with_presence(tmp_path):
    cfg = make_cfg(tmp_path)
    put(cfg, "Agent/docs/INFRA.md")
    buf = io.StringIO()
    assert roles.show(cfg, buf) == 0
    text = buf.getvalue()
    assert "empty: (no docs)" in text and "ok      ~/Agent/docs/INFRA.md" in text
    assert "MISSING ~/Agent/cct/main/dash/CCT-AGENT-PROMPT.md" in text
    assert roles.show(cfg, io.StringIO()) == 0 and cli.cmd_roles(cfg, []) == 0
    with pytest.raises(CctError, match="usage: cct roles"):
        cli.cmd_roles(cfg, ["x"])


def test_rol_08_the_flag_parses_and_a_bad_role_refuses(tmp_path):
    assert cli.parse_spawn_args(["a", "--role", "master"]).role == "master"
    with pytest.raises(CctError, match="needs a value"):
        cli.parse_spawn_args(["a", "--role"])
    cfg = make_cfg(tmp_path)
    with pytest.raises(CctError, match="--role 'boss'"):
        cli.cmd_spawn(cfg, ["a", "--role", "boss", "--detach"])


def test_rol_09_only_a_fresh_spawn_gets_a_role(tmp_path):
    cfg = make_cfg(tmp_path)
    all_docs(cfg)

    def run(mode, **kw):
        sa = SpawnArgs(**kw)
        lifecycle._apply_role(cfg, "agent-x", sa, Resolution(name="agent-x", mode=mode, cwd="/"))
        return sa

    assert run("resume").tags == [] and run("attach").brief == ""
    assert "role-dev" in run("fresh", role="dev").tags and "Read these" in run("fresh").brief
    for kw in ({"bench": True}, {"test": True}, {"ttl": "1h"}):
        assert run("fresh", **kw).brief == ""  # throwaway spawns default to empty
    assert run("fresh", role="master").tags == ["role-master"]


def test_rol_10_the_mcp_spawn_tool_passes_the_role():
    argv = mcp._argv_spawn({"name": "a", "role": "master"})
    assert argv[argv.index("--role") + 1] == "master"
    assert "--role" not in mcp._argv_spawn({"name": "a"})


def test_rol_11_ls_role_matches_the_profile_tag_and_the_name_suffix(tmp_path):
    cfg = make_cfg(tmp_path)
    f = lsfilter.LsFilter(cfg, role="master")
    assert f.match_local("x-master", {}, live=True)  # the name-suffix rule still works
    assert f.match_local("x-dev", {"tags": ["role-master"]}, live=True)  # the spawn profile
    assert not f.match_local("x-dev", {"tags": ["role-dev"]}, live=True)
    assert not f.match_local("x-dev", {}, live=True)


def again(base, **env):
    return Config.from_env({"HOME": base.home, "CCT_DIR": base.cct_dir, **env})


def test_rol_99_prompt_extra_file_is_appended_capped_and_absent_means_unchanged(tmp_path):
    base = make_cfg(tmp_path)
    all_docs(base)
    plain = SpawnArgs(brief="do the thing")
    roles.apply(base, plain, throwaway=False)
    before = plain.brief  # no key set: the kickoff line + brief, exactly as before
    assert "Research" not in before and before.endswith("do the thing")

    note = os.path.join(base.home, ".cct", "prompt-extra.md")
    with open(note, "w", encoding="utf-8") as fh:
        fh.write("## Research goes into kb.user\n- file it first\n")
    cfg = again(base, CCT_PROMPT_EXTRA_FILE="~/.cct/prompt-extra.md")
    sa = SpawnArgs(brief="do the thing")
    roles.apply(cfg, sa, throwaway=False)
    kick = roles.kickoff(cfg, "dev")
    assert sa.brief == f"{kick}\n\n## Research goes into kb.user\n- file it first\n\ndo the thing"
    # a pointer with no brief, and with an empty role (no docs): the pointer alone is the kickoff
    empty = SpawnArgs(role="empty")
    roles.apply(cfg, empty, throwaway=False)
    assert empty.brief == "## Research goes into kb.user\n- file it first"
    # missing file, unset key and an unreadable path: nothing, silently
    for env in ({"CCT_PROMPT_EXTRA_FILE": "/nope/x.md"}, {"CCT_PROMPT_EXTRA_FILE": ""}, {}):
        c = again(base, **env)
        s = SpawnArgs(brief="b")
        roles.apply(c, s, throwaway=False)
        assert s.brief == before.replace("do the thing", "b")
    # capped at 1 KB; throwaways and CCT_ROLE_PROFILES=off never get it
    with open(note, "w", encoding="utf-8") as fh:
        fh.write("y" * 5000)
    assert len(roles.prompt_extra(cfg)) == roles.PROMPT_EXTRA_MAX
    throw = SpawnArgs()
    roles.apply(cfg, throw, throwaway=True)
    assert throw.brief == ""
    off = again(base, CCT_PROMPT_EXTRA_FILE=note, CCT_ROLE_PROFILES="off")
    o = SpawnArgs(brief="b")
    roles.apply(off, o, throwaway=False)
    assert o.brief == "b"


HOST_CCT = ("~/Agent", "/Agent/", "FLEET-REPORT", "which cct", "cct agent-status", "cct send")


def _cell_cfg(tmp_path, monkeypatch):
    """A sandbox-model cell (org acme, fleet f1: isolation on, local) + all site docs."""
    from cct import containerrunner, orgs, settings

    cfg = make_cfg(
        tmp_path, CCT_PROMPT_EXTRA_FILE="~/extra.txt", CCT_SANDBOX_LOCAL="100.64.0.9:8790"
    )  # synthetic: none is shipped
    all_docs(cfg)
    put(cfg, "extra.txt")
    orgs.add_org_file(cfg, "acme")
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on", "model": "local"})
    monkeypatch.setattr(containerrunner, "launch_org", lambda c, fleet, cwd="", strict=True: "acme")
    return cfg


def test_rol_12_a_cell_launch_gets_no_host_cct_kickoff(tmp_path, monkeypatch):
    cfg = _cell_cfg(tmp_path, monkeypatch)
    res = Resolution(name="ent", mode="fresh", cwd="/")
    cell = SpawnArgs(brief="write a story")
    lifecycle._apply_role(cfg, "ent", cell, res, "f1", "/p")
    assert cell.brief == "write a story"  # only the spawner's own brief; no kickoff, no pointer
    assert not any(s in cell.brief for s in HOST_CCT)
    tagged = SpawnArgs(role="master")  # an explicit role is still recorded, with no docs
    lifecycle._apply_role(cfg, "ent", tagged, res, "f1", "/p")
    assert tagged.tags == ["role-master"] and tagged.brief == ""
    # the same spawn outside the cell (other fleet) and an org-less one are unchanged
    plain = SpawnArgs(brief="b")
    lifecycle._apply_role(cfg, "ent", plain, res, "other", "/p")
    assert plain.brief.startswith("Read these first (your role: dev): ")
    assert "~/Agent" in plain.brief or "/Agent/" in plain.brief
    from cct import containerrunner

    monkeypatch.setattr(containerrunner, "launch_org", lambda *a, **k: "")
    free = SpawnArgs(brief="b")
    lifecycle._apply_role(cfg, "ent", free, res, "", "/p")
    assert free.brief.startswith("Read these first (your role: dev): ")


def test_rol_13_the_cell_brief_and_opencode_config_name_no_host_cct(
    tmp_path, monkeypatch, fetch_plugin
):
    from cct import sandboxmodel

    cfg = _cell_cfg(tmp_path, monkeypatch)
    for text in (fetch_plugin.brief(),):
        assert not any(s in text for s in HOST_CCT)
    argv = sandboxmodel.apply(cfg, ["opencode"], "acme", "f1")
    conf = json.loads(argv[1].split("=", 1)[1])
    assert conf["permission"]["external_directory"] == "deny"
    assert not any(s in argv[1] for s in HOST_CCT)
    for m in ("openrouter", "local"):
        assert json.loads(sandboxmodel.config_json(cfg, m))["permission"] == {
            "external_directory": "deny"
        }


def test_rol_14_prepare_session_hands_the_cell_its_fleet_and_cwd(tmp_path, monkeypatch):
    """The real launch path (prepare_session) must pass the spawn's fleet and cwd to the role step,
    or a cell fleet is never recognised. Stops right after it (the rest is not under test)."""
    cfg = make_cfg(tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    seen = {}

    class Stop(Exception):
        pass

    def record(c, name, sa, res, fleet="", cwd=""):
        seen.update(fleet=fleet, cwd=cwd, name=name)

    def stop(c):
        raise Stop

    monkeypatch.setattr(lifecycle, "_apply_role", record)
    monkeypatch.setattr(lifecycle.fleetreq, "enabled", stop)
    res = Resolution(name="ent", mode="fresh", cwd=str(proj))

    class W:
        def mapping(self, name):
            return {}

    sa = SpawnArgs(fleet="f1", engine="opencode", cwd=str(proj))
    with pytest.raises(Stop):
        lifecycle.prepare_session(cfg, W(), res, sa)
    assert seen == {"fleet": "f1", "cwd": str(proj), "name": "ent"}


# --- `cct role`: the role of an agent that already runs ---


def _role_audit(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")) as fh:
        return [json.loads(ln) for ln in fh]


def _agent(cfg, name="alpha-dev", reg_role="dev", **fields):
    """A mapping plus (unless `reg_role` is '') a registry row for `name`."""
    os.makedirs(cfg.agent_root, exist_ok=True)
    mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", fleet="alpha", **fields)
    if reg_role:
        os.makedirs(os.path.join(cfg.agent_root, "alpha"), exist_ok=True)
        registry.upsert(cfg, "alpha", name, fleet="alpha", role=reg_role)
    return name


def _reg_role(cfg, name):
    return fleetreport._caller_role(cfg, name)


def _change(cfg, name, new="", world=None, **kw):
    out = io.StringIO()
    rc = roles.change(cfg, world or World(cfg), name, new, out=out, **kw)
    return rc, out.getvalue()


@pytest.fixture
def human(monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")


@pytest.fixture
def agent_caller(monkeypatch):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "an agent pane")


def test_rol_20_promotion_moves_the_role_everywhere_and_a_demotion_is_free(iso, monkeypatch, human):
    cfg = iso.cfg
    name = _agent(cfg, tags=["keep", "role-dev"], mcp=True)
    assert _change(cfg, name) == (0, "dev  mcp=core\n")
    rc, out = _change(cfg, name, "manager")
    assert rc == 0 and out == "cct role: alpha-dev: dev -> manager  mcp=full\n"
    m = mapping.load(cfg, name)
    assert m["role"] == "manager" and m["tags"] == ["keep", "role-manager"]
    assert _reg_role(cfg, name) == "manager"
    row = _role_audit(cfg)[-1]
    assert (row["verdict"], row["from"], row["to"]) == ("ok", "", "manager")
    assert len(row["loosens"]) == 2
    assert _change(cfg, name, "manager") == (0, "cct role: 'alpha-dev' is already manager\n")

    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "an agent pane")
    assert _change(cfg, name, "lead")[0] == 0  # manager to lead adds nothing
    assert _change(cfg, name, "dev")[1].endswith("lead -> dev  mcp=core\n")
    m = mapping.load(cfg, name)
    assert m["role"] == "dev" and m["tags"] == ["keep", "role-dev"]
    assert _reg_role(cfg, name) == "dev"
    assert _role_audit(cfg)[-1]["by"] == "agent" and _role_audit(cfg)[-1]["loosens"] == []


def test_rol_21_an_agent_cannot_promote(iso, agent_caller):
    cfg = iso.cfg
    name = _agent(cfg)
    before = mapping.load(cfg, name)
    with pytest.raises(CctError, match=r"only the human may do that \(an agent pane\)") as e:
        _change(cfg, name, "manager")
    assert e.value.exit_code == EXIT_BLOCKED
    assert mapping.load(cfg, name) == before and _reg_role(cfg, name) == "dev"
    assert _role_audit(cfg)[-1]["verdict"] == "refused"


@pytest.mark.parametrize("profile", ["core", "full"])
@pytest.mark.parametrize(
    ("name", "reg_role"),
    [("alpha-new", ""), ("alpha-manager", "manager"), ("alpha-dev", "dev")],
)
def test_rol_22_only_the_stored_role_decides_who_needs_the_human(
    iso, agent_caller, profile, name, reg_role
):
    """The caller's CCT_MCP_PROFILE, a manager's name or registry row and the tag are self-given:
    none of them makes a promotion "adds nothing"."""
    iso.env["CCT_MCP_PROFILE"] = profile
    cfg = iso.cfg
    _agent(cfg, name, reg_role=reg_role, tags=["role-manager"])
    assert _change(cfg, name) == (0, f"{reg_role or '(none)'}  mcp={profile}\n")
    with pytest.raises(CctError, match=r"full cct MCP tool set .* write its fleet's report") as e:
        _change(cfg, name, "manager")
    assert e.value.exit_code == EXIT_BLOCKED
    assert not mapping.load(cfg, name).get("role")
    row = _role_audit(cfg)[-1]
    assert (row["verdict"], row["by"], len(row["loosens"])) == ("refused", "agent", 2)


def test_rol_23_the_audit_names_a_human_only_with_the_strict_proof(iso, monkeypatch, human, capsys):
    cfg = iso.cfg
    name = _agent(cfg)
    monkeypatch.setattr(humanproof, "strict", lambda: False)
    _change(cfg, name, "manager")
    row = _role_audit(cfg)[-1]
    assert (row["by"], row["proof"]) == ("unverified", isolation.UNPROVEN)
    assert "NOT proven to be the human" in capsys.readouterr().err
    _change(cfg, name, "dev")
    assert "NOT proven" not in capsys.readouterr().err  # a demotion loosens nothing
    monkeypatch.setattr(humanproof, "strict", lambda: True)
    _change(cfg, name, "manager")
    assert (_role_audit(cfg)[-1]["by"], _role_audit(cfg)[-1]["proof"]) == ("human", "root")
    assert "NOT proven" not in capsys.readouterr().err


def test_rol_24_refusals_and_the_command(iso, human, capsys):
    cfg = iso.cfg
    name = _agent(cfg)
    with pytest.raises(CctError, match=r"not one of: architect, .*manager"):
        _change(cfg, name, "wizard")
    with pytest.raises(CctError, match="no mapping for 'nobody'"):
        _change(cfg, "nobody", "manager")
    with pytest.raises(CctError, match="own host"):
        _change(cfg, "host-a:alpha-dev", "manager")
    for argv in ([], ["a", "dev", "x"], [name, "--nope"]):
        with pytest.raises(CctError, match="usage: cct role"):
            cli.cmd_role(cfg, argv)
    assert cli.cmd_role(cfg, [name]) == 0
    assert capsys.readouterr().out == "dev  mcp=core\n"


def test_rol_25_the_role_survives_a_resume_a_rename_and_a_new_registry_key(iso, human):
    cfg = iso.cfg
    name = _agent(cfg)
    _change(cfg, name, "manager")
    mapping.upsert(cfg, name, cwd=cfg.agent_root)  # what a resume writes
    assert mapping.load(cfg, name)["role"] == "manager"
    entry = registry.upsert(cfg, "alpha", name, session_id="sess-2")  # re-keyed by its id
    assert entry["role"] == "manager"
    mapping.rename_mapping(cfg, name, "alpha-boss")
    assert mapping.load(cfg, "alpha-boss")["role"] == "manager"


def test_rol_26_the_registry_writer_skips_rows_that_are_gone_or_not_rows(tmp_path):
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"agents": {"a": {"name": "x", "role": "dev"}, "b": "junk"}}))
    registry.set_role("x", "manager", [(str(reg), "a", {})])
    assert json.loads(reg.read_text())["agents"]["a"]["role"] == "manager"
    before = reg.read_text()
    registry.set_role("gone", "manager", [(str(reg), "a", {})])
    assert reg.read_text() == before


def test_rol_27_the_report_check_reads_the_role_the_verb_set(iso, monkeypatch, human):
    """A demoted agent stops being the report's writer even if a registry row still says manager."""
    cfg = iso.cfg
    name = _agent(cfg, "alpha-manager", reg_role="manager")
    _change(cfg, name, "dev")
    registry.set_role(name, "manager", registry.registry_index(cfg)[name])
    with pytest.raises(CctError, match="registered as 'dev', not a manager"):
        fleetreport.set_report(cfg, World(cfg), name=name, cooking="x")


def test_rol_34_a_new_conversation_over_the_name_loses_the_role(iso, human, capsys):
    cfg = iso.cfg
    name = _agent(cfg, tags=["keep"])
    _change(cfg, name, "manager")
    m = roles.forget(cfg, World(cfg), name, mapping.load(cfg, name))
    assert not m["role"] and mapping.load(cfg, name)["tags"] == ["keep"]
    assert _reg_role(cfg, name) == "dev" and "'manager' is dropped" in capsys.readouterr().err
    mapping.upsert(cfg, name, cwd=cfg.agent_root)
    assert "role" not in mapping.load(cfg, name)
    # `--role ops --new` replaced the tags already: only the role itself is left to drop
    _change(cfg, name, "manager")
    mapping.upsert(cfg, name, cwd=cfg.agent_root, tags=["role-ops"])
    roles.forget(cfg, World(cfg), name, mapping.load(cfg, name))
    assert mapping.load(cfg, name)["tags"] == ["role-ops"]


class _Live:
    """A world where `alpha-dev` runs, with no tmux behind it."""

    tmux = SimpleNamespace(has_session=lambda name: False)

    def has_live(self, name):
        return True


@pytest.fixture
def told(monkeypatch):
    sent = []

    def send(cfg, world, name, text):
        sent.append((name, text))
        return EXIT_OK

    monkeypatch.setattr(messaging, "send", send)
    monkeypatch.setattr(lifecycle, "self_session_name", lambda cfg, world: "somebody-else")
    return sent


def test_rol_28_the_running_agent_is_told_its_role_and_docs(tmp_path, monkeypatch, human, told):
    cfg = make_cfg(tmp_path)
    docs = all_docs(cfg)
    name = _agent(cfg, mcp=True)
    _change(cfg, name, "master", _Live())
    who, text = told.pop()
    assert who == name and "role is now: master" in text and "after your next cct tool call" in text
    assert text.endswith(", ".join(docs[2:6]))
    _change(cfg, name, "dev", _Live())
    assert "tool set" not in told[0][1] and "(your role: dev)" in told.pop()[1]
    _change(cfg, name, "test", _Live(), tell=False)
    monkeypatch.setattr(lifecycle, "self_session_name", lambda cfg, world: name)
    _change(cfg, name, "ops", _Live())  # the agent changed itself: it knows
    assert told == []


def test_rol_29_no_docs_for_a_cell_or_with_role_profiles_off(tmp_path, monkeypatch, human, told):
    cfg = make_cfg(tmp_path, CCT_ROLE_PROFILES="off")
    all_docs(cfg)
    name = _agent(cfg)
    _change(cfg, name, "dev", _Live())
    assert "Read these first" not in told.pop()[1]
    cfg = Config.from_env({k: v for k, v in cfg.env.items() if k != "CCT_ROLE_PROFILES"})
    monkeypatch.setattr(containerrunner, "launch_org", lambda *a, **k: "acme")
    monkeypatch.setattr(sandboxmodel, "cell_applies", lambda *a: True)
    _change(cfg, name, "master", _Live())
    assert "Read these first" not in told.pop()[1]


def test_rol_30_an_agent_that_cannot_be_told_still_has_its_role(
    tmp_path, monkeypatch, human, told, capsys
):
    cfg = make_cfg(tmp_path)
    name = _agent(cfg)
    monkeypatch.setattr(messaging, "send", lambda *a: EXIT_FAILED)
    assert _change(cfg, name, "ops", _Live())[0] == 0
    assert "was not told (send rc 3)" in capsys.readouterr().err

    def refuse(*a):
        raise CctError("its pane shows a dialog", EXIT_BLOCKED)

    monkeypatch.setattr(messaging, "send", refuse)
    assert _change(cfg, name, "test", _Live())[0] == 0
    assert "was not told: its pane shows a dialog" in capsys.readouterr().err
    assert mapping.load(cfg, name)["role"] == "test"


def _req(method, rid=1, **params):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"


def test_rol_31_a_running_mcp_server_follows_the_role(iso, monkeypatch, human):
    cfg = iso.cfg
    name = _agent(cfg)
    walks = []

    def self_name(c):
        walks.append(1)
        return name

    ran = []

    def run(c, argv):
        ran.append(argv)
        return 0, "[]", ""

    monkeypatch.setattr(mcp, "_self_name", self_name)
    monkeypatch.setattr(mcp, "_run_cct", run)

    def script():
        """One client's session, with role changes between its requests."""
        yield _req("tools/call", 0, name="ls")  # full only; the client has listed nothing yet
        yield _req("tools/list", 1)
        yield _req("tools/call", 2, name="who")
        _change(cfg, name, "manager")
        yield _req("ping", 3)
        yield _req("tools/call", 4, name="who")
        yield _req("tools/list", 5)
        yield _req("tools/call", 6, name="ls")
        _change(cfg, name, "dev")
        yield _req("tools/call", 7, name="ls")
        yield "[]\n"

    out = io.StringIO()
    mcp.serve(cfg, script(), out)
    got = [json.loads(ln) for ln in out.getvalue().splitlines()]
    order = [r["id"] if "id" in r else r["method"] for r in got]
    changed = "notifications/tools/list_changed"
    assert order == [0, 1, 2, 3, 4, changed, 5, 6, 7, changed, None]
    by_id = {r["id"]: r.get("result") for r in got if "id" in r}
    assert len(by_id[1]["tools"]) == len(mcp.CORE)
    assert len(by_id[5]["tools"]) == len(mcp.TOOLS)
    assert [by_id[i]["isError"] for i in (0, 2, 4, 6, 7)] == [True, False, False, False, True]
    assert [a[0] for a in ran] == ["who", "who", "ls"]
    assert len(walks) == 1  # the process walk is not repeated per request
    hello = mcp.handle(cfg, json.loads(_req("initialize")))
    assert hello["result"]["capabilities"]["tools"]["listChanged"] is True


def test_rol_32_the_server_keeps_to_its_own_agent(iso, monkeypatch, human):
    cfg = iso.cfg
    name = _agent(cfg)
    me = [name]
    monkeypatch.setattr(mcp, "_self_name", lambda c: me[0])
    live = mcp._LiveProfile(cfg, "core")
    assert live() == "core"
    full_host = Config.from_env({**iso.env, "CCT_MCP_PROFILE": "full"})
    assert mcp._LiveProfile(full_host, "core")() == "core"  # started `--profile core`: it stays
    mapping.rename_mapping(cfg, name, "alpha-two")
    me[0] = "alpha-two"
    _agent(cfg)  # another agent takes the old name and is made a manager
    _change(cfg, name, "manager")
    assert live() == "core"
    _change(cfg, "alpha-two", "manager")
    assert live() == "full"
    assert mcp._LiveProfile(cfg, "full")() == "full"
    me[0] = ""
    assert mcp._LiveProfile(cfg, "core")() == "core"  # not inside a cct session

    def unreadable(c):
        raise CctError("store down", EXIT_FAILED)

    monkeypatch.setattr(mcp, "_self_name", unreadable)
    assert mcp._LiveProfile(cfg, "core")() == "core"


@pytest.mark.integration
def test_rol_33_a_live_agent_is_promoted_with_its_process_and_mcp_server_kept(iso, monkeypatch):
    """End to end on the dummy engine: same pane pid, same `cct mcp` process, new tools, told."""
    name = iso.name("livedev")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")

    def pane_pid():
        return iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip()

    pid, uuid = pane_pid(), iso.read_mapping(name)["uuid"]
    refused = iso.run_in(name, "role", name, "manager")
    assert refused.returncode == EXIT_BLOCKED and "only the human" in refused.stderr
    env = {**iso.env, **iso.pane_env(name)}
    server = subprocess.Popen(
        [*iso.pane_prog(name), "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )

    def ask(line):
        server.stdin.write(line)
        server.stdin.flush()
        return json.loads(server.stdout.readline())

    try:
        assert len(ask(_req("tools/list"))["result"]["tools"]) == len(mcp.CORE)
        monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
        assert _change(iso.cfg, name, "manager")[0] == 0
        wait_for(lambda: "role is now: manager" in iso.pane_text(name), desc="told")
        assert ask(_req("tools/call", name="who"))["result"]["isError"] is False
        assert json.loads(server.stdout.readline())["method"].endswith("list_changed")
        assert len(ask(_req("tools/list"))["result"]["tools"]) == len(mcp.TOOLS)
    finally:
        server.stdin.close()
        server.wait(timeout=20)
        server.stdout.close()
    assert pane_pid() == pid and iso.read_mapping(name)["uuid"] == uuid
    iso.tmux("kill-session", "-t", f"={name}")
    res = Resolution(name=name, mode="resume", uuid=uuid, cwd=iso.agent_root)
    lifecycle.create_session(iso.cfg, World(iso.cfg), res, SpawnArgs(detach=True))
    assert iso.read_mapping(name)["role"] == "manager"  # the same conversation came back
    iso.tmux("kill-session", "-t", f"={name}")
    res = Resolution(name=name, mode="fresh", cwd=iso.agent_root)
    lifecycle.create_session(iso.cfg, World(iso.cfg), res, SpawnArgs(detach=True, force_new=True))
    assert not iso.read_mapping(name).get("role")  # `--new`: another conversation, no rights
    iso.run("role", name, "dev", "--no-tell", check=0)  # free: no human in this call
    assert iso.run("role", name, check=0).stdout == "dev  mcp=core\n"
    assert name in iso.run("ls", "--role", "dev", check=0).stdout
    assert name not in iso.run("ls", "--role", "manager", check=0).stdout
