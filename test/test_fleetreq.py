"""No agent without a fleet and an org (CCT_REQUIRE_FLEET): pure tests, a tmp orgs.json, no tmux.

Covers the spawn guard (settle/derive), the audit behind `cct ls --no-fleet`, `cct set-fleet`
(local relabel + the remote never-spawn guard) and the wiring pins in lifecycle/commands/version.
"""

import io
import json
import os
from types import SimpleNamespace

import pytest

from cct import cli, fleetreq, lifecycle, mapping, orgs, remote, remotels
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError

REG = {
    "v": 1,
    "orgs": [
        {"org": "Delta", "folder": "delta", "fleets": ["delta", "delta-bench"]},
        {"org": "Solo", "folder": "solo", "fleets": ["solo"]},
        {"org": "Empty", "folder": "empty", "fleets": []},
    ],
    "hidden": {"fleets": [], "agent_prefixes": []},
}


@pytest.fixture
def cfg(tmp_path):
    for d in ("delta/p", "solo/p", "empty/p", "plain"):
        os.makedirs(tmp_path / "root" / d)
    os.makedirs(tmp_path / "cct")
    (tmp_path / "cct" / "orgs.json").write_text(json.dumps(REG))
    env = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_ROOT": str(tmp_path / "root"),
    }
    return Config.from_env(env)


def cwd(cfg, rel):
    return os.path.join(cfg.agent_root, rel)


def test_frq_01_the_flag_is_off_unless_set(cfg):
    assert fleetreq.enabled(cfg) is False
    for v in ("1", "on", "TRUE", "yes"):
        assert fleetreq.enabled(Config.from_env({**cfg.env, "CCT_REQUIRE_FLEET": v})) is True
    assert fleetreq.enabled(Config.from_env({**cfg.env, "CCT_REQUIRE_FLEET": "0"})) is False


def test_frq_02_derive_uses_the_cwd_org_then_the_longest_name_prefix_then_a_sole_fleet(cfg):
    assert fleetreq.derive_fleet(cfg, "delta-master", cwd(cfg, "delta/p"))[0] == "delta"
    assert (
        fleetreq.derive_fleet(cfg, "delta-bench-mgr", cwd(cfg, "delta/p"))[0] == "delta-bench"
    )
    assert fleetreq.derive_fleet(cfg, "delta", cwd(cfg, "delta/p"))[0] == "delta"
    assert (
        fleetreq.derive_fleet(cfg, "anything", cwd(cfg, "solo/p"))[0] == "solo"
    )  # the org's ONLY fleet
    f, org, fleets = fleetreq.derive_fleet(cfg, "helper", cwd(cfg, "delta/p"))
    assert (f, org, fleets) == (
        "",
        "Delta",
        ["delta", "delta-bench"],
    )  # ambiguous: never guessed
    assert fleetreq.derive_fleet(cfg, "x", cwd(cfg, "plain"))[1] is None  # not an org folder
    assert fleetreq.derive_fleet(cfg, "x", "")[1] is None
    assert fleetreq.derive_fleet(cfg, "x", "/nowhere/else")[1] is None


def test_frq_03_settle_prefers_an_explicit_fleet_but_it_must_belong_to_an_org(cfg):
    assert fleetreq.settle(cfg, "a", "delta", cwd(cfg, "plain")) == "delta"
    with pytest.raises(CctError, match=r"belongs to no org.*org add-fleet <Org> mystery") as ei:
        fleetreq.settle(cfg, "a", "mystery", cwd(cfg, "delta/p"))
    assert ei.value.exit_code == EXIT_USAGE


def test_frq_04_settle_refuses_with_a_one_line_hint_and_lists_the_orgs_fleets(cfg):
    with pytest.raises(CctError) as ei:
        fleetreq.settle(cfg, "helper", "", cwd(cfg, "delta/p"))
    msg = str(ei.value)
    assert "\n" not in msg and "--fleet" in msg and "delta, delta-bench" in msg
    with pytest.raises(CctError, match=r"\(none yet\)"):
        fleetreq.settle(cfg, "helper", "", cwd(cfg, "empty/p"))
    with pytest.raises(CctError, match="is not inside an org folder"):
        fleetreq.settle(cfg, "helper", "", cwd(cfg, "plain"))
    assert fleetreq.settle(cfg, "delta-x", "", cwd(cfg, "delta/p")) == "delta"


def test_frq_05_the_spawn_hook_is_after_the_spawner_rung_fresh_only_and_flag_guarded():
    src = open(lifecycle.__file__, encoding="utf-8").read()
    a = src.index("fleet = _spawner_fleet(cfg, world)")
    b = src.index("fleetreq.settle(cfg, name, fleet, cwd)")
    assert a < b  # after every rung (all inside _resolve_fleet)
    # ... and the account is derived from the settled fleet, never before it
    assert src.index("fleet = _resolve_fleet(") < src.index("account = _resolve_account(")
    hook = src[src.rindex("\n", 0, b - 80) : b]
    assert (
        'res.mode == "fresh"' in hook and "fleetreq.enabled(cfg)" in hook
    )  # resumes never gain it


def test_frq_12_a_fresh_launch_takes_the_settled_fleet(cfg, monkeypatch):
    monkeypatch.setattr(fleetreq, "enabled", lambda c: True)
    monkeypatch.setattr(lifecycle, "_spawner_fleet", lambda c, w: "")
    monkeypatch.setattr(lifecycle, "_apply_role", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_judge_fleet", lambda *a: None)
    res = SimpleNamespace(name="delta-x", mode="fresh")
    sa = SimpleNamespace(fleet="", bench=False)
    assert lifecycle._resolve_fleet(cfg, None, res, sa, {}, cwd(cfg, "delta/p")) == "delta"


def test_frq_06_audit_lists_no_fleet_and_orphan_fleet_agents_local_and_remote(cfg, monkeypatch):
    listing = {
        "a": {"fleet": "delta"},
        "b": {"fleet": ""},
        "c": {"fleet": "mystery", "parent": "boss"},
        "d": {"archive": {"state": "archived"}},
        "e": {},
    }
    monkeypatch.setattr(mapping, "load_all_listing", lambda _c, **_k: listing)
    monkeypatch.setattr(
        remotels,
        "remote_agents",
        lambda _c: [
            {"name": "r1", "host": "host-b", "fleet": ""},
            {"name": "r2", "host": "host-b", "fleet": "solo"},
        ],
    )
    rows = fleetreq.audit(cfg)
    assert [(r["name"], r["host"], r["reason"]) for r in rows] == [
        ("b", cfg.host_label, "no fleet"),
        ("c", cfg.host_label, "fleet 'mystery' has no org"),
        ("e", cfg.host_label, "no fleet"),
        ("r1", "host-b", "no fleet"),
    ]
    assert rows[1]["parent"] == "boss" and rows[0]["parent"] == ""


def test_frq_07_ls_no_fleet_prints_rows_json_and_refuses_other_flags(cfg, monkeypatch, capsys):
    rows = [{"name": "b", "host": "h", "fleet": "", "reason": "no fleet", "parent": ""}]
    monkeypatch.setattr(fleetreq, "audit", lambda _c: rows)
    assert cli._ls_no_fleet(cfg, ["ls", "--no-fleet", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == rows
    assert cli._ls_no_fleet(cfg, ["ls", "--no-fleet"]) == 0
    cap = capsys.readouterr()
    assert cap.out == "b\th\tno fleet\n" and "1 agent(s)" in cap.err
    with pytest.raises(CctError, match="combines only with --json"):
        cli._ls_no_fleet(cfg, ["ls", "--no-fleet", "--all"])


class FakeWorld:
    def __init__(self, live):
        self.live, self.tmux = live, SimpleNamespace(opts=[])
        self.tmux.set_option = lambda n, k, v: self.tmux.opts.append((n, k, v))

    def has_live(self, name):
        return self.live


def test_frq_08_relabel_sets_the_mapping_and_the_pill_and_checks_the_org(cfg, monkeypatch):
    store = {"a": {"fleet": ""}}
    monkeypatch.setattr(mapping, "load", lambda _c, n: store.get(n))
    sets = []
    monkeypatch.setattr(mapping, "set_fields", lambda _c, n, **kv: sets.append((n, kv)))
    w = FakeWorld(live=True)
    msg = fleetreq.relabel(cfg, w, "a", "Delta-Bench")
    assert sets == [("a", {"fleet": "delta-bench"})] and w.tmux.opts == [
        ("a", "@fleet", "delta-bench"),
        ("a", "@org", "Delta"),  # the footer's Org: follows the fleet
    ]
    assert "'-' -> 'delta-bench' (org Delta)" in msg
    sets.clear()
    store["a"]["fleet"] = "solo"
    assert "already in fleet" in fleetreq.relabel(cfg, w, "a", "solo") and sets == []
    dormant = FakeWorld(live=False)
    fleetreq.relabel(cfg, dormant, "a", "delta")
    assert dormant.tmux.opts == []  # a dormant agent has no pill to set
    with pytest.raises(CctError, match="belongs to no org"):
        fleetreq.relabel(cfg, w, "a", "nope")
    with pytest.raises(CctError, match="no saved agent 'zz'"):
        fleetreq.relabel(cfg, w, "zz", "delta")


def test_frq_09_set_fleet_cli_local_usage_and_the_remote_never_spawn_guard(
    cfg, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "World", lambda _c: "W")
    monkeypatch.setattr(fleetreq, "relabel", lambda _c, w, n, f: f"done {n} {f} {w}")
    assert (
        cli.cmd_set_fleet(cfg, ["Foo", "delta"]) == 0
        and "done foo delta W" in capsys.readouterr().out
    )
    for bad in ([], ["a"], ["a", "b", "c"], ["-x", "delta"]):
        with pytest.raises(CctError, match="usage: cct set-fleet"):
            cli.cmd_set_fleet(cfg, bad)
    sent = []
    monkeypatch.setattr(remote, "simple", lambda *a, **k: sent.append(a) or 0)
    monkeypatch.setattr(remote, "peer_features", lambda _c, _h: ["batch-recv"])  # an OLD peer
    with pytest.raises(CctError, match=r"does not advertise set-fleet.*nothing was sent"):
        cli.cmd_set_fleet(cfg, ["host-a:foo", "delta"])
    assert sent == []  # the verb was never typed at a peer that would spawn an agent named it
    monkeypatch.setattr(remote, "peer_features", lambda _c, _h: ["set-fleet"])
    assert cli.cmd_set_fleet(cfg, ["host-a:foo", "delta"]) == 0
    assert [a[1:] for a in sent] == [("host-a", ["set-fleet", "foo", "delta"])]


def test_frq_10_peer_features_reads_the_advertised_list_and_is_empty_for_anything_odd(
    cfg, monkeypatch
):
    def reply(rc, out):
        monkeypatch.setattr(
            remote, "run", lambda *_a, **_k: SimpleNamespace(returncode=rc, stdout=out)
        )
        return remote.peer_features(cfg, "h")

    assert reply(0, json.dumps({"features": ["x", "set-fleet"]})) == ["x", "set-fleet"]
    assert reply(0, json.dumps({"name": "cct"})) == [] and reply(0, "cct 1.0") == []
    assert reply(255, "") == [] and reply(0, json.dumps([1])) == []


def test_frq_11_the_verb_is_registered_and_advertised(cfg):
    from cct import commands, version

    assert "set-fleet" in {c.name for c in commands.COMMANDS}
    assert "set-fleet" in version.version_info()["features"]
    assert cli._DISPATCH["set-fleet"] == "cmd_set_fleet" and callable(cli.cmd_set_fleet)
    assert orgs.org_of_fleet(cfg, "solo") == "Solo" and io.StringIO()


def test_frq_20_org_pill_follows_the_fleet_on_org_changes(cfg, monkeypatch):
    """`@org` is the org NAME of the fleet: '' for none/unknown; refreshed for the LIVE sessions of
    a fleet whose org changed (cct org add-fleet / move-fleet / remove-fleet)."""
    assert orgs.pill_org(cfg, "delta-bench") == "Delta"
    assert orgs.pill_org(cfg, "no-such-fleet") == "" and orgs.pill_org(cfg, "") == ""
    listing = {
        "a": {"fleet": "delta-bench"},
        "b": {"fleet": "delta-bench"},
        "c": {"fleet": "delta"},
        "d": {"fleet": ""},
    }
    monkeypatch.setattr(mapping, "load_all_listing", lambda _c, **_k: listing)
    w = FakeWorld(live=True)
    w.has_live = lambda n: n != "b"  # b is dormant: no pill to set
    assert orgs.refresh_org_pills(cfg, w, "delta-bench") == 1
    assert w.tmux.opts == [("a", "@org", "Delta")]
    w.tmux.opts.clear()
    assert orgs.refresh_org_pills(cfg, w) == 3  # every fleet: a, c, d (d has no fleet -> '')
    assert ("d", "@org", "") in w.tmux.opts


def test_frq_21_org_verbs_refresh_the_pills_of_the_moved_fleet(cfg, monkeypatch):
    from cct import dbcli

    calls = []
    monkeypatch.setattr(dbcli, "cmd_org", lambda _c, argv: 0)
    monkeypatch.setattr(orgs, "refresh_org_pills", lambda _c, _w, fleet=None: calls.append(fleet))
    assert cli.cmd_org(cfg, ["move-fleet", "Delta-Bench", "Cct"]) == 0
    assert cli.cmd_org(cfg, ["add-fleet", "Delta", "delta"]) == 0
    assert cli.cmd_org(cfg, ["remove-fleet", "g2"]) == 0
    assert calls == ["delta-bench", "delta", "g2"]
    calls.clear()
    cli.cmd_org(cfg, ["move-fleet", "x", "Cct", "--queue"])  # queued: not applied yet
    cli.cmd_org(cfg, ["show", "Delta"])  # not a fleet verb
    monkeypatch.setattr(dbcli, "cmd_org", lambda _c, argv: 1)
    cli.cmd_org(cfg, ["move-fleet", "x", "Cct"])  # failed verb
    assert calls == []


def test_frq_10_relabel_refuses_a_paneless_identity(cfg, monkeypatch):
    """CALLS r2 finding 1 (MUST): `cct set-fleet` rewrites the mapping's fleet — the field
    broadcast/who target — so it must refuse a kind=call identity instead of derouting a
    fleet's replies (or pulling the identity into a private fleet, which would gag it)."""
    from conftest import FakeWorld

    monkeypatch.setattr(
        mapping,
        "load",
        lambda _c, n: {"kind": "call", "fleet": "delta"} if n == "call-master" else None,
    )
    sets: list[tuple[str, dict]] = []
    monkeypatch.setattr(mapping, "set_fields", lambda _c, n, **kv: sets.append((n, kv)))
    with pytest.raises(CctError, match="pane-less"):
        fleetreq.relabel(cfg, FakeWorld(cfg, live=set()), "call-master", "solo")
    assert sets == []  # nothing written
