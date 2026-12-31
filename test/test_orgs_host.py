"""Cross-host truth: spawn hops, stale cluster slices, fleet broadcasts, bad registry rows."""

from __future__ import annotations

import io
import json
import os
import subprocess
import time

import pytest

from cct import broadcast, cli, cluster, db, fleetreport, registry, remote, remotels
from cct.errors import EXIT_FAILED, EXIT_UNCONFIRMED, CctError


def _hosts(cfg, *aliases):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write("".join(f"{a}\n" for a in aliases))


def test_a_spawn_hop_past_its_deadline_says_still_running_not_nothing_sent(iso, monkeypatch):
    seen = []

    def slow(argv, **kw):
        seen.append(kw["timeout"])
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(remote, "ssh_argv", lambda *a, **k: ["ssh"])
    monkeypatch.setattr(remote.subprocess, "run", slow)
    with pytest.raises(CctError) as ei:
        remote.spawn_hop(iso.cfg, "beta", ["w1", "--detach"])
    assert ei.value.exit_code == EXIT_UNCONFIRMED
    assert "still running on 'beta'" in str(ei.value) and "cct ls --host beta" in str(ei.value)
    assert "nothing was sent" not in str(ei.value)
    assert seen == [iso.cfg.remote_deadline]


def test_a_spawn_hop_mirrors_the_far_answer_and_keeps_other_failures(iso, monkeypatch, capsys):
    done = subprocess.CompletedProcess([], 0, "out\n", "up\n")
    monkeypatch.setattr(remote, "run", lambda *a, **k: done)
    assert remote.spawn_hop(iso.cfg, "beta", ["w1"]) == 0
    assert capsys.readouterr() == ("out\n", "up\n")

    def refused(*a, **k):
        raise CctError("cct: handshake refused", 3)

    monkeypatch.setattr(remote, "run", refused)
    with pytest.raises(CctError, match="handshake refused"):
        remote.spawn_hop(iso.cfg, "beta", ["w1"])


def _slice(cfg, host, names, age):
    cluster.write_slice(cfg, host, names)
    sl = cluster.read_slice(cfg, host)
    sl["fetched_at"] = time.time() - age
    with open(cluster.slice_path(cfg, host), "w") as fh:
        json.dump(sl, fh)


@pytest.mark.parametrize(
    ("answers", "want"),
    [
        ({"beta": ["foo"]}, "beta"),  # confirmed
        ({"beta": []}, None),  # archived there since
    ],
)
def test_a_month_old_slice_only_routes_once_the_host_confirms(
    iso, monkeypatch, capsys, answers, want
):
    _hosts(iso.cfg, "beta")
    _slice(iso.cfg, "beta", ["foo"], 30 * 86400)
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: answers.get(host))
    assert cluster.route(iso.cfg, "foo") == want


@pytest.mark.parametrize("argv", [["foo"], ["foo", "--detach"]])
def test_a_name_whose_host_is_down_is_refused_not_created_a_second_time(iso, monkeypatch, argv):
    _hosts(iso.cfg, "beta")
    _slice(iso.cfg, "beta", ["foo"], 30 * 86400)
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: None)
    born = []
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a: born.append(a))
    with pytest.raises(CctError) as ei:
        cli.cmd_spawn(iso.cfg, argv)
    assert ei.value.exit_code == EXIT_FAILED and born == []
    assert "beta:foo" in str(ei.value) and "cct --new foo" in str(ei.value)


def test_a_silent_old_claim_next_to_a_confirmed_one_is_refused_as_ambiguous(iso, monkeypatch):
    """A host that does not answer proves nothing: its old claim may be the agent that was meant."""
    _hosts(iso.cfg, "beta", "delta")
    _slice(iso.cfg, "beta", ["foo"], 30 * 86400)
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: {"delta": ["foo"]}.get(host))
    with pytest.raises(CctError) as ei:
        cluster.route(iso.cfg, "foo")
    assert "claimed by 2 hosts" in str(ei.value)
    assert "beta:foo" in str(ei.value) and "delta:foo" in str(ei.value)


def test_a_fresh_claim_beside_a_stale_silent_one_is_refused_as_ambiguous(iso, monkeypatch):
    _hosts(iso.cfg, "beta", "delta")
    _slice(iso.cfg, "beta", ["foo"], 1)
    _slice(iso.cfg, "delta", ["foo"], 30 * 86400)
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: None)
    with pytest.raises(CctError) as ei:
        cluster.route(iso.cfg, "foo")
    assert "claimed by 2 hosts" in str(ei.value)


def test_a_fresh_claim_of_a_silent_host_alone_still_routes(iso, monkeypatch):
    _hosts(iso.cfg, "beta", "delta")
    _slice(iso.cfg, "beta", ["foo"], 1)
    _slice(iso.cfg, "delta", [], 1)
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: None)
    assert cluster.route(iso.cfg, "foo") == "beta"


@pytest.mark.parametrize(
    ("fleets", "here", "same"),
    [
        ({"beta": "lanes", "delta": "lanes"}, "", True),  # the DB shows one fleet on both
        ({"beta": "lanes", "delta": "other"}, "", False),
        ({"delta": "lanes"}, "lanes", True),  # the gone host has no row: this host's fleet
        ({}, "", False),  # nothing shows who was meant
    ],
)
def test_an_old_host_that_answers_without_the_name_hands_over_only_within_one_fleet(
    iso, monkeypatch, fleets, here, same
):
    """route() holds the same-fleet proof reroute_after_miss holds: no jumping between agents."""
    _hosts(iso.cfg, "beta", "delta")
    _slice(iso.cfg, "beta", ["foo"], 30 * 86400)
    answers = {"beta": [], "delta": ["foo"]}
    monkeypatch.setattr(cluster, "_query_names", lambda cfg, host: answers.get(host))
    monkeypatch.setattr(cluster, "_fleets_of", lambda cfg, name: fleets)
    monkeypatch.setattr(cluster, "_fleet_here", lambda cfg, name: here)
    if same:
        assert cluster.route(iso.cfg, "foo") == "delta"
        return
    with pytest.raises(CctError) as ei:
        cluster.route(iso.cfg, "foo")
    assert "no longer on beta" in str(ei.value) and "delta:foo" in str(ei.value)


def _bcast(iso, **kw):
    out = io.StringIO()
    world = type("W", (), {"tmux": type("T", (), {"list_session_names": lambda s: ["here1"]})()})
    return out, lambda: broadcast.broadcast(iso.cfg, world(), "stop", out=out, **kw)


@pytest.fixture
def one_local(monkeypatch):
    monkeypatch.setattr(broadcast, "send", lambda *a, **k: 0)
    monkeypatch.setattr(broadcast, "_self", lambda cfg, world: "")
    monkeypatch.setattr(broadcast.mapping_mod, "load_all_listing", lambda cfg: {})
    monkeypatch.setattr(broadcast.mapping_mod, "all_names", lambda cfg: ["here1"])
    monkeypatch.setattr(db, "enabled", lambda cfg, store: True)
    far = [{"name": "far1", "host": "beta", "fleet": "lanes"}]
    monkeypatch.setattr(remotels, "remote_agents", lambda cfg: far)
    return far


def test_a_fleet_broadcast_names_the_members_it_did_not_reach(iso, one_local, monkeypatch):
    monkeypatch.setattr(
        broadcast.mapping_mod, "load_all_listing", lambda cfg: {"here1": {"fleet": "lanes"}}
    )
    out, run = _bcast(iso, fleet="lanes")
    assert run() == 0
    assert "1 member(s) on other hosts NOT reached (beta:far1)" in out.getvalue()


def test_a_fleet_with_only_remote_members_still_names_them(iso, one_local):
    out, run = _bcast(iso, fleet="lanes")
    with pytest.raises(CctError, match="no targets"):
        run()
    assert "beta:far1" in out.getvalue()


def test_a_fleet_that_is_wholly_local_adds_no_line(iso, one_local):
    one_local.clear()
    assert broadcast._elsewhere(iso.cfg, "lanes") == ""


@pytest.mark.parametrize("hosts", [[], ["beta"]])
def test_without_the_shared_db_it_says_other_hosts_were_not_checked(iso, monkeypatch, hosts):
    monkeypatch.setattr(db, "enabled", lambda cfg, store: False)
    _hosts(iso.cfg, *hosts)
    assert ("not checked" in broadcast._elsewhere(iso.cfg, "lanes")) == bool(hosts)


def _write(iso, suffix, doc):
    iso.repo(suffix)
    reg = registry.path(iso.cfg, iso.name(suffix))
    with open(reg, "w") as fh:
        json.dump(doc, fh)
    return reg


@pytest.mark.parametrize("agents", [{"junk": "text"}, [], ["text"]])
def test_a_bad_registry_entry_is_skipped_and_reported_by_every_lookup(iso, capsys, agents):
    _write(iso, "bad", {"version": 4, "agents": agents})
    good = {"name": "a1", "role": "lead", "fleet": "flt", "updated_at": "2026-01-01T00:00:00Z"}
    _write(iso, "good", {"version": 4, "agents": {"a1": good}})
    assert registry.fleet_by_agent(iso.cfg) == {"a1": "flt"}
    assert registry.ambiguous_fleets(iso.cfg) == {}
    assert registry.fleet_agents(iso.cfg, "flt")[0] == [good]
    assert registry.fleet_agents(iso.cfg, iso.name("bad"))[0] == []
    assert registry.all_agent_names(iso.cfg) == {"a1"}
    assert fleetreport._caller_role(iso.cfg, "a1") == "lead"
    assert fleetreport._caller_role(iso.cfg, "nobody") == ""
    assert list(registry.registry_index(iso.cfg)) == ["a1"]
    assert capsys.readouterr().err.count("skipping a bad registry entry") == 1


def test_registering_over_a_bad_entry_reports_it_and_keeps_every_row(iso, capsys):
    reg = _write(iso, "up", {"version": 4, "agents": {"junk": "text", "a1": {"name": "a1"}}})
    registry.upsert(iso.cfg, iso.name("up"), iso.name("a2"))
    with open(reg) as fh:
        assert sorted(json.load(fh)["agents"]) == sorted(["a1", "junk", iso.name("a2")])
    assert "entry 'junk' is not an object" in capsys.readouterr().err


def test_registering_when_agents_is_no_object_refuses_and_writes_nothing(iso):
    rows = [{"name": "a1"}, {"name": "a2"}]
    reg = _write(iso, "up", {"version": 4, "agents": rows})
    before = open(reg).read()
    with pytest.raises(CctError, match="nothing written"):
        registry.upsert(iso.cfg, iso.name("up"), iso.name("a3"))
    assert open(reg).read() == before
