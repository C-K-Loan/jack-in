"""Isolation setting (org and fleet; an agent row applies nothing): resolver, cells, verb, show/ls.
PURE: a temp HOME, the settings file store, no tmux, no containers."""

import json
import os

import pytest
from conftest import sandbox_off_profile
from test_humanproof import _cfg

from cct import containerrunner, dbcli, handoff, isolation, orgs, settings
from cct.errors import CctError


def _set(cfg, kind, scope, val, key="isolation"):
    settings.set_value(cfg, kind, scope, key, val)


def test_iso_01_default_is_off_and_cell_empty(tmp_path):
    cfg = _cfg(tmp_path)
    eff = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert eff["state"] == "off" and eff["cell"] == "" and not isolation.enabled(cfg, "acme")
    assert eff["from"] == dict.fromkeys(isolation.FIELDS, "default")
    assert eff["model"] == "openrouter" and eff["fetch"] is False and eff["allow"] == []


@pytest.mark.parametrize(
    ("org", "fleet", "agent", "state", "cell"),
    [
        ("on", None, None, "on", "acme"),  # org sandboxed: fleets and agents share its cell
        ("on", "on", None, "on", "acme"),  # an inherited `on` is not a new cell
        ("on", "off", None, "off", ""),
        ("on", "off", "on", "off", ""),  # an agent row changes nothing, `on` or `off`
        ("on", None, "off", "on", "acme"),
        ("off", "on", None, "on", "acme/f1"),  # normal org, sandboxed fleet
        (None, "on", "off", "on", "acme/f1"),
        (None, None, "on", "off", ""),  # a normal fleet: its agents start on the host
        ("off", "off", "off", "off", ""),
    ],
)
def test_iso_02_truth_table(tmp_path, org, fleet, agent, state, cell):
    cfg = _cfg(tmp_path)
    for kind, scope, key, st in (
        ("org", "acme", "isolation", org),
        ("fleet", "f1", "isolation", fleet),
        ("fleet", "f1", isolation.agent_key("a1"), agent),
    ):
        if st:
            _set(cfg, kind, scope, {"state": st}, key)
    eff = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert (eff["state"], eff["cell"]) == (state, cell)


def test_iso_03_no_fleet_uses_the_org_cell(tmp_path):
    cfg = _cfg(tmp_path)
    assert isolation.effective_sandbox(cfg, "acme", "", "a1")["state"] == "off"
    _set(cfg, "org", "acme", {"state": "on"})
    assert isolation.effective_sandbox(cfg, "acme", "", "a1")["cell"] == "acme"


def test_iso_04_fields_inherit_independently(tmp_path):
    cfg = _cfg(tmp_path)
    _set(cfg, "org", "acme", {"state": "on", "model": "local", "fetch": True, "allow": ["a.b:1"]})
    _set(cfg, "fleet", "f1", {"model": "local", "allow": ["c.d:443"], "fetch": False})
    _set(cfg, "fleet", "f1", {"fetch": True, "model": "local"}, isolation.agent_key("a1"))
    eff = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert eff["state"] == "on" and eff["cell"] == "acme"
    assert (eff["model"], eff["fetch"], eff["allow"]) == ("local", False, ["c.d:443"])
    assert eff["from"] == {
        **dict.fromkeys(isolation.CELL_WIDE, "default"),
        "state": "org",
        "model": "fleet",
        "fetch": "fleet",
        "allow": "fleet",
        "project": "default",
    }
    other = isolation.effective_sandbox(cfg, "acme", "f2", "a9")
    assert (other["model"], other["fetch"], other["allow"]) == ("local", True, ["a.b:1"])


def test_iso_05_legacy_sandbox_orgs_is_org_level_on(tmp_path):
    cfg = _cfg(tmp_path, CCT_SANDBOX_ORGS="acme", CCT_SANDBOX_FETCH="on")
    eff = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert (eff["state"], eff["cell"], eff["fetch"]) == ("on", "acme", True)
    assert eff["from"]["state"] == "legacy"
    _set(cfg, "fleet", "f1", {"state": "off"})  # a fleet can still switch it off
    assert isolation.effective_sandbox(cfg, "acme", "f1")["state"] == "off"
    _set(cfg, "org", "acme", {"state": "off"})  # an explicit org row beats the legacy list
    assert not isolation.enabled(cfg, "acme")
    assert not isolation.enabled(
        _cfg(tmp_path, CCT_SANDBOX_ORGS="acme", CCT_PROFILE=sandbox_off_profile(tmp_path)), "acme"
    )


def test_iso_06_cell_uses_the_org_folder(tmp_path):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "Acme Inc")
    _set(cfg, "org", "Acme Inc", {"state": "on"})
    eff = isolation.effective_sandbox(cfg, "Acme Inc", "f1")
    assert eff["cell"] == (orgs.folder_of(cfg, "Acme Inc") or "acme-inc")


def test_iso_07_cli_set_show_clear(tmp_path, capsys, monkeypatch):
    _human(monkeypatch)  # the writes include LOOSENING ones (fetch=on): the human's to make
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "on", "model=local", "fetch=on"]) == 0
    assert "org acme isolation: on model=local fetch=on" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "model=local"]) == 0
    assert "fleet f1 isolation: model=local" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "allow=a.b:443, c.d:8080"]) == 0
    assert "on model=local fetch=on allow=a.b:443,c.d:8080" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "model=", "fetch="]) == 0
    assert "isolation: on allow=a.b:443,c.d:8080" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["isolation", "acme", "--fleet", "f1", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["orgs"][0]
    assert row["model"] == "local" and row["cell"] == "acme" and row["from"]["model"] == "fleet"
    assert dbcli.cmd_org(cfg, ["isolation"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("acme") and "on, cell acme; model=openrouter" in out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "off"]) == 0
    assert dbcli.cmd_org(cfg, ["isolation", "acme"]) == 0
    assert "off; model=openrouter" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "clear"]) == 0
    assert "isolation: unset" in capsys.readouterr().out.splitlines()[-1]


def test_iso_08_cli_refuses_bad_input(tmp_path):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    usage = r"set-isolation: <org> \[--fleet <fleet>\] \[on\|off\|clear\]"
    for bad, why in (
        (["set-isolation"], usage),
        (["set-isolation", "acme"], usage),
        (["set-isolation", "nope", "on"], "set-isolation: no such org 'nope'"),
        (["set-isolation", "acme", "on", "off"], r"one of on\|off\|clear, once"),
        (["set-isolation", "acme", "maybe"], "'maybe' is not on"),
        (["set-isolation", "acme", "bogus=1"], "'bogus=1' is not on"),
        (["set-isolation", "acme", "model=gpt"], "model must be one of"),
        (["set-isolation", "acme", "fetch=maybe"], "fetch must be on or off"),
        (["set-isolation", "acme", "allow=nohostport"], "allow= is host:port"),
        (["set-isolation", "acme", "allow=,"], "allow= is host:port"),
        (["set-isolation", "acme", "clear", "model=local"], "clear takes no key=value"),
        (["isolation", "nope"], "org isolation: no such org 'nope'"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, bad)


def test_iso_09_show_and_ls_print_isolation_only_when_set(tmp_path, capsys, monkeypatch):
    _human(monkeypatch)  # `off` is a loosening write: the human's to make
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    orgs.add_org_file(cfg, "plain")
    assert dbcli.cmd_org(cfg, ["show", "acme"]) == 0
    assert "isolation" not in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "on", "model=local"]) == 0
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "off"]) == 0
    capsys.readouterr()
    assert dbcli.cmd_org(cfg, ["show", "acme"]) == 0
    out = capsys.readouterr().out
    assert "  isolation: on, cell acme; model=local" in out
    assert dbcli.cmd_org(cfg, ["ls"]) == 0
    out = capsys.readouterr().out
    assert "  isolation: on, cell acme" in out
    assert out.count("isolation") == 1  # the plain org prints none


def test_iso_10_fleet_lines_and_junk_rows(tmp_path):
    cfg = _cfg(tmp_path)
    _set(cfg, "fleet", "f1", {"state": "on", "bogus": 1})
    _set(cfg, "org", "acme", "not a dict")
    _set(cfg, "org", "acme", {"state": "on"}, key="other")
    got = isolation.lines(cfg, "acme", ["f1", "f2"])
    assert got == ["isolation fleet f1: on, cell acme/f1; model=openrouter fetch=off"]
    assert "bogus" not in isolation.load(cfg)[("fleet", "f1", "isolation")]


# ── PR 4: no agent level, and the human-only `off` ───────────────────────────────────────────
def _human(monkeypatch, why=""):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: why)


def _launch(cfg, fleet):
    """What the launch itself decides (lifecycle asks exactly these, with no agent)."""
    boxed = containerrunner.effective(cfg, "acme", fleet) == "container"
    return "on" if boxed else "off", isolation.cell_fleet(cfg, "acme", fleet)


def _report(cfg, capsys, *more):
    assert dbcli.cmd_org(cfg, ["isolation", "acme", "--fleet", "f1", *more]) == 0
    return capsys.readouterr().out


def test_iso_11_an_agent_row_is_refused_for_everyone_and_audited(tmp_path, capsys, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    run = ["set-isolation", "acme", "--fleet", "f1", "--agent", "a1"]
    for who in ("", "under an agent"):  # the human too: no launch would apply it
        _human(monkeypatch, who)
        for arg in ("on", "off", "model=local", "fetch=off", "allow=a.io:443", "root=on", "up="):
            with pytest.raises(CctError, match=r"only org and fleet settings.*own fleet"):
                dbcli.cmd_org(cfg, [*run, arg])
    assert isolation.load(cfg) == {}
    rows = _audit_rows(cfg)
    assert len(rows) == 14 and {r["verdict"] for r in rows} == {"refused"}
    assert rows[0]["scope"] == "acme/f1/a1" and rows[0]["to"] == {"state": "on"}
    assert rows[0]["by"] == "unverified" and rows[7]["by"] == "agent"
    with pytest.raises(CctError, match="--agent needs --fleet"):
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--agent", "a1", "on"])


@pytest.mark.parametrize(("fleet", "agent"), [(None, "on"), ("on", "off"), ("on", "on")])
def test_iso_11b_the_report_is_what_the_launch_does(tmp_path, capsys, monkeypatch, fleet, agent):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    if fleet:
        _set(cfg, "fleet", "f1", {"state": fleet})
    row = {"state": agent, "model": "local"}
    _set(cfg, "fleet", "f1", row, isolation.agent_key("a1"))  # stored by an older cct
    (got,) = json.loads(_report(cfg, capsys, "--agent", "a1", "--json"))["orgs"]
    assert (got["state"], "f1" if got["cell"] else "") == _launch(cfg, "f1")
    assert got["model"] == "openrouter" and got["agent_row_not_applied"] == row
    text = _report(cfg, capsys, "--agent", "a1")
    assert f"agent a1: stored `{agent} model=local` is NOT applied" in text
    shown = isolation.lines(cfg, "acme", ["f1", "f2"])
    assert f"isolation fleet f1 agent a1: stored `{agent} model=local` is NOT applied" in shown[-1]
    # an agent with no row of its own: nothing to say
    assert "NOT applied" not in _report(cfg, capsys, "--agent", "a2")
    assert "agent_row_not_applied" not in _report(cfg, capsys, "--json")
    # anyone may drop the old row: it held nothing, so nothing loosens
    _human(monkeypatch, "under an agent")
    before = _launch(cfg, "f1")
    clear = ["set-isolation", "acme", "--fleet", "f1", "--agent", "a1", "clear"]
    assert dbcli.cmd_org(cfg, clear) == 0
    assert "NOT applied" not in _report(cfg, capsys, "--agent", "a1")
    assert _launch(cfg, "f1") == before and "loosens" not in _audit_rows(cfg)[-1]


def test_iso_11c_an_agent_off_row_does_not_open_handoff_from_a_cell(tmp_path):
    cfg = _cfg(tmp_path)
    _set(cfg, "fleet", "f1", {"state": "on"})
    _set(cfg, "fleet", "f1", {"state": "off"}, isolation.agent_key("a1"))
    with pytest.raises(CctError, match="sandbox cell"):
        handoff._refuse_cell(cfg, "acme", "f1", "a1")


def test_iso_12_an_agent_may_tighten_but_not_remove_the_box(tmp_path, monkeypatch):
    from cct.errors import EXIT_BLOCKED

    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch, "this process runs under an agent session")
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "on"])  # tightening: allowed
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f2", "fetch=off"])  # no state: ok
    for off in (
        ["set-isolation", "acme", "--fleet", "f1", "off"],  # off under an inherited on
        ["set-isolation", "acme", "off"],  # the org's own on
        ["set-isolation", "acme", "clear"],
    ):
        with pytest.raises(CctError, match="only the human may do that") as e:
            dbcli.cmd_org(cfg, off)
        assert e.value.exit_code == EXIT_BLOCKED
    assert isolation.enabled(cfg, "acme", "f1", "a1")  # nothing was written
    assert {r["verdict"] for r in _audit_rows(cfg)} == {"ok", "refused"}
    # a write that removes no box is not special (a clear of a level that had no row)
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f2", "clear"])
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f3", "fetch=off"])


def test_iso_13_the_human_may_and_it_is_logged(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch)
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "on"])
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "off"])
    assert not isolation.enabled(cfg, "acme", "f1") and isolation.enabled(cfg, "acme", "f2")
    dbcli.cmd_org(cfg, ["set-isolation", "acme", "clear"])
    rows = [
        json.loads(x)
        for x in open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8")
    ]
    assert [r["scope"] for r in rows] == ["acme", "acme/f1", "acme"]
    assert rows[1]["to"] == {"state": "off"} and rows[2]["to"] == "clear" and rows[1]["ts"]
    assert [r["by"] for r in rows] == ["unverified"] * 3
    assert oct(os.stat(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")).st_mode)[-3:] == "600"


def test_iso_14_the_real_check_is_the_shared_not_human_probe(tmp_path, monkeypatch):
    from cct import modelswitch

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(modelswitch, "_not_human", lambda c, w: f"seen {c.cct_dir}")
    assert isolation._not_human(cfg) == f"seen {cfg.cct_dir}"


# ── PR 8: an agent may only TIGHTEN; every write is audited ─────────────────────────────────
def _audit_rows(cfg):
    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    return [json.loads(x) for x in open(path, encoding="utf-8")]


def _cell(tmp_path, monkeypatch, why, **row):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch)  # the setup is the human's
    _set(cfg, "fleet", "f1", {"state": "on", **row})
    _human(monkeypatch, why)
    return cfg


LOOSEN = [
    ["fetch=on"],
    ["allow=x.io:443"],
    ["allow=a.io:443,x.io:443"],  # one more host than the row had
    ["off"],
]


@pytest.mark.parametrize("args", LOOSEN)
def test_iso_15_an_agent_loosening_is_refused_and_audited(tmp_path, monkeypatch, args):
    from cct.errors import EXIT_BLOCKED

    cfg = _cell(tmp_path, monkeypatch, "under an agent", allow=["a.io:443"], fetch=False)
    before = isolation.load(cfg)
    with pytest.raises(CctError, match="only the human may do that") as e:
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", *args])
    assert e.value.exit_code == EXIT_BLOCKED and isolation.load(cfg) == before  # nothing written
    (row,) = _audit_rows(cfg)
    assert (row["by"], row["verdict"], row["scope"]) == ("agent", "refused", "acme/f1")
    assert row["loosens"] and row["verb"] == "set-isolation"


def test_iso_16_an_agent_tightening_is_ok_and_audited(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch, "under an agent", allow=["a.io:443", "b.io:443"], fetch=True)
    f1 = ["set-isolation", "acme", "--fleet", "f1"]
    assert dbcli.cmd_org(cfg, [*f1, "fetch=off"]) == 0
    assert dbcli.cmd_org(cfg, [*f1, "allow=a.io:443"]) == 0  # a removal
    assert dbcli.cmd_org(cfg, [*f1, "on"]) == 0
    eff = isolation.effective_sandbox(cfg, "acme", "f1")
    assert eff["fetch"] is False and eff["allow"] == ["a.io:443"]
    rows = _audit_rows(cfg)
    assert [(r["by"], r["verdict"]) for r in rows] == [("agent", "ok")] * 3
    assert not any("loosens" in r for r in rows)


def test_iso_17_the_human_may_loosen_and_it_is_audited(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch, "", fetch=False)
    f1 = ["set-isolation", "acme", "--fleet", "f1"]
    assert dbcli.cmd_org(cfg, [*f1, "fetch=on"]) == 0
    assert dbcli.cmd_org(cfg, [*f1, "allow=x.io:443"]) == 0
    eff = isolation.effective_sandbox(cfg, "acme", "f1")
    assert eff["fetch"] is True and eff["allow"] == ["x.io:443"]
    rows = _audit_rows(cfg)
    assert [(r["by"], r["verdict"]) for r in rows] == [("unverified", "ok")] * 2
    assert "turns fetch on" in rows[0]["loosens"][0] and "x.io:443" in rows[1]["loosens"][0]
    assert "rate-limited read access to the public web" in rows[0]["loosens"][0]


def test_iso_18_set_net_on_a_cell_is_human_only(tmp_path, monkeypatch):
    from cct import egressbroker
    from cct.errors import EXIT_BLOCKED

    cfg = _cell(tmp_path, monkeypatch, "under an agent")
    args = ["acme", "allowlist", "allow=api.example.com:443"]
    with pytest.raises(CctError, match="only the human may do that") as e:
        egressbroker.command(cfg, "set-net", args, False, fleet="f1")
    assert e.value.exit_code == EXIT_BLOCKED
    assert egressbroker.effective(cfg, "acme", "f1")["allow"] == []  # nothing written
    # a fleet that is NOT a cell stays free for an agent (no cell, no gate)
    assert egressbroker.command(cfg, "set-net", ["acme", "none"], False, fleet="f2") == 0
    _human(monkeypatch)
    assert egressbroker.command(cfg, "set-net", args, False, fleet="f1") == 0
    assert egressbroker.effective(cfg, "acme", "f1")["allow"] == ["api.example.com:443"]
    assert [(r["verb"], r["by"], r["verdict"]) for r in _audit_rows(cfg)] == [
        ("set-net", "agent", "refused"),
        ("set-net", "unverified", "ok"),
    ]


# ── permission profiles S1: root, tools, limits, net as data; human-only loosening ───────────
D = isolation.LIMIT_DEFAULTS


def test_iso_20_profile_defaults_and_inheritance_truth_table(tmp_path):
    cfg = _cfg(tmp_path)
    eff = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert (eff["root"], eff["tools"]) == (False, [])
    assert {k: eff[k] for k in D} == D and eff["from"]["root"] == "default"
    # each field resolves on its own: org < fleet; unset inherits, an explicit off overrides
    _set(cfg, "org", "acme", {"root": True, "tools": ["sqlite"], "rate": 5, "up": 1 << 20})
    _set(cfg, "fleet", "f1", {"root": False, "tools": ["build", "sqlite"], "conns": 2})
    f1 = isolation.effective_sandbox(cfg, "acme", "f1")
    assert (f1["root"], f1["tools"], f1["rate"], f1["conns"], f1["up"]) == (
        False,
        ["build", "sqlite"],
        5,
        2,
        1 << 20,
    )
    assert [f1["from"][k] for k in ("root", "tools", "rate", "conns", "up", "down")] == [
        "fleet",
        "fleet",
        "org",
        "fleet",
        "org",
        "default",
    ]
    f2 = isolation.effective_sandbox(cfg, "acme", "f2")  # a fleet that says nothing inherits
    assert (f2["root"], f2["tools"]) == (True, ["sqlite"])
    # a stored agent row is ignored, every field of it
    _set(cfg, "fleet", "f1", {"root": True, "rate": 1, "model": "local"}, key="isolation@a1")
    a1 = isolation.effective_sandbox(cfg, "acme", "f1", "a1")
    assert a1 == f1


def test_iso_21_cli_sets_parses_and_prints_the_profile(tmp_path, capsys, monkeypatch):
    _human(monkeypatch)
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    run = ["set-isolation", "acme", "--fleet", "f1"]
    assert dbcli.cmd_org(cfg, [*run, "on", "root=on", "tools=build,sqlite,build"]) == 0
    assert (
        dbcli.cmd_org(cfg, [*run, "rate=90", "hostrate=7", "conns=3", "down=3G", "up=1500K"]) == 0
    )
    out = capsys.readouterr().out
    assert "root=on tools=build,sqlite" in out and "down=3G up=1500K" in out
    assert dbcli.cmd_org(cfg, [*run, "up=1234"]) == 0
    assert "up=1234" in capsys.readouterr().out
    stored = isolation.load(cfg)[("fleet", "f1", "isolation")]
    assert stored["tools"] == ["build", "sqlite"] and stored["down"] == 3 << 30
    assert dbcli.cmd_org(cfg, ["isolation", "acme", "--fleet", "f1"]) == 0
    line = capsys.readouterr().out
    assert "root=on tools=build,sqlite rate=90 hostrate=7 conns=3 down=3G up=1234" in line
    assert dbcli.cmd_org(cfg, ["isolation", "acme", "--fleet", "f1", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["orgs"][0]
    assert row["root"] is True and row["net"] == {"mode": "none", "allow": []}
    assert row["from"]["rate"] == "fleet" and row["from"]["down"] == "fleet"
    assert dbcli.cmd_org(cfg, [*run, "root=", "tools=", "rate="]) == 0  # empty drops the field
    assert isolation.effective_sandbox(cfg, "acme", "f1")["tools"] == []
    capsys.readouterr()
    assert dbcli.cmd_org(cfg, [*run, "root=off"]) == 0
    assert "root=off" in capsys.readouterr().out
    # a non-default net shows in the line
    _set(cfg, "fleet", "f1", {"state": "on"}, key="isolation")
    settings.set_value(cfg, "fleet", "f1", "net", {"mode": "web-vpn", "allow": []})
    dbcli.cmd_org(cfg, ["isolation", "acme", "--fleet", "f1"])
    assert "net=web-vpn" in capsys.readouterr().out


@pytest.mark.parametrize(
    "arg",
    [
        "tools=rm -rf /",  # free text
        "tools=build,nope",  # unknown name
        "tools=;",  # nothing usable
        "root=maybe",
        "rate=0",
        "rate=ten",
        "conns=-1",
        "down=5T",
        "up=0",
        "up=",  # handled below as drop; here a bogus key is the failure
    ][:-1],
)
def test_iso_22_catalog_and_limit_inputs_are_checked(tmp_path, monkeypatch, arg):
    _human(monkeypatch)
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    key = arg.split("=")[0]
    why = "root must be on or off" if key == "root" else f"set-isolation: {key}= (takes|is)"
    with pytest.raises(CctError, match=why):
        dbcli.cmd_org(cfg, ["set-isolation", "acme", arg])
    assert isolation.load(cfg) == {}


PROFILE_LOOSEN = [
    (["root=on"], "turns root on"),
    (["tools=sqlite,build,media"], "adds tool media"),
    (["tools=build,media"], "adds tool media"),  # swapping one for another still adds
    (["rate=120"], "raises rate 60->120"),
    (["hostrate=21"], "raises hostrate 20->21"),
    (["conns=17"], "raises conns 16->17"),
    (["down=3G"], "raises down 2G->3G"),
    (["up=300M"], "raises up 200M->300M"),
]


@pytest.mark.parametrize(("args", "why"), PROFILE_LOOSEN)
def test_iso_24_an_agent_may_not_loosen_the_profile(tmp_path, monkeypatch, args, why):
    cfg = _cell(tmp_path, monkeypatch, "under an agent", tools=["sqlite", "build"])
    before = isolation.load(cfg)
    with pytest.raises(CctError, match="only the human may do that"):
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", *args])
    assert isolation.load(cfg) == before
    (row,) = _audit_rows(cfg)
    assert (row["by"], row["verdict"]) == ("agent", "refused") and why in row["loosens"]


def test_iso_25_an_agent_may_tighten_the_profile_and_the_human_loosens(tmp_path, monkeypatch):
    cfg = _cell(
        tmp_path, monkeypatch, "under an agent", root=True, tools=["sqlite", "build"], rate=90
    )
    f1 = ["set-isolation", "acme", "--fleet", "f1"]
    for args in (["root=off"], ["tools=sqlite"], ["rate=30", "down=1G"], ["tools="]):
        assert dbcli.cmd_org(cfg, [*f1, *args]) == 0
    rows = _audit_rows(cfg)
    assert [(r["by"], r["verdict"]) for r in rows] == [("agent", "ok")] * 4
    assert not any("loosens" in r for r in rows)
    # dropping a limit back to the default is a raise from 30, so it is refused for an agent
    with pytest.raises(CctError, match="raises rate 30->60"):
        dbcli.cmd_org(cfg, [*f1, "rate="])
    _human(monkeypatch)
    assert dbcli.cmd_org(cfg, [*f1, "root=on", "tools=media", "rate=200"]) == 0
    last = _audit_rows(cfg)[-1]
    assert (last["by"], last["verdict"]) == ("unverified", "ok")
    assert "turns root on" in last["loosens"] and "adds tool media" in last["loosens"]


def test_iso_26_net_loosening_is_human_only_and_narrowing_is_free(tmp_path, monkeypatch):
    from cct import egressbroker as eb

    cfg = _cell(tmp_path, monkeypatch, "under an agent")  # a cell, caller is an agent
    allow = "allow=a.io:443"
    for args in (["allowlist", allow], ["web-vpn"], ["full"]):
        with pytest.raises(CctError, match="only the human may do that"):
            eb.command(cfg, "set-net", ["acme", *args], False, fleet="f1")
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "web-vpn", allow], False, fleet="f1")
    assert eb.effective(cfg, "acme", "f1")["mode"] == "web-vpn"
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match="puts the stored hosts"):  # web-vpn did not use the list
        eb.command(cfg, "set-net", ["acme", "allowlist"], False, fleet="f1")
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "allowlist"], False, fleet="f1")
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match=r"adds b\.io:443"):
        eb.command(
            cfg, "set-net", ["acme", "allowlist", "allow=a.io:443,b.io:443"], False, fleet="f1"
        )
    eb.command(cfg, "set-net", ["acme", "none"], False, fleet="f1")
    # web-vpn is human-only even for a fleet that is no cell; unchanged web-vpn counts too
    with pytest.raises(CctError, match="only the human may do that"):
        eb.command(cfg, "set-net", ["acme", "web-vpn"], False, fleet="f9")
    _human(monkeypatch)
    eb.command(cfg, "set-net", ["acme", "web-vpn"], False, fleet="f9")
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match="sets egress to web-vpn"):
        eb.command(cfg, "set-net", ["acme", "web-vpn"], False, fleet="f9")
    # the broker treats web-vpn as unknown: fail closed
    assert eb.decide({"mode": "web-vpn"}, "a.io", 443, ["8.8.8.8"])[0] == []


def test_iso_27_cell_profile_prints_lines_and_runs_nothing(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert dbcli.cmd_org(cfg, ["cell-profile", "show"]) == 0
    assert "locked, builder, web-vpn" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["cell-profile", "show", "web-vpn", "acme", "--fleet", "f1"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "cct org set-isolation acme --fleet f1 root=on",
        "cct org set-net acme --fleet f1 web-vpn",
    ]
    assert dbcli.cmd_org(cfg, ["cell-profile", "show", "locked"]) == 0
    assert (
        "set-isolation <org> root=off tools=- rate=60 hostrate=20 conns=16 down=2G up=200M"
        in capsys.readouterr().out
    )
    assert dbcli.cmd_org(cfg, ["cell-profile", "show", "builder"]) == 0
    assert "allow=@pkg-mirrors" in capsys.readouterr().out
    assert isolation.load(cfg) == {}  # nothing was written
    usage = r"cell-profile: show \[locked\|builder\|web-vpn\|browser\]"
    for bad, why in (
        (["cell-profile"], usage),
        (["cell-profile", "run"], usage),
        (["cell-profile", "show", "root"], "'root' is not one of"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, bad)


def test_iso_27b_the_locked_preset_really_locks_what_the_org_set(tmp_path, capsys, monkeypatch):
    """SHOULD 7: `tools=-` is an explicit NO tools and the limits are the defaults again."""
    _human(monkeypatch)
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _set(cfg, "org", "acme", {"root": True, "tools": ["sqlite"], "rate": 500, "up": 1 << 30})
    assert isolation.effective_sandbox(cfg, "acme", "f1")["tools"] == ["sqlite"]  # inherited
    assert dbcli.cmd_org(cfg, ["cell-profile", "show", "locked", "acme", "--fleet", "f1"]) == 0
    line = capsys.readouterr().out.splitlines()[0].split()[2:]
    assert line[:2] == ["set-isolation", "acme"] and "tools=-" in line
    assert dbcli.cmd_org(cfg, [*line[: 1 + 1], *line[2:]]) == 0
    assert "tools=-" in capsys.readouterr().out  # the stored row shows the explicit marker
    eff = isolation.effective_sandbox(cfg, "acme", "f1")
    assert (eff["root"], eff["tools"], eff["from"]["tools"]) == (False, [], "fleet")
    assert {k: eff[k] for k in D} == D
    # an empty `tools=` still only drops the field (inherit); `tools=-` is the marker, never a name
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "tools="]) == 0
    assert isolation.effective_sandbox(cfg, "acme", "f1")["tools"] == ["sqlite"]


def test_iso_28_status_counts_setuid_and_nouser_files_of_a_root_cell(tmp_path, capsys, monkeypatch):
    import pwd

    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    _set(cfg, "fleet", "f1", {"state": "on", "root": True})
    proj = isolation.project_dir(cfg, "acme", "f1")
    os.makedirs(os.path.join(proj, "sub"))
    for name, mode in (("plain", 0o644), ("sub/suid", 0o4755), ("sgid", 0o2755)):
        path = os.path.join(proj, name)
        open(path, "w").close()
        os.chmod(path, mode)
    os.symlink("/nonexistent", os.path.join(proj, "dangling"))
    assert isolation.foreign_files(proj) == 2  # the setuid and the setgid file only
    run = ["isolation", "acme", "--fleet", "f1"]
    assert dbcli.cmd_org(cfg, run) == 0
    assert "[2 setuid/setgid/nouser files in the project]" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, [*run, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["orgs"][0]["foreign_files"] == 2

    def no_such_user(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", no_such_user)  # every file now belongs to nobody known
    assert isolation.foreign_files(proj) == 6  # root + sub + 3 files + the link
    # a clean root cell, a cell with root off, and an org-level view print no note
    monkeypatch.undo()
    for f in ("sgid", "sub/suid"):
        os.chmod(os.path.join(proj, f), 0o644)
    assert dbcli.cmd_org(cfg, run) == 0
    assert "setuid" not in capsys.readouterr().out
    _set(cfg, "fleet", "f1", {"state": "on", "root": False})
    os.chmod(os.path.join(proj, "plain"), 0o4755)
    assert dbcli.cmd_org(cfg, run) == 0 and "setuid" not in capsys.readouterr().out
    assert (
        dbcli.cmd_org(cfg, ["isolation", "acme"]) == 0 and "setuid" not in capsys.readouterr().out
    )


def _two_orgs(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    for org in ("acme", "other"):
        orgs.add_org_file(cfg, org)
    orgs.add_fleet(cfg, "acme", "f1")
    _human(monkeypatch, "under an agent")
    return cfg


def test_iso_28_a_model_change_on_a_box_that_is_on_is_a_loosening(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch, "under an agent", model="openrouter")
    f1 = ["set-isolation", "acme", "--fleet", "f1"]
    for args in (["model=local"], ["model="]):  # `model=` drops the field: same model here
        if args == ["model="]:
            assert dbcli.cmd_org(cfg, [*f1, *args]) == 0
            continue
        with pytest.raises(CctError, match="changes the model openrouter -> local"):
            dbcli.cmd_org(cfg, [*f1, *args])
    with pytest.raises(CctError, match="changes the model"):  # the org's model, inherited below
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "model=local"])
    # no box, no key and route to move: free
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f2", "model=local"]) == 0
    _human(monkeypatch)
    assert dbcli.cmd_org(cfg, [*f1, "model=local"]) == 0


def test_iso_29_a_fleet_is_judged_under_its_own_org(tmp_path, monkeypatch):
    cfg = _two_orgs(tmp_path, monkeypatch)
    _set(cfg, "org", "acme", {"state": "on"})
    with pytest.raises(CctError, match="is not in org other"):
        dbcli.cmd_org(cfg, ["set-isolation", "other", "--fleet", "f1", "off"])
    # a fleet the registry does not know is judged under every org
    with pytest.raises(CctError, match="removes the box"):
        dbcli.cmd_org(cfg, ["set-isolation", "other", "--fleet", "ghost", "off"])
    assert dbcli.cmd_org(cfg, ["set-isolation", "other", "--fleet", "ghost", "fetch=off"]) == 0
    assert isolation.scope_orgs(cfg, "other", "ghost", "x") == ["other", "acme"]
    assert isolation.fleet_rows(cfg, isolation.load(cfg), "acme") == ["ghost"]


def test_iso_30_an_on_that_moves_a_fleet_to_a_broader_cell_is_human_only(tmp_path, monkeypatch):
    cfg = _cell(tmp_path, monkeypatch, "under an agent")  # f1 has its own cell
    _set(cfg, "fleet", "f2", {"state": "on"})
    org_on = ["set-isolation", "acme", "on"]
    with pytest.raises(CctError, match="only the human") as e:
        dbcli.cmd_org(cfg, org_on)
    assert "moves fleet f1 from its own cell acme/f1 to the whole-org cell acme" in str(e.value)
    assert "moves fleet f2 from its own cell acme/f2" in str(e.value)
    assert isolation.effective_sandbox(cfg, "acme", "f1")["cell"] == "acme/f1"
    assert _audit_rows(cfg)[-1]["verdict"] == "refused"
    _human(monkeypatch)
    assert dbcli.cmd_org(cfg, org_on) == 0
    assert isolation.effective_sandbox(cfg, "acme", "f1")["cell"] == "acme"


def test_iso_31_leaving_the_org_box_for_an_own_cell_is_judged_by_its_egress(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _set(cfg, "org", "acme", {"kind": "container"}, "runner")
    _set(cfg, "fleet", "f1", {"mode": "allowlist", "allow": ["a.io:443"]}, "net")
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match=r"moves fleet f1 to cell acme/f1, which adds a\.io:443"):
        dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f1", "on"])
    # no wider egress than the org's: one folder instead of all of them, free
    assert dbcli.cmd_org(cfg, ["set-isolation", "acme", "--fleet", "f2", "on"]) == 0


def test_iso_32_net_loosens_names_added_and_carried_hosts():
    def why(old, new, a=("a.io:443",), b=("a.io:443",)):
        return isolation.net_loosens(
            {"mode": old, "allow": list(a)}, {"mode": new, "allow": list(b)}
        )

    assert why("none", "none", a=()) == ["adds a.io:443 to the egress allowlist"]
    for mode in ("allowlist", "web-vpn", "full"):
        carried = f"puts the stored hosts a.io:443 in force under {mode}"
        assert why("none", mode) == [f"widens egress none -> {mode}", carried]
    # web-vpn does not use the list, so leaving it for the allowlist opens the hosts
    assert why("web-vpn", "allowlist") == [
        "puts the stored hosts a.io:443 in force under allowlist"
    ]
    for old, new in (("allowlist", "allowlist"), ("full", "allowlist"), ("web-vpn", "none")):
        assert why(old, new) == []  # tightening, or no change
    assert why("allowlist", "allowlist", b=()) == []


def test_iso_33_a_file_gone_mid_walk_is_skipped_not_a_crash(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "kept").write_text("x")
    real_walk = os.walk

    def walk_with_ghost(top):
        for here, dirs, files in real_walk(top):
            yield here, dirs, [*files, "vanished"]  # listed, but deleted before the lstat

    monkeypatch.setattr(os, "walk", walk_with_ghost)
    assert isolation.foreign_files(str(proj)) == 0


def test_iso_34_fleet_without_org_means_the_fleets_owner(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    for org, fleet in (("acme", "f1"), ("beta", "f2")):
        orgs.add_org_file(cfg, org)
        orgs.add_fleet(cfg, org, fleet)
    assert dbcli.cmd_org(cfg, ["isolation", "--fleet", "f1", "--json"]) == 0
    assert [r["org"] for r in json.loads(capsys.readouterr().out)["orgs"]] == ["acme"]
    assert dbcli.cmd_org(cfg, ["isolation"]) == 0  # no fleet: still every org
    assert {r.split()[0] for r in capsys.readouterr().out.splitlines()} == {"acme", "beta"}
    with pytest.raises(CctError, match="needs an org"):
        dbcli.cmd_org(cfg, ["isolation", "--fleet", "nofleet"])


def test_iso_35_cell_name_covers_the_cell_and_egress_files_keep_their_names(tmp_path, monkeypatch):
    from cct import egressbroker

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(orgs, "folder_of", lambda _cfg, _org: "Career Dir")
    want = isolation.cell_slug("career-dir", "f1")
    assert isolation.cell_name(cfg, "Career-Org", "f1") == want
    assert isolation.cell_root(cfg, "Career-Org", "f1").endswith("/" + want)
    assert os.path.basename(isolation.image_stamp_path(cfg, "Career-Org", "f1")) == want + ".image"
    assert egressbroker.sock_dir(cfg, "Career-Org", "f1").endswith("/egress-sock/" + want)


@pytest.mark.parametrize(
    ("org", "fleet"),
    [
        ("acme", ""),
        ("acme", "f1"),
        ("Career-Org", "Night Shift"),
        ("Friends&Family", "kids_2"),
        ("lab-rng", "a-very-long-fleet-name-past-the-cap"),
        ("Beta Org", "f1"),
    ],
)
def test_iso_36_egress_file_names_stay_byte_for_byte(tmp_path, org, fleet):
    """A live cell must keep its byte counters and audit log across a deploy: the egress file
    names are the org NAME's slug (as before the one-helper change), for every file kind."""
    from cct import egressbroker, exitguard

    cfg = _cfg(tmp_path)
    old = isolation.cell_slug(org, fleet)
    egress = os.path.join(cfg.cct_dir, "egress")
    assert egressbroker.log_path(cfg, org, fleet) == os.path.join(egress, old + ".log")
    assert egressbroker.budget_path(cfg, org, fleet) == os.path.join(egress, old + ".budget.json")
    assert egressbroker.req_path(cfg, org, fleet) == os.path.join(egress, old + ".req.jsonl")
    assert exitguard.state_path(cfg, org, fleet) == os.path.join(egress, old + ".guard.json")
