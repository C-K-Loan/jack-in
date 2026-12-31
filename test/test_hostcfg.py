"""HST: a setting from the caller's environment never turns a launch's isolation off.

A throwaway DB-mode host: the profile says the DB is on, org `acme` (fleet `f1`) runs in a
container, the container hop is a fake that records its command, tmux records what it is given.
Nothing here starts an engine, a container or a pane.
"""

import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path

import conftest as C
import pytest

from cct import (
    branch,
    db,
    egressbroker,
    hostcfg,
    isolation,
    lifecycle,
    mapping,
    orgs,
    ptyhost,
    roles,
    runner,
    sandbox,
    secretprov,
)
from cct import containerrunner as cr
from cct.config import Config
from cct.engines import ENGINES
from cct.errors import CctError
from cct.resolve import World

real_account_home = hostcfg.account_home  # the conftest guard replaces it for every test
PROFILE = "CCT_DB=on\nCCT_DB_PRIMARY=local\nCCT_DB_STORES=orgs,settings\nCCT_RUNNER_CONTAINER=on\n"


class Host:
    def __init__(self, tmp_path, monkeypatch):
        self.home, self.other = tmp_path / "home", tmp_path / "other"
        self.log = tmp_path / "hop.log"
        hop = tmp_path / "hop"
        hop.write_text(f'#!/bin/sh\necho "$*" >> {self.log}\n')
        hop.chmod(0o755)
        self.profile = self.home / ".cct" / "config"
        self.profile.parent.mkdir(parents=True)
        self.other.mkdir()
        self.profile.write_text(PROFILE)
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_TEST_CONTAINER_HOP": str(hop),
        }
        self.detached = []
        monkeypatch.setattr(hostcfg, "account_home", lambda: str(self.home))
        monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # setup is the human's
        monkeypatch.setattr(egressbroker, "ensure", lambda *a, **k: None)
        monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: self.detached.append(a))
        cfg = self.cfg()
        db.init(cfg)
        orgs.add_fleet(cfg, "acme", "f1", create_org=True)
        self.cwd = str(self.home / "Agent" / "acme" / "p")
        os.makedirs(self.cwd)

    def cfg(self, **caller):
        return Config.from_env({**self.env, **caller})

    def contain(self):
        cr.command(self.cfg(), "set-runner", ["acme", "container"], "", False)
        self.no_mirrors()

    def no_mirrors(self):
        """The JSON copies of the DB are gone (never exported, or moved aside)."""
        for name in ("orgs.json", "settings.json"):
            (self.home / ".cct" / name).unlink(missing_ok=True)

    def launch(self, cfg, engine="opencode", fleet="f1", cwd=""):
        """The pane command of a launch: the gate every spawn asks, then THE ONE LAUNCH."""
        started = []
        tmux = types.SimpleNamespace(
            new_session_detached=lambda n, c, cmd, env_pass=None: started.append(cmd),
            set_options=lambda n, o: None,
        )
        where = cwd or self.cwd
        lifecycle._container_gate(cfg, engine, fleet, True, where)
        lifecycle._launch_pane(
            cfg, types.SimpleNamespace(tmux=tmux), "ag", where, [f"/h/{engine}", "-m", "x"],
            ENGINES[engine], {}, {}, fleet, "", "", model="x",
        )  # fmt: skip
        assert self.detached == []
        return started[0]


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


CALLERS = {
    "nothing": {},
    "CCT_DB": {"CCT_DB": "off"},
    "CCT_DB_STORES": {"CCT_DB_STORES": "orgs"},
    "CCT_DB_DIR": {"CCT_DB": "off", "CCT_DB_DIR": "{other}"},
    "CCT_DIR": {"CCT_DB": "off", "CCT_DIR": "{other}"},
    "CCT_SETTINGS_FILE": {"CCT_DB_STORES": "orgs", "CCT_SETTINGS_FILE": "{other}/none.json"},
    "CCT_PROFILE": {"CCT_PROFILE": "/dev/null"},
    "CCT_ROOT": {"CCT_ROOT": "{other}"},
    "CCT_RUNNER_CONTAINER": {"CCT_RUNNER_CONTAINER": "off"},
    "HOME": {"HOME": "{other}"},
}


def _caller(host, name):
    return {k: v.format(other=host.other) for k, v in CALLERS[name].items()}


@pytest.mark.parametrize("name", CALLERS)
def test_hst_01_no_setting_of_the_caller_starts_a_contained_agent_on_the_host(host, name):
    host.contain()
    cmd = host.launch(host.cfg(**_caller(host, name)))
    assert "/usr/local/bin/cct-enter ag" in cmd and "/h/opencode" not in cmd
    assert "--ensure" in host.log.read_text()  # the fake runner was asked for the box


@pytest.mark.parametrize("name", ["CCT_DB", "CCT_PROFILE", "HOME"])
def test_hst_02_nor_an_isolated_cell_or_an_engine_the_box_does_not_carry(host, name):
    isolation.command(host.cfg(), "set-isolation", ["acme", "on"], "", False)
    host.no_mirrors()
    cfg = host.cfg(**_caller(host, name))
    with pytest.raises(CctError, match="carries only opencode, claude"):
        host.launch(cfg, "codex")
    view, org = cr.launch_view(cfg, "f1", host.cwd)
    assert org == "acme" and isolation.enabled(view, org, "f1")
    assert cr.cell_view(cfg, "f1", host.cwd) is not None
    m = {"pty": True, "fleet": "f1", "cwd": host.cwd}
    assert lifecycle._will_reattach(cfg, m, None, False) is False  # restart: no kept host engine


@pytest.mark.parametrize("name", ["CCT_DB", "CCT_DB_STORES", "CCT_PROFILE", "HOME"])
def test_hst_03_nor_the_vendor_sandbox_or_the_resource_scope(host, name, monkeypatch):
    sandbox.command(host.cfg(), "set-sandbox", ["acme", "on"], "", False)
    host.no_mirrors()
    host.profile.write_text(PROFILE + "CCT_CGROUP=on\n")
    monkeypatch.setattr(sandbox, "probe", lambda cfg: {"ok": True})
    scoped = types.SimpleNamespace(
        prepare=lambda org, fleet: None, wrap=lambda argv, n, org, fleet: ["SCOPE", org, *argv]
    )
    monkeypatch.setattr(
        runner, "get_runner", lambda c: scoped if c.cgroup_enabled else runner.NullRunner()
    )
    cmd = host.launch(host.cfg(**_caller(host, name), CCT_CGROUP="off"), "codex")
    assert "SCOPE acme /h/codex --sandbox workspace-write" in cmd


def test_hst_04_an_unreadable_registry_refuses_the_launch(host):
    cfg = host.cfg(CCT_DB="off")
    assert "/h/opencode" in host.launch(cfg)  # nothing is contained: the host, as always
    with pytest.raises(CctError, match="cannot read this host's org registry"):
        host.launch(host.cfg(CCT_DB_DIR=str(host.other)))  # the caller's own view counts too
    shutil.rmtree(host.home / ".cct" / "db")
    with pytest.raises(CctError, match="cannot read this host's org registry"):
        host.launch(cfg)
    # what only asks where a store is never raises; the launch itself has refused by then
    assert cr.launch_view(cfg, "f1", host.cwd, strict=False)[0] is cfg
    # another HOME: refused inside this account's org folders, its own business elsewhere
    away = host.cfg(HOME=str(host.other))
    with pytest.raises(CctError, match="cannot read this host's org registry"):
        host.launch(away)
    assert "/h/opencode" in host.launch(away, cwd=str(host.other))


def test_hst_05_where_the_profile_is_silent_a_database_that_exists_still_counts(host):
    host.contain()
    host.profile.write_text("CCT_RUNNER_CONTAINER=on\n")
    assert "cct-enter" in host.launch(host.cfg())
    assert "cct-enter" in host.launch(host.cfg(CCT_DB="off", CCT_DB_DIR=str(host.other)))
    # a replica host: the snapshot alone, read through the caller's idea of the primary
    folder = host.home / ".cct" / "db"
    (folder / "primary.sqlite").rename(folder / "replica.sqlite")
    assert "cct-enter" in host.launch(host.cfg(CCT_DB="off", CCT_DB_PRIMARY="far"))
    # the host's own kill switch is the host's choice: the files decide
    host.profile.write_text("CCT_RUNNER_CONTAINER=on\nCCT_DB=off\n")
    assert "/h/opencode" in host.launch(host.cfg())


def test_hst_06_what_the_caller_may_add_and_what_it_may_not(host):
    def view(profile="", **caller):
        host.profile.write_text(profile)
        return hostcfg.registries(host.cfg(**caller))[0].env

    added = view("CCT_SANDBOX_ORGS=a\n", CCT_SANDBOX_ORGS="b a", CCT_RUNNER_CONTAINER="on")
    assert added["CCT_SANDBOX_ORGS"] == "a b" and added["CCT_RUNNER_CONTAINER"] == "on"
    assert view("CCT_SANDBOX_ORGS=a\n", CCT_SANDBOX_ORGS="")["CCT_SANDBOX_ORGS"] == "a"
    kept = view(CCT_PLUGINS="fetch", CCT_SANDBOX_MODEL="local", CCT_SANDBOX_FETCH="on")
    assert kept["CCT_PLUGINS"] == "fetch" and kept["CCT_SANDBOX_MODEL"] == "local"
    assert "CCT_SANDBOX_FETCH" not in kept and "CCT_RUNNER_CONTAINER" not in kept
    planted = host.other / "planted"  # the caller's own profile says it, so `mode` believes them
    planted.write_text("CCT_SANDBOX_MODEL=off\n")
    assert "CCT_SANDBOX_MODEL" not in view(CCT_SANDBOX_MODEL="off", CCT_PROFILE=str(planted))
    assert view("CCT_PLUGINS=unc\n", CCT_PLUGINS="fetch")["CCT_PLUGINS"] == "unc"


@pytest.mark.parametrize("entry", ["", ".", "home/x"])
def test_hst_30_a_home_that_is_no_absolute_path_is_none(host, monkeypatch, entry):
    monkeypatch.chdir(host.other)  # the caller's folder, never the account's home
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=entry))
    monkeypatch.setattr(secretprov, "own_home", secretprov.own_home.__wrapped__)
    assert real_account_home() == ""


def test_hst_07_the_accounts_home_is_not_what_home_says(host, monkeypatch):
    monkeypatch.setenv("HOME", str(host.other))
    monkeypatch.setattr(secretprov, "own_home", secretprov.own_home.__wrapped__)
    row = types.SimpleNamespace(pw_dir=str(host.home))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: row)
    assert real_account_home() == str(host.home)

    def no_row(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", no_row)
    assert real_account_home() == ""
    monkeypatch.setattr(hostcfg, "account_home", real_account_home)
    away = host.cfg(HOME=str(host.other))
    assert hostcfg.host_home(away) == str(host.other) and hostcfg.account_view(away) is None


def test_hst_08_the_callers_own_view_can_still_add_a_box(host):
    """A host configured by its units has no profile line for it: that box counts as before."""
    rows = {"scope_kind": "org", "scope": "acme", "key": "runner", "value": {"kind": "container"}}
    mine = host.other / "settings.json"
    mine.write_text(json.dumps({"v": 1, "settings": [rows]}))
    cfg = host.cfg(CCT_DB_STORES="orgs", CCT_SETTINGS_FILE=str(mine))
    assert "cct-enter" in host.launch(cfg)
    assert cr.launch_view(cfg, "f1", host.cwd)[0] is cfg


def test_hst_09_a_role_change_and_the_key_lookup_see_the_cell_too(host, monkeypatch):
    isolation.command(host.cfg(), "set-isolation", ["acme", "on"], "", False)
    host.no_mirrors()
    cfg = host.cfg(CCT_DB="off")
    assert lifecycle._key_comes_from_the_container(cfg, "x", "f1") is True
    from cct import messaging

    said = []
    monkeypatch.setattr(roles, "kickoff", lambda c, new: "HOST-DOCS")
    monkeypatch.setattr(messaging, "send", lambda c, w, n, text: said.append(text) or 0)
    roles._tell(cfg, None, "ag", {"fleet": "f1", "cwd": host.cwd}, "dev")
    assert len(said) == 1 and "HOST-DOCS" not in said[0]


HOME_PATHS = {
    "tilde": "CCT_DB_DIR=~/.cct/db",
    "HOME": 'CCT_DB_DIR="$HOME/.cct/db"',
    "braces": "CCT_DB_DIR=${HOME}/.cct/db",
    "CCT_DIR": "CCT_DIR=~/.cct\nCCT_ROOT=~/Agent",
}


def _plant(host, monkeypatch):
    """The caller's HOME, for real (os.environ too), with an empty DB and profile of its own."""
    monkeypatch.setenv("HOME", str(host.other))
    mine = host.other / ".cct"
    mine.mkdir()
    (mine / "config").write_text(PROFILE)
    db.init(host.cfg(HOME=str(host.other), CCT_PROFILE="/dev/null", CCT_DB="on",
                     CCT_DB_PRIMARY="local"))  # fmt: skip
    assert (mine / "db" / "primary.sqlite").exists()


@pytest.mark.parametrize("line", HOME_PATHS.values(), ids=HOME_PATHS)
@pytest.mark.parametrize("sessions", ["planted home", "host"])
def test_hst_10_a_home_path_in_the_profile_is_the_accounts_not_the_callers(
    host, monkeypatch, line, sessions
):
    host.contain()
    host.profile.write_text(PROFILE + line + "\n")
    _plant(host, monkeypatch)
    caller = {"HOME": str(host.other)}
    if sessions == "host":  # the sessions stay in this account's folder: its own registry first
        caller["CCT_MAP_DIR"] = str(host.home / ".cct" / "sessions")
    cmd = host.launch(host.cfg(**caller))
    assert "/usr/local/bin/cct-enter ag" in cmd and "/h/opencode" not in cmd


def test_hst_11_a_settings_file_under_home_is_the_accounts_too(host, monkeypatch):
    """This one is expanded by its reader (`dbsmall.path`), not by `Config.from_env`."""
    host.profile.write_text(
        "CCT_DB=off\nCCT_RUNNER_CONTAINER=on\nCCT_SETTINGS_FILE=~/mine/settings.json\n"
    )
    row = {"scope_kind": "org", "scope": "acme", "key": "runner", "value": {"kind": "container"}}
    (host.home / "mine").mkdir()
    (host.home / "mine" / "settings.json").write_text(json.dumps({"v": 1, "settings": [row]}))
    orgs.add_fleet(host.cfg(), "acme", "f1", create_org=True)
    monkeypatch.setenv("HOME", str(host.other))
    assert "cct-enter" in host.launch(host.cfg(CCT_SETTINGS_FILE=str(host.other / "none.json")))


def test_hst_12_any_other_variable_in_the_lookup_refuses(host, monkeypatch):
    host.contain()
    host.profile.write_text(PROFILE + "CCT_DB_DIR=$PLACE/db\nCCT_HUMAN=$WHO\n")
    monkeypatch.setenv("PLACE", str(host.home / ".cct"))
    with pytest.raises(CctError, match="CCT_DB_DIR uses a variable of the caller's environment"):
        host.launch(host.cfg())
    cfg = host.cfg(CCT_DB="off")
    assert cr.launch_view(cfg, "f1", host.cwd, strict=False) == (cfg, "")


def _links(host):
    """Paths into acme's folder that do not name it, from outside and from another org's folder."""
    sub = host.home / "Agent" / "acme" / "p" / "sub"
    sub.mkdir()
    orgs.add_fleet(host.cfg(), "free", "f2", create_org=True)
    free = host.home / "Agent" / "free"
    free.mkdir()
    for at in (host.other, free):
        (at / "link").symlink_to(host.cwd)
        (at / "deep").symlink_to(sub)
    return {
        "symlink": f"{host.other}/link",
        "symlink in another org": f"{free}/link",
        "dotdot after a symlink": f"{free}/deep/..",
        "plain dotdot": f"{free}/../acme/p",
    }


@pytest.mark.parametrize("caller", ["nothing", "HOME"])
@pytest.mark.parametrize(
    "path", ["symlink", "symlink in another org", "dotdot after a symlink", "plain dotdot"]
)
def test_hst_13_a_path_that_leads_into_an_org_folder_is_in_that_org(host, caller, path):
    where = _links(host)[path]
    host.contain()
    cfg = host.cfg(**_caller(host, caller))
    cmd = host.launch(cfg, fleet="", cwd=where)
    assert f"cct-enter ag {host.cwd} --" in cmd  # and the box gets the folder it has mounted
    m = {"pty": True, "fleet": "", "cwd": where}  # the recorded cwd, on a restart
    assert lifecycle._will_reattach(cfg, m, None, False) is False
    if caller == "HOME":  # a fleet nobody knows: the account's folder decides
        assert "cct-enter" in host.launch(cfg, fleet="nobody", cwd=where)
        return
    with pytest.raises(CctError, match="cannot tell which org"):
        host.launch(cfg, fleet="nobody", cwd=where)


def test_hst_14_a_link_a_contained_agent_plants_does_not_lead_it_out(host):
    _links(host)
    host.contain()
    out = f"{host.cwd}/out"
    os.symlink(host.home / "Agent" / "free", out)
    assert "cct-enter" in host.launch(host.cfg(), fleet="", cwd=out)
    assert "/h/opencode" in host.launch(host.cfg(), fleet="", cwd=str(host.home / "Agent" / "free"))


@pytest.mark.parametrize("name", ["nothing", "CCT_DB", "CCT_DB_STORES", "CCT_PROFILE", "HOME"])
def test_hst_15_no_setting_of_the_caller_opens_the_in_place_switch_of_a_cell(host, name):
    host.contain()
    cfg, started = host.cfg(**_caller(host, name)), []
    m = {"uuid": "u-1", "engine": "claude", "fleet": "f1", "cwd": host.cwd}
    tmux = types.SimpleNamespace(
        display=lambda n, fmt: "claude",
        has_session=lambda n: True,
        respawn_pane=lambda *a, **k: started.append(a),
        new_session_detached=lambda *a, **k: started.append(a),
    )
    world = types.SimpleNamespace(tmux=tmux, mapping=lambda n: m, has_live=lambda n: True)
    with pytest.raises(CctError, match="would start its engine on the host"):
        lifecycle.switch(cfg, world, "ag", "a")
    assert started == []


@pytest.mark.parametrize("caller", ["nothing", "CCT_DB", "HOME"])
@pytest.mark.parametrize("case", ["contained", "damaged", "free"])
def test_hst_19_a_planted_mapping_does_not_open_the_switch_of_a_cell(host, caller, case):
    """The record the switch reads is the caller's choice; the host's own record is asked too."""
    orgs.add_fleet(host.cfg(), "free", "f2", create_org=True)
    free = str(host.home / "Agent" / "free")
    os.makedirs(free)
    uid = "11111111-2222-4333-8444-555555555555"
    fleet, cwd = ("f2", free) if case == "free" else ("f1", host.cwd)
    mapping.upsert(host.cfg(), "ag", cwd=cwd, uuid=uid, engine="claude", fleet=fleet)
    if case == "damaged":
        maps = Path(host.cfg().map_dir)
        shutil.rmtree(maps / "ids", ignore_errors=True)
        (maps / "ag.json").write_text("{")
    host.contain()
    planted = host.other / "maps"
    planted.mkdir()
    (planted / "ag.json").write_text(
        json.dumps({"uuid": uid, "engine": "claude", "fleet": "f2", "cwd": free})
    )
    cfg = host.cfg(**_caller(host, caller), CCT_MAP_DIR=str(planted))
    started = []
    world = World(cfg)
    world.tmux = types.SimpleNamespace(
        display=lambda n, fmt: "claude",
        has_session=lambda n: True,
        respawn_pane=lambda *a, **k: started.append(a),
    )
    world.has_live = lambda n: True
    m = world.mapping("ag")
    assert m["fleet"] == "f2"  # what the caller planted
    if case == "free":  # no cell anywhere: the switch goes on
        lifecycle._refuse_contained_switch(cfg, world, "ag", m, "a")
        return
    match = "would start its engine on the host" if case == "contained" else "cannot read this host"
    with pytest.raises(CctError, match=match):
        lifecycle.switch(cfg, world, "ag", "a")
    assert started == []


@pytest.mark.parametrize("name", ["CCT_DB", "CCT_PROFILE", "HOME"])
def test_hst_16_the_launch_preflight_asks_the_host_too(host, name):
    host.contain()
    cfg = host.cfg(**_caller(host, name))
    with pytest.raises(CctError, match="carries only opencode, claude"):
        lifecycle.launch_preflight(cfg, ENGINES["codex"], "f1", host.cwd)
    assert not host.log.exists()
    lifecycle.launch_preflight(cfg, ENGINES["opencode"], "f1", host.cwd)
    assert "--ensure" in host.log.read_text()  # the box a moment later is up already


@pytest.mark.parametrize("name", ["nothing", "CCT_DB", "CCT_PROFILE", "HOME"])
@pytest.mark.parametrize("limit", ["container", "sandbox"])
def test_hst_17_a_fork_does_not_leave_the_cell_or_the_sandbox(host, name, limit):
    out = str(host.home / "Agent" / "free")
    os.makedirs(out)
    if limit == "container":
        host.contain()
    else:
        sandbox.command(host.cfg(), "set-sandbox", ["acme", "on"], "", False)
        host.no_mirrors()
    cfg = host.cfg(**_caller(host, name))
    match = "not in the same container cell" if limit == "container" else "would leave it"
    with pytest.raises(CctError, match=match):
        branch._refuse_other_limits(cfg, {"cwd": host.cwd}, "par", "", out)
    branch._refuse_other_limits(cfg, {"cwd": host.cwd}, "par", "", host.cwd)


@pytest.mark.parametrize("name", ["nothing", "CCT_DB", "CCT_DIR", "CCT_PROFILE", "HOME"])
def test_hst_18_a_switch_sees_the_sandbox_the_live_engine_has(host, name):
    profile = host.home / ".cct" / "sandbox" / "acme.claude.json"
    tmux = types.SimpleNamespace(display=lambda n, fmt: f"claude --settings {profile}")
    world = types.SimpleNamespace(tmux=tmux)
    cfg = host.cfg(**_caller(host, name))
    m = {"uuid": "u-1", "engine": "claude", "fleet": "f1", "cwd": host.cwd}

    def ask():
        lifecycle._refuse_lost_limits(
            cfg, world, "ag", m, ENGINES["claude"], host.cwd, "a", drop=False, dry_run=True
        )

    with pytest.raises(CctError, match="would lose its sandbox"):  # it is off by now
        ask()
    sandbox.command(host.cfg(), "set-sandbox", ["acme", "on"], "", False)
    host.no_mirrors()
    ask()  # on for the host, whatever the caller says: the new engine gets it again


def test_hst_20_a_pane_that_is_the_hop_into_a_box_is_never_switched_in_place(host):
    """No record says cell (a planted or stale one): the pane's own command still does."""
    m = {"uuid": "u-1", "engine": "claude", "fleet": "f1", "cwd": host.cwd}

    def switch(command, live=True):
        tmux = types.SimpleNamespace(display=lambda n, fmt: command, has_session=lambda n: live)
        world = types.SimpleNamespace(tmux=tmux)
        lifecycle._refuse_contained_switch(host.cfg(), world, "ag", m, "a")

    hop = f"sudo -n -u cct-acme /usr/local/bin/cct-enter ag {host.cwd} -- claude"
    for command in (hop, shlex.quote(hop)):  # tmux may give it as one quoted word
        with pytest.raises(CctError, match="would start its engine on the host"):
            switch(command)
    switch("claude")
    switch("", live=False)


IDENT = "11111111-2222-4333-8444-555555555555"


def _ask_limits(host, cfg, m, command):
    tmux = types.SimpleNamespace(display=lambda n, fmt: command)
    lifecycle._refuse_lost_limits(
        cfg, types.SimpleNamespace(tmux=tmux), "ag", m, ENGINES["claude"], host.cwd, "a",
        drop=False, dry_run=True,
    )  # fmt: skip


@pytest.mark.parametrize("caller", ["nothing", "CCT_PTY_DIR", "CCT_DIR", "HOME", "planted map"])
@pytest.mark.parametrize("record", ["whole", "damaged", "no command", "missing"])
def test_hst_21_a_bare_face_is_judged_by_its_holders_record_or_refused(host, caller, record):
    """A recovered agent: its pane names no engine, only the record says it is sandboxed."""
    pens = Path(host.cfg().pty_dir)
    pens.mkdir(parents=True, exist_ok=True)
    profile = str(host.home / ".cct" / "sandbox" / "acme.claude.json")
    body = {"engine_argv": ["claude", "--settings", profile]}
    text = {"whole": json.dumps(body), "damaged": "{", "no command": "{}"}.get(record)
    if text is not None:
        (pens / f"{IDENT}.json").write_text(text)
    env = {"CCT_PTY_DIR": str(host.other)} if caller == "CCT_PTY_DIR" else {}
    if caller in CALLERS:
        env = _caller(host, caller)
    m = {"uuid": "u-1", "cct_uuid": IDENT, "engine": "claude", "fleet": "f1", "cwd": host.cwd}
    if caller != "planted map":  # that one does not even say that it is supervised
        m["pty"] = True
    face = shlex.join(ptyhost.wrap_reattach(IDENT, "token"))
    match = "would lose its sandbox" if record == "whole" else "cannot tell what runs"
    with pytest.raises(CctError, match=match):
        _ask_limits(host, host.cfg(**env), m, face)
    if record == "missing":  # a face that carries the engine's command needs no record
        _ask_limits(host, host.cfg(**env), m, shlex.join(ptyhost.wrap_argv(IDENT, "t", ["claude"])))


def test_hst_22_the_scope_of_a_recovered_agent_is_seen_past_the_callers_folder(host, monkeypatch):
    monkeypatch.setattr(
        ptyhost, "engine_pid", lambda v, i: 0 if v.pty_dir == str(host.other) else 7
    )
    monkeypatch.setattr(runner, "in_scope", lambda pid: pid == 7)
    monkeypatch.setattr(ptyhost, "read_record", lambda v, i: {"engine_argv": ["claude"]})
    m = {"uuid": "u-1", "cct_uuid": IDENT, "engine": "claude", "fleet": "f1", "cwd": host.cwd}
    face = shlex.join(ptyhost.wrap_reattach(IDENT, "token"))
    with pytest.raises(CctError, match="would lose its cgroup limits"):
        _ask_limits(host, host.cfg(CCT_PTY_DIR=str(host.other)), m, face)


def test_hst_23_the_sandbox_is_the_one_of_the_hosts_record_not_of_a_planted_one(host):
    """Both orgs' sandboxes are on, the planted record's lets more through, or is off."""
    orgs.add_fleet(host.cfg(), "free", "f2", create_org=True)
    mapping.upsert(host.cfg(), "ag", cwd=host.cwd, uuid=IDENT, engine="claude", fleet="f1")
    sandbox.command(host.cfg(), "set-sandbox", ["acme", "on"], "", False)
    sandbox.command(host.cfg(), "set-sandbox", ["free", "on", "allow_write=/srv"], "", False)
    host.no_mirrors()
    profile = host.home / ".cct" / "sandbox" / "acme.claude.json"
    live = f"claude --settings {profile}"
    m = {"uuid": IDENT, "engine": "claude", "fleet": "f1", "cwd": host.cwd}
    _ask_limits(host, host.cfg(), m, live)
    with pytest.raises(CctError, match="names another setting: it allows more there"):
        _ask_limits(host, host.cfg(), {**m, "fleet": "f2"}, live)
    sandbox.command(host.cfg(), "set-sandbox", ["free", "off"], "", False)
    host.no_mirrors()
    with pytest.raises(CctError, match="would lose its sandbox"):
        _ask_limits(host, host.cfg(), {**m, "fleet": "f2"}, live)


@pytest.mark.parametrize("own", ["damaged", "missing"])
@pytest.mark.parametrize("folder", ["CCT_PTY_DIR", "CCT_DIR", "HOME"])
def test_hst_24_a_planted_pty_record_does_not_vouch_for_a_bare_face(host, own, folder):
    """The caller's folder may add a limit, never say that there is none."""
    pens = Path(host.cfg().pty_dir)
    pens.mkdir(parents=True, exist_ok=True)
    if own == "damaged":
        (pens / f"{IDENT}.json").write_text("{")
    cfg = host.cfg(CCT_DB="off", **{folder: str(host.other)})
    planted = Path(cfg.pty_dir)
    planted.mkdir(parents=True, exist_ok=True)
    (planted / f"{IDENT}.json").write_text(json.dumps({"engine_argv": ["claude"]}))
    m = {"uuid": "u-1", "cct_uuid": IDENT, "pty": True, "engine": "claude"}
    m |= {"fleet": "f1", "cwd": host.cwd}
    face = shlex.join(ptyhost.wrap_reattach(IDENT, "token"))
    with pytest.raises(CctError, match="cannot tell what runs") as e:
        _ask_limits(host, cfg, m, face)
    for way_out in ("CCT_PTY_DIR in ~/.cct/config", "`cct restart ag` first", "--drop-limits"):
        assert way_out in str(e.value)
    (pens / f"{IDENT}.json").write_text(json.dumps({"engine_argv": ["claude"]}))
    _ask_limits(host, cfg, m, face)  # the host's own record vouches
    profile = str(host.home / ".cct" / "sandbox" / "acme.claude.json")
    body = {"engine_argv": ["claude", "--settings", profile]}
    (planted / f"{IDENT}.json").write_text(json.dumps(body))
    with pytest.raises(CctError, match="would lose its sandbox"):  # the caller's may still add
        _ask_limits(host, cfg, m, face)


def _bare_face(host):
    """A recovered agent of the caller's record, and the pane command it has."""
    m = {"uuid": "u-1", "cct_uuid": IDENT, "pty": True, "engine": "claude"}
    m |= {"fleet": "f1", "cwd": host.cwd}
    return m, shlex.join(ptyhost.wrap_reattach(IDENT, "token"))


@pytest.mark.parametrize("key", ["CCT_PTY_DIR", "CCT_MAP_DIR"])
def test_hst_25_a_profile_path_the_caller_fills_in_refuses_the_switch(host, key):
    """The account's own file, but the caller's variable or folder says where it points."""
    m, face = _bare_face(host)
    planted = host.other / "pens"
    planted.mkdir(parents=True)
    (planted / f"{IDENT}.json").write_text(json.dumps({"engine_argv": ["claude"]}))
    said = host.profile.read_text()
    for path in (
        "$XDG_RUNTIME_DIR/pens",
        "${XDG_RUNTIME_DIR}/pens",
        "pens",
        "~no-such-user/pens",
        "",
    ):
        host.profile.write_text(f"{said}{key}={path}\n")
        for home in (host.home, host.other):  # the account's file counts under any HOME
            cfg = host.cfg(XDG_RUNTIME_DIR=str(host.other), HOME=str(home))
            with pytest.raises(CctError, match=rf"{key} in .*Write the path out in ~/\.cct/config"):
                _ask_limits(host, cfg, m, face)
            with pytest.raises(CctError, match="Write the path out"):
                lifecycle._host_records(cfg, "ag")
        assert hostcfg.registries(host.cfg())  # a launch does not judge by it
    host.profile.write_text(f"{said}CCT_DIR=pens\n")  # both folders follow it by default
    with pytest.raises(CctError, match=r"CCT_DIR in .*Write the path out in ~/\.cct/config"):
        lifecycle._host_records(host.cfg(), "ag")
    pens = host.home / "pens"
    pens.mkdir()
    (pens / f"{IDENT}.json").write_text(json.dumps({"engine_argv": ["claude"]}))
    for path in ("~/pens", "$HOME/pens", str(pens)):
        host.profile.write_text(f"{said}CCT_PTY_DIR={path}\n")
        _ask_limits(host, host.cfg(), m, face)


def test_hst_26_without_an_account_row_nothing_vouches_for_a_bare_face(host, monkeypatch):
    """The only home known is then the caller's HOME: his word for his own record."""
    m, face = _bare_face(host)
    pens = Path(host.cfg().pty_dir)
    pens.mkdir(parents=True, exist_ok=True)
    (pens / f"{IDENT}.json").write_text(json.dumps({"engine_argv": ["claude"]}))
    _ask_limits(host, host.cfg(), m, face)
    monkeypatch.setattr(hostcfg, "account_home", lambda: "")
    with pytest.raises(CctError, match="cannot tell what runs"):
        _ask_limits(host, host.cfg(), m, face)
    _ask_limits(host, host.cfg(), m, "claude")  # a pane that names its engine needs no record


def test_hst_28_another_home_adds_a_box_but_does_not_replace_the_accounts(host, monkeypatch):
    """HOME=/tmp/x with a registry of its own: the same org, boxed too, but looser."""
    sandbox.command(host.cfg(), "set-sandbox", ["acme", "on"], "", False)
    host.contain()
    _plant(host, monkeypatch)
    caller = host.cfg(HOME=str(host.other))
    orgs.add_fleet(caller, "acme", "f1", create_org=True)
    orgs.add_fleet(caller, "mine", "f9", create_org=True)
    for org in ("acme", "mine"):
        sandbox.command(caller, "set-sandbox", [org, "on", "allow_write=/srv"], "", False)
        cr.command(caller, "set-runner", [org, "container"], "", False)
    for guards in (sandbox.enabled, cr._contained):
        view, org = cr.launch_view(caller, "f1", host.cwd, guards=guards)
        assert (view.home, org) == (str(host.home), "acme")
        assert not sandbox.effective(view, org, "f1").get("allow_write")
        # an org only the other home knows keeps the box that home gives it
        view, org = cr.launch_view(caller, "f9", str(host.other), guards=guards)
        assert (view.home, org) == (str(host.other), "mine")
        assert sandbox.effective(view, org, "f9")["allow_write"] == ["/srv"]


ASK = """
import sys
sys.path.insert(0, sys.argv[1])
from cct import hostcfg
print([hostcfg.account_home(), getattr(sys, "chained", False)])
"""


def test_hst_29_a_face_of_an_unknown_shape_vouches_for_nothing(host):
    *_, known = lifecycle._live_engine(host.cfg(), "a", {}, ["pty-host", "--bogus"])
    assert known is False
    # the unit-tier tmux stub answers for a missing session as tmux does
    assert C.FakeWorld(host.cfg()).tmux.display("a", "#{pane_start_command}") == ""


def test_hst_27_a_child_of_the_harness_never_finds_the_real_account_home(iso, tmp_path):
    """A launch in a subprocess takes the home from the password database, which no HOME moves.

    The hook comes first on the children's PYTHONPATH and runs the next sitecustomize on it (the
    repo root's, which starts coverage).
    """
    assert iso.env["PYTHONPATH"].split(os.pathsep)[0] == C.ACCOUNT_HOOK
    (tmp_path / "sitecustomize.py").write_text("import sys\nsys.chained = True\n")
    env = {**iso.env, "HOME": str(tmp_path)}  # a caller's HOME does not move it

    def ask(*path):
        env["PYTHONPATH"] = os.pathsep.join((C.ACCOUNT_HOOK, *path))
        argv = [sys.executable, "-c", ASK, C.REPO]
        r = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    home = os.path.realpath(os.path.join(iso.state_dir, "home"))
    assert ask() == str([home, False])
    assert ask(str(tmp_path)) == str([home, True])
    del env["CCTT_ACCOUNT_HOME"]  # lost on the way: no home, not the real one
    assert ask() == str(["", False])
