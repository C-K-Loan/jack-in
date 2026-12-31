"""The fix of X35, X36 and X37: registering a pane-less identity is one create, and its labels
belong to it, its manager and the human.

The verbs from the outside, file mode and DB mode side by side, are in test_prop_paneless_gate.py;
here are the refusals, the crash windows and who counts as whom.
"""

import json
import os

import pytest

from cct import db, dbmappings, headless, ids, isolation, lifecycle, mapping, registry, roles, tags
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError
from cct.resolve import World

NAME = "desk-oncall"
ON = {"CCT_DB": "on", "CCT_DB_STORES": "mappings", "CCT_DB_PRIMARY": "local"}
FIELDS = {"cwd": "", "uuid": "", "engine": "claude", "project": "proj-a", "fleet": "f1"}
FIELDS |= {"working_on": "", "kind": "call"}


def _cfg(tmp_path, monkeypatch, **extra):
    env = {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_TEST_MODE": "1"}
    env |= {"CCT_PROFILE": "/nonexistent/paneless-register", "CCT_ROOT": str(tmp_path / "Agent")}
    env |= {"CCT_TMUX_SOCKET": "cct-paneless-register-no-server"}
    cfg = Config.from_env(env | extra)
    os.makedirs(os.path.join(cfg.agent_root, "proj-a"))
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    if extra.get("CCT_DB"):
        db.init(cfg)
    return cfg


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    return _cfg(tmp_path, monkeypatch)


@pytest.fixture
def base(tmp_path, monkeypatch):
    return _cfg(tmp_path, monkeypatch, **ON)


def _register(cfg, fleet="f1"):
    return headless.register(cfg, NAME, desc="the desk", project="proj-a", fleet=fleet)


def _retire(cfg, name=NAME):
    mapping.archive_mapping(cfg, name, check=lambda _m: None)
    headless.purge_roster(cfg, name)


def _create(cfg):
    return mapping.create_paneless(cfg, NAME, journal_op="headless-register", **FIELDS)


def _agent(cfg, name, fleet, role=""):
    mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", fleet=fleet)
    mapping.set_fields(cfg, name, role=role)


# ── file mode: the refusals and the crash windows ───────────────────────────
@pytest.mark.parametrize("idv2", ["on", "off"])
def test_the_create_works_with_and_without_the_ids_store(tmp_path, monkeypatch, idv2):
    cfg = _cfg(tmp_path, monkeypatch, CCT_IDV2=idv2)
    assert _register(cfg) == 0
    m = mapping.load(cfg, NAME)
    assert (m["kind"], m["fleet"], "cct_uuid" in m) == ("call", "f1", idv2 == "on")
    _retire(cfg)
    assert _register(cfg, fleet="f2") == 0
    assert mapping.load(cfg, NAME)["fleet"] == "f2"
    assert len(mapping.archived_names(cfg)) == 1


def test_a_damaged_mapping_file_is_never_overwritten(cfg):
    os.makedirs(cfg.map_dir, exist_ok=True)
    with open(mapping.path(cfg, NAME), "w") as fh:
        fh.write("{torn")
    with pytest.raises(CctError, match="already has a saved mapping"):
        _register(cfg)
    with open(mapping.path(cfg, NAME)) as fh:
        assert fh.read() == "{torn"


def test_an_ordinary_archived_name_is_not_the_humans_to_register_over(cfg):
    _agent(cfg, NAME, "f1")
    _retire(cfg)
    with pytest.raises(CctError, match="is archived") as e:
        _register(cfg)
    assert e.value.exit_code == EXIT_BLOCKED
    assert mapping.archived_names(cfg) == [NAME]


def test_a_re_register_killed_between_its_two_writes_holds_the_name_and_is_finished(
    cfg, monkeypatch, capsys
):
    assert _register(cfg) == 0
    _retire(cfg)
    with monkeypatch.context() as m:
        m.setattr(mapping, "_set_archived_aside", lambda *_a: (_ for _ in ()).throw(OSError("x")))
        with pytest.raises(OSError, match="x"):
            _register(cfg, fleet="f2")
    assert headless.is_headless(mapping.load(cfg, NAME))  # taken, by the identity
    assert mapping.archived_names(cfg) == [NAME]
    assert _register(cfg, fleet="f3") == 0
    assert "finishing the interrupted registration" in capsys.readouterr().err
    assert mapping.load(cfg, NAME)["fleet"] == "f2"  # as it was first asked
    assert registry.registry_index(cfg)[NAME][0][2]["fleet"] == "f2"
    assert [n.startswith(f"{NAME}-archived-") for n in mapping.archived_names(cfg)] == [True]
    with pytest.raises(CctError, match="already a registered pane-less identity"):
        _register(cfg)


# ── DB mode: what the primary checks itself ─────────────────────────────────
def test_a_lost_roster_row_is_written_by_the_next_register(base, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(registry, "upsert", lambda *_a, **_k: (_ for _ in ()).throw(OSError("x")))
        with pytest.raises(OSError, match="x"):
            _register(base)
    assert NAME not in registry.all_agent_names(base)
    assert _register(base) == 0
    assert NAME in registry.all_agent_names(base)
    with pytest.raises(CctError, match="already has a mapping"):
        _create(base)


def _put(cfg, verb, **args):
    op = db.make_op(cfg, "mappings", verb, args, writer="test")
    got = db.apply(cfg, [op])[0]
    return got["outcome"], got["detail"]


def test_the_primary_refuses_a_registration_that_is_not_one(base):
    new = {"name": NAME, "cct_uuid": "c-new", "fields": FIELDS}
    for fields in (None, {**FIELDS, "tags": "x"}, {**FIELDS, "kind": "x"}, {**FIELDS, "cwd": 1}):
        outcome, why = _put(base, "register", **{**new, "fields": fields})
        assert (outcome, "invalid pane-less" in why) == (db.REFUSED, True)
    assert _put(base, "register", **new)[0] == db.APPLIED  # no journal op: a repoint
    assert "already exists" in _put(base, "register", **{**new, "name": "other"})[1]
    _agent(base, "plain", "f1")
    plain = mapping.load(base, "plain")["cct_uuid"]
    for name, retired in ((NAME, "c-new"), (NAME, "c-none"), ("plain", plain)):
        args = {**new, "name": name, "cct_uuid": "c-2", "retired": retired, "aside": "aside"}
        assert "is not the retired" in _put(base, "register", **args)[1]
    _retire(base, "plain")
    args = {**new, "name": "plain", "cct_uuid": "c-2", "retired": plain, "aside": "aside"}
    assert "is not the retired" in _put(base, "register", **args)[1]  # retired, not pane-less
    assert "is claimed by" in _put(base, "register", **{**args, "retired": None})[1]


def test_the_primary_holds_a_retired_name_against_a_stale_client(base):
    """A client whose replica does not show the retirement, or an older one, sends these."""
    assert _register(base) == 0
    _retire(base)
    old = mapping.load_archived(base, NAME)["cct_uuid"]
    spawn = {"cwd": "/x", "started_at": 1}
    fresh = {"name": NAME, "cct_uuid": "c-s", "existing": False, "uuid": "", "fields": spawn}
    assert "retired name" in _put(base, "spawn", **fresh, allow_archived=True)[1]
    aside = {"name": NAME, "cct_uuid": old, "new": "away", "aside": True}
    assert "retired name" in _put(base, "rename", **aside)[1]
    assert mapping.archived_names(base) == [NAME]
    args = {"name": NAME, "cct_uuid": "c-3", "fields": FIELDS, "retired": old, "aside": "away"}
    assert _put(base, "register", **args, journal_op="spawn")[0] == db.APPLIED
    assert (mapping.archived_names(base), mapping.load(base, NAME)["cct_uuid"]) == (["away"], "c-3")


def test_on_the_primary_the_retired_identitys_store_goes_aside_with_it(base, monkeypatch):
    """The store belongs to the identity (#1696): the new one starts empty; a failed send undoes."""
    from cct import opencodeid

    assert _register(base) == 0
    _retire(base)
    store = opencodeid._xdg_dir(base, NAME)
    os.makedirs(store)
    open(os.path.join(store, "mark"), "w").close()

    def refused(_cfg, _op):
        raise CctError("the primary is away")

    monkeypatch.setattr(dbmappings, "send", refused)
    with pytest.raises(CctError, match="the primary is away"):
        _register(base)
    assert os.path.isfile(os.path.join(store, "mark"))  # back under the retired name
    monkeypatch.undo()
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    assert _register(base) == 0
    (aside,) = mapping.archived_names(base)
    assert not os.path.exists(store)
    assert os.path.isfile(os.path.join(opencodeid._xdg_dir(base, aside), "mark"))


def test_on_the_primary_a_failed_first_registration_moves_no_store(base, monkeypatch):
    """No retired identity, so nothing went aside and nothing is moved back when the send fails."""
    from cct import opencodeid

    moves = []
    monkeypatch.setattr(opencodeid, "move_store", lambda *a: moves.append(a) or True)

    def refused(_cfg, _op):
        raise CctError("the primary is away")

    monkeypatch.setattr(dbmappings, "send", refused)
    with pytest.raises(CctError, match="the primary is away"):
        _register(base)
    assert (moves, mapping.load(base, NAME)) == ([], None)


def test_both_halves_reach_the_files_and_the_journal(base):
    assert _register(base) == 0
    _retire(base)
    assert _register(base, fleet="f2") == 0
    off = Config.from_env({**base.env, "CCT_DB": "off"})
    assert mapping.load(off, NAME)["fleet"] == "f2"
    assert mapping.archived_names(off) == mapping.archived_names(base)
    assert ids.find_by_name(off, NAME)["cct_uuid"] == dbmappings.load(base, NAME)["cct_uuid"]


# ── X37: who may change the labels ──────────────────────────────────────────
@pytest.mark.parametrize(
    ("caller", "origin", "ok"),
    [
        ("", NAME, False),  # a claimed name, nothing measured
        (NAME, "", True),
        ("boss", "", True),
        ("boss", NAME, True),
        ("member", NAME, False),  # measured in a pane: the claim does not count
        ("boss-b", "", False),  # another fleet's manager
        ("x-master", "", False),  # a manager by name only
        ("", "boss", False),  # a claimed manager
        ("nobody", "", False),
        ("", "", False),
    ],
)
def test_the_labels_are_the_agents_its_managers_and_the_humans(
    cfg, monkeypatch, caller, origin, ok
):
    assert _register(cfg) == 0
    _agent(cfg, "boss", "f1", "manager")
    _agent(cfg, "boss-b", "f2", "manager")
    _agent(cfg, "member", "f1", "dev")
    _agent(cfg, "x-master", "f1")
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "inside a cct session")
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *_a: caller)
    cfg.env["CCT_SEND_ORIGIN"] = origin
    world = World(cfg)
    if ok:
        assert tags.tag(cfg, world, NAME, ["+mine"]) == 0
        assert roles.change(cfg, world, NAME, "dev", tell=False, out=None) == 0
        assert mapping.load(cfg, NAME)["role"] == "dev"
        return
    before = mapping.load(cfg, NAME)
    for dry in (True, False):  # the dry run gives the real answer
        with pytest.raises(CctError, match="only the human, a manager of its fleet"):
            tags.tag(cfg, world, NAME, ["+mine"], dry_run=dry)
    with pytest.raises(CctError, match="cct role: 'desk-oncall' is a registered pane-less"):
        roles.change(cfg, world, NAME, "dev", out=None)
    assert mapping.load(cfg, NAME) == before
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")) as fh:
        rows = [json.loads(line) for line in fh][-2:]
    want = [("tag-headless", "refused"), ("role-headless", "refused")]
    assert [(r["verb"], r["verdict"]) for r in rows] == want


def test_a_label_change_on_a_paneless_identity_without_a_fleet_needs_the_human(cfg, monkeypatch):
    assert _register(cfg, fleet="") == 0
    _agent(cfg, "boss", "", "manager")
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "inside a cct session")
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *_a: "boss")
    with pytest.raises(CctError, match="only the human"):
        tags.tag(cfg, World(cfg), NAME, ["+mine"])
    _agent(cfg, "peer", "")
    assert tags.tag(cfg, World(cfg), "peer", ["+mine"]) == 0  # ordinary agents: as before
