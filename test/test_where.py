"""WHERE: one resolution rule for a bare name — live here > live peer > dormant here >
dormant peer > archived here — used by spawn/attach, send, peek, kill and restart (cct-20/21)."""

import sys

import pytest

from cct import cli, cluster, errors, remotels, where
from cct.config import Config


class _World:
    def __init__(self, live=(), mapped=()):
        self.live, self.mapped = set(live), set(mapped)

    def has_live(self, name):
        return name in self.live

    def mapping(self, name):
        return {"name": name} if name in self.mapped else None


def _peer(host, live):
    return {"name": "n", "host": host, "live": live}


@pytest.fixture(autouse=True)
def _never_the_network(monkeypatch):
    """No test here may reach a real host: a stray ssh answers from whichever peer the machine
    running the suite can see, so the same test passed on host-b and failed on user. A test that
    needs a hop stubs `remote.run` itself, after this runs."""
    from cct import remote

    def boom(*a, **k):
        pytest.fail("test_where reached the network: stub remote.run/run_io")

    monkeypatch.setattr(remote, "run", boom)
    monkeypatch.setattr(remote, "run_io", boom)


@pytest.fixture
def peers(monkeypatch):
    """Control the replica evidence; record any pull and slice lookup. Every peer is registered."""
    from cct import remote

    monkeypatch.setattr(remote, "alias_for", lambda cfg, label: label)
    rows, log = [], []
    monkeypatch.setattr(remotels, "peer_claims", lambda cfg, name, **kw: [*rows])
    # fixture rows ARE the evidence: the peer's tmux answers "unknown", never a real ssh
    monkeypatch.setattr(remotels, "_host_live", lambda cfg, host, name: None)
    monkeypatch.setattr(where.mapping, "load_archived", lambda cfg, name: None)
    monkeypatch.setattr(cluster, "route", lambda cfg, name: log.append("slices"))
    return rows, log


def _loc(iso, world):
    return where.locate(iso.cfg, world, "n")


def test_wh_01_live_here_wins_and_never_touches_the_replica(iso, peers):
    rows, log = peers
    rows.append(_peer("host-b", True))
    assert _loc(iso, _World(live={"n"})).kind == "here"
    assert log == [], "live here needs no pull and no peer evidence"


def test_wh_02_live_peer_beats_a_stale_local_dormant_mapping(iso, peers):
    rows, log = peers
    rows += [_peer("host-b", True), _peer("mac", False)]
    w = _loc(iso, _World(mapped={"n"}))
    assert (w.kind, w.host, w.why) == ("peer", "host-b", "live on host-b")


def test_wh_03_dormant_here_beats_dormant_peer(iso, peers):
    rows, _ = peers
    rows.append(_peer("host-b", False))
    assert _loc(iso, _World(mapped={"n"})).kind == "here"


def test_wh_04_dormant_peer_beats_archived_here(iso, peers, monkeypatch):
    rows, _ = peers
    rows.append(_peer("host-b", False))
    monkeypatch.setattr(where.mapping, "load_archived", lambda cfg, name: {"archive": {}})
    w = _loc(iso, _World())
    assert (w.kind, w.host, w.why) == ("peer", "host-b", "mapped on host-b")


def test_wh_05_archived_here_and_nowhere_else_stays_local_to_refuse(iso, peers, monkeypatch):
    _, log = peers
    monkeypatch.setattr(where.mapping, "load_archived", lambda cfg, name: {"archive": {}})
    assert _loc(iso, _World()).kind == "here"  # the caller's refuse_archived speaks
    assert log == ["slices"], "DB-off hosts fall back to the cluster slices"


def test_wh_06_archived_here_replica_blind_but_slice_has_it_goes_there(iso, peers, monkeypatch):
    monkeypatch.setattr(where.mapping, "load_archived", lambda cfg, name: {"archive": {}})
    monkeypatch.setattr(cluster, "route", lambda cfg, name: "host-b")
    w = _loc(iso, _World())
    assert (w.kind, w.host) == ("peer", "host-b")
    assert "archived here" in w.why


def test_wh_07_unknown_everywhere_is_local_so_a_fresh_spawn_proceeds(iso, peers):
    _, log = peers
    assert _loc(iso, _World()).kind == "here"
    assert "slices" not in log


def test_wh_08_two_live_peers_refuse_and_list_host_name_choices(iso, peers):
    rows, _ = peers
    rows += [_peer("host-b", True), _peer("mac", True)]
    with pytest.raises(errors.CctError) as e:
        _loc(iso, _World(mapped={"n"}))  # even with a local dormant record: never guess
    assert "live on 2 hosts" in str(e.value)
    assert "host-b:n" in str(e.value) and "mac:n" in str(e.value)


def test_wh_09_two_dormant_peers_refuse_too(iso, peers):
    rows, _ = peers
    rows += [_peer("host-b", False), _peer("mac", False)]
    with pytest.raises(errors.CctError) as e:
        _loc(iso, _World())
    assert "mapped on 2 hosts" in str(e.value)


def test_wh_10_cluster_off_is_pure_local(iso, peers):
    rows, log = peers
    rows.append(_peer("host-b", True))
    cfg = Config.from_env({**iso.env, "CCT_CLUSTER": "off"})
    assert where.locate(cfg, _World(), "n").kind == "here"
    assert log == []


# ── the five verbs ──────────────────────────────────────────────────────────


@pytest.fixture
def on_peer(monkeypatch):
    monkeypatch.setattr(
        where, "locate", lambda cfg, world, name: where.Where("peer", "host-b", "live on host-b")
    )


def test_wh_11_spawn_attaches_remote_or_prints_the_address_headless(iso, on_peer, monkeypatch):
    from cct import remote

    rec = []
    monkeypatch.setattr(remote, "attach", lambda cfg, host, name: rec.append((host, name)) or 0)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "resolve", lambda *a: pytest.fail("resolve must not run"))
    assert cli.cmd_spawn(iso.cfg, ["infra-master"]) == 0
    assert rec == [("host-b", "infra-master")]
    rec.clear()
    assert cli.cmd_spawn(iso.cfg, ["infra-master", "--detach"]) == 0
    assert rec == [], "--detach prints the address and does not exec"


def test_wh_12_spawn_with_shaping_flags_is_never_routed(iso, monkeypatch):
    from cct.resolve import Resolution

    monkeypatch.setattr(where, "locate", lambda *a: pytest.fail("locate must not run"))
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="x", mode="attach", notes=[])
    )
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.cmd_spawn(iso.cfg, ["x", "--engine", "codex"]) == 0


def test_wh_13_send_peek_kill_restart_follow_the_same_rule(iso, on_peer, monkeypatch):
    from cct import remote

    calls = []
    monkeypatch.setattr(
        remote, "simple", lambda cfg, host, args, **k: calls.append((host, args)) or 0
    )
    assert cli.cmd_peek(iso.cfg, ["infra-master", "5"]) == 0
    assert cli.cmd_kill(iso.cfg, ["infra-master"]) == 0
    assert cli.cmd_restart(iso.cfg, ["infra-master"]) == 0
    assert cli.cmd_restart(iso.cfg, ["infra-master", "--pty"]) == 0
    assert cli.cmd_restart(iso.cfg, ["infra-master", "--no-pty"]) == 0
    assert calls == [
        ("host-b", ["peek", "--", "infra-master", "5"]),
        ("host-b", ["kill", "--", "infra-master"]),
        ("host-b", ["restart", "infra-master"]),
        ("host-b", ["restart", "infra-master", "--pty"]),
        ("host-b", ["restart", "infra-master", "--no-pty"]),
    ]
    assert cli._cluster_route_send_target(iso.cfg, _World(), "infra-master") == (
        "host-b:infra-master",
        True,
    )


def test_wh_14_a_local_name_stays_local_for_every_verb(iso, monkeypatch):
    monkeypatch.setattr(where, "locate", lambda *a: where.Where("here"))
    assert where.reroute(iso.cfg, _World(), "n") is None
    assert cli._on_peer(iso.cfg, "n", "kill", "{}") is None


# ── moved_to ────────────────────────────────────────────────────────────────


def test_wh_15_archive_records_moved_to_and_the_refusal_names_the_host(iso, capsys):
    from cct import mapping

    moved = iso.name("movedone")
    iso.write_mapping(moved, uuid="u-1", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, ["--moved-to", "host-b", moved]) == 0
    audit = mapping.load_archived(iso.cfg, moved)["archive"]
    assert audit["moved_to"] == "host-b"
    with pytest.raises(errors.CctError) as e:
        mapping.refuse_archived(iso.cfg, moved)
    assert "moved to host-b" in str(e.value) and f"cct host-b:{moved}" in str(e.value)

    plain = iso.name("plain")
    iso.write_mapping(plain, uuid="u-2", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, [plain]) == 0
    assert "moved_to" not in mapping.load_archived(iso.cfg, plain)["archive"]
    with pytest.raises(errors.CctError) as e:
        mapping.refuse_archived(iso.cfg, plain)
    assert "is archived" in str(e.value) and "moved to" not in str(e.value)


@pytest.fixture
def live_stdout(monkeypatch):
    """`archive.run(out=sys.stdout)` binds the stdout of IMPORT time, which pytest has closed by
    the time a test that is not first on its worker archives: hand it one that writes to the live
    stdout of the moment."""
    from cct import archive

    class _Live:
        def write(self, text):
            return sys.stdout.write(text)

    monkeypatch.setitem(archive.run.__kwdefaults__, "out", _Live())


def test_wh_30_a_move_back_supersedes_the_moved_tombstone_and_keeps_it_aside(iso, live_stdout):
    """Bench M25 (1a8f09c6): a->b->a was refused on a ("moved to b ... cct unarchive"), and
    `cct unarchive` was refused too (b holds the live copy). The incoming move hands the target
    spawn `--id <uuid>`; a tombstone of THAT conversation no longer blocks the name, and the old
    archive is kept aside under `<name>-moved-<UTC>`, so a second move away is not blocked by it.
    """
    from cct import mapping

    name = iso.name("roundtrip")
    iso.write_mapping(name, uuid="aaaa-1", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, ["--moved-to", "b", name]) == 0  # a -> b
    # the hint no longer points at a command that is refused in this state
    with pytest.raises(errors.CctError) as e:
        mapping.refuse_archived(iso.cfg, name)
    assert f"cct b:{name}" in str(e.value) and "unarchive" not in str(e.value)
    assert f"cct move {name} <this host>" in str(e.value)
    # not for another conversation, a plain archive, or a fresh spawn without the identity
    with pytest.raises(errors.CctError, match="was moved to b"):
        mapping.refuse_archived(iso.cfg, name, ident="bbbb-2")
    # b -> a: the same conversation supersedes the tombstone (uuid case/space-insensitive)
    mapping.refuse_archived(iso.cfg, name, ident=" AAAA-1 ")
    assert mapping.load_archived(iso.cfg, name) is None  # the name is free again
    aside = [n for n in mapping.archived_names(iso.cfg) if n.startswith(f"{name}-moved-")]
    assert len(aside) == 1
    kept = mapping.load_archived(iso.cfg, aside[0])
    assert kept["uuid"] == "aaaa-1" and kept["archive"]["moved_to"] == "b"
    # the agent lives here again and can be moved away a second time (a -> b -> a -> b)
    iso.write_mapping(name, uuid="aaaa-1", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, ["--moved-to", "b", name]) == 0
    assert mapping.load_archived(iso.cfg, name)["archive"]["moved_to"] == "b"
    assert len([n for n in mapping.archived_names(iso.cfg) if n.startswith(f"{name}-moved-")]) == 1

    plain = iso.name("plainarch")
    iso.write_mapping(plain, uuid="cccc-3", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, [plain]) == 0  # archived, but not by a move
    with pytest.raises(errors.CctError, match="is archived — use"):
        mapping.refuse_archived(iso.cfg, plain, ident="cccc-3")


def test_wh_32_a_spawn_failing_after_the_supersede_loses_nothing(iso, live_stdout):
    """`refuse_archived` renames the tombstone aside BEFORE the spawn; the spawn then fails.

    The guard runs up to three times during resolve, so the later calls must see a settled
    state, and a failed spawn must leave: the old tombstone kept under `<name>-moved-*` (its
    `moved_to` host and uuid intact, so the agent is still addressable as `cct b:<name>` and the
    audit trail is whole), and no local mapping claiming the name. State, not a rollback: the
    tombstone is not put back, because on a failure the mover restores its own source.
    """
    from cct import mapping

    name = iso.name("failspawn")
    iso.write_mapping(name, uuid="dddd-4", cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, ["--moved-to", "b", name]) == 0
    for _ in range(3):  # the three guard calls of one resolve; only the first has work to do
        mapping.refuse_archived(iso.cfg, name, ident="dddd-4")
    # ... the spawn fails here: nothing was written under the bare name
    assert mapping.load(iso.cfg, name) is None
    aside = [n for n in mapping.archived_names(iso.cfg) if n.startswith(f"{name}-moved-")]
    assert len(aside) == 1
    kept = mapping.load_archived(iso.cfg, aside[0])
    assert kept["archive"]["moved_to"] == "b" and kept["uuid"] == "dddd-4"
    assert kept["archive"]["state"] == "archived"  # still a tombstone, just under its own name


def test_wh_33_would_accept_asks_the_spawn_guards_and_changes_nothing(iso, capsys, live_stdout):
    """`cct <name> --id U ... --would-accept` is the `cct move` preflight: the same guards a
    spawn runs, an answer, and no spawn, no rename, no mapping."""
    from cct import mapping

    name = iso.name("askfirst")
    moved_id = "11111111-2222-4333-8444-555555555555"
    other_id = "66666666-7777-4888-9999-000000000000"
    iso.write_mapping(name, uuid=moved_id, cwd=iso.env["HOME"])
    assert cli.cmd_archive(iso.cfg, ["--moved-to", "b", name]) == 0
    spawn = [name, "--cwd", iso.env["HOME"], "--engine", "claude", "--detach", "--would-accept"]
    # the conversation that moved away may come back: accepted, and the tombstone is NOT touched
    assert cli.cmd_spawn(iso.cfg, [*spawn, "--id", moved_id]) == 0
    assert "would be accepted here" in capsys.readouterr().err
    assert mapping.load_archived(iso.cfg, name)["archive"]["moved_to"] == "b"
    assert not [n for n in mapping.archived_names(iso.cfg) if n.startswith(f"{name}-moved-")]
    assert mapping.load(iso.cfg, name) is None
    # another conversation under that name is refused with the target's own message
    with pytest.raises(errors.CctError, match="moved to b"):
        cli.cmd_spawn(iso.cfg, [*spawn, "--id", other_id])


def test_wh_34_would_accept_refuses_a_live_name_without_touching_it(iso, monkeypatch):
    """A NEW target that already RUNS the name: the move would claim it. The preflight refuses
    (rc 2) and nothing is attached, spawned or typed into the live session."""
    from cct import lifecycle, resolve

    name = iso.name("livehere")
    touched = []
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: resolve.Resolution(name=name, mode="attach")
    )
    monkeypatch.setattr(lifecycle, "create_session", lambda *a, **k: touched.append("spawn"))
    monkeypatch.setattr(cli.World, "__init__", lambda self, cfg: touched.append("world") or None)
    argv = [name, "--id", "11111111-2222-4333-8444-555555555555", "--detach", "--would-accept"]
    with pytest.raises(errors.CctError, match="already live on this host") as e:
        cli.cmd_spawn(iso.cfg, argv)
    assert e.value.exit_code == errors.EXIT_BLOCKED
    assert touched == ["world"]  # resolved, nothing else: no spawn, no attach


def test_wh_35_an_unknown_flag_is_refused_at_parse_before_any_spawn_path(iso, monkeypatch):
    """What an OLD target does with `--would-accept` (prod 1a8f09c has no such flag):
    `_dispatch` parses the spawn flags first (`parse_spawn_args`, via the typo guard) and an
    unknown `-flag` raises usage (rc 1) before resolve, attach or spawn. `cct move` reads rc 1
    as "this target cannot be asked" and goes on as before."""
    from cct import commands, lifecycle

    # `main` runs in this process: with the machine's own profile it would load the plugins named
    # there, and their verbs would stay in the registry for every later test of this worker
    for key, value in iso.env.items():
        monkeypatch.setenv(key, value)
    verbs = commands.COMMANDS
    hits: list = []
    boom = lambda *a, **k: hits.append((a, k))  # noqa: E731 - one line so it is covered without being called

    monkeypatch.setattr(cli, "resolve", boom)
    monkeypatch.setattr(cli, "cmd_spawn", boom)
    monkeypatch.setattr(lifecycle, "create_session", boom)
    rc = cli.main([iso.name("oldtarget"), "--id", "11111111-2222-4333-8444-555555555555",
                   "--detach", "--would-not-exist-flag"])  # fmt: skip
    assert rc == errors.EXIT_USAGE
    assert hits == []  # no spawn path was entered
    assert commands.COMMANDS is verbs


def test_wh_31_db_mode_a_move_back_supersedes_the_moved_tombstone(iso):
    from test_dbmappings import _primary, _spawn

    from cct import db, mapping

    cfg = _primary(iso)
    db.init(cfg)
    name = iso.name("dbback")
    _spawn(cfg, name, uuid="eng-back")
    mapping.archive_mapping(cfg, name, moved_to="b", check=lambda m: None)
    with pytest.raises(errors.CctError, match="was moved to b"):
        mapping.refuse_archived(cfg, name)
    mapping.refuse_archived(cfg, name, ident="eng-back")  # no raise: restores the tombstone
    assert mapping.load(cfg, name)["uuid"] == "eng-back"
    assert mapping.load(cfg, name)["archive_history"][0]["moved_to"] == "b"  # audit kept


def test_wh_36_db_mode_round_trip_goes_through_the_claim_path(iso):
    """Bench M25b (ebebd6f7): B->A still failed 3/3 ("still claimed after 4 retries"). In DB mode
    the archived tombstone RESERVES `(host, name)` and `(host, engine_uuid)`, so the incoming
    spawn of the very conversation that moved away was refused by the claim guard even after
    `refuse_archived` let it through. a -> b -> a -> b through the REAL upsert: the returning
    conversation restores its tombstone (nothing deleted: the audit goes to archive_history),
    and a spawn of ANOTHER conversation is still refused."""
    from test_dbmappings import _primary, _spawn

    from cct import db, dbmappings, mapping

    cfg = _primary(iso)
    db.init(cfg)
    name = iso.name("claimpath")
    _spawn(cfg, name, uuid="eng-claim")
    for rnd in range(2):
        mapping.archive_mapping(cfg, name, moved_to="b", check=lambda m: None)  # a -> b
        assert mapping.load(cfg, name) is None
        # the repro of M25b: a plain spawn is refused by the claim guard, the tombstone reserves
        with pytest.raises(dbmappings.MappingRefusedError, match="is claimed by"):
            _spawn(cfg, name, uuid="eng-claim")
        with pytest.raises(
            errors.CctError, match="was moved to b"
        ):  # another conversation: still refused
            mapping.refuse_archived(cfg, name, ident="someone-else")
        assert mapping.load_archived(cfg, name)["archive"]["moved_to"] == "b"
        # b -> a: what `cct NAME --id <uuid>` does on the origin host
        mapping.refuse_archived(cfg, name, ident="eng-claim")
        _spawn(cfg, name, uuid="eng-claim")
        live = mapping.load(cfg, name)
        assert live["uuid"] == "eng-claim"
        kept = [h for h in live["archive_history"] if h.get("moved_to") == "b"]
        assert len(kept) == rnd + 1  # every old archive is kept


def test_wh_16_moved_to_is_refused_where_it_means_nothing(iso):
    with pytest.raises(errors.CctError, match="--moved-to goes with explicit names"):
        cli.cmd_archive(iso.cfg, ["--moved-to", "host-b", "--broken"])
    with pytest.raises(errors.CctError, match="--moved-to goes with explicit names"):
        cli.cmd_unarchive(iso.cfg, ["--moved-to", "host-b", "x"])
    with pytest.raises(errors.CctError, match="invalid --moved-to host 'bad host!'"):
        cli.cmd_archive(iso.cfg, ["--moved-to", "bad host!", "x"])


# ── replica evidence + freshness ────────────────────────────────────────────


def test_wh_17_peer_claims_flags_live_by_recent_status(iso, monkeypatch):
    rows = [
        {"name": "n", "host": "a", "state": "idle", "mtime": 4900.0},
        {"name": "n", "host": "b", "state": "done", "mtime": 4900.0},
        {"name": "n", "host": "c", "state": "working", "mtime": 1.0},
        {"name": "n", "host": "d", "state": "", "mtime": 0.0},
        {"name": "other", "host": "a", "state": "idle", "mtime": 4900.0},
    ]
    monkeypatch.setattr(
        remotels,
        "remote_agents",
        lambda cfg, name="", all_hosts=False: [r for r in rows if r["name"] == name],
    )
    got = {p["host"]: p["live"] for p in remotels.peer_claims(iso.cfg, "n", now=5000.0)}
    assert got == {"a": True, "b": False, "c": False, "d": False}
    assert remotels.peer_claims(iso.cfg, "n")  # default clock path


def _stale_primary(monkeypatch, *, stale=True):
    monkeypatch.setattr(remotels.db, "enabled", lambda c, s=None: True)
    monkeypatch.setattr(remotels.db, "is_primary", lambda c: False)
    monkeypatch.setattr(remotels.db, "replica_age", lambda c: 999.0 if stale else 5.0)


def test_wh_18_stale_replica_asks_the_primary_about_one_name_never_pulls(iso, monkeypatch):
    """cct-23: the resolve path costs one cheap ssh, not a ~250 MB snapshot pull."""
    _stale_primary(monkeypatch)
    asked = []
    monkeypatch.setattr(remotels.db, "pull", lambda *a, **k: pytest.fail("resolve must never pull"))
    answer = [
        {"name": "n", "host": "host-b", "state": "idle", "mtime": 4990.0},
        {"name": "n", "host": iso.cfg.host_label, "state": "idle", "mtime": 4990.0},
    ]
    monkeypatch.setattr(remotels, "_ask_primary", lambda cfg, name: asked.append(name) or answer)
    got = remotels.peer_claims(iso.cfg, "n", now=5000.0)
    assert asked == ["n"] and [(p["host"], p["live"]) for p in got] == [
        ("host-b", True),
        (iso.cfg.host_label, True),
    ]
    # primary silent -> the (stale) replica we hold still answers
    monkeypatch.setattr(remotels, "_ask_primary", lambda cfg, name: None)
    monkeypatch.setattr(
        remotels, "remote_agents", lambda cfg, name="", all_hosts=False: [answer[0]]
    )
    assert [p["host"] for p in remotels.peer_claims(iso.cfg, "n", now=5000.0)] == ["host-b"]
    # a fresh replica answers locally: no ssh at all
    _stale_primary(monkeypatch, stale=False)
    monkeypatch.setattr(remotels, "_ask_primary", lambda *a: pytest.fail("fresh = no ssh"))
    assert remotels.peer_claims(iso.cfg, "n", now=5000.0)


def test_wh_18b_ask_primary_parses_and_degrades_to_none(iso, monkeypatch):
    import json
    import subprocess

    from cct import remote

    def cp(rc, out):
        return subprocess.CompletedProcess([], rc, stdout=out, stderr="")

    seen = []
    mine = iso.cfg.host_label

    def run(cfg, host, args, **k):
        seen.append((host, args, k["deadline"]))
        return replies.pop(0)

    monkeypatch.setattr(remote, "run", run)
    peer = {"name": "n", "host": "zz-peer", "state": "idle", "mtime": 1.0}
    replies = [
        cp(0, json.dumps([peer, {**peer, "host": mine}])),
        cp(2, ""),
        cp(0, "not json"),
        cp(0, '{"a": 1}'),
        cp(0, "[1]"),
        errors.CctError("ssh down", 3),
    ]
    assert remotels._ask_primary(iso.cfg, "n") == [peer]  # own host filtered out
    assert seen[0][1] == ["db", "where", "n", "--json"] and seen[0][2] <= 3.0
    for _ in range(4):
        assert remotels._ask_primary(iso.cfg, "n") is None

    def boom(cfg, host, args, **k):
        raise errors.CctError("ssh down", 3)

    monkeypatch.setattr(remote, "run", boom)
    assert remotels._ask_primary(iso.cfg, "n") is None


def test_wh_18c_db_where_answers_one_name_for_every_host(iso, capsys):
    from test_remotels import _cfg, _remote_mapping, _status

    from cct import dbcli

    cfg = _cfg(iso)
    from cct import db

    db.init(cfg)
    _remote_mapping(cfg, "wanted-one", "c1", "host-b")
    _remote_mapping(cfg, "mine-one", "c2", "me")
    _remote_mapping(cfg, "other-one", "c3", "host-b")
    _status(cfg, "wanted-one", "host-b", state="idle")
    assert dbcli.cmd_db(cfg, ["where", "wanted-one", "--json"]) == 0
    import json

    rows = json.loads(capsys.readouterr().out)
    assert [(r["host"], r["state"]) for r in rows] == [("host-b", "idle")]
    assert dbcli.cmd_db(cfg, ["where", "mine-one", "--json"]) == 0
    mine = json.loads(capsys.readouterr().out)
    assert [r["host"] for r in mine] == ["me"], "the primary's OWN rows are answered too"
    for bad in (["where"], ["where", "a", "b", "--json"], ["where", "a"]):
        with pytest.raises(errors.CctError, match="usage: cct db where <name>"):
            dbcli.cmd_db(cfg, bad)


def test_wh_19_kick_pull_is_detached_and_throttled(iso, monkeypatch):
    from cct import lifecycle

    started = []
    monkeypatch.setattr(remotels, "_stale", lambda cfg: True)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: started.append(argv[-2:]))
    assert remotels.kick_pull(iso.cfg) is True
    assert started == [["db", "pull"]]
    assert remotels.kick_pull(iso.cfg) is False, "a burst of TABs starts ONE pull"
    monkeypatch.setattr(remotels, "_stale", lambda cfg: False)
    assert remotels.kick_pull(iso.cfg) is False
    import os

    os.unlink(os.path.join(iso.cfg.cct_dir, "db-pull-kick"))
    monkeypatch.setattr(remotels, "_stale", lambda cfg: True)

    def nope(argv, env):
        raise OSError("no fork")

    monkeypatch.setattr(lifecycle, "_spawn_detached", nope)
    assert remotels.kick_pull(iso.cfg) is False


def test_wh_20_ls_and_completion_kick_a_background_pull_never_an_inline_one(iso, monkeypatch):
    import io

    from cct import fleet

    kicked = []
    monkeypatch.setattr(remotels, "kick_pull", lambda cfg: kicked.append(1))
    fleet.ls_names(iso.cfg, remote=True, out=io.StringIO())
    assert kicked == [1]


def test_wh_21_db_mode_archive_records_moved_to(iso):
    """The DB-backed archive carries moved_to into the replicated audit too."""
    from test_dbmappings import _primary, _spawn

    from cct import db, mapping

    cfg = _primary(iso)
    db.init(cfg)
    moved, plain = iso.name("dbmoved"), iso.name("dbplain")
    _spawn(cfg, moved, uuid="eng-m")
    _spawn(cfg, plain, uuid="eng-p")
    mapping.archive_mapping(cfg, moved, moved_to="host-b", check=lambda m: None)
    mapping.archive_mapping(cfg, plain, check=lambda m: None)
    assert mapping.load_archived(cfg, moved)["archive"]["moved_to"] == "host-b"
    assert "moved_to" not in mapping.load_archived(cfg, plain)["archive"]
    with pytest.raises(errors.CctError, match="moved to host-b"):
        mapping.refuse_archived(cfg, moved)


def test_wh_22_a_killed_pull_leaves_no_snapshot_behind_for_long(tmp_path):
    import os
    import time

    from cct import db

    d = str(tmp_path)
    old, fresh, other = ".pull.1.sqlite", ".pull.2.sqlite", "replica.sqlite"
    for f in (old, fresh, other):
        (tmp_path / f).write_bytes(b"x")
    past = time.time() - 3600
    os.utime(tmp_path / old, (past, past))
    os.utime(tmp_path / other, (past, past))
    assert db._sweep_pull_tmp(d) == 1
    assert sorted(os.listdir(d)) == [fresh, other], "only a STALE .pull.* goes"
    assert db._sweep_pull_tmp(str(tmp_path / "missing")) == 0
    (tmp_path / ".pull.3.sqlite").mkdir()  # an undeletable entry never raises
    p = tmp_path / ".pull.3.sqlite"
    os.utime(p, (past, past))
    assert db._sweep_pull_tmp(d) == 0
    # a killed primary snapshot and a killed atomic meta write are leftovers too (error review L4)
    snap, meta = ".snap.9.sqlite", "primary.meta.json.999999999.134117947818112.tmp"
    for f in (snap, meta):
        (tmp_path / f).write_bytes(b"x")
        os.utime(tmp_path / f, (past, past))
    assert db._sweep_pull_tmp(d) == 2
    assert not (tmp_path / snap).exists() and not (tmp_path / meta).exists()


# ── cct-33: O2 routed marker, O5 paste, O6 liveness truth, O11 peek --json + MCP timeout ──────


def _routed_cfg(iso):
    return Config.from_env({**iso.env, "CCT_ROUTED": "1"})


def test_wh_23_a_hop_that_arrives_routed_is_never_routed_again(iso, peers, monkeypatch):
    """O2: `send B:foo` lands on B as a bare `foo`; B must not bounce it to where foo is live."""
    rows, log = peers
    rows.append(_peer("host-b", True))
    cfg = _routed_cfg(iso)
    assert where.already_routed(cfg) and not where.already_routed(iso.cfg)
    assert where.locate(cfg, _World(mapped={"n"}), "n").kind == "here"
    assert where.reroute(cfg, _World(), "n") is None
    # the slice fallback in the send path and the U1 spawn hook honour it too
    monkeypatch.setattr(cluster, "route", lambda *a: pytest.fail("a routed hop never fans out"))
    assert cli._cluster_route_send_target(cfg, _World(), "nobody-n") == ("nobody-n", False)
    assert cli._is_hop(cfg) and not cli._is_hop(iso.cfg)
    # a spawned agent must not inherit the marker, or its own routing would die silently
    assert "CCT_ROUTED" not in cfg.child_env() and cfg.env["CCT_ROUTED"] == "1"


def test_wh_24_every_routing_hop_carries_the_marker(iso, on_peer, monkeypatch):
    from cct import remote

    seen = []
    monkeypatch.setattr(
        remote, "simple", lambda cfg, host, args, **k: seen.append(k.get("env")) or 0
    )
    cli.cmd_peek(iso.cfg, ["infra-master"])
    cli.cmd_kill(iso.cfg, ["infra-master"])
    cli.cmd_peek(iso.cfg, ["zz-peer:infra-master"])
    cli.cmd_kill(iso.cfg, ["zz-peer:infra-master"])
    assert seen == [remote.ROUTED_ENV] * 4


def test_wh_25_peek_json_survives_both_hops(iso, on_peer, monkeypatch):
    """O11: the MCP peek tool needs --json from a peer agent too."""
    from cct import remote

    calls = []
    monkeypatch.setattr(remote, "simple", lambda cfg, host, args, **k: calls.append(args) or 0)
    cli.cmd_peek(iso.cfg, ["infra-master", "5", "--json"])
    cli.cmd_peek(iso.cfg, ["zz-peer:infra-master", "--json"])
    cli.cmd_peek(iso.cfg, ["zz-peer:infra-master"])
    assert calls == [
        ["peek", "--", "infra-master", "5", "--json"],
        ["peek", "--", "infra-master", "--json"],
        ["peek", "--", "infra-master"],
    ]


def test_wh_26_paste_pushes_the_file_for_every_remote_spelling(iso, tmp_path, monkeypatch):
    """O5: only a literal host:name pushed the file; an alias or a rerouted bare name did not."""
    from cct import paste

    src = tmp_path / "s.png"
    src.write_bytes(b"x")
    pushed, sent = [], []
    monkeypatch.setattr(paste, "_push", lambda cfg, host, path, run: pushed.append(host) or "/r/p")
    monkeypatch.setattr(
        paste.remote, "parse_at_target", lambda cfg, t: ("mac", "dev") if "@" in t else None
    )
    monkeypatch.setattr(where, "reroute", lambda cfg, world, name: "host-b:" + name)

    def go(target):
        pushed.clear()
        sent.clear()
        rc = paste.cmd_paste(
            iso.cfg, ["--file", str(src), target], send=lambda a: sent.append(a) or 0
        )
        return rc, list(pushed), list(sent[0])

    assert go("zz:dev")[1:] == (["zz"], ["zz:dev", "[image] /r/p"])
    assert go("dev@mac")[1:] == (["mac"], ["mac:dev", "[image] /r/p"])  # alias, canonicalised
    assert go("bare")[1:] == (["host-b"], ["host-b:bare", "[image] /r/p"])  # rerouted bare name
    monkeypatch.setattr(where, "reroute", lambda cfg, world, name: None)
    rc, hosts, msg = go("local")
    assert (rc, hosts, msg[0]) == (0, [], "local") and msg[1].startswith("[image] /")


def test_wh_27_peer_liveness_is_asked_of_the_peers_tmux(iso, peers, monkeypatch):
    """O6: a 2 h idle peer is live, a crashed 'live' one is not, a silent host keeps the guess."""
    rows, _ = peers
    truth = {}
    monkeypatch.setattr(remotels, "_host_live", lambda cfg, host, name: truth.get(host))
    # stale LOCAL record + peer the status window calls dormant, but whose tmux is alive
    rows.append(_peer("host-b", False))
    truth["host-b"] = True
    w = _loc(iso, _World(mapped={"n"}))
    assert (w.kind, w.host) == ("peer", "host-b"), "no forked resume of the stale local mapping"
    # the window says live, the peer's tmux says the session is gone: local record wins
    rows[:] = [_peer("host-b", True)]
    truth["host-b"] = False
    assert _loc(iso, _World(mapped={"n"})).kind == "here"
    # peer unreachable: the status-window guess stands
    rows[:] = [_peer("host-b", True)]
    truth.clear()
    assert _loc(iso, _World(mapped={"n"})).host == "host-b"
    # two peers: tmux truth breaks the tie instead of refusing
    rows[:] = [_peer("host-b", True), _peer("mac", True)]
    truth.update({"host-b": False, "mac": True})
    assert _loc(iso, _World()).host == "mac"


def test_wh_28_host_live_parses_the_peers_answer(iso, monkeypatch):
    import subprocess

    from cct import remote

    replies = [
        subprocess.CompletedProcess([], 0, stdout='["a", "n"]', stderr=""),
        subprocess.CompletedProcess([], 0, stdout='["a"]', stderr=""),
        subprocess.CompletedProcess([], 2, stdout="", stderr="unknown flag"),
        subprocess.CompletedProcess([], 0, stdout="junk", stderr=""),
        subprocess.CompletedProcess([], 0, stdout='{"a": 1}', stderr=""),
    ]
    sent = []
    monkeypatch.setattr(
        remote, "run", lambda cfg, host, args, **k: sent.append(args) or replies.pop(0)
    )
    assert remotels._host_live(iso.cfg, "h", "n") is True
    assert sent[0] == ["ls", "--names", "--live", "--json"]
    assert remotels._host_live(iso.cfg, "h", "n") is False
    for _ in range(3):
        assert remotels._host_live(iso.cfg, "h", "n") is None  # old peer / junk / wrong shape

    def down(cfg, host, args, **k):
        raise errors.CctError("ssh down", 3)

    monkeypatch.setattr(remote, "run", down)
    assert remotels._host_live(iso.cfg, "h", "n") is None


def test_wh_29_ls_names_live_lists_only_live_sessions_and_needs_names(iso, monkeypatch):
    import io

    from cct import fleet

    iso.write_mapping(iso.name("up"), uuid="u-1", cwd=iso.env["HOME"])
    iso.write_mapping(iso.name("down"), uuid="u-2", cwd=iso.env["HOME"])
    monkeypatch.setattr(fleet.Tmux, "list_session_names", lambda self: [iso.name("up")])
    out = io.StringIO()
    fleet.ls_names(iso.cfg, live=True, out=out)
    assert out.getvalue().split() == [iso.name("up")]
    with pytest.raises(errors.CctError, match="modifier of --names"):
        cli.cmd_ls(iso.cfg, ["ls", "--live"])
    got = {}
    monkeypatch.setattr(fleet, "ls_names", lambda cfg, **k: got.update(k) or 0)
    assert cli.cmd_ls(iso.cfg, ["ls", "--names", "--live", "--json"]) == 0
    assert got == {"as_json": True, "remote": False, "live": True}


def test_network_guard_trips_on_a_stray_hop():
    """The autouse guard must fail loudly, not let a real ssh through."""
    from cct import remote

    with pytest.raises(pytest.fail.Exception, match="reached the network"):
        remote.run("host-b", ["true"])


def test_wh_33_restart_host_name_relays_both_spellings_and_flags(iso, monkeypatch):
    """cct-18: `cct restart host:name` was rc 3 'no mapping'; it relays like kill/peek."""
    from cct import remote

    iso.set_hosts("zz-peer")
    calls = []
    monkeypatch.setattr(
        remote, "simple", lambda cfg, host, args, **k: calls.append((host, args, k)) or 0
    )
    assert cli.cmd_restart(iso.cfg, ["zz-peer:dev"]) == 0
    assert cli.cmd_restart(iso.cfg, ["dev@zz-peer", "--pty"]) == 0
    assert calls == [
        ("zz-peer", ["restart", "dev"], {"env": remote.ROUTED_ENV}),
        ("zz-peer", ["restart", "dev", "--pty"], {"env": remote.ROUTED_ENV}),
    ]


def test_wh_19_fresh_replica_miss_asks_the_primary_once(iso, monkeypatch):
    """A just-created remote agent is absent from a FRESH replica: ask the primary, not spawn."""
    _stale_primary(monkeypatch, stale=False)
    monkeypatch.setattr(remotels, "remote_agents", lambda cfg, name="", all_hosts=False: [])
    asked = []
    new = [{"name": "n", "host": "host-b", "state": "idle", "mtime": 4990.0}]
    monkeypatch.setattr(remotels, "_ask_primary", lambda cfg, name: asked.append(name) or new)
    assert remotels.peer_claims(iso.cfg, "n", now=5000.0) == []  # default: no extra ssh
    assert asked == []
    got = remotels.peer_claims(iso.cfg, "n", now=5000.0, ask_on_miss=True)
    assert asked == ["n"] and [(p["host"], p["live"]) for p in got] == [("host-b", True)]
    # primary silent -> still "nothing", never a crash
    monkeypatch.setattr(remotels, "_ask_primary", lambda cfg, name: None)
    assert remotels.peer_claims(iso.cfg, "n", now=5000.0, ask_on_miss=True) == []
    # the primary itself has nothing to lag behind
    monkeypatch.setattr(remotels.db, "is_primary", lambda c: True)
    monkeypatch.setattr(remotels, "_ask_primary", lambda *a: pytest.fail("primary asks nobody"))
    assert remotels.peer_claims(iso.cfg, "n", now=5000.0, ask_on_miss=True) == []


def test_wh_20_locate_asks_on_miss_only_without_a_local_record(iso, monkeypatch):
    seen = []

    def fake(cfg, name, **kw):
        seen.append(kw.get("ask_on_miss"))
        return []

    monkeypatch.setattr(remotels, "peer_claims", fake)
    monkeypatch.setattr(where.mapping, "load_archived", lambda cfg, name: None)
    world = _World(mapped={"haslocal"})
    where.locate(iso.cfg, world, "nolocal")
    where.locate(iso.cfg, world, "haslocal")
    assert seen == [True, False]
