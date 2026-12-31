"""P0: an opencode agent's revive reattaches its old chat; a cell pane that dies is kept and said.

opencode mints its `ses_` id on the first message, in its own sqlite store. cct reads it from there
(opencodeid), records it in the mapping, and revives with `--session <id>`. A container cell's pane
is `sudo ... podman exec -it opencode`, so when opencode exits the pane (and the tmux session)
vanished and the attached client printed a bare `[exited]`: now `remain-on-exit` keeps it.
"""

import json
import os
import sqlite3
import types

import pytest
from conftest import DUMMY, wait_for
from test_containerrunner import _boxcfg, _hop
from test_db import _primary_env

from cct import containerrunner as cr
from cct import (
    db,
    engines,
    ids,
    lifecycle,
    mapping,
    opencodeid,
    panegone,
    privacy,
    rename,
    settings,
    transcripts,
)
from cct.config import Config
from cct.engines import ENGINES
from cct.errors import CctError
from cct.resolve import Resolution, SpawnArgs, World

SES_A = "ses_d8291f2baffebjJCenxO7MM5Lb"
SES_B = "ses_d832b0f4dffeCIhfVws2Z7WXIm"
SES_SUB = "ses_aaaaaaaaaaaaaaaaaaaaaaaaaa"
BOX = "/srv/cells/x/project"


def _store(path, rows):
    """An opencode store holding `(id, directory, time_updated, parent_id, archived)` rows."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE session (id text PRIMARY KEY, directory text NOT NULL, parent_id text, "
        "time_updated integer NOT NULL, time_archived integer)"
    )
    for sid, d, t, parent, arch in rows:
        con.execute("INSERT INTO session VALUES (?,?,?,?,?)", (sid, d, parent, t, arch))
    con.commit()
    con.close()
    return path


def test_oc_00_launch_poll_of_a_launch_that_has_not_happened_is_none(iso):
    """The poll helper's not-yet-written branch, hit on purpose (it was a timing race)."""
    assert iso.launch_or_none("ses_never_launched") is None


@pytest.fixture(autouse=True)
def _no_broker(monkeypatch):
    from cct import egressbroker

    monkeypatch.setattr(egressbroker, "ensure", lambda cfg, org, fleet="": None)


def _cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path / "h"), "CCT_DIR": str(tmp_path / "cct")})


def _xdg_db(cfg, name):
    return os.path.join(cfg.cct_dir, "opencode-xdg", name, "opencode", "opencode.db")


def test_oc_01_latest_is_the_newest_top_level_unarchived_session_of_the_folder(tmp_path):
    db = _store(
        str(tmp_path / "s.db"),
        [
            (SES_B, "/w", 100, None, None),
            (SES_A, "/w", 200, None, None),  # newest of /w
            (SES_SUB, "/w", 900, SES_A, None),  # a sub-agent session never leads
            ("ses_archivedarchived12", "/w", 800, None, 5),
            ("ses_otherfolderother12", "/other", 999, None, None),
        ],
    )
    assert opencodeid.latest_in(db, ("/w",)) == SES_A
    assert opencodeid.latest_in(db, ("/nowhere",)) == ""
    assert opencodeid.latest_in(db, ("/nowhere", "/other")) == "ses_otherfolderother12"
    assert opencodeid.latest_in(str(tmp_path / "absent.db"), ("/w",)) == ""
    junk = tmp_path / "junk.db"
    junk.write_text("not a sqlite file")
    assert opencodeid.latest_in(str(junk), ("/w",)) == ""  # could not look: never a crash
    assert opencodeid.valid(SES_A) and not opencodeid.valid("ses_x; rm -rf /")
    assert not opencodeid.valid("") and not opencodeid.valid("claude-uuid")


def test_oc_02_find_keeps_a_recorded_id_unless_a_readable_store_contradicts_it(tmp_path):
    cfg = _cfg(tmp_path)
    db = _store(_xdg_db(cfg, "ag"), [(SES_A, "/w", 200, None, None)])
    assert opencodeid.find(cfg, "ag", "", "/w") == SES_A  # nothing recorded: the newest
    assert opencodeid.find(cfg, "ag", "", "/w", SES_A) == SES_A  # recorded and held
    assert opencodeid.find(cfg, "ag", "", "/w", SES_B) == SES_A  # recorded, store lacks it
    os.unlink(db)
    assert opencodeid.find(cfg, "ag", "", "/w", SES_B) == SES_B  # no store: it proves nothing
    assert opencodeid.find(cfg, "ag", "", "/w") == ""  # no id, no store: a fresh start
    open(db, "w").write("garbage")  # unreadable store: also proves nothing
    assert opencodeid.find(cfg, "ag", "", "/w", SES_B) == SES_B


def test_oc_02b_a_neighbours_conversation_is_never_handed_out(tmp_path):
    cfg = _cfg(tmp_path)
    _store(
        _xdg_db(cfg, "ag"),
        [(SES_A, "/w", 200, None, None), (SES_B, "/w", 100, None, None)],
    )
    mapping.upsert(cfg, "other", cwd="/w", uuid=SES_A, engine="opencode")  # owns the newest
    assert opencodeid.find(cfg, "ag", "", "/w") == SES_B
    mapping.upsert(cfg, "other2", cwd="/w", uuid=SES_B, engine="opencode")
    assert opencodeid.find(cfg, "ag", "", "/w") == ""  # both owned: a fresh start


def test_oc_03_a_cell_agent_is_read_from_the_cells_state(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    state = str(tmp_path / "cellhome" / "state")
    monkeypatch.setattr(cr, "cell_view", lambda c, fleet, cwd: (state, BOX))
    _store(
        os.path.join(state, ".local", "share", "opencode", "opencode.db"),
        [(SES_A, BOX, 5, None, None)],  # the box records the folder at ITS path
    )
    assert opencodeid.find(cfg, "ag", "f1", "/home/user/Agent/org/project") == SES_A


def test_oc_04_cell_view_is_the_cells_state_only_for_a_container_launch(tmp_path):
    cfg = _boxcfg(tmp_path)
    cwd = f"{cfg.agent_root}/acme/p"
    state, in_box = cr.cell_view(cfg, "f1", cwd)
    assert state.endswith("/state") and in_box == cwd
    assert cr.cell_view(cfg, "", "/nowhere/else") is None  # no org derivable: not a cell
    plain = Config.from_env({"HOME": str(tmp_path / "plain"), "CCT_TEST_MODE": "1"})
    assert cr.cell_view(plain, "", "") is None


def test_oc_05_resume_argv_is_by_id_and_never_the_newest(tmp_path):
    cfg = _cfg(tmp_path)
    eng = ENGINES["opencode"]
    assert eng.resume_argv(cfg, session_id="") is None  # nothing precise to resume: fresh
    assert eng.resume_argv(cfg, session_id="not-an-id") is None
    argv = eng.resume_argv(cfg, model="p/m", session_id=SES_A)
    assert argv[-4:] == ["--session", SES_A, "-m", "p/m"] and "--continue" not in argv
    assert eng.resume_argv(cfg, session_id=SES_A)[-2:] == ["--session", SES_A]


def test_oc_06_backstop_records_the_id_once_and_never_overwrites(tmp_path):
    cfg = _cfg(tmp_path)
    cwd = str(tmp_path / "w")
    _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 200, None, None)])
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="", engine="opencode")
    opencodeid.backstop(cfg, "ag")
    assert mapping.load(cfg, "ag")["uuid"] == SES_A
    mapping.set_fields(cfg, "ag", uuid=SES_B)
    opencodeid.backstop(cfg, "ag")  # an id is recorded: persist once
    assert mapping.load(cfg, "ag")["uuid"] == SES_B
    mapping.upsert(cfg, "bare", cwd=cwd, uuid="", engine="opencode")
    opencodeid.backstop(cfg, "bare")  # no store holds a session: nothing to record
    assert mapping.load(cfg, "bare")["uuid"] == ""
    mapping.upsert(cfg, "cl", cwd=cwd, uuid="", engine="claude")
    opencodeid.backstop(cfg, "cl")  # another engine: untouched
    assert mapping.load(cfg, "cl")["uuid"] == ""
    opencodeid.backstop(cfg, "no-such-agent")  # never raises


def test_oc_07_revive_passes_the_session_flag_and_records_the_id(iso):
    iso.setup_fleet_key(iso.name("fl"))
    name = iso.name("ocdev")
    iso.write_mapping(name, uuid="", cwd=iso.agent_root, engine="opencode", fleet=iso.name("fl"))
    _store(
        os.path.join(iso.cct_dir, "opencode-xdg", name, "opencode", "opencode.db"),
        [(SES_B, iso.agent_root, 100, None, None), (SES_A, iso.agent_root, 200, None, None)],
    )
    r = iso.run(name, "--detach", env={"CCT_ENGINE_CMD_OPENCODE": DUMMY}, check=0)
    assert "cannot reliably resume" not in r.stderr
    launch = wait_for(lambda: iso.launch_or_none(SES_A), desc="opencode resume launch")
    argv = launch["argv"]
    assert argv[argv.index("--session") + 1] == SES_A and "--continue" not in argv
    m = iso.read_mapping(name)
    assert m["uuid"] == SES_A and m["resume_status"] == "resumed"


def test_oc_08_a_cell_pane_is_kept_after_its_engine_exits(tmp_path):
    hop, _log = _hop(tmp_path)
    cfg = _boxcfg(tmp_path, hop)
    opts = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: None,
        set_options=lambda n, o: opts.append(dict(o)),
    )
    world = types.SimpleNamespace(tmux=tmux)
    cwd = f"{cfg.agent_root}/acme/p"
    lifecycle._launch_pane(
        cfg, world, "ag", cwd, ["opencode", "-m", "x"], ENGINES["opencode"], {}, {}, "f1", "",
        "ident", model="x",
    )  # fmt: skip
    assert opts[0]["remain-on-exit"] == "on"
    opts.clear()
    lifecycle._launch_pane(
        _cfg(tmp_path), world, "ag", cwd, ["opencode"], ENGINES["opencode"], {}, {}, "", "",
        "", model="",
    )  # fmt: skip
    assert "remain-on-exit" not in opts[0]  # a host pane keeps its old behaviour


class _DeadPane:
    """A tmux whose cell pane's engine exited with `status`/`signal`, kept by remain-on-exit."""

    def __init__(self, dead=True, status="1", signal="", live=True):
        self.live, self.dead, self.vals = live, dead, {
            "#{pane_dead_status}": status,
            "#{pane_dead_signal}": signal,
        }  # fmt: skip
        self.killed = []

    def has_session(self, name):
        return self.live

    def pane_dead(self, name):
        return self.dead

    def display(self, name, fmt):
        return self.vals[fmt]

    def capture_pane(self, name, scrollback=None):
        assert scrollback  # the last screen is in the history once tmux paints "Pane is dead"
        return "opencode: fatal: out of memory\n$ \n"

    def kill_session(self, name):
        self.killed.append(name)
        return True


def test_oc_09_bury_records_why_the_pane_died_and_frees_the_name(tmp_path):
    cfg = _cfg(tmp_path)
    mapping.upsert(cfg, "ag", cwd="/w", uuid=SES_A, engine="opencode")
    tmux = _DeadPane(status="137", signal="9")
    assert panegone.bury(cfg, types.SimpleNamespace(tmux=tmux), "ag") is True
    assert tmux.killed == ["ag"]
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] == 137 and row["source"] == "dead-pane signal=9"
    assert "out of memory" in " ".join(row["tail"])
    tmux2 = _DeadPane(status="", signal="")  # tmux did not say: no code is claimed
    assert panegone.bury(cfg, types.SimpleNamespace(tmux=tmux2), "ag") is True
    row = [json.loads(x) for x in open(os.path.join(cfg.cct_dir, "harness.jsonl"))][-1]
    assert row["exit_code"] is None and row["source"] == "dead-pane"


def test_oc_10_bury_leaves_live_gone_and_pty_supervised_panes_alone(tmp_path):
    cfg = _cfg(tmp_path)
    mapping.upsert(cfg, "ag", cwd="/w", uuid=SES_A, engine="opencode")
    mapping.upsert(cfg, "pt", cwd="/w", uuid=SES_B, engine="opencode", pty=True)
    for name, tmux in (
        ("ag", _DeadPane(live=False)),  # no session
        ("ag", _DeadPane(dead=False)),  # a live pane
        ("pt", _DeadPane()),  # its holder respawns the face
    ):
        assert panegone.bury(cfg, types.SimpleNamespace(tmux=tmux), name) is False
        assert tmux.killed == []


def test_oc_11_the_exit_cause_is_reproduced_with_fakes(iso):
    """A cell pane whose engine dies right after a turn: kept dead, buried, revived with the id.

    (tmux 3.4 sometimes leaves `#{pane_dead_status}` empty (a race between the pty EOF and the
    reaping): the code is then None and the output tail is the evidence, so either is accepted.)
    """
    iso.setup_fleet_key(iso.name("fl"))
    name = iso.name("ocexit")
    iso.write_mapping(name, uuid=SES_A, cwd=iso.agent_root, engine="opencode", fleet=iso.name("fl"))
    dies = os.path.join(iso.cct_dir, "dies-after-a-turn")
    open(dies, "w").write("#!/bin/sh\necho 'opencode: stdin closed' >&2\nsleep 1\nexit 3\n")
    os.chmod(dies, 0o755)
    iso.tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "24", dies)
    iso.tmux("set-option", "-t", name, "remain-on-exit", "on")

    def pane_dead():
        r = iso.tmux("display-message", "-p", "-t", name, "#{pane_dead}")
        return r.stdout.strip() == "1"

    wait_for(pane_dead, desc="engine exit")
    assert iso.tmux("has-session", "-t", name).returncode == 0  # the session SURVIVED the exit
    r = iso.run(name, "--detach", env={"CCT_ENGINE_CMD_OPENCODE": DUMMY}, check=0)
    launch = wait_for(lambda: iso.launch_or_none(SES_A), desc="revive after the dead pane")
    assert launch["argv"][launch["argv"].index("--session") + 1] == SES_A
    rows = [json.loads(x) for x in open(os.path.join(iso.cct_dir, "harness.jsonl"))]
    gone = [x for x in rows if x.get("event") == "pane-gone" and x["agent"] == name]
    assert (
        gone and gone[-1]["exit_code"] in (3, None) and "stdin closed" in " ".join(gone[-1]["tail"])
    )
    assert r.returncode == 0


def test_oc_12_cli_resolves_again_after_burying_a_dead_pane(monkeypatch):
    """In-process (the subprocess runs above are not in the narrow coverage run)."""
    from cct import cli

    calls = []
    modes = iter(["attach", "resume"])

    def fake_resolve(cfg, world, sa):
        calls.append("resolve")
        return types.SimpleNamespace(mode=next(modes), name="ag")

    monkeypatch.setattr(cli, "resolve", fake_resolve)
    monkeypatch.setattr(panegone, "bury", lambda cfg, world, name: calls.append("bury") or True)
    sa = types.SimpleNamespace(would_accept=False)
    assert cli._resolve_burying_dead(None, None, sa).mode == "resume"
    assert calls == ["resolve", "bury", "resolve"]
    calls.clear()
    monkeypatch.setattr(panegone, "bury", lambda cfg, world, name: calls.append("bury") or False)
    modes = iter(["attach"])
    assert cli._resolve_burying_dead(None, None, sa).mode == "attach"  # a live pane: attach
    assert calls == ["resolve", "bury"]


# ── one lookup: the agent's own store only, and never a private agent's session ──
SES_HUMAN = "ses_humanOwnhumanOwnhumanOw"


@pytest.fixture(params=["files", "db"])
def both(request, iso):
    """The same cfg with the mappings in files and in the DB."""
    env = {**iso.env, "CCT_ENGINE_CMD_OPENCODE": DUMMY}
    if request.param == "db":
        env = {**_primary_env(iso), "CCT_HOST": "primary", "CCT_DB_STORES": "orgs,mappings"}
        env["CCT_ENGINE_CMD_OPENCODE"] = DUMMY
    cfg = Config.from_env(env)
    if request.param == "db":
        db.init(cfg)
    privacy.reset()
    yield types.SimpleNamespace(cfg=cfg, cwd=iso.agent_root, iso=iso)
    privacy.reset()


def _human_db(cfg):
    return os.path.join(cfg.home, ".local", "share", "opencode", "opencode.db")


def _cell(monkeypatch, cfg, cwd, rows):
    """Every launch runs in ONE cell whose store holds `rows`."""
    state = os.path.join(cfg.cct_dir, "cellstate")
    monkeypatch.setattr(cr, "cell_view", lambda c, fleet, d: (state, d))
    return _store(
        os.path.join(state, ".local", "share", "opencode", "opencode.db"),
        [(sid, cwd, at, None, None) for sid, at in rows],
    )


def _private(cfg, fleet="sec"):
    settings.set_value(cfg, "fleet", fleet, "private", {"on": True})
    privacy.reset()


def _asides(m):
    return [x["uuid"] for x in m.get("uuid_aside", [])]


def test_oc_13_the_humans_own_db_is_not_the_agents_store(both, monkeypatch):
    cfg, cwd = both.cfg, both.cwd
    _store(_human_db(cfg), [(SES_HUMAN, cwd, 900, None, None)])
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="", engine="opencode")
    assert opencodeid.find(cfg, "ag", "", cwd) == SES_HUMAN  # no xdg dir: the old launch's store
    os.makedirs(os.path.dirname(_xdg_db(cfg, "ag")))
    assert opencodeid.find(cfg, "ag", "", cwd) == ""  # launched, no message yet
    assert opencodeid.find(cfg, "ag", "", cwd, SES_HUMAN) == ""  # and a pin on it does not stand
    opencodeid.backstop(cfg, "ag")
    assert mapping.load(cfg, "ag")["uuid"] == ""
    _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 5, None, None)])
    assert opencodeid.find(cfg, "ag", "", cwd) == SES_A
    _cell(monkeypatch, cfg, cwd, [])
    assert opencodeid.find(cfg, "ag", "", cwd) == ""  # a cell engine sees neither host store
    assert opencodeid.find(cfg, "ag", "", cwd, SES_A) == ""


def test_oc_14_a_pin_from_another_store_is_moved_aside_and_resolved_again(both):
    cfg, cwd = both.cfg, both.cwd
    _store(_human_db(cfg), [(SES_HUMAN, cwd, 900, None, None)])
    os.makedirs(os.path.dirname(_xdg_db(cfg, "ag")))
    mapping.upsert(cfg, "ag", cwd=cwd, uuid=SES_HUMAN, engine="opencode")
    opencodeid.backstop(cfg, "ag")
    m = mapping.load(cfg, "ag")
    assert m["uuid"] == "" and _asides(m) == [SES_HUMAN]  # unknown again, and nothing lost
    _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 5, None, None)])
    opencodeid.backstop(cfg, "ag")
    m = mapping.upsert(cfg, "ag", cwd=cwd, engine="opencode")  # a later launch keeps the list
    assert m["uuid"] == SES_A and _asides(m) == [SES_HUMAN]
    mapping.set_fields(cfg, "ag", uuid=SES_HUMAN)
    opencodeid.backstop(cfg, "ag")  # pinned wrong once more: both steps stay on the record
    m = mapping.load(cfg, "ag")
    assert m["uuid"] == SES_A and _asides(m) == [SES_HUMAN, SES_HUMAN]


def test_oc_15_an_own_store_that_cannot_be_read_never_drops_a_pin(both):
    cfg, cwd = both.cfg, both.cwd
    _store(_human_db(cfg), [(SES_HUMAN, cwd, 900, None, None)])
    db_path = _xdg_db(cfg, "ag")
    os.makedirs(os.path.dirname(db_path))
    open(db_path, "w").write("garbage")
    assert not opencodeid.foreign(cfg, "ag", "", cwd, SES_HUMAN)
    assert opencodeid.find(cfg, "ag", "", cwd, SES_HUMAN) == SES_HUMAN
    assert not opencodeid.foreign(cfg, "ag", "", cwd, "not-an-id")


def test_oc_16_a_send_replaces_the_wrong_pin_with_the_session_it_proved(both):
    cfg, cwd = both.cfg, both.cwd
    _store(_human_db(cfg), [(SES_HUMAN, cwd, 900, None, None)])
    os.makedirs(os.path.dirname(_xdg_db(cfg, "ag")))
    m = mapping.upsert(cfg, "ag", cwd=cwd, uuid=SES_HUMAN, engine="opencode", fleet="f1")
    # no store of its own yet: pane evidence decides, the send never waits out the window (rc 5)
    assert not opencodeid.can_prove(cfg, m) and transcripts.locate(cfg, m) is None
    own = _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 9_000, None, None)])
    con = sqlite3.connect(own)
    con.executescript(
        "CREATE TABLE message (id text, session_id text, time_created integer, data text);"
        "CREATE TABLE part (id text, message_id text, time_updated integer, data text);"
    )
    con.execute("INSERT INTO message VALUES ('m1', ?, 9000, ?)", (SES_A, '{"role": "user"}'))
    con.execute("INSERT INTO part VALUES ('p1', 'm1', 9000, ?)", ('{"text": "hello"}',))
    con.commit()
    con.close()
    assert opencodeid.can_prove(cfg, m)
    assert opencodeid.session_from_prompt(cfg, m, "hello", 5) == SES_A
    m = mapping.load(cfg, "ag")
    assert m["uuid"] == SES_A and _asides(m) == [SES_HUMAN]
    assert opencodeid.session_from_prompt(cfg, m, "hello", 5) == ""  # a standing id: persist once


@pytest.mark.parametrize("found", [SES_A, ""])
def test_oc_17_a_revive_never_opens_the_wrong_pin_and_keeps_it_aside(both, found, capsys):
    cfg, cwd, iso = both.cfg, both.cwd, both.iso
    name, fleet = iso.name("ocrev"), iso.name("fl")
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, fleet + ".key"), "w") as fh:
        fh.write("synthetic")
    _store(_human_db(cfg), [(SES_HUMAN, cwd, 900, None, None)])
    os.makedirs(os.path.dirname(_xdg_db(cfg, name)))
    if found:
        _store(_xdg_db(cfg, name), [(found, cwd, 5, None, None)])
    mapping.upsert(cfg, name, cwd=cwd, uuid=SES_HUMAN, engine="opencode", fleet=fleet)

    def stop():
        raise RuntimeError("before the pane")

    res = Resolution(name=name, mode="resume", cwd=cwd, uuid=SES_HUMAN)
    launch = lifecycle.prepare_session(
        cfg, World(cfg), res, SpawnArgs(detach=True, engine="opencode"), before_pane=stop
    )
    assert mapping.load(cfg, name)["uuid"] == SES_HUMAN  # preparing changes no mapping
    with pytest.raises(RuntimeError, match="before the pane"):
        launch()
    m = mapping.load(cfg, name)
    assert m["uuid"] == found and _asides(m) == [SES_HUMAN]
    assert m["resume_status"] == ("resumed" if found else "fresh-fallback")
    assert (f"uuid={SES_HUMAN} dropped" in capsys.readouterr().err) is (not found)


def test_oc_18_no_lookup_takes_a_private_agents_session_in_a_shared_cell(both, monkeypatch):
    cfg, cwd = both.cfg, both.cwd
    _cell(monkeypatch, cfg, cwd, [(SES_A, 200)])
    mapping.upsert(cfg, "pub", cwd=cwd, uuid="", engine="opencode", fleet="open")
    mapping.upsert(cfg, "pri", cwd=cwd, uuid="", engine="opencode", fleet="sec")
    assert opencodeid.find(cfg, "pub", "open", cwd) == SES_A  # nobody is private: the newest
    _private(cfg)
    assert opencodeid.find(cfg, "pub", "open", cwd) == ""  # revive: fresh
    opencodeid.backstop(cfg, "pub")  # kill and restart: nothing recorded
    m = mapping.load(cfg, "pub")
    assert m["uuid"] == "" and not opencodeid.can_prove(cfg, m)  # send: pane evidence
    assert opencodeid.find(cfg, "pri", "sec", cwd) == SES_A  # the private agent keeps its own
    mapping.archive_mapping(cfg, "pri", restore=False, check=lambda m: None)
    assert opencodeid.find(cfg, "pub", "open", cwd) == ""  # its sessions outlive the agent
    own = os.path.dirname(_xdg_db(cfg, "pub"))
    monkeypatch.setattr(cr, "cell_view", lambda *a: None)
    os.makedirs(own)
    _store(_xdg_db(cfg, "pub"), [(SES_B, cwd, 5, None, None)])
    assert opencodeid.find(cfg, "pub", "open", cwd) == SES_B  # its own xdg db has no neighbour


def test_oc_19_an_id_on_a_private_row_is_refused_with_the_private_rc(both, monkeypatch):
    cfg, cwd = both.cfg, both.cwd
    _cell(monkeypatch, cfg, cwd, [(SES_A, 200), (SES_B, 100)])
    mapping.upsert(cfg, "pri", cwd=cwd, uuid=SES_A, engine="opencode", fleet="sec")
    pub = {"tmux_name": "pub", "engine": "opencode", "uuid": SES_A, "cwd": cwd, "fleet": "open"}
    assert transcripts.locate(cfg, pub)
    _private(cfg)
    with pytest.raises(CctError) as e:
        opencodeid.find(cfg, "pub", "open", cwd, SES_A)
    assert e.value.exit_code == privacy.EXIT_PRIVATE and privacy.STUB in str(e.value)
    assert transcripts.locate(cfg, pub) is None  # send, peek, ls: no handle on it
    assert not opencodeid.can_prove(cfg, pub)  # so a send falls back to pane evidence, not rc 5
    assert opencodeid.find(cfg, "pri", "sec", cwd, SES_A) == SES_A
    assert opencodeid.find(cfg, "pub", "open", cwd, SES_B) == SES_B  # its own recorded id stands
    assert transcripts.locate(cfg, {**pub, "uuid": SES_B})


def _archive(cfg, name):
    mapping.archive_mapping(cfg, name, restore=False, check=lambda m: None)


def _xdg_names(cfg):
    return sorted(os.listdir(os.path.join(cfg.cct_dir, "opencode-xdg")))


def test_oc_20_a_reused_archived_name_starts_with_an_empty_store(both):
    cfg, cwd = both.cfg, both.cwd
    _private(cfg)
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="", engine="opencode", fleet="sec")
    _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 5, None, None)])
    _archive(cfg, "ag")
    mapping.refuse_archived(cfg, "ag", force_new=True, new_identity=True, check=True)
    assert _xdg_names(cfg) == ["ag"]  # a preflight moves nothing
    mapping.refuse_archived(cfg, "ag", force_new=True, new_identity=True)
    [aside] = mapping.archived_names(cfg)
    assert _xdg_names(cfg) == [aside]  # the store went with its identity, whole
    assert opencodeid.latest_in(_xdg_db(cfg, aside), (cwd,)) == SES_A
    mapping.upsert(
        cfg, "ag", cwd=cwd, uuid="", engine="opencode", fleet="open", allow_archived=True
    )
    opencodeid.backstop(cfg, "ag")  # the public agent's kill
    m = mapping.load(cfg, "ag")
    assert m["uuid"] == "" and transcripts.locate(cfg, {**m, "uuid": SES_A}) is None  # its peek
    mapping.archive_mapping(cfg, aside, restore=True, check=lambda m: None)
    assert opencodeid.find(cfg, aside, "sec", cwd) == SES_A  # unarchived: it has its chat


@pytest.mark.parametrize("fails", ["store", "identity"])
def test_oc_21_a_name_is_not_reused_when_store_or_identity_cannot_move(both, monkeypatch, fails):
    from cct import dbmappings

    cfg, cwd = both.cfg, both.cwd
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="", engine="opencode")
    _store(_xdg_db(cfg, "ag"), [(SES_A, cwd, 5, None, None)])
    _archive(cfg, "ag")

    def broken(*a):
        raise OSError("no")

    with monkeypatch.context() as mp:
        if fails == "store":
            mp.setattr(opencodeid.os, "rename", broken)
        else:
            mp.setattr(dbmappings, "set_aside", broken)
            mp.setattr(mapping, "rename_mapping", broken)
        with pytest.raises(CctError if fails == "store" else OSError):
            mapping.refuse_archived(cfg, "ag", force_new=True, new_identity=True)
    assert mapping.archived_names(cfg) == ["ag"] and _xdg_names(cfg) == ["ag"]


def test_oc_27_an_identity_without_a_store_keeps_its_name_when_it_cannot_move(both, monkeypatch):
    from cct import dbmappings

    cfg, cwd = both.cfg, both.cwd
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="", engine="opencode")
    _archive(cfg, "ag")

    def broken(*a):
        raise OSError("no")

    with monkeypatch.context() as mp:
        mp.setattr(dbmappings, "set_aside", broken)
        mp.setattr(mapping, "rename_mapping", broken)
        with pytest.raises(OSError, match="no"):
            mapping.refuse_archived(cfg, "ag", force_new=True, new_identity=True)
    assert mapping.archived_names(cfg) == ["ag"]
    assert not os.path.exists(os.path.join(cfg.cct_dir, "opencode-xdg"))  # none was made up


def test_oc_28_another_engines_launch_gets_no_store_and_no_key(iso):
    res = Resolution(name="cl", mode="fresh", cwd=iso.agent_root)
    eng = engines.get(iso.cfg, "claude")
    got = lifecycle._opencode_isolation(iso.cfg, "cl", res, SpawnArgs(), eng, "", "fl", {"A": "1"})
    assert got == ({"A": "1"}, "fl")
    assert not os.path.exists(os.path.join(iso.cfg.cct_dir, "opencode-xdg"))


def test_oc_29_a_revive_with_the_right_pin_sets_nothing_aside(both):
    cfg, cwd, iso = both.cfg, both.cwd, both.iso
    name, fleet = iso.name("ocsame"), iso.name("fl")
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, fleet + ".key"), "w") as fh:
        fh.write("synthetic")
    _store(_xdg_db(cfg, name), [(SES_A, cwd, 5, None, None)])
    mapping.upsert(cfg, name, cwd=cwd, uuid=SES_A, engine="opencode", fleet=fleet)

    def stop():
        raise RuntimeError("before the pane")

    res = Resolution(name=name, mode="resume", cwd=cwd, uuid=SES_A)
    launch = lifecycle.prepare_session(
        cfg, World(cfg), res, SpawnArgs(detach=True, engine="opencode"), before_pane=stop
    )
    with pytest.raises(RuntimeError, match="before the pane"):
        launch()
    m = mapping.load(cfg, name)
    assert m["uuid"] == SES_A and _asides(m) == [] and m["resume_status"] == "resumed"


def test_oc_22_a_store_nobody_owns_is_set_aside_for_a_spawn(both):
    cfg, cwd, iso = both.cfg, both.cwd, both.iso
    name, fleet = iso.name("ocleft"), iso.name("fl")
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, fleet + ".key"), "w") as fh:
        fh.write("synthetic")
    _store(_xdg_db(cfg, name), [(SES_A, cwd, 5, None, None)])
    res = Resolution(name=name, mode="fresh", cwd=cwd)
    lifecycle.prepare_session(
        cfg, World(cfg), res, SpawnArgs(detach=True, engine="opencode", fleet=fleet)
    )
    [left] = [n for n in _xdg_names(cfg) if n != name]
    assert left.startswith(f"{name}-left-") and opencodeid.find(cfg, name, fleet, cwd) == ""
    assert opencodeid.latest_in(_xdg_db(cfg, left), (cwd,)) == SES_A  # kept, whole


@pytest.mark.parametrize("own", [True, False])
def test_oc_26_a_rename_never_takes_over_an_ownerless_store(both, monkeypatch, own):
    cfg, cwd, iso = both.cfg, both.cwd, both.iso
    old, new = iso.name("ocold"), iso.name("ocnew")
    mapping.upsert(cfg, old, cwd=cwd, uuid="", engine="opencode")
    if own:
        _store(_xdg_db(cfg, old), [(SES_B, cwd, 5, None, None)])
    _store(_xdg_db(cfg, new), [(SES_A, cwd, 9, None, None)])  # nobody is called `new`

    def broken(*a):
        raise OSError("no")

    with monkeypatch.context() as mp:
        mp.setattr(opencodeid.os, "rename", broken)
        with pytest.raises(CctError, match="cannot be moved"):
            rename.rename_session(cfg, World(cfg), old, new)
    assert mapping.load(cfg, old) and mapping.load(cfg, new) is None  # refused, nothing renamed
    assert rename.rename_session(cfg, World(cfg), old, new) == 0
    assert opencodeid.find(cfg, new, "", cwd) == (SES_B if own else "")
    [left] = [n for n in _xdg_names(cfg) if n.startswith(f"{new}-left-")]
    assert opencodeid.latest_in(_xdg_db(cfg, left), (cwd,)) == SES_A  # kept, whole
    if cfg.env.get("CCT_DB_STORES"):  # finishing a committed rename again: its own store stays
        assert rename.rename_session(cfg, World(cfg), old, new) == 0
        assert opencodeid.find(cfg, new, "", cwd) == (SES_B if own else "")


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("damage", ["newer", "mirror", "record"])
def test_oc_23_an_unreadable_row_counts_as_private(iso, monkeypatch, damage, archived):
    """File store: a row of a newer cct, a damaged legacy file, a damaged v2 record."""
    cfg, cwd = Config.from_env(iso.env), iso.agent_root
    privacy.reset()
    _cell(monkeypatch, cfg, cwd, [(SES_A, 200), (SES_B, 100)])
    cid = mapping.upsert(cfg, "pri", cwd=cwd, uuid=SES_A, engine="opencode", fleet="x")["cct_uuid"]
    store = cfg
    if archived:
        _archive(cfg, "pri")
        store = mapping.archive_config(cfg)
    rec, mirror = ids.record_path(store, cid), mapping.path(store, "pri")
    if damage == "newer":
        with open(rec) as fh:
            doc = json.load(fh)
        with open(rec, "w") as fh:
            json.dump({**doc, "schema": 9999}, fh)
    elif damage == "mirror":
        os.unlink(rec)
        open(mirror, "w").write("{damaged")
    else:
        os.unlink(mirror)
        open(rec, "w").write("{damaged")
    pub = {"tmux_name": "pub", "engine": "opencode", "uuid": "", "cwd": cwd, "fleet": "open"}
    assert opencodeid.can_prove(cfg, pub)  # no private fleet: nothing to guard
    _private(cfg)
    assert opencodeid.find(cfg, "pub", "open", cwd) == ""
    assert not opencodeid.can_prove(cfg, pub)
    assert transcripts.locate(cfg, {**pub, "uuid": SES_B})  # a recorded id nobody else shows
    seen = transcripts.locate(cfg, {**pub, "uuid": SES_A})
    assert (seen is None) is (damage == "newer")  # a newer record still shows its id: refused
    privacy.reset()


def test_oc_24_a_store_that_cannot_be_listed_is_private_and_a_partial_row_too(both, monkeypatch):
    cfg, cwd = both.cfg, both.cwd
    _cell(monkeypatch, cfg, cwd, [(SES_A, 200)])
    _private(cfg)
    rows = {}
    monkeypatch.setattr(mapping, "load_all_listing", lambda c, archived=False: rows)
    assert opencodeid.find(cfg, "pub", "open", cwd) == SES_A
    for row, private in (
        ({"uuid": "x"}, True),  # neither engine nor fleet
        ({"engine": "opencode", "cwd": cwd}, True),  # no fleet
        ({"engine": "opencode", "fleet": "sec"}, True),  # private, folder unknown
        ({"engine": "opencode", "fleet": "open", "cwd": cwd}, False),
        ({"fleet": "sec", "cwd": cwd}, False),  # no engine is claude: another store
        ({"engine": "claude", "cwd": cwd}, False),
    ):
        rows["o"] = row
        assert (opencodeid.find(cfg, "pub", "open", cwd) == "") is private, row

    def boom(c, archived=False):
        raise ValueError("damaged row")

    monkeypatch.setattr(mapping, "load_all_listing", boom)
    assert opencodeid.find(cfg, "pub", "open", cwd) == ""


def test_oc_25_damaged_record_files_are_named_and_no_store_is_no_leftover(tmp_path):
    cfg = _cfg(tmp_path)
    assert ids.damaged(cfg) == []  # no store yet
    opencodeid.leftover_aside(cfg, "ok")  # nobody left a store under the name: nothing to move
    assert not os.path.exists(os.path.join(cfg.cct_dir, "opencode-xdg"))
    mapping.upsert(cfg, "ok", cwd="/w", uuid="", engine="opencode")
    assert ids.damaged(cfg) == []
    open(ids.record_path(cfg, "bad-one"), "w").write("[]")
    assert ids.damaged(cfg) == ["bad-one"]
