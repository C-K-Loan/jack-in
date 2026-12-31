"""Vendor per-command sandboxes (opt-in per org, default OFF, never fail-open): probe, setting,
engine profiles, refusals, CLI. PURE: a temp HOME, fake bwrap/socat scripts named by CCT_TEST_*,
no tmux, no systemd, nothing of the host's."""

import io
import json
import os
import shlex
import stat

import pytest

from cct import dbcli, orgs, sandbox
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, CctError


def _tool(d, name, rc=0):
    d.mkdir(exist_ok=True)
    f = d / name
    f.write_text(f"#!/bin/sh\nexit {rc}\n")
    f.chmod(0o755)
    return str(f)


def _proc(tmp_path, restrict=None, max_ns=100, name="procsys"):
    root = tmp_path / name
    (root / "kernel").mkdir(parents=True, exist_ok=True)
    (root / "user").mkdir(parents=True, exist_ok=True)
    if restrict is not None:
        (root / "kernel" / "apparmor_restrict_unprivileged_userns").write_text(f"{restrict}\n")
    (root / "user" / "max_user_namespaces").write_text(f"{max_ns}\n")
    return str(root)


def _cfg(tmp_path, bwrap_rc=0, with_tools=True):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
    if with_tools:
        bins = tmp_path / "bin"
        env["CCT_TEST_BWRAP"] = _tool(bins, "bwrap", bwrap_rc)
        env["CCT_TEST_SOCAT"] = _tool(bins, "socat")
    return Config.from_env(env)


def _on(cfg, org="acme", fleet="", **extra):
    from cct import settings

    orgs.add_org_file(cfg, org)
    kind, scope = ("fleet", fleet) if fleet else ("org", org)
    settings.set_value(cfg, kind, scope, "sandbox", {"mode": "on", **extra})


def test_sbx_01_probe_says_why_and_how_to_fix(tmp_path):
    ok = sandbox.probe(
        _cfg(tmp_path), fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0)
    )
    assert ok["ok"] and ok["kind"] == "bubblewrap" and ok["restrict_userns"] == 0
    bare = sandbox.probe(
        _cfg(tmp_path, with_tools=False), fresh=True, platform="linux", proc_root=_proc(tmp_path)
    )
    assert not bare["ok"] and "bubblewrap and socat not installed" in bare["reason"]
    assert bare["fix"] == "apt install bubblewrap socat"
    blocked = sandbox.probe(
        _cfg(tmp_path, bwrap_rc=1),
        fresh=True,
        platform="linux",
        proc_root=_proc(tmp_path, restrict=1),
    )
    assert not blocked["ok"] and "AppArmor restricts them" in blocked["reason"]
    assert (
        "userns" in blocked["fix"] and "apparmor_restrict_unprivileged_userns=0" in blocked["fix"]
    )
    plain = sandbox.probe(
        _cfg(tmp_path, bwrap_rc=1),
        fresh=True,
        platform="linux",
        proc_root=_proc(tmp_path, name="plain"),
    )
    assert "the kernel refused" in plain["reason"]
    off = sandbox.probe(
        _cfg(tmp_path),
        fresh=True,
        platform="linux",
        proc_root=_proc(tmp_path, max_ns=0, name="nons"),
    )
    assert not off["ok"] and "max_user_namespaces=0" in off["reason"]
    mac = sandbox.probe(_cfg(tmp_path, with_tools=False), fresh=True, platform="darwin")
    assert mac["ok"] and mac["kind"] == "seatbelt"
    other = sandbox.probe(_cfg(tmp_path), fresh=True, platform="win32")
    assert not other["ok"] and other["kind"] == "none"


def test_sbx_02_probe_is_cached_and_a_missing_proc_or_broken_exec_is_just_no(tmp_path):
    cfg = _cfg(tmp_path)
    proc = _proc(tmp_path, restrict=0)
    first = sandbox.probe(cfg, platform="linux", proc_root=proc)
    assert first["ok"]
    cfg2 = _cfg(tmp_path, bwrap_rc=1)  # same cct_dir: the stamp answers, the fake is not asked
    assert sandbox.probe(cfg2, platform="linux", proc_root=proc)["ok"]
    assert not sandbox.probe(cfg2, fresh=True, platform="linux", proc_root=proc)["ok"]
    stamp = os.path.join(cfg.cct_dir, "cache", "sandbox-probe")
    os.utime(stamp, (1, 1))  # an old stamp is probed again
    cfg3 = _cfg(tmp_path)
    assert sandbox.probe(cfg3, platform="linux", proc_root=proc)["ok"]
    with open(stamp, "w") as fh:
        fh.write("garbage")  # an unreadable stamp is a miss, not a crash
    assert sandbox.probe(cfg3, platform="linux", proc_root=str(tmp_path / "nope"))["ok"]
    with open(stamp, "w") as fh:
        fh.write('{"unrelated": 1}')  # valid JSON that is not a probe result is a miss too
    assert sandbox.probe(cfg3, platform="linux", proc_root=proc)["ok"]
    missing = _cfg(tmp_path)
    missing.env["CCT_TEST_BWRAP"] = str(tmp_path / "gone" / "bwrap")  # exists as a name only
    assert not sandbox._bwrap_works(missing, str(tmp_path / "gone" / "bwrap"))


def test_sbx_03_off_by_default_even_when_the_host_cannot_sandbox(tmp_path):
    cfg = _cfg(tmp_path, with_tools=False)
    argv = ["claude", "--x"]
    assert sandbox.apply(cfg, "claude", argv, "acme", "", 1) is argv
    assert not sandbox.enabled(cfg, "acme")
    from cct import settings

    settings.set_value(cfg, "org", "acme", "sandbox", {"mode": "off"})
    assert sandbox.apply(cfg, "claude", argv, "acme", "", 1) is argv


def test_sbx_04_claude_gets_a_settings_file_that_cannot_fall_open(tmp_path):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    os.makedirs(os.path.join(cfg.agent_root, "acme"), exist_ok=True)
    _on(cfg, net=["github.com", "*.npmjs.org"], exclude=["docker *"], deny_read=["~/.ssh"])
    out = sandbox.apply(cfg, "claude", ["claude", "--resume", "u"], "acme", "", 1)
    assert out[:3] == ["claude", "--resume", "u"] and out[3] == "--settings"
    path = out[4]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    box = json.load(open(path))["sandbox"]
    assert box["enabled"] is True and box["failIfUnavailable"] is True
    assert box["allowUnsandboxedCommands"] is False
    assert box["excludedCommands"] == ["cct *", "docker *"]
    assert "~/.cct" in box["filesystem"]["denyRead"] and "~/.ssh" in box["filesystem"]["denyRead"]
    assert box["filesystem"]["allowWrite"] == [os.path.join(cfg.agent_root, "acme")]
    assert box["network"] == {
        "allowedDomains": ["github.com", "*.npmjs.org"],
        "strictAllowlist": True,
    }
    before = os.stat(path).st_mtime_ns
    again = sandbox.apply(cfg, "claude", ["claude"], "acme", "", 1)
    assert again[-1] == path and os.stat(path).st_mtime_ns == before  # identical: not rewritten
    _on(cfg, net=["github.com"])  # the setting changed: the file is rewritten, not served stale
    changed = sandbox.apply(cfg, "claude", ["claude"], "acme", "", 1)[-1]
    assert changed == path and json.load(open(path))["sandbox"]["network"]["allowedDomains"] == [
        "github.com"
    ]
    # no net list: the network key is absent (the vendor default), not an empty allowlist
    _on(cfg, "plain")
    plain = json.load(open(sandbox.apply(cfg, "claude", ["claude"], "plain", "", 1)[-1]))
    assert "network" not in plain["sandbox"] and "allowWrite" not in plain["sandbox"]["filesystem"]


def test_sbx_05_codex_yolo_is_replaced_by_a_confined_autonomy(tmp_path):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    _on(cfg)
    yolo = ["codex", "--dangerously-bypass-approvals-and-sandbox", "resume", "abc"]
    got = sandbox.apply(cfg, "codex", yolo, "acme", "", 1)
    assert got == [
        "codex",
        "--sandbox",
        "workspace-write",
        "--ask-for-approval",
        "never",
        "resume",
        "abc",
    ]  # globals BEFORE the subcommand, the bypass flag gone
    assert sandbox.apply(cfg, "codex", ["codex", "-m", "x"], "acme", "", 1) == [
        "codex",
        "--sandbox",
        "workspace-write",
        "-m",
        "x",
    ]
    mine = ["codex", "-s", "read-only", "--dangerously-bypass-approvals-and-sandbox"]
    assert sandbox.apply(cfg, "codex", mine, "acme", "", 1) == [
        "codex",
        "--ask-for-approval",
        "never",
        "-s",
        "read-only",
    ]


def test_sbx_06_never_fail_open_a_blocked_host_or_an_unsupported_engine_refuses(tmp_path):
    cfg = _cfg(tmp_path, bwrap_rc=1)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=1))
    _on(cfg)
    with pytest.raises(CctError) as e:
        sandbox.apply(cfg, "claude", ["claude"], "acme", "", 1)
    assert e.value.exit_code == EXIT_FAILED
    msg = str(e.value)
    assert "ON for org acme" in msg and "AppArmor restricts them" in msg
    assert (
        "Not spawning an agent that would run unconfined" in msg and "set-sandbox acme off" in msg
    )
    good = _cfg(tmp_path)
    sandbox.probe(good, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    with pytest.raises(CctError, match="engine 'agy' has no sandbox profile"):
        sandbox.apply(good, "agy", ["agy"], "acme", "", 1)
    _on(good, "acme", "f1")  # a fleet-level ON names the fleet
    with pytest.raises(CctError, match=r"org acme/fleet f1"):
        sandbox.apply(good, "agy", ["agy"], "acme", "f1", 1)


def test_sbx_07_fleet_setting_overlays_the_org_one(tmp_path):
    from cct import settings

    cfg = _cfg(tmp_path)
    _on(cfg, net=["a.com"])
    settings.set_value(cfg, "fleet", "f1", "sandbox", {"mode": "off"})
    assert sandbox.enabled(cfg, "acme", "f2") and not sandbox.enabled(cfg, "acme", "f1")
    assert sandbox.effective(cfg, "acme", "f2")["net"] == ["a.com"]
    assert sandbox.effective(cfg, "", "") == {}


def test_sbx_08_cli_set_show_clear(tmp_path, capsys, human_caller):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    orgs.add_org_file(cfg, "acme")
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "on", "net=github.com,pypi.org"]) == 0
    assert "mode=on net=github.com,pypi.org" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "off"]) == 0  # keeps its lists, mode off
    assert "mode=off net=github.com,pypi.org" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "on", "--fleet", "f1", "exclude=make *"]) == 0
    assert "fleet f1 sandbox: mode=on exclude=make *" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["sandbox"]) == 0
    out = capsys.readouterr().out
    assert "this host (bubblewrap)" in out
    assert dbcli.cmd_org(cfg, ["sandbox", "acme", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["orgs"][0]["org"] == "acme" and doc["orgs"][0]["setting"]["mode"] == "off"
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "clear"]) == 0
    assert "off (default)" in capsys.readouterr().out
    usage = r"set-sandbox: <org> \[--fleet <fleet>\] on\|off\|clear"
    for bad, why in (
        (["set-sandbox"], usage),
        (["set-sandbox", "acme"], usage),
        (["set-sandbox", "acme", "maybe"], usage),
        (["set-sandbox", "nope", "on"], "set-sandbox: no such org 'nope'"),
        (["set-sandbox", "acme", "on", "net"], "'net' is not key=a,b"),
        (["set-sandbox", "acme", "on", "bogus=1"], "'bogus=1' is not key=a,b"),
        (["sandbox", "nope"], "org sandbox: no such org 'nope'"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, bad)


def test_sbx_09_set_on_a_host_that_cannot_says_so_on_stderr(tmp_path, capsys):
    cfg = _cfg(tmp_path, with_tools=False)
    orgs.add_org_file(cfg, "acme")
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "on"]) == 0
    err = capsys.readouterr().err
    assert "spawns here will be REFUSED" in err and "apt install bubblewrap socat" in err
    assert dbcli.cmd_org(cfg, ["sandbox"]) == 0
    assert "NO: bubblewrap and socat not installed" in capsys.readouterr().out


def test_sbx_10_the_launch_seam_applies_it_before_anything_is_wrapped(tmp_path, monkeypatch):
    """`_pane_command`, the one command a launch and a switch run, hands the engine argv to
    sandbox.apply FIRST (so the pty face and the cgroup scope wrap the already-confined argv, and a
    refusal happens before any tmux session exists or is replaced)."""
    import inspect

    from cct import lifecycle

    for caller in (lifecycle._launch_pane, lifecycle.switch):
        assert "_pane_command(" in inspect.getsource(caller)
    src = inspect.getsource(lifecycle._pane_command)
    assert src.index("sandbox.apply(") < src.index("prepare_launch(") < src.index("wrap_argv(")
    # the pty face is wrapped before the cgroup scope, so the scope is the outermost of the two
    assert src.index("wrap_argv(") < src.index("_in_scope(")
    assert src.index("sandbox.apply(") < src.index("_in_scope(")


def test_sbx_11_outside_test_mode_the_host_path_is_searched(tmp_path):
    bins = tmp_path / "realbin"
    _tool(bins, "bwrap")
    _tool(bins, "socat")
    home = tmp_path / "h"
    home.mkdir()
    cfg = Config.from_env({"HOME": str(home), "PATH": str(bins)})
    assert not cfg.test_mode
    got = sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, name="p2"))
    assert got["ok"]
    none = Config.from_env({"HOME": str(home), "PATH": str(tmp_path / "empty")})
    assert not sandbox.probe(none, fresh=True, platform="linux", proc_root=str(tmp_path))["ok"]
    default = sandbox.probe(
        cfg, fresh=True
    )  # the real /proc/sys and sys.platform: a dict, no raise
    assert isinstance(default["ok"], bool)


# ── lowering it is the human's (`_lowers`, isolation.gate) ──────────────────
AGENT = "inside a cct session"
STORED = {
    "mode": "on",
    "net": ["a.com", "b.com"],
    "exclude": ["make *"],
    "deny_read": ["~/.ssh", "~/.kube"],
    "allow_write": ["/data"],
}


def _who(monkeypatch, why):
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda cfg: why)


def _audit_rows(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _put(cfg, kind, scope, value):
    from cct import settings

    settings.set_value(cfg, kind, scope, "sandbox", value)


def _both_ways(cfg, monkeypatch, args, why):
    """An agent is refused, audited, and changes nothing; the human's same command goes through."""
    from cct import settings

    before = settings.rows(cfg)
    _who(monkeypatch, AGENT)
    with pytest.raises(CctError, match="only the human may do that") as e:
        dbcli.cmd_org(cfg, ["set-sandbox", *args])
    assert e.value.exit_code == EXIT_BLOCKED and AGENT in str(e.value) and why in str(e.value)
    assert settings.rows(cfg) == before
    row = _audit_rows(cfg)[-1]
    assert (row["verb"], row["by"], row["verdict"]) == ("set-sandbox", "agent", "refused")
    assert any(why in reason for reason in row["loosens"])
    _who(monkeypatch, "")
    assert dbcli.cmd_org(cfg, ["set-sandbox", *args]) == 0
    assert settings.rows(cfg) != before
    assert _audit_rows(cfg)[-1]["verdict"] == "ok"


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (["off"], "switches the command sandbox off"),
        (["clear"], "switches the command sandbox off"),
        (["on", "net=a.com,evil.com"], "adds evil.com to net"),
        (["on", "net=,"], "lifts the network allowlist"),
        (["on", "exclude=make *,sh *"], "adds sh * to exclude"),
        (["on", "allow_write=/data,/etc"], "adds /etc to allow_write"),
        (["on", "deny_read=~/.kube"], "lets commands read ~/.ssh"),
    ],
)
def test_sbx_12_lowering_is_human_only(tmp_path, monkeypatch, args, why):
    cfg = _cfg(tmp_path)
    _on(cfg, **{k: v for k, v in STORED.items() if k != "mode"})
    _both_ways(cfg, monkeypatch, ["acme", *args], why)


@pytest.mark.parametrize(
    "args",
    [
        ["on"],
        ["on", "net=a.com"],
        ["on", "exclude=,", "allow_write=,"],
        ["on", "deny_read=~/.ssh,~/.kube,~/.docker"],
    ],
)
def test_sbx_13_the_same_or_narrower_is_open_to_an_agent(tmp_path, monkeypatch, args):
    cfg = _cfg(tmp_path)
    _on(cfg, **{k: v for k, v in STORED.items() if k != "mode"})
    _who(monkeypatch, AGENT)
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", *args]) == 0
    row = _audit_rows(cfg)[-1]
    assert row["verdict"] == "ok" and row["by"] == "agent" and "loosens" not in row


def test_sbx_14_a_first_on_is_open_and_a_first_net_list_narrows(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _who(monkeypatch, AGENT)
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "on", "exclude=make *"]) == 0
    assert dbcli.cmd_org(cfg, ["set-sandbox", "acme", "on", "net=a.com"]) == 0
    assert sandbox.effective(cfg, "acme") == {
        "mode": "on",
        "exclude": ["make *"],
        "net": ["a.com"],
    }


def test_sbx_15_a_fleet_is_judged_against_the_org_lists_it_replaces(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _on(cfg, net=["a.com"])
    _both_ways(cfg, monkeypatch, ["acme", "on", "net=b.com", "--fleet", "f1"], "adds b.com to net")


def test_sbx_16_an_org_write_is_judged_for_the_fleets_that_inherit(tmp_path, monkeypatch):
    """The org has no row; fleet f1 is on: a `first` org list would reach f1's commands."""
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _put(cfg, "fleet", "f1", {"mode": "on"})
    _both_ways(cfg, monkeypatch, ["acme", "on", "exclude=sh *"], "adds sh * to exclude")


def test_sbx_17_lists_of_a_switched_off_row_still_count(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _put(cfg, "org", "acme", {**STORED, "mode": "off"})
    _both_ways(cfg, monkeypatch, ["acme", "on", "net=a.com,c.com"], "adds c.com to net")


def test_sbx_18_a_damaged_list_is_the_humans_to_replace(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _put(cfg, "org", "acme", {"mode": "on", "net": 5})
    _both_ways(cfg, monkeypatch, ["acme", "on", "net=a.com"], "replaces a damaged net list")


def test_sbx_19_a_fleet_of_another_org_is_refused(tmp_path, monkeypatch, human_caller):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    monkeypatch.setattr(orgs, "org_of_fleet", lambda _cfg, _fleet: "other")
    for mode in ("on", "off"):
        with pytest.raises(CctError, match="is not in org acme"):
            dbcli.cmd_org(cfg, ["set-sandbox", "acme", mode, "--fleet", "f1"])


def test_sbx_20_a_fleet_in_no_org_is_judged_on_its_own_too(tmp_path, monkeypatch):
    """Nothing is new under Bo, but `ghost` launched outside every org folder would gain `a`."""
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "Bo")
    _put(cfg, "org", "Bo", {"mode": "on", "exclude": ["a"]})
    _put(cfg, "fleet", "ghost", {"mode": "on"})
    args = ["Bo", "on", "exclude=a", "--fleet", "ghost"]
    _both_ways(cfg, monkeypatch, args, "adds a to exclude")
    # the same write for a fleet that IS in Bo adds nothing: open to an agent
    _put(cfg, "fleet", "ghost", {"mode": "on"})
    monkeypatch.setattr(orgs, "org_of_fleet", lambda _cfg, _fleet: "Bo")
    _who(monkeypatch, AGENT)
    assert dbcli.cmd_org(cfg, ["set-sandbox", *args]) == 0


@pytest.mark.parametrize(
    ("engine", "own", "named"),
    [
        ("claude", ["--settings", "mine.json"], "--settings"),
        ("claude", ["--settings={}"], "--settings"),
        ("claude", ["--add-dir", "/data"], "--add-dir /data"),
        ("codex", ["-s", "danger-full-access"], "--sandbox danger-full-access"),
        ("codex", ["-sdanger-full-access"], "--sandbox danger-full-access"),
        ("codex", ["--sandbox=danger-full-access"], "--sandbox danger-full-access"),
        ("codex", ["-s"], "--sandbox "),
        ("codex", ["-c", "sandbox_mode=danger-full-access"], "-c sandbox_mode"),
        ("codex", ["-csandbox_workspace_write.network_access=true"], "-c sandbox_workspace_write"),
        ("codex", ["--config=default_permissions=x"], "-c default_permissions"),
        ("codex", ["--add-dir=/data"], "--add-dir /data"),
        ("codex", ["-C", "/data"], "--cd /data"),
        ("codex", ["--cd=/data"], "--cd /data"),
        ("codex", ["-p", "wide"], "--profile wide"),
        ("codex", ["--profile", "wide"], "--profile wide"),
        ("codex", ["-c", "profile=wide"], "-c profile"),
    ],
)
def test_sbx_21_an_engine_command_with_its_own_box_flags_is_the_humans(
    tmp_path, monkeypatch, engine, own, named
):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    _on(cfg)
    argv = [engine, *own]
    _who(monkeypatch, AGENT)
    with pytest.raises(CctError, match="only the human may do that") as e:
        sandbox.apply(cfg, engine, argv, "acme", "f1", len(argv))
    assert e.value.exit_code == EXIT_BLOCKED and named in str(e.value)
    assert f"CCT_ENGINE_CMD_{engine.upper()}" in str(e.value)
    row = _audit_rows(cfg)[-1]
    assert (row["verb"], row["scope"], row["verdict"]) == ("launch", "acme/f1", "refused")
    assert not os.path.exists(os.path.join(cfg.cct_dir, "sandbox"))  # no profile written
    _who(monkeypatch, "")
    got = sandbox.apply(cfg, engine, argv, "acme", "f1", len(argv))
    assert got[: len(argv)] == argv and _audit_rows(cfg)[-1]["verdict"] == "ok"
    assert sum(a.startswith("--settings") for a in got) == (engine == "claude")  # never doubled


def test_sbx_22_a_confined_mode_and_other_flags_are_free(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    _on(cfg)
    _who(monkeypatch, AGENT)
    for own in (["-s", "workspace-write"], ["--sandbox=read-only"], ["-sread-only"]):
        argv = ["codex", *own, "-c", "model_reasoning_effort=high"]
        assert sandbox.apply(cfg, "codex", argv, "acme", "", len(argv)) == argv  # not doubled
    ours = ["codex", "resume", "u-1", "-C", "/p", "-p", "cct-x"]  # past the operator's command
    assert sandbox.apply(cfg, "codex", ours, "acme", "", 1)[3:] == ours[1:]
    got = sandbox.apply(cfg, "codex", ["codex", "--yolo"], "acme", "", 1)  # the bypass's alias
    assert got == ["codex", "--sandbox", "workspace-write", "--ask-for-approval", "never"]
    claude = ["claude", "--dangerously-skip-permissions", "-c"]  # claude's -c is --continue
    assert sandbox.apply(cfg, "claude", claude, "acme", "", 1)[:3] == claude
    assert not os.path.exists(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"))


def _live_switch(cfg, monkeypatch, engine, fleet="f1"):
    """`cct switch` of a live fake session: (the call, the commands its pane was respawned with)."""
    import types

    from cct import inbound, lifecycle, mapping

    cwd = os.path.join(cfg.agent_root, "acme", "p")
    os.makedirs(cwd, exist_ok=True)
    mapping.upsert(cfg, "ag", cwd=cwd, uuid="u-1", engine=engine, fleet=fleet, account="b")
    mapping.set_fields(cfg, "ag", pty=False)
    ran = []
    tmux = types.SimpleNamespace(
        has_session=lambda n: True,
        # `#{pane_start_command}`: the whole command as one quoted word
        display=lambda n, f: shlex.quote(ran[-1]) if ran else engine,
        respawn_pane=lambda n, cmd, cwd="": ran.append(cmd),
        set_option=lambda *a: None,
        set_session_env=lambda *a: None,
    )
    world = types.SimpleNamespace(
        cfg=cfg,
        tmux=tmux,
        mapping=lambda n: mapping.load(cfg, n),
        has_live=lambda n: True,
        live_names=lambda: ["ag"],
    )
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: ("", lifecycle.SELF_BARE))
    for mod, name in (
        (lifecycle, "_pretrust_cwd"),
        (lifecycle, "_wait_ready_marker"),
        (inbound, "prepare_launch"),
    ):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "yolo_forever", lambda c: True)
    return lambda: lifecycle.switch(cfg, world, "ag", "default"), ran


@pytest.mark.parametrize(
    ("engine", "boxed", "bypass"),
    [
        ("claude", "--settings", ""),
        ("codex", "--sandbox workspace-write", "--dangerously-bypass-approvals-and-sandbox"),
    ],
)
def test_sbx_23_a_live_switch_keeps_the_sandbox(tmp_path, monkeypatch, engine, boxed, bypass):
    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    switch, ran = _live_switch(cfg, monkeypatch, engine)
    assert switch() == 0  # off: as before
    assert boxed not in ran[-1] and bypass in ran[-1]
    _on(cfg)
    assert switch() == 0
    assert len(ran) == 2 and boxed in ran[-1]
    assert not bypass or bypass not in ran[-1]


def test_sbx_24_a_live_switch_that_cannot_be_confined_respawns_nothing(tmp_path, monkeypatch):
    from cct import mapping

    cfg = _cfg(tmp_path)
    sandbox.probe(cfg, fresh=True, platform="linux", proc_root=_proc(tmp_path, restrict=0))
    cfg.env["CCT_ENGINE_CMD_CLAUDE"] = "claude --settings mine.json"
    _on(cfg)
    orgs.add_fleet(cfg, "acme", "f1")
    switch, ran = _live_switch(cfg, monkeypatch, "claude")
    _who(monkeypatch, AGENT)
    before = mapping.load(cfg, "ag")
    with pytest.raises(CctError, match="only the human may do that"):
        switch()
    assert ran == [] and mapping.load(cfg, "ag") == before
    _who(monkeypatch, "")
    assert switch() == 0
    assert len(ran) == 1 and "--settings mine.json" in ran[0]


@pytest.mark.parametrize("store", ["file", "db"])
@pytest.mark.parametrize(
    "bad",
    ["on", None, [], {"mode": "ON"}, {"net": []}, {"mode": "on", "net": "a.example"},
     {"mode": "off", "exclude": [1]}],
)  # fmt: skip
def test_sbx_90_a_damaged_sandbox_row_refuses_to_start(
    tmp_path, capsys, monkeypatch, human_caller, store, bad
):
    from cct import db, settings

    cfg = _cfg(tmp_path)
    if store == "db":
        env = {**cfg.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "settings"}
        cfg = Config.from_env(env)
        db.init(cfg)
    monkeypatch.setattr(settings, "_NOTED", set())
    orgs.add_org_file(cfg, "acme")
    for kind, scope, fleet in (("org", "acme", ""), ("fleet", "f1", "f1")):
        settings.set_value(cfg, kind, scope, "sandbox", bad)
        capsys.readouterr()
        assert sandbox.enabled(cfg, "acme", fleet)
        assert f"the sandbox row of {kind} {scope} is damaged" in capsys.readouterr().err
        with pytest.raises(CctError, match=f"sandbox row of {kind} {scope} is damaged"):
            sandbox.apply(cfg, "claude", ["claude"], "acme", fleet, 1)
        assert sandbox.command(cfg, "set-sandbox", ["acme", "off"], fleet, False) == 0
        argv = ["claude"]
        assert sandbox.apply(cfg, "claude", argv, "acme", fleet, 1) is argv


@pytest.mark.parametrize("bad", [{"mode": 5}, "on"])
def test_sbx_91_an_agent_cannot_overwrite_a_damaged_row(tmp_path, monkeypatch, bad):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    _put(cfg, "org", "acme", bad)
    _both_ways(cfg, monkeypatch, ["acme", "on", "net=a.com"], "replaces a damaged net list")


def test_sbx_92_a_damaged_org_row_is_not_loosened_by_a_fleet_write(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    _put(cfg, "org", "acme", {"mode": 5})
    _who(monkeypatch, AGENT)
    with pytest.raises(CctError, match="only the human may do that"):
        sandbox.command(cfg, "set-sandbox", ["acme", "on", "net=a.com"], "f1", False)


def test_sbx_93_an_org_write_beside_a_damaged_fleet_row_stays_free(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    _put(cfg, "org", "acme", {"mode": "on"})
    _put(cfg, "fleet", "f1", {"mode": 5})
    _who(monkeypatch, AGENT)
    assert sandbox.command(cfg, "set-sandbox", ["acme", "on", "net=a.com"], "", False) == 0


def test_sbx_94_a_rename_keeps_the_damage_and_a_fork_cannot_leave_it(tmp_path):
    from cct import settings

    cfg = _cfg(tmp_path)
    _put(cfg, "fleet", "f1", {"mode": 5})
    sandbox.carry(cfg, "f1", "f2", io.StringIO())
    assert sandbox.damaged(settings.find(cfg, "fleet", "f2", "sandbox"))
    assert sandbox.any_on(cfg)
    broken = sandbox.effective(cfg, "", "f1")
    assert sandbox.looser(broken, {"mode": "on"}) == "what it allowed here is unknown"
    assert sandbox.looser(broken, broken) == ""
