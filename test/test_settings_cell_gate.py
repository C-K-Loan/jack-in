"""Fable review MUST-FIX 1 / SHOULD 3: the generic settings writers cannot touch a cell's keys."""

import contextlib
import io
import json
import os
import pwd
from pathlib import Path

import pytest
from test_db import _fake_ssh, _on_env, _primary_env
from test_dbsmall import _cfg as _dbcfg
from test_dbsmall import _import, _json_file
from test_isolation import _cfg, _human
from test_mdl import _chain

from cct import dbcli, isolation, orgs, provenance, settings
from cct import egressbroker as eb
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

PROBES = [  # the reviewer's probe, verbatim, plus the per-agent row and the org scope
    (["--fleet", "f1", "net", '{"mode":"full","allow":[]}', "--json"], "cct org set-net"),
    (["--fleet", "f1", "isolation", '{"state":"off"}', "--json"], "cct org set-isolation"),
    (["--fleet", "f1", "isolation@bob", '{"state":"off"}', "--json"], "cct org set-isolation"),
    (["--org", "acme", "net", '{"mode":"full"}', "--json"], "cct org set-net"),
    (["--fleet", "f1", "runner", '{"kind":"scope"}', "--json"], "cct org set-runner"),
    (["--org", "acme", "limits", '{"pids":99999}', "--json"], "cct org set-limits"),
    (["--org", "acme", "sandbox", '{"mode":"off"}', "--json"], "cct org set-sandbox"),
]


@pytest.mark.parametrize(("args", "verb"), PROBES)
def test_scg_01_generic_set_of_a_cell_key_is_refused(tmp_path, monkeypatch, args, verb):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    for who in ("under an agent", ""):  # even the human is pointed at the audited verb
        _human(monkeypatch, who)
        with pytest.raises(CctError, match=verb) as e:
            settings.command(cfg, _argv(args))
        assert e.value.exit_code == EXIT_BLOCKED
    assert settings.rows(cfg) == []  # nothing written


def _argv(args):
    scope, key, value, flag = args[:2], args[2], args[3], args[4]
    return [*scope, "set", key, value, flag]


def test_scg_02_other_keys_and_the_real_verbs_still_work(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    assert settings.command(cfg, ["--fleet", "f1", "set", "model", "x"]) == 0
    assert settings.command(cfg, ["--fleet", "f1", "set", "isolationist", "x"]) == 0
    assert settings.command(cfg, ["--fleet", "f1", "set", "network", "x"]) == 0
    capsys.readouterr()
    _human(monkeypatch)
    assert eb.command(cfg, "set-net", ["acme", "full"], False, fleet="f1") == 0
    assert isolation.guarded_verb("model") == ""


def test_scg_02b_the_devices_key_is_gated_too(tmp_path):
    """The devices plugin's grant key: a generic settings write is refused, named verb only."""
    cfg = _cfg(tmp_path)
    assert isolation.guarded_verb("devices") == "cct devices grant"
    with pytest.raises(CctError, match="use `cct devices grant`"):
        isolation.refuse_generic("devices")


def test_scg_02c_db_import_cannot_switch_the_command_sandbox_off(iso, monkeypatch):
    """The import door: refused with nothing changed; the human's way is the named verb."""
    from cct import db, dbcli, sandbox

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    orgs.add_org_file(cfg, "acme")
    settings.set_value(cfg, "org", "acme", "sandbox", {"mode": "on"})
    before = settings.rows(cfg)
    row = {"scope_kind": "org", "scope": "acme", "key": "sandbox", "value": {"mode": "off"}}
    src = _json_file(iso.agent_root + "/sandbox-in.json", {"v": 1, "settings": [row]})
    r = _import(iso, cfg, "settings", src, "--apply", check=EXIT_BLOCKED)
    assert "cct org set-sandbox" in r.stderr
    assert settings.rows(cfg) == before and sandbox.enabled(cfg, "acme")
    _human(monkeypatch)
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "off"]) == 0
    assert not sandbox.enabled(cfg, "acme")


def test_scg_03_db_import_cannot_add_or_change_a_cell_key(iso):
    cfg = _dbcfg(iso, "settings")
    from cct import db

    db.init(cfg)
    iso.run("settings", "set", "model", "m", "--fleet", "f1", env=cfg.env, check=0)
    row = {"scope_kind": "fleet", "scope": "f1", "key": "net", "value": {"mode": "full"}}
    free = {"scope_kind": "fleet", "scope": "f1", "key": "model", "value": "m2"}
    src = _json_file(iso.agent_root + "/settings-in.json", {"v": 1, "settings": [free, row]})
    r = _import(iso, cfg, "settings", src, "--apply", check=EXIT_BLOCKED)
    assert "cct org set-net" in r.stderr
    got = json.loads(iso.run("settings", "ls", env=cfg.env, check=0).stdout)
    assert [g["key"] for g in got] == ["model"] and got[0]["value"] == "m"  # nothing applied
    # an unchanged cell row round-trips (an export fed back in is not a change)
    settings.set_value(cfg, "fleet", "f1", "net", row["value"])
    _import(iso, cfg, "settings", src, "--apply", check=0)
    got = json.loads(iso.run("settings", "ls", env=cfg.env, check=0).stdout)
    assert {g["key"]: g["value"] for g in got} == {"model": "m2", "net": row["value"]}


def test_scg_04_set_net_gates_a_fleet_with_a_cell_user_even_before_isolation_is_on(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _human(monkeypatch, "under an agent")
    assert not isolation.enabled(cfg, "acme", "f1")
    # no cell user: free, as before
    monkeypatch.setattr(pwd, "getpwnam", lambda n: (_ for _ in ()).throw(KeyError(n)))
    assert eb.command(cfg, "set-net", ["acme", "none"], False, fleet="f1") == 0
    assert eb.command(cfg, "set-net", ["acme", "none"], False) == 0  # an org write: no fleet
    seen = []
    monkeypatch.setattr(pwd, "getpwnam", lambda n: seen.append(n) or object())
    with pytest.raises(CctError, match="only the human may do that"):
        eb.command(cfg, "set-net", ["acme", "full"], False, fleet="f1")
    assert seen == ["cct-org-acme--f1"]
    assert eb.effective(cfg, "acme", "f1")["mode"] == "none"
    # a widening on a fleet that is no cell at all is gated and audited too (E2E SHOULD 3)
    monkeypatch.setattr(pwd, "getpwnam", lambda n: (_ for _ in ()).throw(KeyError(n)))
    with pytest.raises(CctError, match="only the human may do that"):
        eb.command(cfg, "set-net", ["acme", "full"], False, fleet="f1")
    assert eb.effective(cfg, "acme", "f1")["mode"] == "none"


def test_scg_05_the_import_check_in_process(iso):
    from cct import db, dbsmall

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    free = {"scope_kind": "fleet", "scope": "f1", "key": "model", "value": 1}
    cell = {"scope_kind": "fleet", "scope": "f1", "key": "isolation@bob", "value": {"state": "on"}}
    with contextlib.closing(dbsmall.open_store(cfg)) as con:
        dbsmall._refuse_cell_keys(con, {"settings": [free]})
        with pytest.raises(CctError, match="set-isolation"):
            dbsmall._refuse_cell_keys(con, {"settings": [free, cell]})
    settings.set_value(cfg, "fleet", "f1", "isolation@bob", cell["value"])
    with contextlib.closing(dbsmall.open_store(cfg)) as con:  # a store is a snapshot: reopen
        dbsmall._refuse_cell_keys(con, {"settings": [cell]})


def test_scg_06_an_import_op_from_an_older_host_is_refused_where_it_is_applied(iso):
    """The importer's check runs on the sending host; the primary asks again."""
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)

    def send(key, value):
        row = {"scope_kind": "fleet", "scope": "f1", "key": key, "value": value}
        body = json.dumps({"v": 1, "settings": [row]})
        return db.apply(cfg, [db.make_op(cfg, "settings", "import", {"body": body}, writer="old")])

    got = send("isolation", {"state": "off"})[0]
    assert got["outcome"] == db.REFUSED and "set-isolation" in got["detail"]
    assert send("model", "m")[0]["outcome"] == db.APPLIED
    assert [r["key"] for r in settings.rows(cfg)] == ["model"]


def _ops(cfg, *rows):
    from cct import db

    made = [db.make_op(cfg, "settings", "set", r, writer="t") for r in rows]
    return "".join(json.dumps(op) + "\n" for op in made)


def _row(key, value, scope="f1"):
    return {"scope_kind": "fleet", "scope": scope, "key": key, "value": value}


def _judged(cfg, row):
    """`row` as a replica ships it: with the judgement of the rows it was typed against."""
    from cct import dbsmall

    return {**row, "judged": dbsmall.judged(settings.rows(cfg), orgs.registry_doc(cfg)[0])}


def _apply_stdin(cfg, monkeypatch, text):
    from cct import dbcli

    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return dbcli.cmd_db(cfg, ["apply", "--stdin"])


def _admitted(monkeypatch):
    """The verb's own gate (test_db_apply_gate_*) lets the caller in: what is judged per op."""
    from cct import dbcli

    monkeypatch.setattr(dbcli, "_raw_ops_refusal", lambda cfg: "")


def _rows_audited(cfg):
    path = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


@pytest.mark.parametrize(
    "key", ["sandbox", "net", "private", "limits", "runner", "isolation@bob", "devices"]
)
def test_scg_07_a_raw_op_on_a_gated_key_is_the_humans(iso, monkeypatch, key):
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    monkeypatch.setattr(isolation, "_hop", lambda c: "")
    text = _ops(cfg, _row("model", "m"), _row(key, {"on": False}))
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match=r"cct db apply: refused.*only the human") as e:
        _apply_stdin(cfg, monkeypatch, text)
    assert e.value.exit_code == EXIT_BLOCKED and isolation.guarded_verb(key) in str(e.value)
    assert settings.rows(cfg) == []  # the free op of the batch did not go in either
    row = _rows_audited(cfg)[-1]
    assert (row["verb"], row["scope"], row["verdict"]) == ("db apply", "fleet f1", "refused")
    assert row["to"] == [_row(key, {"on": False})]
    _human(monkeypatch)
    assert _apply_stdin(cfg, monkeypatch, text) == 0
    assert {r["key"] for r in settings.rows(cfg)} == {"model", key}
    assert _rows_audited(cfg)[-1]["verdict"] == "ok"


def test_scg_08_free_ops_ask_nobody_and_a_broken_one_is_the_validators(iso, monkeypatch):
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    _human(monkeypatch, "under an agent")
    _admitted(monkeypatch)
    assert _apply_stdin(cfg, monkeypatch, _ops(cfg, _row("model", "m"))) == 0
    with pytest.raises(CctError, match="no args object"):
        _apply_stdin(cfg, monkeypatch, _ops(cfg, "junk"))
    assert _rows_audited(cfg) == []


def test_scg_09_a_replicas_hop_was_judged_where_it_was_typed(iso, monkeypatch):
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    _human(monkeypatch, "no controlling terminal")
    monkeypatch.setattr(isolation, "_hop", lambda c: "relay")
    _admitted(monkeypatch)
    assert (
        _apply_stdin(cfg, monkeypatch, _ops(cfg, _judged(cfg, _row("private", {"on": True})))) == 0
    )
    assert [r["key"] for r in settings.rows(cfg)] == ["private"]
    row = _rows_audited(cfg)[-1]
    assert (row["by"], row["verdict"], row["scope"]) == ("relay", "ok", "fleet f1")


def test_scg_10_the_hop_is_known_by_the_relay_rule_not_by_the_environment(iso, monkeypatch):
    from cct import modelswitch

    monkeypatch.setattr(provenance, "ssh_from_here", lambda: False)
    cfg = _dbcfg(iso, "settings")
    seen, verdict = [], ["an agent pane"]
    monkeypatch.setattr(
        modelswitch, "_human_gate", lambda c, w: seen.append(c.env) or (verdict[0], "legacy", {})
    )
    assert isolation._hop(cfg) == ""
    verdict[0] = ""
    assert isolation._hop(cfg) == "relay"
    assert [e["CCT_ROUTED"] for e in seen] == ["1", "1"] and "CCT_ROUTED" not in cfg.env


SSH_ENV = {"SSH_CONNECTION": "192.0.2.7 40000 192.0.2.1 22", "SSH_CLIENT": "192.0.2.7 40000 22"}
# above any pid_max: the fake ancestors are never a pid of ours
_SSHD, _SSHD_ROOT = (1 << 22) + 4242, (1 << 22) + 4243
HOP = {
    "parents_extra": {os.getpid(): (_SSHD, "?"), _SSHD: (_SSHD_ROOT, "?"), _SSHD_ROOT: (1, "?")},
    "comms": {_SSHD: "sshd", _SSHD_ROOT: "sshd"},
}


@pytest.mark.parametrize(
    ("shape", "from_here", "passes"),
    [
        ({"server_pid": 7000}, False, False),  # inside a cct session on the primary
        ({}, False, False),  # setsid / systemd-run: shed the pane, no sshd either
        ({**HOP, "uids": {}}, False, False),  # an "sshd" the agent named itself, no root above it
        ({**HOP, "uids": {_SSHD_ROOT: 0}}, True, False),  # `ssh localhost` from a session
        ({**HOP, "uids": {_SSHD_ROOT: 0}}, False, True),  # a replica
    ],
)
def test_scg_11_only_a_hop_from_another_host_is_the_relay(
    iso, monkeypatch, shape, from_here, passes
):
    """The real check over a faked process tree; the ssh variables are set every time."""
    from cct import db

    cfg = _dbcfg(iso, "settings", **SSH_ENV, SSH_TTY="/dev/pts/9", CCT_ROUTED="1")
    for k, v in SSH_ENV.items():
        monkeypatch.setenv(k, v)
    db.init(cfg)
    _chain(monkeypatch, **shape)
    monkeypatch.setattr(provenance, "_exe_is_sshd", lambda pid: True)
    monkeypatch.setattr(
        provenance, "_read_text", lambda p: "sshd" if p in SSHD_COMMS and "uids" in shape else ""
    )
    monkeypatch.setattr(provenance, "ssh_from_here", lambda: from_here)
    text = _ops(cfg, _row("sandbox", {"mode": "off"}))
    if passes:
        assert _apply_stdin(cfg, monkeypatch, text) == 0
        assert _rows_audited(cfg)[-1]["by"] == "relay"
        return
    with pytest.raises(CctError, match="only the human may do that") as e:
        _apply_stdin(cfg, monkeypatch, text)
    assert e.value.exit_code == EXIT_BLOCKED and settings.rows(cfg) == []
    assert ("an ssh from this host to itself is open" in str(e.value)) is from_here
    assert _rows_audited(cfg)[-1]["verdict"] == "refused"


SSHD_CONFIG = """#Port 1
Port 2222
port "2223"
ListenAddress 0.0.0.0:2224
ListenAddress [::]:2225
ListenAddress ::
"""
SSHD_COMMS = (f"/proc/{_SSHD}/comm", f"/proc/{_SSHD_ROOT}/comm")
HEAD = "  sl  local_address rem_address   st\n"


def _conn(remote, port=22, state="01"):
    return f"{HEAD}   0: 010200C0:{port:04X} {remote}:9C40 {state} 0:0 0:0 0 0 0 1\n"


HERE, HERE6 = "0100007F", "0000000000000000FFFF00000100007F"  # 127.0.0.1, and v4-mapped
AWAY = "070200C0"  # 192.0.2.7: a documentation address, never this host's


@pytest.mark.parametrize(
    ("tcp", "tcp6", "want"),
    [
        (_conn(AWAY), HEAD, False),
        (_conn(HERE), HEAD, True),
        (HEAD, _conn(HERE6), True),
        (HEAD, _conn("000080FE000000000000000001000000"), True),  # link-local: cannot be told
        (_conn(HERE, state="08"), HEAD, True),  # the client is gone, its sshd is still held
        (_conn(HERE, state="06"), HEAD, False),
        (_conn(HERE, state="0A"), HEAD, False),
        (_conn(HERE, port=5432), HEAD, False),  # not sshd
        (_conn(HERE, port=2222), HEAD, True),  # sshd_config's own ports, however written
        (_conn(HERE, port=2223), HEAD, True),
        (_conn(HERE, port=2224), HEAD, True),
        (_conn(HERE, port=2225), HEAD, True),
        (_conn(HERE, port=1), HEAD, False),  # a comment
        ("", "", True),  # no table: never proven remote
    ],
)
def test_scg_12_an_ssh_from_this_host_to_itself_is_seen(monkeypatch, tcp, tcp6, want):
    files = {"/etc/ssh/sshd_config": SSHD_CONFIG}
    files.update({"/proc/net/tcp": tcp, "/proc/net/tcp6": tcp6})
    monkeypatch.setattr(provenance, "_read_text", lambda p: files.get(p, ""))
    assert provenance.ssh_from_here() is want


def test_scg_13_the_table_is_read_before_the_ancestors(iso, monkeypatch):
    """Read last, an agent could stop its own cct in between, close its ssh, and go on."""
    from cct import modelswitch

    order = []
    monkeypatch.setattr(provenance, "ssh_from_here", lambda: bool(order.append("table")))
    monkeypatch.setattr(
        modelswitch, "_human_gate", lambda c, w: order.append("tree") or ("", "legacy", {})
    )
    assert isolation._hop(_dbcfg(iso, "settings")) == "relay" and order == ["table", "tree"]


def _primary(cfg):
    """A new primary with org acme and its fleet f1, nothing in a cell yet."""
    from cct import db

    db.init(cfg)
    assert dbcli.cmd_org(cfg, ["add", "acme"]) == 0
    assert dbcli.cmd_org(cfg, ["move-fleet", "f1", "acme"]) == 0


def _off(cfg):
    return isolation.command(cfg, "set-isolation", ["acme", "off"], "f1", False)


def test_scg_14_a_loosening_judged_by_an_old_copy_is_refused_at_the_primary(iso, monkeypatch):
    """The replica says the cell is off already, so nobody is asked: the primary still says no."""
    from cct import db

    iso.env["CCT_DB_STORES"] = "orgs,settings"
    primary = Config.from_env(_primary_env(iso))
    _primary(primary)
    here = Config.from_env(_on_env(iso, _fake_ssh(iso)))
    shim = Path(iso.state_dir, "hop-bin", "cct")  # the primary's cct behind the fake ssh
    patch = "from cct import isolation\nisolation._hop = lambda cfg: 'relay'\n"
    shim.write_text(shim.read_text().replace("runpy.run_path(", patch + "runpy.run_path("))
    db.pull(here)  # before the cell is on: this copy is what a caller could also plant
    settings.set_value(primary, "fleet", "f1", "isolation", {"state": "on"})
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match=r"judged it by other settings.*cct db pull"):
        _off(here)
    assert isolation.enabled(primary, "acme", "f1")
    db.pull(here)
    with pytest.raises(CctError, match="only the human may do that"):  # now the gate sees it
        _off(here)
    _human(monkeypatch)
    assert _off(here) == 0
    assert not isolation.enabled(primary, "acme", "f1")
    row = settings.rows(primary)[0]
    assert set(row) == {"scope_kind", "scope", "key", "value"}  # the judgement is not stored


def test_scg_15_a_planted_org_registry_does_not_judge_a_real_fleet(iso, tmp_path, monkeypatch):
    cfg = _dbcfg(iso, "orgs,settings")
    _primary(cfg)
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "on"})
    mine = Config.from_env(
        {
            **cfg.env,
            "CCT_DB_STORES": "settings",
            "CCT_DB_DIR": cfg.db_dir,
            "CCT_DIR": str(tmp_path / "planted"),
        }
    )
    orgs.add_org_file(mine, "decoy")
    _human(monkeypatch, "under an agent")
    with pytest.raises(CctError, match="judged it by other settings or orgs"):
        isolation.command(mine, "set-isolation", ["decoy", "off"], "f1", False)
    assert isolation.enabled(cfg, "acme", "f1")


def test_scg_16_a_cell_key_without_a_judgement_is_refused(iso):
    from cct import db

    cfg = _dbcfg(iso, "orgs,settings")
    _primary(cfg)

    def send(key, **more):
        args = {"scope_kind": "fleet", "scope": "f1", "key": key, "value": {"state": "off"}, **more}
        return db.apply(cfg, [db.make_op(cfg, "settings", "set", args, writer="old")])[0]

    for more in ({}, {"judged": "x"}, {"judged": {}}):
        got = send("isolation", **more)
        assert got["outcome"] == db.REFUSED and "cct org set-isolation" in got["detail"]
    assert send("model")["outcome"] == db.APPLIED  # a free key needs none
    assert [r["key"] for r in settings.rows(cfg)] == ["model"]


@pytest.mark.parametrize("extra", [{}, {"human": True}])
def test_scg_17_a_hop_op_without_a_judgement_is_refused(iso, monkeypatch, capsys, extra):
    """The op says nothing about who typed it: no word of its own skips the check."""
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    _human(monkeypatch, "no controlling terminal")
    monkeypatch.setattr(isolation, "_hop", lambda c: "relay")
    _admitted(monkeypatch)
    _apply_stdin(cfg, monkeypatch, _ops(cfg, {**_row("private", {"on": True}), **extra}))
    assert '"outcome": "refused"' in capsys.readouterr().out
    assert settings.rows(cfg) == []


def test_scg_18_only_the_human_at_db_apply_goes_unjudged(iso, monkeypatch):
    from cct import db

    cfg = _dbcfg(iso, "settings")
    db.init(cfg)
    _human(monkeypatch)
    op = db.make_op(cfg, "settings", "set", _row("private", {"on": True}), writer="t")
    assert db.apply(cfg, [op])[0]["outcome"] == "refused"  # the primary's own queue is judged
    assert _apply_stdin(cfg, monkeypatch, _ops(cfg, _row("private", {"on": True}))) == 0
    assert [r["key"] for r in settings.rows(cfg)] == ["private"]
    assert _rows_audited(cfg)[-1]["verdict"] == "ok"


def test_scg_19_each_row_of_one_write_is_judged_after_the_ones_before_it(iso, monkeypatch):
    """A fleet rename sends several cell keys at once: each meets what the batch wrote before."""
    cfg = _dbcfg(iso, "orgs,settings")
    _primary(cfg)
    rows = [_row("isolation", {"state": "on"}), _row("model", "m"), _row("private", {"on": True})]
    settings.set_rows(cfg, rows)
    assert sorted(r["key"] for r in settings.rows(cfg)) == ["isolation", "model", "private"]
    old = settings.rows(cfg)
    settings.set_value(cfg, "fleet", "f2", "private", {"on": True})
    monkeypatch.setattr(settings, "_rows", lambda c: old)  # a copy from before that write
    with pytest.raises(CctError, match="judged it by other settings"):
        settings.set_rows(cfg, [_row("isolation", {"state": "off"})])
