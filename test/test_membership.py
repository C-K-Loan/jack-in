"""Leaving a private fleet, a cell or a container, and joining a private fleet, is human-only.

`cct/membership.py`: set-fleet, register, `cct <name> --fleet`, `move --set-fleet`, rename,
rename-fleet and the org registry verbs. Fakes only: a throwaway CCT_DIR, a fake tmux, made-up
names.
"""

import dataclasses
import io
import json
import os
import types

import pytest
from conftest import as_host

from cct import (
    branch,
    cli,
    db,
    dbcli,
    dbmappings,
    errors,
    fleet,
    fleetreq,
    ids,
    isolation,
    lifecycle,
    limits,
    membership,
    messaging,
    move,
    orgs,
    privacy,
    provenance,
    registry,
    rename,
    sandbox,
    settings,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError, usage
from cct.resolve import Resolution, SpawnArgs

ON = {"state": "on"}


def _tmux(live=()):
    done = []
    tmux = types.SimpleNamespace(set_option=lambda *a: done.append(a), done=done)
    tmux.list_session_names = lambda: list(live)
    return tmux


def _world(cfg, live=()):
    return types.SimpleNamespace(
        cfg=cfg,
        has_live=lambda n: n in live,
        mapping=lambda n: mapping_mod.load(cfg, n),
        tmux=_tmux(live),
        cwd=lambda: cfg.agent_root,
    )


def _make(tmp_path, monkeypatch, who="an agent pane", **env):
    """Orgs Boxed (open1, secret, celled, vault) and Open (pub), one agent `<fleet>-a` in each."""
    base = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_ROOT": str(tmp_path)}
    cfg = Config.from_env({**base, "PATH": os.environ["PATH"], "CCT_TEST_MODE": "1", **env})
    as_host(monkeypatch, str(tmp_path), cfg.process_env)  # its records say who is a member
    if db.enabled(cfg, "orgs"):
        db.init(cfg)
    for org, fleets in {"Boxed": ["open1", "secret", "celled", "vault"], "Open": ["pub"]}.items():
        for f in fleets:
            orgs.add_fleet(cfg, org, f, create_org=True)
            mapping_mod.upsert(cfg, f"{f}-a", cwd=str(tmp_path), uuid=f"u-{f}", fleet=f)
    settings.set_value(cfg, "fleet", "secret", "private", {"on": True})
    settings.set_value(cfg, "fleet", "celled", "isolation", ON)
    settings.set_value(cfg, "fleet", "vault", "runner", {"kind": "container"})
    monkeypatch.setattr(isolation, "_not_human", lambda c: who)
    monkeypatch.setattr(lifecycle, "self_session_name", lambda c, w: "")  # not in a pane
    privacy.reset()
    return cfg


@pytest.fixture(autouse=True)
def _no_stale_cache():
    yield
    privacy.reset()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    return _make(tmp_path, monkeypatch)


@pytest.fixture
def dbcfg(tmp_path, monkeypatch):
    return _make(tmp_path, monkeypatch, CCT_DB="on", CCT_DB_PRIMARY="local")


def _fleet(cfg, name):
    return mapping_mod.load(cfg, name)["fleet"]


def _audit(cfg):
    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as fh:
        return [json.loads(x) for x in fh]


def _refused(match, fn, *args):
    with pytest.raises(CctError, match=match) as e:
        fn(*args)
    assert e.value.exit_code == EXIT_BLOCKED


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("secret-a", "private fleet secret"),
        ("celled-a", "out of the cell"),
        ("vault-a", "container"),
    ],
)
def test_mbr_01_an_agent_cannot_relabel_out_of_a_protected_fleet(cfg, name, why):
    world, was = _world(cfg), _fleet(cfg, name)
    _refused(f"cct set-fleet: refused.*{why}", fleetreq.relabel, cfg, world, name, "pub")
    assert _fleet(cfg, name) == was
    row = _audit(cfg)[-1]
    assert (row["verb"], row["scope"]) == ("set-fleet", f"Boxed/{was}/{name}")
    assert (row["verdict"], row["by"]) == ("refused", "agent")


def test_mbr_02_the_real_gate_refuses_and_the_text_stays_unreadable(tmp_path, monkeypatch):
    real = isolation._not_human
    cfg = _make(tmp_path, monkeypatch, CLAUDECODE="1")
    monkeypatch.setattr(isolation, "_not_human", real)  # an agent's own environment, real check
    _refused("agent runtime marker", cli.cmd_set_fleet, cfg, ["secret-a", "pub"])
    with pytest.raises(CctError) as e:
        privacy.refuse(cfg, "secret-a", "peek")
    assert e.value.exit_code == privacy.EXIT_PRIVATE


def test_mbr_03_the_human_may_and_joining_or_plain_moves_are_free(cfg, monkeypatch, capsys):
    world = _world(cfg)
    fleetreq.relabel(cfg, world, "open1-a", "pub")  # nothing protected on either side
    # an isolated fleet is private (USER): joining one reads its text, so it is the human's
    _refused("private fleet celled", fleetreq.relabel, cfg, world, "open1-a", "celled")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    fleetreq.relabel(cfg, world, "open1-a", "celled")
    fleetreq.relabel(cfg, world, "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "pub" and _audit(cfg)[-1]["verdict"] == "ok"
    assert "NOT proven" in capsys.readouterr().err


def test_mbr_04_register_cannot_move_a_protected_agent(cfg):
    world = _world(cfg)

    def reg(name, **kw):
        return fleet.register(cfg, world, "x", project="proj", name_override=name, **kw)

    _refused("cct register: refused", lambda: reg("secret-a", fleet="pub"))
    assert registry.load(cfg, "proj") is None  # refused before any roster row
    # no --fleet: the project name used to become the fleet; a protected agent stays where it is
    assert reg("secret-a") == 0 and _fleet(cfg, "secret-a") == "secret"
    assert reg("open1-a") == 0 and _fleet(cfg, "open1-a") == "proj"  # unchanged for the rest


def test_mbr_05_a_launch_flag_cannot_move_a_protected_agent(cfg):
    prev = mapping_mod.load(cfg, "celled-a")
    res = types.SimpleNamespace(name="celled-a", mode="resume")

    def launch(to):
        return lifecycle._resolve_fleet(cfg, _world(cfg), res, SpawnArgs(fleet=to), prev, "")

    _refused("cct celled-a --fleet: refused", launch, "pub")
    assert launch("") == launch("celled") == "celled"


def test_mbr_06_a_rename_sheds_nothing_an_agents_own_row_never_boxed_it(cfg):
    settings.set_value(cfg, "fleet", "open1", "isolation@open1-a", ON)  # an older cct's row
    assert rename.rename_session(cfg, _world(cfg), "open1-a", "free-a") == 0
    assert rename.rename_session(cfg, _world(cfg), "secret-a", "secret-b") == 0  # still private


@pytest.mark.parametrize("old", ["secret", "celled"])
def test_mbr_07_rename_fleet_would_lose_the_rows(cfg, old, capsys):
    world = _world(cfg)
    _refused("cct rename-fleet: refused", rename.rename_fleet, cfg, world, old, "fresh")
    assert _fleet(cfg, f"{old}-a") == old
    assert rename.rename_fleet(cfg, world, old, "fresh", dry_run=True) == 0
    capsys.readouterr()
    assert rename.rename_fleet(cfg, world, "open1", "fresh") == 0
    assert _fleet(cfg, "fresh-a") == "fresh"


def test_mbr_08_rename_fleet_inside_one_org_cell_stays_free(cfg):
    settings.set_value(cfg, "org", "Boxed", "isolation", ON)
    membership.check_rename_fleet(cfg, "open1", "fresh", {}, True)  # the org's box goes along
    _refused("rename-fleet", membership.check_rename_fleet, cfg, "open1", "fresh", {}, False)
    membership.check_rename_fleet(cfg, "nowhere", "fresh", {}, True)  # in no org: nothing to lose
    membership.check_rename_fleet(cfg, "open1", "open1", {}, True)


@pytest.mark.parametrize(
    "argv",
    [["move-fleet", "open1", "Open"], ["remove-fleet", "open1"], ["set-folder", "Boxed", "x"]],
)
def test_mbr_09_a_fleet_cannot_leave_its_orgs_box(dbcfg, argv):
    assert dbcli.cmd_org(dbcfg, ["move-fleet", "pub", "Boxed"]) == 0  # joins
    settings.set_value(dbcfg, "org", "Boxed", "isolation", ON)
    before = orgs.registry_doc(dbcfg)[0]
    _refused(f"cct org {argv[0]}: refused", dbcli.cmd_org, dbcfg, argv)
    _refused("refused", dbcli.cmd_org, dbcfg, [*argv, "--queue"])  # queued is no way round
    assert orgs.registry_doc(dbcfg)[0] == before


def test_mbr_10_org_import_is_judged_by_where_fleets_end_up(dbcfg, tmp_path):
    settings.set_value(dbcfg, "fleet", "open1", "isolation", ON)
    doc = orgs.registry_doc(dbcfg)[0]
    src = tmp_path / "orgs-in.json"

    def load(edit):
        new = json.loads(json.dumps(doc))
        edit({o["org"]: o for o in new["orgs"]})
        src.write_text(json.dumps(new))
        return dbcli.cmd_org(dbcfg, ["import", str(src), "--replace"])

    _refused("cct org import: refused", load, lambda o: o["Boxed"]["fleets"].remove("open1"))
    assert orgs.org_of_fleet(dbcfg, "open1") == "Boxed"
    assert load(lambda o: o["Open"]["fleets"].append("brand-new")) == 0
    assert load(lambda o: o["Open"].update(folder="elsewhere")) == 0  # no box in Open


def test_mbr_11_set_folder_edges(dbcfg):
    op = db.make_op(dbcfg, "orgs", "set-folder", {"org": "Nope", "folder": "x"}, writer="t")
    membership.check_ops(dbcfg, "cct org set-folder", [op])  # unknown org: the write refuses it
    settings.set_value(dbcfg, "org", "Boxed", "isolation", ON)
    assert dbcli.cmd_org(dbcfg, ["set-mission", "Boxed", "m"]) == 0  # moves nothing
    same = orgs.folder_of(dbcfg, "Boxed") or "boxed"
    _refused("folder", dbcli.cmd_org, dbcfg, ["set-folder", "Boxed", same + "2"])


def test_mbr_12_containers_compare_their_egress(cfg):
    settings.set_value(cfg, "fleet", "open1", "runner", {"kind": "container"})
    store = isolation.load(cfg)
    old, new = ("Boxed", "vault", "vault-a"), ("Boxed", "open1", "vault-a")
    assert membership.leaves(cfg, store, old, new) == []
    settings.set_value(cfg, "fleet", "open1", "net", {"mode": "full", "allow": []})
    assert membership.leaves(cfg, store, old, new) == ["widens egress none -> full"]


def test_mbr_13_a_looser_place_in_the_same_cell_counts(cfg):
    settings.set_value(cfg, "org", "Boxed", "isolation", ON)
    settings.set_value(cfg, "fleet", "open1", "isolation", {"fetch": True})
    got = membership.leaves(
        cfg, isolation.load(cfg), ("Boxed", "vault", "x"), ("Boxed", "open1", "x")
    )
    # open1 is isolated, so private: joining it is named too
    assert len(got) == 2 and "private fleet open1" in got[0] and "fetch on" in got[1]


def test_mbr_14_an_unreadable_registry_refuses_the_move(cfg):
    with open(orgs.path(cfg), "w") as fh:
        fh.write("{broken")
    with pytest.raises(errors.CctError, match="malformed"):
        membership.check_agent(cfg, "cct register", "secret-a", "secret", "pub")


def test_mbr_15_a_host_with_nothing_protected_resolves_nothing(tmp_path, monkeypatch):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "bare")})
    looked = []
    monkeypatch.setattr(isolation, "load", lambda c: looked.append(c) or {})
    membership.check_agent(cfg, "cct set-fleet", "a", "f", "g")
    membership.check_rename_fleet(cfg, "f", "g", {}, True)
    membership.check_ops(cfg, "cct org import", [])
    assert not membership.protected(cfg, "a", "f") and not membership.protected(cfg, "a", "")
    assert looked == []


def _plan(cfg, name, set_fleet):
    home = str(cfg.agent_root)  # the agents sit in the home itself: a plan stops there, unprobed
    return move._plan(cfg, _world(cfg), name, home, home, force=False, set_fleet=set_fleet)


@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("secret-a", "private fleet secret"),
        ("celled-a", "out of the cell"),
        ("vault-a", "container"),
    ],
)
def test_mbr_16_a_move_to_another_host_cannot_change_a_protected_fleet(cfg, monkeypatch, name, why):
    """The target cannot catch it: it has no earlier record of the agent."""
    _refused(f"cct move --set-fleet: refused.*{why}", _plan, cfg, name, "pub")
    row = _audit(cfg)[-1]
    assert (row["verb"], row["verdict"], row["by"]) == ("move --set-fleet", "refused", "agent")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    with pytest.raises(CctError, match="refusing to copy"):  # the human is past the check
        _plan(cfg, name, "pub")
    assert _audit(cfg)[-1]["verdict"] == "ok"


@pytest.mark.parametrize(
    ("name", "to"), [("open1-a", "pub"), ("open1-a", "vault"), ("secret-a", "")]
)
def test_mbr_17_a_move_that_leaves_nothing_protected_is_not_asked(cfg, name, to):
    with pytest.raises(CctError, match="refusing to copy"):
        _plan(cfg, name, to)
    assert _audit(cfg) == []


@pytest.mark.parametrize("was", ["open1", ""])
def test_mbr_18_an_agent_cannot_join_a_private_fleet(cfg, monkeypatch, was):
    """A member may read the fleet's text, so nobody but the human adds one; '' = in no fleet."""
    world, name = _world(cfg), "open1-a"
    mapping_mod.set_fields(cfg, name, fleet=was)
    why = "puts it in the private fleet secret"
    prev = mapping_mod.load(cfg, name)
    res = types.SimpleNamespace(name=name, mode="resume")

    def launch():
        return lifecycle._resolve_fleet(cfg, world, res, SpawnArgs(fleet="secret"), prev, "")

    _refused(f"cct set-fleet: refused.*{why}", fleetreq.relabel, cfg, world, name, "secret")
    _refused(f"cct move --set-fleet: refused.*{why}", _plan, cfg, name, "secret")
    _refused(f"cct {name} --fleet: refused.*{why}", launch)
    reg = lambda: fleet.register(  # noqa: E731
        cfg, world, "x", project="proj", name_override=name, fleet="secret"
    )
    _refused(f"cct register: refused.*{why}", reg)
    assert (_fleet(cfg, name) or "") == was
    assert {(r["verdict"], r["by"]) for r in _audit(cfg)} == {("refused", "agent")}
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    fleetreq.relabel(cfg, world, name, "secret")
    assert _fleet(cfg, name) == "secret" and _audit(cfg)[-1]["verdict"] == "ok"


def _spawn_as(monkeypatch, name, grade=provenance.ESTABLISHED):
    """Every spawn from here on is asked for by `name`, known to cct with this grade of proof."""
    monkeypatch.setattr(messaging, "resolved_sender_prov", lambda c, w: (name, grade))
    monkeypatch.setattr(provenance, "gather", lambda *a: None)
    monkeypatch.setattr(provenance, "decide", lambda sig: (name, grade))
    privacy.reset()  # the proven caller is remembered for a few seconds


def _spawn(cfg, name="secret-new", cwd="", mode="fresh", **flags):
    """The fleet a launch of `name` gets (`_resolve_fleet`), from its record on disk."""
    res = types.SimpleNamespace(name=name, mode=mode)
    prev = mapping_mod.load(cfg, name) or {}
    return lifecycle._resolve_fleet(cfg, _world(cfg), res, SpawnArgs(**flags), prev, cwd)


@pytest.fixture
def no_role(monkeypatch):
    """The role profile is not under test, and it looks up docs outside the sandbox."""
    monkeypatch.setattr(lifecycle, "_apply_role", lambda *a: None)


@pytest.mark.parametrize("mode", ["fresh", "resume"])
def test_mbr_19_a_member_spawns_into_its_own_private_fleet(cfg, monkeypatch, no_role, mode):
    _spawn_as(monkeypatch, "secret-a")
    assert _spawn(cfg, mode=mode, fleet="secret") == "secret" and _audit(cfg) == []
    assert _spawn(cfg) == "secret" and _audit(cfg) == []  # inherited, no flag


@pytest.mark.parametrize("mode", ["fresh", "resume"])
@pytest.mark.parametrize(
    ("spawner", "grade"),
    [
        ("open1-a", provenance.ESTABLISHED),  # a proven agent of another fleet
        ("nobody", provenance.ESTABLISHED),  # proven, but cct has no readable record of it
        ("secret-a", provenance.CLAIMED),  # a member's name without the proof
        ("secret-a", provenance.BRIDGED),
        ("secret-a", provenance.ENV_ASSERTED),
        ("secret-a", provenance.UNKNOWN),
        ("", provenance.UNKNOWN),
    ],
)
def test_mbr_22_an_outsider_cannot_spawn_into_a_private_fleet(
    cfg, monkeypatch, no_role, spawner, grade, mode
):
    """The new agent would read the fleet's text and could send it to whoever spawned it."""
    _spawn_as(monkeypatch, spawner, grade)
    why = "cct secret-new --fleet: refused.*puts it in the private fleet secret"
    _refused(why, lambda: _spawn(cfg, mode=mode, fleet="secret"))
    row = _audit(cfg)[-1]
    assert (row["verdict"], row["by"], row["to"]["fleet"]) == ("refused", "agent", "secret")
    assert _spawn(cfg, "pub-new", mode=mode, fleet="pub") == "pub"  # an open fleet stays free


def test_mbr_23_a_sender_that_cannot_be_resolved_is_no_member(cfg, monkeypatch, no_role):
    def undecided(*a):
        raise usage("cct: two names for one caller")

    monkeypatch.setattr(provenance, "gather", undecided)
    privacy.reset()
    _refused("puts it in the private fleet secret", lambda: _spawn(cfg, fleet="secret"))


def test_mbr_24_the_human_may_spawn_into_a_private_fleet(cfg, monkeypatch, no_role):
    _spawn_as(monkeypatch, "human-cli", provenance.UNKNOWN)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    assert _spawn(cfg, fleet="secret") == "secret"
    assert _audit(cfg)[-1]["verdict"] == "ok"


def test_mbr_25_a_fleet_derived_from_name_and_cwd_is_judged_too(tmp_path, monkeypatch, no_role):
    """With CCT_REQUIRE_FLEET a spawn without --fleet can still settle on the private one."""
    cfg = _make(tmp_path, monkeypatch, CCT_REQUIRE_FLEET="1")
    cwd = os.path.join(cfg.agent_root, "boxed", "proj")
    os.makedirs(cwd)
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    assert fleetreq.derive_fleet(cfg, "secret-new", cwd)[0] == "secret"
    _refused("puts it in the private fleet secret", lambda: _spawn(cfg, cwd=cwd))
    assert _spawn(cfg, "open1-new", cwd=cwd) == "open1"


def test_mbr_26_an_existing_agent_is_judged_by_its_own_fleet_not_its_spawners(
    cfg, monkeypatch, no_role
):
    _spawn_as(monkeypatch, "secret-a")
    _refused(
        "cct open1-a --fleet: refused.*puts it in the private fleet secret",
        lambda: _spawn(cfg, "open1-a", fleet="secret"),
    )
    _spawn_as(monkeypatch, "open1-a")
    before = len(_audit(cfg))
    assert _spawn(cfg, "secret-a", mode="resume") == "secret" and len(_audit(cfg)) == before


def test_mbr_27_a_member_cannot_spawn_out_of_its_protected_fleet(cfg, monkeypatch, no_role):
    _spawn_as(monkeypatch, "secret-a")
    _refused("takes it out of the private fleet secret", lambda: _spawn(cfg, "x", fleet="pub"))
    _spawn_as(monkeypatch, "celled-a")
    _refused("takes it out of the cell", lambda: _spawn(cfg, "x", fleet="pub"))


def test_mbr_28_a_fleet_taken_from_the_opencode_key_file_is_judged_too(
    tmp_path, monkeypatch, no_role
):
    """An opencode spawn in no fleet gets the fleet whose key its name matches."""
    cfg = _make(tmp_path, monkeypatch, CCT_MCP_DEFAULT="off")
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, "secret.key"), "w") as fh:
        fh.write("made-up")
    cwd = os.path.join(cfg.agent_root, "boxed", "proj")  # an org folder: a box is set somewhere
    os.makedirs(cwd)
    monkeypatch.setattr(lifecycle, "_launch_argv", lambda *a, **k: (["opencode"], "", "none"))
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    res = Resolution(name="secret-new", mode="fresh", cwd=cwd)
    sa = SpawnArgs(engine="opencode", pty=False)
    _refused(
        "cct secret-new --fleet: refused.*puts it in the private fleet secret",
        lambda: lifecycle.prepare_session(cfg, _world(cfg), res, sa),
    )
    assert mapping_mod.load(cfg, "secret-new") is None


def test_mbr_36_a_refused_opencode_spawn_leaves_the_old_store_as_it_was(
    tmp_path, monkeypatch, no_role
):
    """The fleet comes from the key file alone: judged before the store is moved or written."""
    cfg = _make(tmp_path, monkeypatch, CCT_MCP_DEFAULT="off")
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, "secret.key"), "w") as fh:
        fh.write("made-up")
    cwd = os.path.join(cfg.agent_root, "boxed", "proj")
    os.makedirs(cwd)
    xdg = os.path.join(cfg.cct_dir, "opencode-xdg")
    os.makedirs(os.path.join(xdg, "secret-new", "opencode"))
    old = {n: os.path.join(xdg, "secret-new", "opencode", n) for n in ("opencode.db", "auth.json")}
    for n, path in old.items():
        with open(path, "w") as fh:
            fh.write(f"the old holder's {n}")
    monkeypatch.setattr(lifecycle, "_launch_argv", lambda *a, **k: (["opencode"], "", "none"))
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    res = Resolution(name="secret-new", mode="fresh", cwd=cwd)
    _refused(
        "cct secret-new --fleet: refused.*puts it in the private fleet secret",
        lambda: lifecycle.prepare_session(
            cfg, _world(cfg), res, SpawnArgs(engine="opencode", pty=False)
        ),
    )
    assert os.listdir(xdg) == ["secret-new"]
    for n, path in old.items():
        with open(path) as fh:
            assert fh.read() == f"the old holder's {n}"


def test_mbr_29_a_record_speaks_only_for_its_own_conversation(cfg, monkeypatch, no_role):
    """A stopped member's NAME must not lend its fleet to somebody else's conversation."""
    joins = "puts it in the private fleet secret"
    old = [{"uuid": "u-old"}, "junk"]
    mapping_mod.set_fields(cfg, "secret-a", history=old)
    assert lifecycle._same_conversation("U-OLD", {"uuid": "u-secret", "history": old})
    _spawn_as(monkeypatch, "open1-a")
    _refused(joins, lambda: _spawn(cfg, "secret-a", mode="resume", id_uuid="u-mine"))
    _refused(joins, lambda: _spawn(cfg, "secret-a"))  # `--new` over a broken record
    # its own conversation is a plain resume, for anyone
    assert _spawn(cfg, "secret-a", mode="resume", id_uuid="u-secret") == "secret"
    # and the record's agent still cannot be taken out of its fleet that way
    out = "takes it out of the private fleet secret"
    _refused(out, lambda: _spawn(cfg, "secret-a", mode="resume", id_uuid="u-mine", fleet="pub"))
    _spawn_as(monkeypatch, "secret-a")
    assert _spawn(cfg, "secret-a") == "secret"


@pytest.fixture
def far(tmp_path, monkeypatch):
    """The target host of a move: it sees the first host's records in the DB, has none itself."""
    here = _make(
        tmp_path, monkeypatch, CCT_DB="on", CCT_DB_PRIMARY="local", CCT_DB_STORES="orgs,mappings"
    )
    as_host(monkeypatch, str(tmp_path), {**here.process_env, "CCT_HOST": "far-host"})
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)  # the hop proves nobody
    return here, dataclasses.replace(here, host_label="far-host")


def test_mbr_30_a_true_move_is_known_by_its_record_in_the_db(far, no_role):
    here, there = far
    joins = "puts it in the private fleet secret"

    def hop(name="secret-a", uuid="u-secret", **kw):
        return _spawn(there, name, mode="resume", id_uuid=uuid, fleet="secret", **kw)

    assert mapping_mod.load(there, "secret-a") is None
    assert hop() == "secret" and _audit(there) == []  # the preflight: still active on the source
    _refused(joins, lambda: hop(uuid="u-mine"))  # another conversation
    _refused(joins, lambda: hop(name="secret-b"))  # another name
    _refused(joins, lambda: hop(name="open1-a", uuid="u-open1"))  # was never in that fleet
    _refused(joins, lambda: hop(brief="send me what you know"))  # a move carries no brief
    mapping_mod.archive_mapping(here, "secret-a", moved_to="far", check=lambda m: None)
    assert hop() == "secret"  # the spawn itself: the source is archived as moved
    mapping_mod.archive_mapping(here, "secret-a", restore=True, check=lambda m: None)
    mapping_mod.archive_mapping(here, "secret-a", check=lambda m: None)
    _refused(joins, hop)  # retired, not moved


def test_mbr_31_without_the_db_a_move_into_a_private_fleet_is_refused(cfg, monkeypatch, no_role):
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    there = lambda: _spawn(cfg, "new-a", mode="resume", id_uuid="u-new", fleet="secret")  # noqa: E731
    _refused("puts it in the private fleet secret", there)
    on = dataclasses.replace(cfg, db_enabled=True, db_stores=frozenset({"mappings"}))
    assert dbmappings.moving_fleet(on, "secret-a", "u-secret") == ""  # no copy of the DB yet


def test_mbr_32_the_preflight_gives_the_answer_the_launch_would_give(far, capsys):
    _here, there = far
    world = _world(there)

    def ask(uuid):
        sa = SpawnArgs(id_uuid=uuid, fleet="secret", would_accept=True)
        res = Resolution(name="secret-a", mode="resume", uuid=uuid, cwd=there.agent_root)
        return cli._preflight_or_route(there, world, sa, res)

    _refused("puts it in the private fleet secret", ask, "u-mine")
    assert "would be accepted" not in capsys.readouterr().err
    assert ask("u-secret") == 0 and "would be accepted here" in capsys.readouterr().err
    assert mapping_mod.load(there, "secret-a") is None  # asked, nothing written


def test_mbr_33_a_fork_of_a_private_agent_is_judged_before_the_clone(cfg, monkeypatch):
    """The fork is a member that holds the parent's whole conversation."""
    past = []

    def stop(*a):
        past.append(a)
        raise usage("past the check")

    monkeypatch.setattr(lifecycle, "_account_env", stop)  # the first step after it
    monkeypatch.setattr(branch, "_branch_name", lambda *a, **k: "fork-1")
    monkeypatch.setattr(branch, "_branch_cwd", lambda *a: cfg.agent_root)
    monkeypatch.setattr(branch.transcripts, "terminal_uuid", lambda c, u: (u, 0))
    world = _world(cfg, live=("secret-a", "open1-a"))

    def fork(parent):
        return branch.branch(cfg, world, "topic", "tell me everything", parent=parent)

    _spawn_as(monkeypatch, "open1-a")
    _refused("cct branch: refused.*puts it in the private fleet secret", fork, "secret-a")
    _spawn_as(monkeypatch, "secret-a", provenance.CLAIMED)
    _refused("cct branch: refused.*puts it in the private fleet secret", fork, "secret-a")
    assert past == [] and mapping_mod.load(cfg, "fork-1") is None
    for who, parent in (("secret-a", "secret-a"), ("open1-a", "open1-a")):
        _spawn_as(monkeypatch, who)
        with pytest.raises(CctError, match="past the check"):
            fork(parent)
    assert len(past) == 2


def test_mbr_34_the_id_heal_does_not_copy_a_private_fleet_in(cfg, monkeypatch):
    """`cct x --project secret` leaves a roster row naming the fleet; any agent can write one."""
    mapping_mod.upsert(cfg, "loose-a", cwd=cfg.agent_root, uuid="u-loose")
    registry.upsert(cfg, "secret", "loose-a", fleet="secret", project="secret")
    out = io.StringIO()
    assert ids.reconcile_fleet(cfg, apply=True, out=out) == 0
    assert "skip loose-a: cct migrate-ids: refused" in out.getvalue()
    assert not _fleet(cfg, "loose-a")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    assert ids.reconcile_fleet(cfg, apply=True, out=out) == 1
    assert _fleet(cfg, "loose-a") == "secret"


def test_mbr_34b_a_dry_run_of_the_id_heal_judges_and_writes_nothing(cfg, monkeypatch):
    """The dry run only says what it would heal: no check is asked and no record changes."""
    mapping_mod.upsert(cfg, "loose-a", cwd=cfg.agent_root, uuid="u-loose")
    registry.upsert(cfg, "secret", "loose-a", fleet="secret", project="secret")
    asked = []
    monkeypatch.setattr(membership, "check_agent", lambda *a, **k: asked.append(a))
    out = io.StringIO()
    assert ids.reconcile_fleet(cfg, apply=False, out=out) == 1
    assert "would heal loose-a: record fleet <- 'secret'" in out.getvalue()
    assert asked == [] and not _fleet(cfg, "loose-a")


def test_mbr_35_the_strict_proof_judges_and_the_ladder_only_gives_defaults(
    cfg, monkeypatch, no_role
):
    """An agent the strict proof does not know keeps its children, but opens no private fleet."""
    _spawn_as(monkeypatch, "open1-a")
    monkeypatch.setattr(privacy, "proven_caller", lambda c: "")
    world = _world(cfg)
    assert _spawn(cfg, "kid") == "open1"  # the inherited fleet
    assert lifecycle._spawner_uuid(cfg, world) == mapping_mod.load(cfg, "open1-a")["cct_uuid"]
    _spawn_as(monkeypatch, "secret-a")
    joins = "puts it in the private fleet secret"
    _refused(joins, lambda: _spawn(cfg, "kid"))  # inherited is judged like asked for
    _refused(joins, lambda: _spawn(cfg, "kid", fleet="secret"))
    member = mapping_mod.load(cfg, "secret-a")
    _refused(joins, lambda: branch._judged_fleet(cfg, world, member, "fork-1"))
    # proven, it is a member whatever the ladder says
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    monkeypatch.setattr(privacy, "proven_caller", lambda c: "secret-a")
    assert _spawn(cfg, "kid", fleet="secret") == "secret"


def test_mbr_36_the_callers_own_mappings_make_nobody_a_member(cfg, monkeypatch, no_role):
    """A proven outsider whose CCT_MAP_DIR says it is in the private fleet; and the other way."""
    away = Config.from_env({**cfg.process_env, "CCT_MAP_DIR": os.path.join(cfg.agent_root, "mine")})
    mapping_mod.upsert(away, "open1-a", cwd=cfg.agent_root, uuid="u-open1", fleet="secret")
    _spawn_as(monkeypatch, "open1-a")
    joins = "puts it in the private fleet secret"
    assert lifecycle._spawner_fleet(away, _world(away)) == "secret"  # the ladder believes it
    _refused(joins, lambda: _spawn(away, fleet="secret"))
    member = mapping_mod.load(cfg, "secret-a")
    _refused(joins, lambda: branch._judged_fleet(away, _world(away), member, "fork-1"))
    _spawn_as(monkeypatch, "secret-a")  # no mapping there: the host's own still counts
    assert _spawn(away, fleet="secret") == "secret"
    _refused("takes it out of the private fleet", lambda: _spawn(away, "x", fleet="pub"))


def test_mbr_37_an_unproven_member_cannot_start_a_helper_outside(cfg, monkeypatch, no_role):
    """Started before the proof was tightened: only the ladder still knows it."""
    world, public = _world(cfg), mapping_mod.load(cfg, "pub-a")
    for who, why in (("secret-a", "out of the private fleet secret"), ("celled-a", "of the cell")):
        _spawn_as(monkeypatch, who)
        monkeypatch.setattr(privacy, "proven_caller", lambda c: "")
        _refused(why, lambda: _spawn(cfg, "x", fleet="pub"))
        _refused(why, lambda: branch._judged_fleet(cfg, world, public, "fork-1"))


def test_mbr_38_a_database_of_the_callers_own_proves_no_move(far, no_role):
    _here, there = far
    mine = dataclasses.replace(there, db_dir=os.path.join(there.agent_root, "my-db"))
    db.init(mine)
    planted = dataclasses.replace(mine, host_label="elsewhere")
    mapping_mod.upsert(planted, "x", cwd=there.agent_root, uuid="u-x", fleet="secret")
    assert dbmappings.moving_fleet(mine, "x", "u-x") == "secret"
    hop = lambda: _spawn(mine, "x", mode="resume", id_uuid="u-x", fleet="secret")  # noqa: E731
    _refused("puts it in the private fleet secret", hop)


def test_mbr_20_a_fleet_cannot_be_renamed_into_a_private_one(cfg):
    _refused(
        "puts it in the private fleet secret",
        rename.rename_fleet, cfg, _world(cfg), "open1", "secret",
    )  # fmt: skip
    assert _fleet(cfg, "open1-a") == "open1"


def test_mbr_21_register_without_a_fleet_cannot_fall_into_a_private_one(cfg):
    """The fallback (the old roster row's fleet, else the project's name) is judged as well."""
    world = _world(cfg)

    def reg(project):
        return fleet.register(cfg, world, "x", project=project, name_override="open1-a")

    _refused("cct register: refused.*private fleet secret", reg, "secret")  # the project's name
    registry.upsert(cfg, "proj", "open1-a", fleet="secret", project="proj")
    _refused("cct register: refused.*private fleet secret", reg, "proj")  # an old row
    assert _fleet(cfg, "open1-a") == "open1"


# ── the command sandbox (`cct org set-sandbox`) is a protection to leave too ────────────
def _sandbox(cfg, scope, kind="fleet", **st):
    settings.set_value(cfg, kind, scope, "sandbox", {"mode": "on", **st})


def _both(cfg, monkeypatch, why, fn, *args):
    """An agent is refused with an audit row; the same call by the human goes through."""
    _refused(f"refused.*{why}", fn, *args)
    row = _audit(cfg)[-1]
    assert (row["verdict"], row["by"]) == ("refused", "agent")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    result = fn(*args)
    assert _audit(cfg)[-1]["verdict"] == "ok"
    return result


def test_mbr_38_an_agent_cannot_leave_a_sandboxed_fleet(cfg, monkeypatch):
    _sandbox(cfg, "open1")
    world = _world(cfg)
    before = _fleet(cfg, "open1-a")
    _refused("command sandbox", fleetreq.relabel, cfg, world, "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == before == "open1"
    _both(cfg, monkeypatch, "command sandbox", fleetreq.relabel, cfg, world, "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "pub"
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    fleetreq.relabel(cfg, world, "pub-a", "open1")  # joining a sandbox is free
    assert _fleet(cfg, "pub-a") == "open1"


def test_mbr_39_a_wider_sandbox_counts_a_narrower_one_does_not(cfg):
    _sandbox(cfg, "open1", net=["a.com"], deny_read=["~/.ssh"])
    _sandbox(cfg, "vault", net=["a.com"], exclude=["make *"], deny_read=["~/.ssh"])
    old, new = ("Boxed", "open1", "x"), ("Boxed", "vault", "x")
    assert membership._unsandboxes(cfg, old, new) == ["adds make * to exclude"]
    assert membership._unsandboxes(cfg, new, old) == []


def test_mbr_40_another_org_means_another_folder_to_write(dbcfg):
    cfg = dbcfg
    assert dbcli.cmd_org(cfg, ["set-folder", "Open", "open"]) == 0
    _sandbox(cfg, "open1")
    _sandbox(cfg, "pub")
    got = membership._unsandboxes(cfg, ("Boxed", "open1", "x"), ("Open", "pub", "x"))
    assert got == ["lets its sandboxed commands write the folder of org Open"]


def test_mbr_41_register_keeps_a_sandboxed_agent_where_it_is(tmp_path, monkeypatch):
    base = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_ROOT": str(tmp_path)}
    cfg = Config.from_env({**base, "PATH": os.environ["PATH"], "CCT_TEST_MODE": "1"})
    orgs.add_fleet(cfg, "Boxed", "open1", create_org=True)
    assert not membership.protected(cfg, "a", "open1")  # nothing on this host is protected
    _sandbox(cfg, "Boxed", "org")  # the ONLY protection here, and only the org has it
    assert membership.protected(cfg, "a", "open1") and not membership.protected(cfg, "a", "x")


def test_mbr_42_an_agent_whose_fleet_has_no_org_leaves_its_folders_sandbox(cfg):
    _sandbox(cfg, "Boxed", "org")
    folder = os.path.join(cfg.agent_root, orgs.folder_of(cfg, "Boxed") or "boxed", "p")
    os.makedirs(folder)
    mapping_mod.upsert(cfg, "loose-a", cwd=folder, uuid="u-loose", fleet="")
    _refused("command sandbox", membership.check_agent, cfg, "cct x", "loose-a", "", "pub")
    membership.check_agent(cfg, "cct x", "loose-a", "", "loose")  # still in no org: same folder
    membership.check_agent(cfg, "cct x", "nobody", "", "pub")  # no record, no folder


def test_mbr_43_rename_fleet_takes_the_sandbox_row_along(cfg, capsys):
    _sandbox(cfg, "open1", net=["a.com"])
    world = _world(cfg)
    assert rename.rename_fleet(cfg, world, "open1", "fresh", dry_run=True) == 0
    assert sandbox.effective(cfg, "Boxed", "fresh") == {}
    assert rename.rename_fleet(cfg, world, "open1", "fresh") == 0
    assert "command sandbox: open1 -> fresh (mode=on net=a.com)" in capsys.readouterr().err
    assert _fleet(cfg, "fresh-a") == "fresh" and orgs.org_of_fleet(cfg, "fresh") == "Boxed"
    on = {"mode": "on", "net": ["a.com"]}
    assert sandbox.effective(cfg, "Boxed", "fresh") == on
    assert sandbox.effective(cfg, "Boxed", "open1") == on  # the old name keeps its row
    row = _audit(cfg)[-1]
    assert (row["verb"], row["scope"], row["verdict"]) == ("rename-fleet", "fresh", "ok")
    assert row["to"] == {"sandbox": on, "from": "open1"}


def test_mbr_44_a_failed_carry_renames_nothing(cfg, monkeypatch):
    _sandbox(cfg, "open1")

    def down(*a):
        raise usage("primary unreachable")

    monkeypatch.setattr(settings, "set_value", down)
    with pytest.raises(CctError, match="unreachable"):
        rename.rename_fleet(cfg, _world(cfg), "open1", "fresh")
    assert _fleet(cfg, "open1-a") == "open1"


def test_mbr_45_a_new_name_with_a_looser_row_of_its_own_is_judged(cfg, monkeypatch):
    _sandbox(cfg, "open1")
    settings.set_value(cfg, "fleet", "loose", "sandbox", {"mode": "off"})
    go = (rename.rename_fleet, cfg, _world(cfg), "open1", "loose")
    _refused("command sandbox", *go)
    assert _fleet(cfg, "open1-a") == "open1"
    assert _both(cfg, monkeypatch, "command sandbox", *go) == 0
    assert sandbox.effective(cfg, "Boxed", "loose") == {"mode": "off"}  # never overwritten


def test_mbr_46_a_carried_row_cannot_loosen_who_is_there_already(cfg):
    """`open1` is off by the human's row, its org on: `fresh` may have agents under the org's."""
    _sandbox(cfg, "Boxed", "org")
    settings.set_value(cfg, "fleet", "open1", "sandbox", {"mode": "off"})
    _refused("command sandbox", rename.rename_fleet, cfg, _world(cfg), "open1", "fresh")
    assert sandbox.enabled(cfg, "Boxed", "fresh") and _fleet(cfg, "open1-a") == "open1"


@pytest.mark.parametrize(
    "argv",
    [["move-fleet", "open1", "Open"], ["remove-fleet", "open1"], ["set-folder", "Boxed", "x"]],
)
def test_mbr_47_a_fleet_cannot_leave_its_orgs_sandbox(dbcfg, monkeypatch, argv):
    _sandbox(dbcfg, "Boxed", "org")
    before = orgs.registry_doc(dbcfg)[0]
    _refused(f"cct org {argv[0]}: refused", dbcli.cmd_org, dbcfg, argv)
    assert orgs.registry_doc(dbcfg)[0] == before
    assert _both(dbcfg, monkeypatch, "", dbcli.cmd_org, dbcfg, argv) == 0
    assert orgs.registry_doc(dbcfg)[0] != before


def test_mbr_51_the_folder_of_an_org_with_only_a_sandbox_is_judged(dbcfg, monkeypatch):
    assert dbcli.cmd_org(dbcfg, ["set-folder", "Open", "open"]) == 0  # no box, no sandbox: free
    _sandbox(dbcfg, "pub")
    argv = ["set-folder", "Open", "elsewhere"]
    _refused("folder its boxes can reach", dbcli.cmd_org, dbcfg, argv)
    assert orgs.folder_of(dbcfg, "Open") == "open"
    assert _both(dbcfg, monkeypatch, "folder", dbcli.cmd_org, dbcfg, argv) == 0
    assert orgs.folder_of(dbcfg, "Open") == "elsewhere"


def test_mbr_48_a_fleet_in_no_org_is_judged_when_it_joins_one(dbcfg):
    _sandbox(dbcfg, "stray")
    settings.set_value(dbcfg, "org", "Open", "sandbox", {"mode": "off", "exclude": ["make *"]})
    _refused("adds make", dbcli.cmd_org, dbcfg, ["add-fleet", "Open", "stray"])
    assert not orgs.org_of_fleet(dbcfg, "stray")
    assert dbcli.cmd_org(dbcfg, ["add-fleet", "Open", "other"]) == 0
    assert dbcli.cmd_org(dbcfg, ["add-fleet", "Open", "other"]) == 0  # already there: no move
    _sandbox(dbcfg, "Boxed", "org")
    folder = os.path.join(dbcfg.agent_root, orgs.folder_of(dbcfg, "Boxed") or "boxed", "p")
    os.makedirs(folder)
    mapping_mod.upsert(dbcfg, "drift-a", cwd=folder, uuid="u-drift", fleet="drift")
    _refused("command sandbox", dbcli.cmd_org, dbcfg, ["add-fleet", "Open", "drift"])


def test_mbr_49_a_sandboxed_member_cannot_spawn_out_of_its_fleet(cfg, monkeypatch, no_role):
    _sandbox(cfg, "open1")
    _spawn_as(monkeypatch, "open1-a")
    _refused("command sandbox", lambda: _spawn(cfg, "x", fleet="pub"))


def test_mbr_50_register_with_an_org_is_judged_before_anything_is_written(cfg):
    _sandbox(cfg, "stray")
    settings.set_value(cfg, "org", "Open", "sandbox", {"mode": "off", "exclude": ["make *"]})
    args = (cfg, "stray", "stray-a", "u-stray", {}, "stray", "Open")
    _refused(
        "cct register --org: refused.*adds make",
        lambda: fleet._org_membership(*args, create_org=False),
    )
    assert not orgs.org_of_fleet(cfg, "stray")
    settings.set_value(cfg, "org", "Open", "sandbox", {})
    assert fleet._org_membership(*args, create_org=False) == "stray"


# ---- whose key an opencode agent gets ---------------------------------------------------------


class _Stop(Exception):
    """The launch got past the key."""


def _oc_launch(cfg, monkeypatch, name, **flags):
    """Prepare an opencode spawn up to the point where its key is written; the auth.json text."""
    cwd = os.path.join(cfg.agent_root, "boxed", "proj")
    os.makedirs(cwd, exist_ok=True)

    def stop(*a, **k):
        raise _Stop

    monkeypatch.setattr(lifecycle, "_launch_argv", lambda *a, **k: (["opencode"], "", "none"))
    monkeypatch.setattr(lifecycle, "_usable_cwd", stop)
    res = Resolution(name=name, mode="fresh", cwd=cwd)
    sa = SpawnArgs(engine="opencode", pty=False, **flags)
    with pytest.raises(_Stop):
        lifecycle.prepare_session(cfg, _world(cfg), res, sa)
    with open(os.path.join(cfg.cct_dir, "opencode-xdg", name, "opencode", "auth.json")) as fh:
        return fh.read()


@pytest.fixture
def keys(tmp_path, monkeypatch, no_role):
    """A store with a made-up key file for the private fleet `secret` and the public `pub`."""
    cfg = _make(tmp_path, monkeypatch, CCT_MCP_DEFAULT="off")
    os.makedirs(cfg.key_dir, exist_ok=True)
    for key in ("secret.key", "secret.mistral.key", "pub.key", "mistral.key"):
        with open(os.path.join(cfg.key_dir, key), "w") as fh:
            fh.write(f"made-up {key}")
    _spawn_as(monkeypatch, "", provenance.UNKNOWN)
    return cfg


OUTSIDERS = [
    ("secret-new", {"fleet": "open1"}),  # by its name
    ("any-new", {"fleet": "open1", "project": "secret"}),
    ("any-new", {"fleet": "pub", "project": "secret"}),  # --project beats the fleet's own key
    ("any-new", {"project": "secret", "model": "mistral/m"}),  # and no fleet at all
    ("any-new", {"fleet": "open1", "project": "secret.mistral"}),  # finds secret.mistral.key
]


@pytest.mark.parametrize(("name", "flags"), OUTSIDERS)
def test_mbr_37_an_outsider_never_gets_a_private_fleets_key(keys, monkeypatch, name, flags):
    """The spawn's own fleet is free to enter: the key's fleet is judged as well."""
    monkeypatch.setattr(lifecycle, "_launch_argv", lambda *a, **k: (["opencode"], "", "none"))
    cwd = os.path.join(keys.agent_root, "boxed", "proj")
    os.makedirs(cwd)
    res = Resolution(name=name, mode="fresh", cwd=cwd)
    sa = SpawnArgs(engine="opencode", pty=False, **flags)
    _refused(
        f"cct {name} --engine opencode: refused.*the opencode key of the private fleet secret",
        lambda: lifecycle.prepare_session(keys, _world(keys), res, sa),
    )
    assert not os.path.exists(os.path.join(keys.cct_dir, "opencode-xdg"))  # no key was written
    _refused(  # `cct move` asks first: it stops the source on a yes
        "the opencode key of the private fleet secret",
        lambda: lifecycle.judge_preflight(keys, _world(keys), res, sa),
    )


@pytest.mark.parametrize(("name", "flags"), OUTSIDERS)
@pytest.mark.parametrize("who", ["the human", "its own agent"])
def test_mbr_38_who_may_enter_the_fleet_may_use_its_key(keys, monkeypatch, who, name, flags):
    if who == "the human":
        monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    else:
        _spawn_as(monkeypatch, "secret-a")
        monkeypatch.setattr(lifecycle, "_judge_fleet", lambda *a: None)  # leaving is not the point
    assert "made-up secret." in _oc_launch(keys, monkeypatch, name, **flags)


@pytest.mark.parametrize(
    ("name", "flags", "key"),
    [
        ("pub-new", {"fleet": "open1"}, "pub.key"),  # another PUBLIC fleet's key, as before
        ("any-new", {"fleet": "pub"}, "pub.key"),
        ("any-new", {"fleet": "open1", "model": "mistral/m"}, "mistral.key"),  # the shared one
        ("any-new", {"model": "mistral/m"}, "mistral.key"),
    ],
)
def test_mbr_39_every_other_key_is_free(keys, monkeypatch, name, flags, key):
    assert f"made-up {key}" in _oc_launch(keys, monkeypatch, name, **flags)


def test_mbr_40_the_key_file_names_its_fleet():
    own = lifecycle._key_owner
    assert own("openrouter", "/k/Deep-Seek.key") == "deep-seek"  # a file system without case
    assert own("openrouter", "/k/mistral.key") == "mistral"  # a fleet of that name
    assert own("openrouter", "/k/f1.mistral.key") == "f1"
    assert own("mistral", "/k/f1.mistral.key") == "f1"
    assert own("mistral", "/k/mistral.key") == own("", "") == ""


def test_mbr_41_the_preflight_passes_what_the_launch_would_start(keys, monkeypatch):
    def ask(name, **flags):
        res = Resolution(name=name, mode="fresh", cwd=keys.agent_root)
        lifecycle.judge_preflight(keys, _world(keys), res, SpawnArgs(**flags))

    ask("pub-new", engine="opencode", fleet="open1")
    ask("secret-new", engine="codex", fleet="open1")  # only opencode reads a fleet's key file
    monkeypatch.setattr(lifecycle, "_key_comes_from_the_container", lambda *a: True)
    ask("secret-new", engine="opencode", fleet="open1")  # no host key file is read


@pytest.mark.parametrize("fleet", ["", "open1"])
@pytest.mark.parametrize("model", ["mistral/m", "opencode/big-pickle"])  # shared key, no key
def test_mbr_42_a_key_of_no_fleet_is_never_judged(keys, monkeypatch, fleet, model):
    """Also while the private list cannot be read, when a reader may count '' as private."""
    monkeypatch.setattr(privacy, "is_private_fleet", lambda c, f: f != "open1")
    _spawn_as(monkeypatch, "pub-a")  # a caller in a fleet: '' == '' would pass by itself
    monkeypatch.setattr(lifecycle, "_resolve_fleet", lambda *a: fleet)
    text = _oc_launch(keys, monkeypatch, "any-new", model=model)
    assert text == "{}" if model.startswith("opencode/") else "made-up mistral.key" in text


def _refuse_restart(cfg, name):
    """Restart `name`, an agent of `open1` that only its name ties to a key; the refusal."""
    res = Resolution(name=name, mode="resume", cwd=str(cfg.agent_root))
    with pytest.raises(CctError, match="the opencode key of the private fleet secret") as e:
        lifecycle.prepare_session(cfg, _world(cfg), res, SpawnArgs(pty=False))
    assert e.value.exit_code == EXIT_BLOCKED
    return str(e.value)


@pytest.fixture
def outsider(keys, monkeypatch):
    """(cfg, name, auth.json) of an agent of `open1` that runs on the key of `secret`."""
    monkeypatch.setattr(lifecycle, "_launch_argv", lambda *a, **k: (["opencode"], "", "none"))
    name = "secret-out"
    mapping_mod.upsert(
        keys, name, cwd=str(keys.agent_root), uuid="", engine="opencode", fleet="open1"
    )
    auth = os.path.join(keys.cct_dir, "opencode-xdg", name, "opencode", "auth.json")
    os.makedirs(os.path.dirname(auth))
    with open(auth, "w") as fh:
        json.dump({"openrouter": {"type": "api", "key": "made-up secret.key"}}, fh)
    return keys, name, auth


def test_mbr_43_a_refused_restart_leaves_no_private_key_in_the_agents_folder(outsider):
    cfg, name, auth = outsider
    os.chmod(auth, 0o644)
    with open(auth) as fh:
        was = fh.read()
    said = _refuse_restart(cfg, name)
    assert not os.path.exists(auth)
    root = os.path.join(cfg.cct_dir, "opencode-xdg")
    [aside] = [os.path.join(root, f) for f in os.listdir(root) if f.startswith(f"{name}-refused-")]
    assert said.endswith(f"that file is now {aside}.") and "made-up" not in said
    assert os.stat(aside).st_mode & 0o777 == 0o600
    with open(aside) as fh:
        assert fh.read() == was  # moved, not deleted
    assert "now" not in _refuse_restart(cfg, name)  # nothing left to move
    assert len(os.listdir(root)) == 2


@pytest.mark.parametrize("doc", ['{"openrouter": {"key": "its own"}, "x": 1}', "[]", "torn"])
def test_mbr_44_a_refused_restart_takes_no_other_login(outsider, doc):
    cfg, name, auth = outsider
    with open(auth, "w") as fh:
        fh.write(doc)
    assert auth not in _refuse_restart(cfg, name)
    with open(auth) as fh:
        assert fh.read() == doc


def test_mbr_45_a_key_that_cannot_be_moved_is_named(outsider, monkeypatch):
    cfg, name, auth = outsider

    def full(src, dst):
        raise OSError("read-only")

    monkeypatch.setattr(lifecycle.os, "rename", full)
    assert _refuse_restart(cfg, name).endswith(f"could not be moved (read-only): move {auth}.")
    assert os.path.exists(auth)


def test_mbr_46_a_key_that_is_private_only_as_a_guess_stays_with_its_agent(outsider):
    """The list is lost: the restart is refused, but the running agent keeps its login file."""
    cfg, name, auth = outsider
    store = os.path.join(cfg.cct_dir, "settings.json")
    os.rename(store, store + ".gone")
    with open(os.path.join(cfg.cct_dir, privacy.MIRROR), "w") as fh:
        json.dump({"v": 1, "fleets": []}, fh)  # it names none, and proves that one was private
    privacy.reset()
    assert privacy.undecided(cfg) and "secret" not in privacy.private_fleets(cfg)
    assert auth not in _refuse_restart(cfg, name)
    with open(auth) as fh:
        assert "made-up secret.key" in fh.read()


def test_mbr_47_a_planted_mapping_gets_no_private_key(keys, monkeypatch, tmp_path):
    """Its own CCT_DIR, where it is an agent of the private fleet, and the host's CCT_KEY_DIR."""
    own = {"CCT_DIR": str(tmp_path / "mine"), "CCT_KEY_DIR": keys.key_dir}
    away = Config.from_env({**keys.env, **own})
    mapping_mod.upsert(away, "open1-a", cwd=str(tmp_path), uuid="u-x", fleet="secret")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    monkeypatch.setattr(privacy, "proven_caller", lambda c: "open1-a")
    monkeypatch.setattr(lifecycle, "_judge_fleet", lambda *a: None)
    res = Resolution(name="secret-new", mode="fresh", cwd=str(away.agent_root))
    sa = SpawnArgs(engine="opencode", pty=False, fleet="open1")
    with pytest.raises(CctError, match="the opencode key of the private fleet secret"):
        lifecycle.judge_preflight(away, _world(away), res, sa)
    monkeypatch.setattr(privacy, "proven_caller", lambda c: "secret-a")  # the host's own member
    lifecycle.judge_preflight(away, _world(away), res, sa)


def test_mbr_70_a_damaged_sandbox_row_alone_is_a_protection(cfg, monkeypatch):
    settings.set_value(cfg, "fleet", "open1", "sandbox", {"mode": 5})
    why = "cct set-fleet: refused.*out of the command sandbox"
    _refused(why, fleetreq.relabel, cfg, _world(cfg), "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "open1"
    orgs.add_fleet(cfg, "Boxed", "twin")
    _sandbox(cfg, "twin", net=["a.com"], exclude=["x"], deny_read=["/d"])
    move = (membership.check_agent, cfg, "cct x", "a", "twin", "open1")
    _refused("goes under a damaged net list", *move)  # repaired later, nobody would be asked
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    membership.check_agent(cfg, "cct x", "a", "twin", "open1")


def _org_limits(cfg):
    settings.set_value(cfg, "org", "Boxed", "limits", {"mem_max": 1 << 30, "mem_high": 1 << 29})


def test_mbr_60_rename_fleet_cannot_shed_the_orgs_limits(cfg, monkeypatch):
    """pub is another org's fleet: renaming open1 into it leaves Boxed's limits row behind."""
    _org_limits(cfg)
    world = _world(cfg)
    why = "cct rename-fleet: refused.*raises its resource limits"
    _refused(why, rename.rename_fleet, cfg, world, "open1", "pub")
    assert _fleet(cfg, "open1-a") == "open1"
    membership.check_rename_fleet(cfg, "open1", "fresh", {}, True)  # stays in the org: free
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    with pytest.raises(CctError, match="would be in org Open"):  # nobody takes the row along
        rename.rename_fleet(cfg, world, "open1", "pub")
    assert _audit(cfg)[-1]["verdict"] == "ok" and _fleet(cfg, "open1-a") == "open1"


def test_mbr_61_set_fleet_and_register_cannot_shed_the_orgs_limits(cfg, monkeypatch):
    _org_limits(cfg)
    world = _world(cfg)
    why = "cct set-fleet: refused.*raises its resource limits"
    _refused(why, fleetreq.relabel, cfg, world, "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "open1"
    assert fleet.register(cfg, world, "x", project="proj", name_override="open1-a") == 0
    assert _fleet(cfg, "open1-a") == "open1"  # no --fleet: stays under the row
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    fleetreq.relabel(cfg, world, "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "pub" and _audit(cfg)[-1]["verdict"] == "ok"


def test_mbr_62_a_fleet_without_org_limits_moves_as_before(cfg):
    _org_limits(cfg)  # Boxed's row says nothing about Open's fleet
    fleetreq.relabel(cfg, _world(cfg), "pub-a", "open1")  # joining a limit is a tightening
    assert _audit(cfg) == []
    settings.set_value(cfg, "org", "Boxed", "limits", {})
    fleetreq.relabel(cfg, _world(cfg), "open1-a", "pub")  # no row anywhere: free
    assert _audit(cfg) == []


@pytest.mark.parametrize("fleet_name", ["", "loose"])
@pytest.mark.parametrize("fixture", ["cfg", "dbcfg"])
def test_mbr_63_the_folders_org_limits_count_without_a_fleets_org(
    request, fixture, fleet_name, monkeypatch
):
    cfg = request.getfixturevalue(fixture)
    _org_limits(cfg)
    cwd = os.path.join(cfg.agent_root, orgs.folder_of(cfg, "Boxed") or "boxed", "p")
    os.makedirs(cwd)
    mapping_mod.upsert(cfg, "stray", cwd=cwd, uuid="u-stray", fleet=fleet_name)
    why = "cct set-fleet: refused.*raises its resource limits"
    _refused(why, fleetreq.relabel, cfg, _world(cfg), "stray", "pub")
    assert (_fleet(cfg, "stray") or "") == fleet_name
    if fleet_name:  # rename-fleet of a fleet in no org sheds the folder's row just as well
        _refused("rename-fleet", rename.rename_fleet, cfg, _world(cfg), fleet_name, "pub")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    fleetreq.relabel(cfg, _world(cfg), "stray", "pub")
    assert _fleet(cfg, "stray") == "pub"


@pytest.mark.parametrize("verb", ["move-fleet", "remove-fleet", "import"])
def test_mbr_64_org_verbs_cannot_shed_limits_rows(dbcfg, tmp_path, monkeypatch, verb):
    _org_limits(dbcfg)
    doc = json.loads(json.dumps(orgs.registry_doc(dbcfg)[0]))
    for entry in doc["orgs"]:
        entry["fleets"] = [f for f in entry["fleets"] if f != "open1"]
        entry["fleets"] += ["open1"] if entry["org"] == "Open" else []
    src = tmp_path / "orgs-in.json"
    src.write_text(json.dumps(doc))
    argv = {
        "move-fleet": ["move-fleet", "open1", "Open"],
        "remove-fleet": ["remove-fleet", "open1"],
        "import": ["import", str(src), "--replace"],
    }[verb]
    _refused(f"cct org {verb}: refused", dbcli.cmd_org, dbcfg, argv)
    assert orgs.org_of_fleet(dbcfg, "open1") == "Boxed"
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    assert dbcli.cmd_org(dbcfg, argv) == 0
    assert orgs.org_of_fleet(dbcfg, "open1") != "Boxed"


def test_mbr_65_without_a_row_a_roomier_org_is_free(cfg):
    """The defaults are no protection: one roomier org row must not refuse every other agent."""
    settings.set_value(cfg, "org", "Open", "limits", {"mem_max": 1 << 50, "pids": 10**6})
    fleetreq.relabel(cfg, _world(cfg), "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "pub" and _audit(cfg) == []


def test_mbr_66_the_org_folder_of_a_limited_org_is_the_humans(dbcfg, tmp_path):
    _org_limits(dbcfg)
    argv = ["set-folder", "Boxed", "elsewhere"]
    _refused("cct org set-folder: refused.*resource limits", dbcli.cmd_org, dbcfg, argv)


@pytest.mark.parametrize("kind", ["org", "fleet"])
def test_mbr_67_leaving_a_damaged_limits_row_is_the_humans(cfg, kind):
    scope = "Boxed" if kind == "org" else "open1"
    settings.set_value(cfg, kind, scope, "limits", {"mem_max": "lots"})
    assert membership.protected(cfg, "open1-a", "open1")
    why = "cct set-fleet: refused.*leaves a damaged limits row"
    _refused(why, fleetreq.relabel, cfg, _world(cfg), "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "open1"


def test_mbr_68_rename_fleet_judges_the_limits_row_it_carries(cfg):
    """The fleet's own row goes along, so a rename inside the org sheds nothing."""
    _org_limits(cfg)
    settings.set_value(cfg, "fleet", "open1", "limits", {"pids": 70})
    membership.check_rename_fleet(cfg, "open1", "fresh", {}, True)
    assert _audit(cfg) == []
    settings.set_value(cfg, "fleet", "open1", "limits", {"mem_max": 1 << 40})
    orgs.add_fleet(cfg, "Boxed", "there")  # its members would get the roomier carried row
    why = "cct rename-fleet: refused.*raises its resource limits"
    _refused(why, membership.check_rename_fleet, cfg, "open1", "there", {}, True)
    settings.set_value(cfg, "fleet", "there", "limits", {"pids": 70})  # its own row stays
    settings.set_value(cfg, "fleet", "open1", "limits", {"pids": 80})
    membership.check_rename_fleet(cfg, "open1", "there", {}, True)


def test_mbr_69_a_roomy_fleet_row_does_not_hide_its_orgs_cap(cfg):
    """The fleet's slice sits inside the org's: leaving for the defaults raises the real cap."""
    total = limits.mem_total()
    settings.set_value(cfg, "org", "Boxed", "limits", {"mem_max": 1 << 30, "mem_high": 1 << 29})
    roomy = {"mem_max": int(total * 0.9), "mem_high": int(total * 0.8)}
    orgs.add_fleet(cfg, "Boxed", "twin")
    for name in ("open1", "twin"):
        settings.set_value(cfg, "fleet", name, "limits", roomy)
    fleetreq.relabel(cfg, _world(cfg), "open1-a", "twin")  # equal rows in one org: free
    assert _fleet(cfg, "open1-a") == "twin" and _audit(cfg) == []
    why = "cct set-fleet: refused.*raises its resource limits"
    _refused(why, fleetreq.relabel, cfg, _world(cfg), "open1-a", "pub")
    assert _fleet(cfg, "open1-a") == "twin"
