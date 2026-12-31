"""PRX: a proxy address in a setting never widens a cell without the human (sandboxmodel routes)."""

import types

import pytest
from conftest import sandbox_off_profile

from cct import containerrunner as cr
from cct import egressbroker as eb
from cct import isolation, orgs, settings
from cct import sandboxmodel as sm
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

LOCAL = "192.0.2.10:8080"
PLANTED = "203.0.113.9:80"


def _cfg(tmp_path, **env):
    base = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "CCT_TEST_MODE": "1",
        "CCT_RUNNER_CONTAINER": "on",
        "CCT_TEST_CONTAINER_HOP": "/bin/false",
        **env,
    }
    cfg = Config.from_env(base)
    orgs.add_org_file(cfg, "acme")
    return cfg


def _box(cfg, model="local", mode="allowlist", allow=(LOCAL,), **fields):
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on", "model": model, **fields})
    settings.set_value(cfg, "fleet", "f1", "net", {"mode": mode, "allow": list(allow)})


def _last(cfg):
    return sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1")[-1]


def test_prx_01_a_launch_refuses_a_model_address_the_human_never_approved(tmp_path):
    _box(_cfg(tmp_path))
    assert cr.refusal(_cfg(tmp_path, CCT_SANDBOX_LOCAL=LOCAL), "opencode", "acme", "f1") == ""
    planted = _cfg(tmp_path, CCT_SANDBOX_LOCAL=PLANTED)
    with pytest.raises(CctError, match=f"CCT_SANDBOX_LOCAL points .* {PLANTED}") as ei:
        cr.refusal(planted, "opencode", "acme", "f1")
    assert ei.value.exit_code == EXIT_BLOCKED and "set-net acme --fleet f1" in str(ei.value)
    with pytest.raises(CctError, match="Refusing to launch"):  # the second launch point too
        cr.ContainerRunner(planted).prepare("acme", "f1")


@pytest.mark.parametrize("mode", ["full", "web-vpn"])
def test_prx_02_an_open_mode_does_not_approve_the_address_either(tmp_path, mode):
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=PLANTED)
    _box(cfg, mode=mode)
    with pytest.raises(CctError, match="not on its egress"):
        sm.check_route(cfg, "acme", "f1")
    _box(cfg, mode=mode, allow=[PLANTED])
    sm.check_route(cfg, "acme", "f1")


def test_prx_03_nothing_to_check_without_egress_or_without_a_setting(tmp_path):
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=PLANTED)
    _box(cfg, mode="none", allow=[])
    sm.check_route(cfg, "acme", "f1")
    cfg = _cfg(tmp_path)
    for model in ("openrouter", "local"):  # shipped values, or no address
        _box(cfg, model=model, allow=["a.io:443"])
        sm.check_route(cfg, "acme", "f1")


def test_prx_05_the_script_never_approves_a_new_address_itself(tmp_path, fetch_plugin):
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=PLANTED, CCT_SANDBOX_FETCH_ADDR="198.51.100.7:9000")
    _box(cfg, fetch=True)
    title, text = _last(cfg)
    assert "NOT run here" in title
    assert all(line.startswith("# ") for line in text.splitlines())
    assert f"{PLANTED} comes from CCT_SANDBOX_LOCAL" in text
    assert "198.51.100.7:9000 comes from CCT_SANDBOX_FETCH_ADDR" in text
    _box(cfg, fetch=True, allow=[PLANTED, "198.51.100.7:9000"])  # approved: a step again
    assert _last(cfg)[1] == (
        f"cct org set-net acme --fleet f1 allowlist allow={PLANTED},198.51.100.7:9000"
    )


@pytest.mark.parametrize(
    "bad",
    [
        f"{LOCAL}; touch /tmp/x #",
        f"{LOCAL},evil.example:443",
        "$(id):80",
        "*.example.com:443",
        "evil.example\n:80",
        "nohost",
    ],
)
def test_prx_06_a_value_that_is_not_one_address_is_refused_everywhere(tmp_path, fetch_plugin, bad):
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=bad)
    _box(cfg)
    for call in (
        lambda: _last(cfg),
        lambda: sm.config_json(cfg, "local"),
        lambda: sm.allow(cfg, "acme", "f1"),
        lambda: sm.check_route(cfg, "acme", "f1"),
    ):
        with pytest.raises(CctError, match="is not one host:port"):
            call()
    for key, model in (("FETCH_ADDR", "openrouter"),):
        cfg = _cfg(tmp_path, **{f"CCT_SANDBOX_{key}": bad})
        _box(cfg, model=model, fetch=True)
        with pytest.raises(CctError, match=f"CCT_SANDBOX_{key}=.* is not one host:port"):
            sm.allow(cfg, "acme", "f1")


def test_prx_07_an_agent_cannot_add_the_address_itself(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=PLANTED)
    _box(cfg)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "under an agent")
    with pytest.raises(CctError, match="only the human"):
        eb.command(cfg, "set-net", ["acme", "allowlist", f"allow={PLANTED}"], False, "f1")
    assert eb.effective(cfg, "acme", "f1")["allow"] == [LOCAL]


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize(
    ("model", "route"),
    [("openrouter", "openrouter.ai:443"), ("", "")],
)
def test_prx_10_an_unstored_model_is_a_setting_too(tmp_path, legacy, model, route):
    env = {"CCT_SANDBOX_MODEL": model} if model else {}  # unset is an edit too: openrouter
    route = route or "openrouter.ai:443"
    if legacy:
        env["CCT_SANDBOX_ORGS"] = "acme"
    cfg = _cfg(tmp_path, CCT_SANDBOX_LOCAL=LOCAL, **env)
    if not legacy:
        settings.set_value(cfg, "org", "acme", "isolation", {"state": "on"})
    settings.set_value(cfg, "org", "acme", "net", {"mode": "full", "allow": [LOCAL]})
    text = sm.provision_steps(cfg, "acme", "cct-org-acme")[-1][1]
    assert f"# {route} comes from CCT_SANDBOX_MODEL" in text
    assert all(line.startswith("# ") for line in text.splitlines())
    with pytest.raises(CctError, match="CCT_SANDBOX_MODEL points") as ei:
        cr.refusal(cfg, "opencode", "acme")
    assert "set-isolation acme model=" in str(ei.value)
    settings.set_value(cfg, "org", "acme", "net", {"mode": "allowlist", "allow": [route]})
    assert cr.refusal(cfg, "opencode", "acme") == ""  # the human listed it
    assert sm.provision_steps(cfg, "acme", "cct-org-acme")[-1][1].startswith("cct org set-net")


def test_prx_11_a_stored_model_wins_over_the_setting(tmp_path):
    cfg = _cfg(tmp_path, CCT_SANDBOX_MODEL="local", CCT_SANDBOX_ORGS="acme")
    settings.set_value(cfg, "org", "acme", "isolation", {"model": "openrouter"})
    assert sm.setting_routes(cfg, "acme") == []
    off = _cfg(tmp_path, CCT_PROFILE=sandbox_off_profile(tmp_path))
    settings.set_value(off, "org", "acme", "isolation", {"state": "on"})
    assert sm.setting_routes(off, "acme") == []  # no sandbox model: no route of its own


def test_prx_08_a_moved_model_port_cannot_take_over_the_report_address(tmp_path):
    def route(port, **env):
        srv = types.SimpleNamespace(cfg=_cfg(tmp_path, **env))
        me = types.SimpleNamespace(plain=None, server=srv)
        return eb._Handler._local_relay(me, "127.0.0.1", port, [f"127.0.0.1:{port}"])

    assert route(18793) == "model" and route(8192) == "report" and route(5) == ""
    assert route(8192, CCT_SANDBOX_PROXY="127.0.0.1:8192") == "report"


def test_prx_09_listed_matches_like_the_broker_does():
    assert eb.listed(["*.a.io:443"], "x.a.io:443") and eb.listed(["a.io:443"], "A.io:443")
    assert not eb.listed(["a.io:443"], "a.io:80") and not eb.listed([], "a.io:443")
