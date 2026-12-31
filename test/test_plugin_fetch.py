"""The `fetch` plugin: without it a cell that asks for fetch refuses; nothing else changes."""

import os

import pytest

from cct import cli, containerrunner, plugins, sandboxmodel, settings
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError


def _cfg(tmp_path, **env):
    base = {
        "HOME": str(tmp_path),
        "CCT_TEST_MODE": "1",
        "CCT_RUNNER_CONTAINER": "on",
        "CCT_SANDBOX_FETCH_ADDR": "100.64.0.9:8191",
        **env,
    }
    return Config.from_env(base)


@pytest.fixture
def absent(monkeypatch):
    for name, fresh in (("SERVICES", {}), ("SUBCOMMANDS", {}), ("_loaded", set())):
        monkeypatch.setattr(plugins, name, fresh)


def _cell(cfg, **row):
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on", "model": "local", **row})


# asked for but not installed only warns (#1363): what loaded is what counts
@pytest.mark.parametrize("asked", ["", "nosuch"])
def test_pfe_01_a_cell_asking_for_fetch_refuses_and_names_the_plugin(tmp_path, absent, asked):
    cfg = _cfg(tmp_path, CCT_PLUGINS=asked)
    _cell(cfg, fetch=True)
    calls = [
        lambda: containerrunner.refusal(cfg, "opencode", "acme", "f1"),
        lambda: containerrunner.ContainerRunner(cfg).prepare("acme", "f1"),
        lambda: sandboxmodel.allow(cfg, "acme", "f1"),
        lambda: sandboxmodel.provision_steps(cfg, "acme", "u", "f1"),
    ]
    for call in calls:
        with pytest.raises(CctError, match=r"needs plugin 'fetch'.*CCT_PLUGINS") as e:
            call()
        assert e.value.exit_code == EXIT_BLOCKED


def test_pfe_02_a_cell_without_fetch_is_unaffected(tmp_path, absent):
    cfg = _cfg(tmp_path)
    _cell(cfg, fetch=False)
    assert containerrunner.refusal(cfg, "opencode", "acme", "f1") == ""
    assert sandboxmodel.allow(cfg, "acme", "f1") == []
    cmds = "\n".join(c for _, c in sandboxmodel.provision_steps(cfg, "acme", "u", "f1"))
    assert "podman secret rm torrent_token" in cmds  # fetch off still removes the secret
    assert containerrunner.refusal(cfg, "opencode", "other", "") == ""  # not isolated


@pytest.mark.parametrize(
    ("argv", "plugin"),
    [(["brief"], "fetch"), (["template", "x"], "fetch"), (["box-allow"], "sbie")],
)
def test_pfe_03_the_verbs_need_their_plugin(tmp_path, absent, argv, plugin):
    with pytest.raises(CctError, match=f"needs plugin '{plugin}'") as e:
        cli.cmd_sandbox_model(_cfg(tmp_path), argv)
    assert e.value.exit_code == EXIT_USAGE


def test_pfe_04_with_the_plugin_the_cell_gets_the_same_token_and_route(tmp_path, fetch_plugin):
    cfg = _cfg(tmp_path, CCT_PLUGINS="fetch")
    _cell(cfg, fetch=True)
    assert containerrunner.refusal(cfg, "opencode", "acme", "f1") == ""
    assert sandboxmodel.allow(cfg, "acme", "f1") == ["100.64.0.9:8191"]
    assert fetch_plugin.secret(cfg) == ("torrent_token", "sandbox_fetch_token")
    assert os.path.isfile(fetch_plugin.BRIEF)


def test_pfe_05_the_service_seam_is_its_own_plugins_and_once(absent):
    obj = object()
    for plugin, name in (("demo", "fetch"), ("demo", "demo")):
        with pytest.raises(CctError, match="not its free core seam"):
            plugins.PluginApi(plugin).add_service(name, obj)
    plugins.PluginApi("fetch", {"services": ["fetch"]}).add_service("fetch", obj)
    with pytest.raises(CctError, match="not its free core seam"):
        plugins.PluginApi("fetch").add_service("fetch", obj)
    assert {"fetch": obj} == plugins.SERVICES
