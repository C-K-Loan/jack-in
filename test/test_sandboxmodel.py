"""SBM: the sandbox model wiring (cct/sandboxmodel.py): OpenRouter or a local server."""

from __future__ import annotations

import io
import json
import types

import pytest
from conftest import sandbox_off_profile

from cct import cli, containerrunner, plugins, runnerplan, sandboxmodel
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

# USER's one profile line, as a dict (a SECRET-named kwarg trips ruff S106)
CCT_SECRET = {"CCT_SECRET_CMD": "cct-secret get"}


pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


def cfg_of(tmp_path, **env):
    base = {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_SANDBOX_ORGS": "box"}
    base.update(env)
    return Config.from_env(base)


def test_sbm_01_defaults_are_openrouter_with_the_cheap_tool_calling_model(tmp_path):
    cfg = cfg_of(tmp_path)
    assert sandboxmodel.mode(cfg) == "openrouter"
    assert sandboxmodel.model_name(cfg) == "openrouter/qwen/qwen3.7-flash"
    assert sandboxmodel.allow(cfg) == ["openrouter.ai:443"]
    assert sandboxmodel.applies(cfg, "box") and not sandboxmodel.applies(cfg, "ghost")
    assert not sandboxmodel.applies(cfg_of(tmp_path, CCT_SANDBOX_ORGS=""), "box")


def test_sbm_02_local_mode_allowlists_exactly_the_configured_ip_port_and_names_its_model(
    tmp_path, fetch_plugin
):
    # no address is shipped as a default: unset = no allowlist entry and a config that refuses
    cfg = cfg_of(tmp_path, CCT_SANDBOX_MODEL="local")
    assert sandboxmodel.DEFAULT_LOCAL == "" and fetch_plugin.DEFAULT_ADDR == ""
    assert sandboxmodel.allow(cfg) == []
    with pytest.raises(CctError, match="CCT_SANDBOX_LOCAL"):
        sandboxmodel.config_json(cfg)
    cfg = cfg_of(tmp_path, CCT_SANDBOX_MODEL="local", CCT_SANDBOX_LOCAL="100.64.0.9:8790")
    assert sandboxmodel.allow(cfg) == ["100.64.0.9:8790"]
    assert sandboxmodel.model_name(cfg) == "sandbox/sandbox-qwen2.5-1.5b"
    conf = json.loads(sandboxmodel.config_json(cfg))
    assert conf["provider"]["sandbox"]["options"]["baseURL"] == "http://100.64.0.9:8790/v1"
    assert conf["provider"]["sandbox"]["npm"] == "@ai-sdk/openai-compatible"
    cfg = cfg_of(tmp_path, CCT_SANDBOX_MODEL="local", CCT_SANDBOX_LOCAL="100.64.0.9:9000")
    conf = json.loads(sandboxmodel.config_json(cfg))
    assert conf["provider"]["sandbox"]["options"]["baseURL"] == "http://100.64.0.9:9000/v1"


def test_sbm_03_an_off_in_the_profile_changes_nothing(tmp_path):
    host = {"CCT_PROFILE": sandbox_off_profile(tmp_path)}
    for env in (host, {**host, "CCT_SANDBOX_MODEL": " OFF "}):  # a caller may repeat it
        cfg = cfg_of(tmp_path, **env)
        assert sandboxmodel.mode(cfg) == "off" and not sandboxmodel.applies(cfg, "box")
        assert sandboxmodel.allow(cfg) == []
        argv = ["opencode", "run"]
        assert sandboxmodel.apply(cfg, argv, "box") is argv


@pytest.mark.parametrize("word", ["on", "1", "open-router", "openrouter;"])
@pytest.mark.parametrize("where", ["caller", "profile"])
def test_sbm_12_a_word_that_is_no_mode_refuses_the_launch(tmp_path, word, where):
    env = {"CCT_RUNNER_CONTAINER": "on"}
    if where == "caller":
        env["CCT_SANDBOX_MODEL"] = word
    else:
        (tmp_path / ".cct").mkdir()
        (tmp_path / ".cct" / "config").write_text(f'CCT_SANDBOX_MODEL="{word}"\n')
    cfg = cfg_of(tmp_path, **env)
    with pytest.raises(CctError) as ei:
        containerrunner.refusal(cfg, "opencode", "box")  # what every launch asks first
    said = str(ei.value)
    assert ei.value.exit_code == EXIT_BLOCKED
    assert f"CCT_SANDBOX_MODEL='{word}'" in said
    assert "openrouter, local, off" in said


@pytest.mark.parametrize("profile", ["", "CCT_SANDBOX_MODEL=local\n"])
def test_sbm_13_a_caller_cannot_switch_the_sandbox_off(tmp_path, profile):
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text(profile)
    cfg = cfg_of(tmp_path, CCT_SANDBOX_MODEL="off")
    with pytest.raises(CctError, match="not from the profile") as ei:
        containerrunner.refusal(cfg, "opencode", "box")
    assert ei.value.exit_code == EXIT_BLOCKED


def test_sbm_14_a_sandbox_org_is_found_in_any_case(tmp_path):
    assert sandboxmodel.applies(cfg_of(tmp_path, CCT_SANDBOX_ORGS="a Games"), "games")
    assert sandboxmodel.applies(cfg_of(tmp_path, CCT_SANDBOX_ORGS="a games"), "Games")


def test_sbm_04_the_config_holds_no_secret_and_turns_off_update_and_share(tmp_path):
    key = "synthetic-openrouter-value"
    cfg = cfg_of(tmp_path, CCT_SANDBOX_OR_MODEL="x/y", OPENROUTER_API_KEY=key)
    text = sandboxmodel.config_json(cfg)
    conf = json.loads(text)
    assert conf["autoupdate"] is False and conf["share"] == "disabled"
    assert conf["provider"] == {"openrouter": {"models": {"x/y": {"name": "x/y"}}}}
    assert set(conf) == {"$schema", "autoupdate", "share", "permission", "provider"}
    assert cfg.env["OPENROUTER_API_KEY"] == key and key not in text


def test_sbm_05_apply_wraps_only_opencode_of_a_sandbox_org_and_keeps_an_explicit_model(tmp_path):
    cfg = cfg_of(tmp_path)
    out = sandboxmodel.apply(cfg, ["/x/opencode", "run", "hi"], "box")
    assert out[0] == "env" and out[1].startswith("OPENCODE_CONFIG_CONTENT={")
    n = 2 + len(sandboxmodel.CELL_ENV)  # the cell's own HOME/XDG env sits between
    assert out[2:n] == list(sandboxmodel.CELL_ENV)
    assert out[n:] == ["/x/opencode", "-m", "openrouter/qwen/qwen3.7-flash", "run", "hi"]
    for given in (["-m", "a/b"], ["--model", "a/b"], ["--model=a/b"]):
        out = sandboxmodel.apply(cfg, ["opencode", *given, "run"], "box")
        assert "openrouter/qwen/qwen3.7-flash" not in out and out[n] == "opencode"
    other = ["claude", "--resume", "x"]
    assert sandboxmodel.apply(cfg, other, "box") is other
    plain = ["opencode", "run"]
    assert sandboxmodel.apply(cfg, plain, "ghost") is plain


def test_sbm_06_the_container_exec_carries_the_endpoint_for_a_sandbox_org_only(tmp_path):
    cfg = cfg_of(tmp_path)
    box = containerrunner.ContainerRunner(cfg)
    got = box.wrap(["opencode", "run"], "agent1", "box", "", "/home/user/Agent/box")
    assert got[:3] == ["env", "-C", "/"]  # the hop never inherits the caller's cwd
    assert got[3:8] == ["sudo", "-n", "-u", "cct-org-box", runnerplan.ENTER]
    assert got[8:11] == ["agent1", "/home/user/Agent/box", "--"] and got[11] == "env"
    assert got[12].startswith("OPENCODE_CONFIG_CONTENT=") and "opencode" in got
    plain = box.wrap(["opencode", "run"], "agent1", "ghost", "", "/home/user/Agent/ghost")
    assert plain[11:] == ["opencode", "run"]


def test_sbm_07_provision_adds_the_secret_steps_and_the_allowlist_for_a_sandbox_org(
    tmp_path, fetch_plugin
):
    cfg = cfg_of(
        tmp_path,
        CCT_SANDBOX_KEY="sandbox/k2",
        CCT_SANDBOX_FETCH="on",
        **CCT_SECRET,
        CCT_SANDBOX_FETCH_KEY="infra/sandbox_torrent_proxy_token",
        CCT_SANDBOX_FETCH_ADDR="100.64.0.9:8191",
    )
    steps = sandboxmodel.provision_steps(cfg, "Box", "cct-org-box")
    cmds = "\n".join(c for _, c in steps)
    assert (
        "v=$(cct-secret get sandbox/k2 | tr -d '\\r\\n');" in cmds
        and "podman secret create openrouter_key -" in cmds
    )
    assert "cct-secret get infra/sandbox_torrent_proxy_token " in cmds
    assert "podman secret create torrent_token -" in cmds
    assert cmds.rstrip().endswith(
        "cct org set-net Box allowlist allow=openrouter.ai:443,100.64.0.9:8191"
    )
    assert sandboxmodel.provision_steps(cfg, "Ghost", "cct-org-ghost") == []
    local = cfg_of(tmp_path, CCT_SANDBOX_MODEL="local")
    lsteps = sandboxmodel.provision_steps(local, "Box", "cct-org-box")
    assert [t for t, _ in lsteps][-1].startswith("the egress allowlist of Box")
    assert "openrouter_key" not in "\n".join(c for _, c in lsteps)  # a local model needs no key


def test_sbm_08_provision_runner_script_includes_them(tmp_path):
    cfg = cfg_of(tmp_path)
    out = io.StringIO()
    env = runnerplan.Env(
        which=lambda t: None,
        read=lambda p: None,
        exists=lambda p: False,
        out=lambda a: None,
        uids=set,
    )
    assert runnerplan.run(cfg, ["box", "--script"], out, env, me="user") == 0
    assert "podman secret create openrouter_key -" in out.getvalue()
    assert "allow=openrouter.ai:443" in out.getvalue()


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_sbm_09_usage_reads_the_keys_own_budget_and_never_prints_the_key(tmp_path, monkeypatch):
    import subprocess

    cfg = cfg_of(tmp_path, **CCT_SECRET)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return types.SimpleNamespace(returncode=0, stdout="sk-secret\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    def opener(req, timeout):
        seen["auth"] = req.headers["Authorization"]
        body = {"data": {"usage": 0.01, "limit": 3, "limit_remaining": 2.99, "label": "x"}}
        return Resp(json.dumps(body).encode())

    got = sandboxmodel.usage(cfg, opener=opener)
    assert got == {"usage": 0.01, "limit": 3, "limit_remaining": 2.99}
    assert seen["cmd"] == ["cct-secret", "get", "openrouter_key"]
    assert seen["auth"] == "Bearer sk-secret"
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="")
    )
    with pytest.raises(CctError, match="CCT_SECRET_CMD gave no value"):
        sandboxmodel.usage(cfg)
    monkeypatch.setattr(subprocess, "run", fake_run)

    def broken(req, timeout):
        raise OSError("no route")

    with pytest.raises(CctError) as e:
        sandboxmodel.usage(cfg, opener=broken)
    assert "sk-secret" not in str(e.value)


def test_sbm_10_the_cli_shows_the_settings_and_the_usage_and_refuses_junk(
    tmp_path, monkeypatch, capsys
):
    cfg = cfg_of(tmp_path)
    assert cli.cmd_sandbox_model(cfg, []) == 0
    out = capsys.readouterr().out
    assert "mode        openrouter" in out and "allowlist   openrouter.ai:443" in out
    assert "orgs        box" in out
    assert cli.cmd_sandbox_model(cfg_of(tmp_path, CCT_SANDBOX_ORGS=""), ["show"]) == 0
    assert "nothing changes" in capsys.readouterr().out
    monkeypatch.setattr(
        sandboxmodel, "usage", lambda c: {"usage": 1.5, "limit": 3, "limit_remaining": 1.5}
    )
    assert cli.cmd_sandbox_model(cfg, ["usage"]) == 0
    assert "usage $1.5  limit $3  remaining $1.5" in capsys.readouterr().out
    with pytest.raises(CctError, match=r"usage: cct sandbox-model \["):
        cli.cmd_sandbox_model(cfg, ["nope"])


def test_sbm_10b_show_prints_the_settings_when_a_plugin_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(plugins, "SERVICES", {})
    cfg = cfg_of(tmp_path, CCT_SANDBOX_FETCH="on")
    assert cli.cmd_sandbox_model(cfg, ["show"]) == EXIT_BLOCKED
    out = capsys.readouterr().out
    assert "mode        openrouter" in out and "orgs        box" in out
    assert "allowlist   REFUSED: " in out and "needs plugin 'fetch'" in out


def test_sbm_11_the_download_org_template_and_brief(tmp_path, capsys, fetch_plugin):
    on = cfg_of(tmp_path, CCT_SANDBOX_FETCH="on", CCT_SANDBOX_FETCH_ADDR="100.64.0.9:8191")
    steps = fetch_plugin.template(on, "dl-1")
    text = "\n".join(steps)
    assert 'CCT_SANDBOX_ORGS="<existing orgs> dl-1"' in text and "CCT_SANDBOX_FETCH=on" in text
    assert 'mkdir -p "$HOME/Agent/dl-1"' in text  # before provisioning: its ACLs need the folder
    assert "cct org set-runner dl-1 container" in text and "provision-runner dl-1 --script" in text
    assert "allowlist openrouter.ai:443, 100.64.0.9:8191" in text  # the model + the proxy only
    # fetch on with NO CCT_SANDBOX_FETCH_ADDR configured: the proxy gets no allowlist entry
    noaddr = "\n".join(fetch_plugin.template(cfg_of(tmp_path, CCT_SANDBOX_FETCH="on"), "dl-2"))
    assert "allowlist openrouter.ai:443" in noaddr and "8191" not in noaddr
    assert "--fleet dl-1-dl --engine opencode" in text and "sandbox-model brief" in text
    # the script a human runs never sits at a path another process of this user can write
    assert "/tmp/" not in text and "sudo mktemp -d /run/cct-provision." in text
    assert "(none yet)" in "\n".join(
        fetch_plugin.template(cfg_of(tmp_path, CCT_PROFILE=sandbox_off_profile(tmp_path)), "x")
    )
    brief = fetch_plugin.brief()
    for must in ("cct-fetch add", "cct-fetch status", "Never", "quarantine", "CCT_FETCH_TOKEN"):
        assert must in brief
    assert cli.cmd_sandbox_model(on, ["brief"]) == 0
    assert capsys.readouterr().out == brief
    assert cli.cmd_sandbox_model(on, ["template", "DL 1"]) == 0  # the org name is slugged
    assert "cct org add dl-1 " in capsys.readouterr().out
