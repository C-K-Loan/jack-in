"""Cell plumbing (PR 2): a fleet cell has its own user, broker socket, allowlist and log; an org
cell is byte-for-byte what it was. PURE: fake hop, fake DNS/connect, no podman, no sudo."""

import io
import socket
import threading

import pytest
from test_cellscope import _hop

from cct import containerrunner as cr
from cct import egressbroker as eb
from cct import isolation, orgs, runnerplan, settings
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


def _cfg(tmp_path, hop="", **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    # synthetic endpoints: none is shipped as a default (CCT_SANDBOX_LOCAL / _FETCH_ADDR)
    base = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "CCT_TEST_MODE": "1",
        "CCT_SANDBOX_LOCAL": "100.64.0.9:8790",
        "CCT_SANDBOX_FETCH_ADDR": "100.64.0.9:8191",
        **env,
    }
    if hop:
        base["CCT_TEST_CONTAINER_HOP"] = hop
        base["CCT_RUNNER_CONTAINER"] = "on"
    cfg = Config.from_env(base)
    orgs.add_org_file(cfg, "acme")
    return cfg


def test_cel_01_cell_slug_names(tmp_path):
    assert isolation.cell_slug("acme") == "acme"
    assert isolation.cell_slug("acme", "f1") == "acme--f1"
    odd = isolation.cell_slug("acme", "My_Fleet.1")  # not already [a-z0-9-]: hashed
    assert odd != isolation.cell_slug("acme", "my-fleet-1")
    assert odd.startswith("acme--my-fleet-1-")
    long_a = isolation.cell_slug("acme-research", "a-very-long-fleet-name-one")
    long_b = isolation.cell_slug("acme-research", "a-very-long-fleet-name-two")
    assert len(long_a) <= isolation.SLUG_MAX and long_a != long_b
    assert isolation.cell_slug("acme", "___").startswith("acme--f-")  # nothing left to slug


def test_cel_02_cell_fleet_says_which_fleet_owns_the_cell(tmp_path):
    cfg = _cfg(tmp_path)
    assert isolation.cell_fleet(cfg, "acme", "") == ""
    assert isolation.cell_fleet(cfg, "acme", "f1") == ""  # nothing sandboxed
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on"})
    assert isolation.cell_fleet(cfg, "acme", "f1") == "f1"
    assert isolation.cell_fleet(cfg, "acme", "f2") == ""  # the sibling stays in the org's cell
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "on"})
    assert isolation.cell_fleet(cfg, "acme", "f1") == ""  # an inherited `on` shares the org cell


def test_cel_03_org_dirs_fleet_cell_has_its_own_user_and_only_its_project_folder(tmp_path):
    cfg = _cfg(tmp_path)
    org_user, org_dir, _ = cr._org_dirs(cfg, "acme")
    cell_user, cell_dir, cell_home = cr._org_dirs(cfg, "acme", "f1")
    assert org_user == "cct-org-acme" and cell_user == "cct-org-acme--f1"
    assert cell_dir == org_dir + "/f1" and cell_home.endswith("cct-org-acme--f1")


def test_cel_04_broker_socket_allowlist_and_log_are_per_cell(tmp_path):
    cfg = _cfg(tmp_path)
    assert eb.sock_dir(cfg, "acme") != eb.sock_dir(cfg, "acme", "f1")
    assert eb.sock_dir(cfg, "acme", "f1").endswith("/egress-sock/acme--f1")
    assert eb.sock_path(cfg, "acme", "f1").endswith("/acme--f1/proxy.sock")
    settings.set_value(cfg, "org", "acme", "net", {"mode": "full"})
    assert eb.effective(cfg, "acme")["mode"] == "full"
    assert eb.effective(cfg, "acme", "f1") == {"mode": "none", "allow": []}  # not the org's
    settings.set_value(cfg, "fleet", "f1", "net", {"mode": "allowlist", "allow": ["a.io:443"]})
    assert eb.effective(cfg, "acme", "f1") == {"mode": "allowlist", "allow": ["a.io:443"]}


def test_cel_05_a_fleet_cell_broker_enforces_its_own_allowlist(tmp_path):
    import tempfile

    short = tempfile.mkdtemp(prefix="cel")  # a unix socket path is capped at ~100 bytes
    cfg = _cfg(tmp_path, CCT_ROOT=short, CCT_DIR=short)
    settings.set_value(cfg, "org", "acme", "net", {"mode": "full"})
    settings.set_value(cfg, "fleet", "f1", "net", {"mode": "allowlist", "allow": ["ok.io:443"]})
    up_a, _up_b = socket.socketpair()
    path = str(tmp_path / "c.sock")
    srv = eb.Broker(
        path, cfg, "acme", lambda h, p: ["93.184.216.34"], lambda a, p: up_a, fleet="f1"
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for host, want in (("other.io", b"HTTP/1.1 403"), ("ok.io", b"HTTP/1.1 200")):
            c = socket.socket(socket.AF_UNIX)
            c.connect(path)
            c.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
            assert c.recv(100).startswith(want), host
            c.close()
    finally:
        srv.shutdown()
        srv.server_close()
    log = open(f"{cfg.cct_dir}/egress/acme--f1.log", encoding="utf-8").read()
    assert "DENY other.io:443" in log and "ALLOW ok.io:443" in log


def test_cel_06_ensure_and_serve_carry_the_fleet(tmp_path, monkeypatch):
    import tempfile

    import cct.lifecycle as lc

    short = tempfile.mkdtemp(prefix="cel")  # serve() binds a real unix socket under cct_dir
    cfg = _cfg(tmp_path, CCT_ROOT=short, CCT_DIR=short)
    started = []
    monkeypatch.setattr(lc, "_spawn_detached", lambda argv, env: started.append(argv))
    monkeypatch.setattr(eb.time, "sleep", lambda s: None)
    with pytest.raises(CctError, match="did not come up"):
        eb.ensure(cfg, "acme", "f1")
    assert started[0][-4:] == ["egress-serve", "acme", "--fleet", "f1"]
    seen = []
    monkeypatch.setattr(eb.Broker, "serve_forever", lambda self: seen.append(self.fleet))
    assert eb.serve(cfg, "acme", "f1") == 0 and seen == ["f1"]
    from cct import dbcli

    assert dbcli.cmd_org(cfg, ["egress-serve", "acme", "--fleet", "f2"]) == 0
    assert seen == ["f1", "f2"]


def test_cel_07_prepare_and_wrap_use_the_fleet_cell(tmp_path, monkeypatch):
    ensured = []
    monkeypatch.setattr(eb, "ensure", lambda cfg, org, fleet="": ensured.append((org, fleet)))
    hop, log = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    orgs.add_fleet(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "container"], "", False)
    cr.ContainerRunner(cfg).prepare("acme", "f1")  # not isolated: the org's cell, as before
    line = log.read_text().strip()
    assert ensured == [("acme", "")] and "-u cct-org-acme " in line and "seccomp" not in line
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on"})
    log.write_text("")
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    line = log.read_text().strip()
    assert ensured[-1] == ("acme", "f1")
    assert "-u cct-org-acme--f1 " in line and "egress-sock/acme--f1" in line
    assert "seccomp-no-userns.json" in line  # a fleet cell is hardened like a sandbox org
    wrapped = cr.ContainerRunner(cfg).wrap(["claude"], "ag", "acme", "f1", "/w")
    assert wrapped[:7] == ["env", "-C", "/", "sudo", "-n", "-u", "cct-org-acme--f1"]
    other = cr.ContainerRunner(cfg).wrap(["claude"], "ag", "acme", "f2", "/w")
    assert other[6] == "cct-org-acme"


def _env():
    return runnerplan.Env(
        which=lambda t: None,
        read=lambda p: None,
        exists=lambda p: False,
        out=lambda a: None,
        uids=set,
    )


def test_cel_08_provision_runner_for_a_fleet_cell(tmp_path):
    cfg = _cfg(tmp_path)
    out = io.StringIO()
    assert runnerplan.run(cfg, ["acme", "--fleet", "f1"], out, _env(), me="user") == 0
    text = out.getvalue()
    assert "org 'acme' fleet 'f1' (user cct-org-acme--f1)" in text
    assert "/acme--f1/sock" in text and "provision-runner acme --fleet f1 --probe" in text
    out = io.StringIO()
    assert runnerplan.run(cfg, ["acme", "--fleet", "f1", "--script"], out, _env(), me="user") == 0
    script = out.getvalue()
    assert "cct org provision-runner acme --fleet f1 --script" in script
    assert script.rstrip().endswith("cct org provision-runner acme --fleet f1 --probe")
    out = io.StringIO()  # the org's own run is unchanged
    assert runnerplan.run(cfg, ["acme", "--probe"], out, _env(), me="user") == 0
    assert "org 'acme' (user cct-org-acme)" in out.getvalue()
    for bad in (["acme", "--fleet"], ["acme", "--fleet", "f1", "x"]):
        with pytest.raises(CctError, match="usage"):
            runnerplan.run(cfg, bad, io.StringIO(), _env())


# ── PR 3: per-cell model, fetch, secrets, allowlist ──────────────────────────────────────────
def _iso(cfg, fleet="f1", **row):
    settings.set_value(cfg, "fleet", fleet, "isolation", {"state": "on", **row})


def test_cel_10_fleet_cell_secrets_and_allowlist_follow_its_own_fields(tmp_path, fetch_plugin):
    from cct import sandboxmodel as sm

    cfg = _cfg(tmp_path)
    _iso(cfg, model="local", fetch=False, allow=["x.io:443", "100.64.0.9:8790"])
    steps = sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1")
    cmds = "\n".join(c for _, c in steps)
    assert "openrouter_key" not in cmds and "create torrent_token" not in cmds
    assert "podman secret rm torrent_token 2>/dev/null || true" in cmds  # fetch off: no secret
    assert steps[-1][1] == (
        "cct org set-net acme --fleet f1 allowlist allow=100.64.0.9:8790,x.io:443"
    )
    assert "of acme --fleet f1:" in steps[-1][0] and "torrent" not in steps[-1][0]
    assert sm.allow(cfg, "acme", "f1") == ["100.64.0.9:8790", "x.io:443"]  # no proxy route
    _iso(cfg, model="openrouter", fetch=True)
    steps = sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1")
    cmds = "\n".join(c for _, c in steps)
    assert "create openrouter_key -" in cmds and "create torrent_token -" in cmds
    assert "podman secret rm torrent_token 2>/dev/null || true;" in cmds  # re-create: rm first
    assert sm.allow(cfg, "acme", "f1") == ["openrouter.ai:443", "100.64.0.9:8191"]
    assert sm.provision_steps(cfg, "acme", "cct-org-acme") == []  # the org itself: not isolated
    assert sm.allow(cfg, "acme") == []
    assert sm.allow(cfg) == ["openrouter.ai:443"]  # no org: the global answer, as before


def test_cel_10b_the_proxy_address_secret_is_live_only_when_the_human_approved_it(
    tmp_path, fetch_plugin
):
    from cct import sandboxmodel as sm

    def step(cfg):
        steps = sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1")
        (found,) = [c for t, c in steps if t.startswith("store the proxy address fetch_addr")]
        return found

    cfg = _cfg(tmp_path)
    _iso(cfg, model="local", fetch=True, allow=["100.64.0.9:8191"])
    live = step(cfg)
    assert live.startswith("sudo ") and "printf %s 100.64.0.9:8191 | sudo " in live
    assert live.endswith("podman secret create fetch_addr -")
    _iso(cfg, model="local", fetch=True)  # the address is on no list the human widens
    held = step(cfg).splitlines()
    assert all(line.startswith("# ") for line in held) and "create fetch_addr -" in held[-1]
    assert "CCT_SANDBOX_FETCH_ADDR, a setting any agent can edit" in held[0]
    unset = _cfg(tmp_path, CCT_SANDBOX_FETCH_ADDR="")
    assert step(unset).startswith("# no CCT_SANDBOX_FETCH_ADDR") and "create" not in step(unset)


def test_cel_11_only_a_cell_with_a_usable_model_applies(tmp_path):
    from cct import sandboxmodel as sm

    cfg = _cfg(tmp_path)
    assert not sm.cell_applies(cfg, "acme", "f1") and sm.cell_mode(cfg, "acme", "f1") == "off"
    _iso(cfg, model="bogus")  # a model no mode knows
    assert not sm.cell_applies(cfg, "acme", "f1")
    _iso(cfg, model="local")
    assert sm.cell_applies(cfg, "acme", "f1") and not sm.cell_applies(cfg, "acme", "f2")
    assert sm.provision_steps(_cfg(tmp_path), "acme", "u", "f9") == []


def test_cel_12_opencode_in_a_fleet_cell_gets_that_cells_model(tmp_path):
    from cct import sandboxmodel as sm

    cfg = _cfg(tmp_path)
    _iso(cfg, model="local")
    got = sm.apply(cfg, ["opencode", "run"], "acme", "f1")
    assert got[0] == "env" and got[1].startswith("OPENCODE_CONFIG_CONTENT=")
    assert "sandbox" in got[1] and got[got.index("-m") + 1].startswith("sandbox/")
    assert sm.apply(cfg, ["opencode", "run"], "acme", "f2") == ["opencode", "run"]
    assert sm.apply(cfg, ["claude"], "acme", "f1") == ["claude"]


def test_cel_13_isolation_on_means_the_container_runner(tmp_path):
    cfg = _cfg(tmp_path, CCT_RUNNER_CONTAINER="on")
    orgs.add_fleet(cfg, "acme", "f1")
    assert cr.effective(cfg, "acme", "f1") == "scope" and not cr._any_container(cfg)
    assert cr.profiles(cfg) == []
    _iso(cfg, model="local")
    cr.command(cfg, "set-runner", ["acme", "scope"], "f1", False)  # a runner row cannot undo it
    assert cr.effective(cfg, "acme", "f1") == "container" and cr.wanted(cfg, "acme", "f1")
    assert cr.effective(cfg, "acme", "f2") == "scope" and cr.effective(cfg, "", "") == "scope"
    assert cr._any_container(cfg)
    (row,) = cr.profiles(cfg)
    assert (row["org"], row["fleet"], row["cell"]) == ("acme", "f1", "acme--f1")
    assert row["user"] == "cct-org-acme--f1"


def test_cel_14_any_container_sees_org_and_agent_isolation_rows(tmp_path):
    cfg = _cfg(tmp_path)
    assert not cr._any_container(cfg)
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "off"})
    assert not cr._any_container(cfg)
    settings.set_value(cfg, "fleet", "f1", "isolation@a1", {"state": "on"})
    assert cr._any_container(cfg)


def test_cel_15_set_net_and_net_address_a_fleet_cell(tmp_path, capsys, human_caller):
    import json

    cfg = _cfg(tmp_path)
    assert eb.command(cfg, "set-net", ["acme", "allowlist", "allow=a.io:443"], False, "f1") == 0
    assert "fleet f1 net: allowlist a.io:443" in capsys.readouterr().out
    assert eb.effective(cfg, "acme", "f1")["allow"] == ["a.io:443"]
    assert eb.effective(cfg, "acme")["mode"] == "none"  # the org's own row is untouched
    assert eb.command(cfg, "net", ["acme"], True, "f1") == 0
    assert json.loads(capsys.readouterr().out)["orgs"][0]["fleet"] == "f1"


def test_cel_16_provision_script_for_a_fleet_cell_carries_its_secrets(tmp_path):
    cfg = _cfg(tmp_path)
    _iso(cfg, model="openrouter", fetch=False)
    out = io.StringIO()
    assert runnerplan.run(cfg, ["acme", "--fleet", "f1", "--script"], out, _env(), me="user") == 0
    script = out.getvalue()
    assert "create openrouter_key -" in script and "podman secret rm torrent_token" in script
    assert "cct org set-net acme --fleet f1 allowlist allow=openrouter.ai:443" in script
    assert runnerplan.KEY_SECRET not in script  # a sandbox cell skips the generic provider key


def test_cel_17_a_fleet_cell_launch_needs_no_host_key_file(tmp_path):
    from cct import lifecycle

    cfg = _cfg(tmp_path, CCT_RUNNER_CONTAINER="on")
    orgs.add_fleet(cfg, "acme", "f1")
    assert not lifecycle._key_comes_from_the_container(cfg, "m", "f1")
    _iso(cfg, model="local")
    assert lifecycle._key_comes_from_the_container(cfg, "m", "f1")
