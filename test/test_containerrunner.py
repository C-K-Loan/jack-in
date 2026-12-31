"""CRN: the container runner's setting, refusals and generated commands (pure, no podman)."""

import json
import os
import re
import types
import uuid

import pytest

from cct import containerrunner as cr
from cct import db, dbcli, isolation, orgs, sandbox, settings, toolscatalog
from cct.config import Config
from cct.errors import CctError


@pytest.fixture(autouse=True)
def broker_calls(monkeypatch):
    from cct import egressbroker

    calls = []
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")  # setup is the human's
    monkeypatch.setattr(egressbroker, "ensure", lambda cfg, org, fleet="": calls.append(org))
    return calls


def _cfg(tmp_path, flag="", sub="home"):
    home = tmp_path / sub
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
    if flag:
        env["CCT_RUNNER_CONTAINER"] = flag
    cfg = Config.from_env(env)
    orgs.add_org_file(cfg, "acme")
    return cfg


def test_crn_01_default_is_scope_and_the_flag_is_off(tmp_path):
    cfg = _cfg(tmp_path)
    assert cr.effective(cfg, "acme") == "scope" and not cr.flag_on(cfg)
    assert not cr.wanted(cfg, "acme") and cr.refusal(cfg, "claude", "acme") == ""


def test_crn_02_set_runner_org_and_fleet_and_clear(tmp_path, capsys):
    cfg = _cfg(tmp_path, "on")
    assert cr.command(cfg, "set-runner", ["acme", "container"], "", False) == 0
    assert cr.effective(cfg, "acme") == "container" and cr.wanted(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "scope"], "f1", False)  # a fleet can opt out
    assert not cr.wanted(cfg, "acme", "f1") and cr.wanted(cfg, "acme")
    cr.command(cfg, "set-runner", ["acme", "clear"], "f1", False)
    assert cr.wanted(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "clear"], "", False)
    assert cr.effective(cfg, "acme") == "scope"
    capsys.readouterr()
    cr.command(cfg, "runner", [], "", True)
    assert json.loads(capsys.readouterr().out) == {
        "flag": True,
        "orgs": [{"org": "acme", "runner": "scope"}],
        "profiles": [],
    }
    cr.command(cfg, "runner", [], "", False)
    assert "acme" in capsys.readouterr().out


def test_crn_03_bad_input_is_a_usage_error(tmp_path):
    cfg = _cfg(tmp_path)
    usage = r"set-runner: <org> \[--fleet <fleet>\] scope\|container\|clear"
    for sub, rest, why in [
        ("set-runner", ["acme"], usage),
        ("set-runner", ["acme", "vm"], usage),
        ("set-runner", ["nope", "container"], "set-runner: no such org 'nope'"),
        ("runner", ["nope"], "org runner: no such org 'nope'"),
    ]:
        with pytest.raises(CctError, match=why):
            cr.command(cfg, sub, rest, "", False)


def test_crn_04_never_fail_open(tmp_path, capsys):
    off = _cfg(tmp_path)
    cr.command(off, "set-runner", ["acme", "container"], "", False)
    assert "REFUSED" in capsys.readouterr().err
    assert "not on here" in cr.refusal(off, "opencode", "acme")
    on = _cfg(tmp_path, "on")
    assert cr.refusal(on, "opencode", "acme") == ""
    assert cr.refusal(on, "claude", "acme") == ""
    assert "carries only opencode, claude" in cr.refusal(on, "codex", "acme")
    assert "carries only opencode, claude" in cr.refusal(on, "agy", "acme")
    assert not cr.wanted(off, "acme")  # the flag is part of "wanted", the refusal covers the gap


def test_crn_05_run_argv_is_hardened_and_bounded():
    lim = {"mem_max": 1 << 30, "pids": 100, "cpu_quota": 250}
    sock = "/home/u/.cct/egress-sock/acme"
    a = cr.run_argv("cct-org-acme", "/home/u/Agent/acme", "/home/cct-org-acme", lim, sockdir=sock)
    for want in (
        "--read-only",
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        "--network=none",
        "--userns=keep-id",
        "--name=cct-org-acme",
        "--volume=/home/u/Agent/acme:/home/u/Agent/acme:rw,nosuid,nodev",
        "--volume=/home/cct-org-acme/state:/state:rw,nosuid,nodev",
        f"--volume={sock}:{sock}:ro",  # the broker socket dir: outside the org folder, read-only
        f"--env=CCT_EGRESS_SOCK={sock}/proxy.sock",
        f"--memory={1 << 30}",
        f"--memory-swap={1 << 30}",
        "--pids-limit=100",
        "--cpus=2.5",
    ):
        assert want in a
    assert a[-1] == "cct-org-agent" and a[:2] == ["podman", "run"]
    assert not [x for x in a if x.startswith(("--privileged", "--cap-add", "--device", "--pid="))]
    # no host ~/.cct EXCEPT the one read-only socket directory under it
    assert not any(re.search(r"/\.cct(/|:|$)", x) for x in a if sock not in x)
    bare = cr.run_argv("u", "/o", "/h", {}, sockdir="/s")
    assert not [x for x in bare if x.startswith(("--memory", "--pids", "--cpus"))]


def test_crn_06_paths_must_be_plain_absolute():
    for bad in ("rel", "/a:/b", "/a/../b", "/a b", "/a,b"):
        with pytest.raises(
            CctError, match=re.escape(f"org folder {bad!r} is not a plain absolute path")
        ):
            cr.run_argv("u", bad, "/h", {})
        with pytest.raises(CctError, match=re.escape(f"cwd {bad!r} is not a plain absolute path")):
            cr.enter_argv("u", "n", bad, ["x"])


def test_crn_07_enter_argv_hops_down_and_uses_the_container_binary(tmp_path):
    out = cr.ContainerRunner(_cfg(tmp_path)).wrap(
        ["/home/user/.opencode/bin/opencode", "-m", "x"], "ag", "acme", "", "/o/acme/p"
    )
    assert out == [
        "env", "-C", "/", "sudo", "-n", "-u", "cct-org-acme", "/usr/local/bin/cct-enter",
        "ag", "/o/acme/p", "--", "opencode", "-m", "x",
    ]  # fmt: skip


def test_crn_08_cli_dispatch(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert dbcli.cmd_org(cfg, ["set-runner", "acme", "container"]) == 0
    assert dbcli.cmd_org(cfg, ["runner", "acme", "--json"]) == 0
    assert '"container"' in capsys.readouterr().out


def _hop(tmp_path, rc=0, err=""):
    log = tmp_path / "hop.log"
    f = tmp_path / "hop"
    f.write_text(f'#!/bin/sh\necho "$*" >> {log}\n[ {rc} = 0 ] || echo "{err}" >&2\nexit {rc}\n')
    f.chmod(0o755)
    return str(f), log


def _boxcfg(tmp_path, hop="", *, sandbox=False):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"}
    env["CCT_RUNNER_CONTAINER"] = "on"
    if sandbox:
        env["CCT_SANDBOX_ORGS"] = "acme"
    if hop:
        env["CCT_TEST_CONTAINER_HOP"] = hop
    cfg = Config.from_env(env)
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "container"], "", False)
    return cfg


def _fake_default(tmp_path, **over):
    base = {
        "defaultAction": "SCMP_ACT_ERRNO",
        "defaultErrnoRet": 38,
        "archMap": [],
        "syscalls": [
            {"names": ["read", "clone", "clone3", "unshare", "keyctl"], "action": "SCMP_ACT_ALLOW"},
            {"names": ["bpf"], "action": "SCMP_ACT_ALLOW", "includes": {"caps": ["CAP_SYS_ADMIN"]}},
            {"names": ["io_uring_setup"], "action": "SCMP_ACT_ALLOW"},
        ],
    }
    base.update(over)
    path = tmp_path / "default.json"
    path.write_text(json.dumps(base))
    return str(path)


def test_crn_08b_seccomp_profile_path_is_idempotent_and_world_readable(tmp_path):
    env = {"HOME": str(tmp_path / "h"), "CCT_TEST_MODE": "1"}
    cfg = Config.from_env(env)
    path = cr.seccomp_profile_path(cfg)
    assert path == os.path.join(cfg.cct_dir, "seccomp-no-userns.json")
    body = json.loads(open(path, encoding="utf-8").read())
    assert body == cr.seccomp_profile()
    assert oct(os.stat(path).st_mode)[-3:] == "644"
    mtime = os.stat(path).st_mtime
    assert cr.seccomp_profile_path(cfg) == path
    assert os.stat(path).st_mtime == mtime  # unchanged content: not rewritten


def test_crn_08e_profile_is_the_default_plus_our_rules(tmp_path):
    body = cr.seccomp_profile(_fake_default(tmp_path))
    assert body["defaultAction"] == "SCMP_ACT_ERRNO" and body["defaultErrnoRet"] == 38
    rules = body["syscalls"]
    assert rules[: len(cr.EXTRA_RULES)] == cr.EXTRA_RULES  # ours first (ordering note)
    rest = rules[len(cr.EXTRA_RULES) :]
    assert rest == [{"names": ["read"], "action": "SCMP_ACT_ALLOW"}]  # the default's rest, kept
    deny = rules[0]
    assert deny["names"] == ["clone", "unshare"] and deny["action"] == "SCMP_ACT_ERRNO"
    assert deny["args"][0] == {
        "index": 0,
        "value": 0x10000000,
        "valueTwo": 0x10000000,
        "op": "SCMP_CMP_MASKED_EQ",
    }
    assert rules[1]["action"] == "SCMP_ACT_ALLOW" and rules[1]["args"][0]["valueTwo"] == 0
    by = {n: r for r in rules[:5] for n in r["names"] if "errnoRet" in r}
    assert by["clone3"]["errnoRet"] == 38  # ENOSYS: glibc falls back
    for n in ("io_uring_setup", "io_uring_enter", "io_uring_register"):
        assert by[n]["errnoRet"] == 38
    for n in ("bpf", "keyctl", "add_key", "request_key", "userfaultfd"):
        assert by[n]["errnoRet"] == 1


@pytest.mark.parametrize(
    "content",
    [None, "{not json", "[]", '{"defaultAction": "SCMP_ACT_ERRNO"}']
    + [
        json.dumps({"defaultAction": a, "syscalls": []})
        for a in ("SCMP_ACT_ALLOW", "SCMP_ACT_LOG", None)
    ]
    + [json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": [{"action": "x"}]})],
)
def test_crn_08f_profile_fails_closed(tmp_path, content):
    path = tmp_path / "d.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(CctError) as err:
        cr.seccomp_profile(str(path))
    assert "refusing to start a cell with a looser profile" in str(err.value)


def test_crn_08c_run_argv_adds_seccomp_only_when_given_a_path(tmp_path):
    bare = cr.run_argv("u", "/o/d", "/h", {}, sockdir="/s")
    assert not any("seccomp" in a for a in bare)
    with_it = cr.run_argv("u", "/o/d", "/h", {}, sockdir="/s", seccomp="/etc/cct/seccomp.json")
    assert "--security-opt=seccomp=/etc/cct/seccomp.json" in with_it


def test_crn_08d_prepare_passes_seccomp_only_for_a_sandbox_org(tmp_path, broker_calls):
    hop, log = _hop(tmp_path)
    cfg = _boxcfg(tmp_path, hop)
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    assert "seccomp" not in log.read_text()  # a plain org: no seccomp override

    sbx = _boxcfg(tmp_path, hop, sandbox=True)
    log.write_text("")
    cr.ContainerRunner(sbx).prepare("acme", "f1")
    line = log.read_text().strip()
    expected = f"--security-opt=seccomp={sbx.cct_dir}/seccomp-no-userns.json"
    assert expected in line


def test_crn_09_prepare_ensures_the_container_through_the_hop(tmp_path, broker_calls):
    hop, log = _hop(tmp_path)
    cfg = _boxcfg(tmp_path, hop)
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    assert broker_calls == ["acme"]  # the broker is up BEFORE the container starts
    line = log.read_text().strip()
    assert line.startswith(
        "sudo -n -u cct-org-acme /usr/local/bin/cct-enter --ensure -- podman run"
    )
    assert "--network=none" in line and line.endswith("cct-org-agent")
    assert f"{cfg.agent_root}/acme" in line


def test_crn_10_a_failed_ensure_refuses_and_test_mode_has_no_real_host(tmp_path):
    hop, _ = _hop(tmp_path, rc=3, err="boom")
    with pytest.raises(CctError, match=r"could not be started.*boom"):
        cr.ContainerRunner(_boxcfg(tmp_path, hop)).prepare("acme", "")
    with pytest.raises(CctError, match="no container host"):
        cr.ContainerRunner(_boxcfg(tmp_path)).prepare("acme", "")
    gone = _boxcfg(tmp_path, str(tmp_path / "missing-hop"))
    with pytest.raises(CctError, match="rc 127"):
        cr.ContainerRunner(gone).prepare("acme", "")


def test_crn_11_the_launch_gate_refuses_and_drops_pty(tmp_path):
    from cct import lifecycle

    cfg = _boxcfg(tmp_path)
    assert lifecycle._container_gate(cfg, "opencode", "f1", True) is False  # contained: no pty
    with pytest.raises(CctError, match="carries only opencode"):
        lifecycle._container_gate(cfg, "agy", "f1", True)
    plain = _cfg(tmp_path, sub="plain")  # a host with no container setting at all
    assert lifecycle._container_gate(plain, "claude", "", True) is True  # untouched when scope


def test_crn_12_the_pane_runs_the_enter_hop_not_the_host_engine(tmp_path):
    import types

    from cct import lifecycle
    from cct.engines import ENGINES

    hop, log = _hop(tmp_path)
    cfg = _boxcfg(tmp_path, hop)
    started = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: started.append(cmd),
        set_options=lambda n, o: None,
    )
    world = types.SimpleNamespace(tmux=tmux)
    cwd = f"{cfg.agent_root}/acme/p"
    lifecycle._launch_pane(
        cfg, world, "ag", cwd, ["/h/.opencode/bin/opencode", "-m", "x"],
        ENGINES["opencode"], {}, {}, "f1", "", "ptyident", model="x",
    )  # fmt: skip
    assert "env -C / sudo -n -u cct-org-acme /usr/local/bin/cct-enter ag" in started[0]
    assert "-- opencode -m x" in started[0] and "ptyhost" not in started[0]
    assert "--ensure" in log.read_text()


def test_crn_13_outside_test_mode_the_hop_command_runs_for_real(tmp_path):
    cfg = Config.from_env({"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert not cfg.test_mode
    assert cr._exec(cfg, ["true"]).returncode == 0
    assert cr._exec(cfg, ["/nonexistent/hop"]).returncode == 127


def test_crn_14_runner_and_show_name_the_net_mode_only_for_a_container_org(
    tmp_path, capsys, human_caller
):
    cfg = _cfg(tmp_path, "on")
    dbcli.cmd_org(cfg, ["show", "acme"])
    assert "runner:" not in capsys.readouterr().out  # a plain org's output is unchanged
    cr.command(cfg, "set-runner", ["acme", "container"], "", False)
    from cct import egressbroker

    egressbroker.command(cfg, "set-net", ["acme", "allowlist", "allow=api.mistral.ai:443"], False)
    capsys.readouterr()
    dbcli.cmd_org(cfg, ["show", "acme"])
    assert "runner: container, net allowlist api.mistral.ai:443" in capsys.readouterr().out
    cr.command(cfg, "runner", [], "", False)
    assert "container, net allowlist api.mistral.ai:443" in capsys.readouterr().out
    cr.command(cfg, "runner", ["acme"], "", True)
    row = json.loads(capsys.readouterr().out)["orgs"][0]
    assert row["net"] == {"mode": "allowlist", "allow": ["api.mistral.ai:443"]}
    assert cr.summary(cfg, "nobody") == "scope"


def test_crn_12_a_contained_mistral_launch_needs_no_host_key_file(tmp_path):
    """The key is the org's podman secret inside the container, not ~/.cct/keys/mistral.key."""
    from cct import lifecycle

    cfg = _boxcfg(tmp_path)  # org of f1 runs `container`, flag on
    assert lifecycle._key_comes_from_the_container(cfg, "mistral/ministral-3b-latest", "f1")
    assert not lifecycle._key_comes_from_the_container(cfg, "openrouter/x", "f1")  # no secret
    assert not lifecycle._key_comes_from_the_container(cfg, "mistral/x", "")  # no org: the host
    assert not lifecycle._key_comes_from_the_container(_cfg(tmp_path), "mistral/x", "f1")  # scope
    # a SANDBOX org's opencode takes OPENROUTER_API_KEY from its own secret: no fleet key file
    (tmp_path / "sbx").mkdir()
    sbx = _boxcfg(tmp_path / "sbx", sandbox=True)
    assert lifecycle._key_comes_from_the_container(sbx, "", "f1")
    assert lifecycle._key_comes_from_the_container(sbx, "openrouter/x", "f1")
    assert not lifecycle._key_comes_from_the_container(sbx, "openrouter/x", "")  # no org: host


def test_crn_13_the_fleets_own_limits_size_the_container_it_creates(tmp_path, broker_calls):
    from cct import limits

    hop, log = _hop(tmp_path)
    cfg = _boxcfg(tmp_path, hop)
    limits.command(cfg, "set-limits", ["acme", "mem=1G", "pids=500"], "f1", False)
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    line = log.read_text().strip()
    assert f"--memory={1 << 30}" in line and "--pids-limit=500" in line


def test_crn_14_profiles_lists_the_container_orgs_and_fleets_for_the_dashboard(tmp_path, capsys):
    cfg = _boxcfg(tmp_path)  # org acme is container
    orgs.add_org_file(cfg, "plain")
    orgs.add_fleet(cfg, "plain", "sandbox")
    cr.command(cfg, "set-runner", ["plain", "container"], "sandbox", False)
    capsys.readouterr()
    rows = cr.profiles(cfg)
    assert [(r["org"], r["fleet"]) for r in rows] == [("acme", ""), ("plain", "sandbox")]
    row = rows[1]
    assert row["runner"] == "container" and row["enabled"] is True
    assert row["user"] == "cct-org-plain" and row["image"] == "cct-org-agent"
    assert row["engines"] == ["opencode", "claude"]
    assert row["secrets"] == [
        "claude_token",
        "fetch_addr",
        "fetch_done_dir",
        "mistral_key",
        "openrouter_key",
        "torrent_token",
    ]  # no rotating credential
    assert row["state"] == "/home/cct-org-plain/state" and row["net"]["mode"]
    assert set(row["limits"]) <= {"mem_max", "cpu_quota", "pids"}
    cr.command(cfg, "runner", [], "", True)
    assert [p["fleet"] for p in json.loads(capsys.readouterr().out)["profiles"]] == ["", "sandbox"]


def test_crn_15_an_org_that_cannot_be_derived_fails_closed_when_any_org_runs_contained(
    tmp_path, monkeypatch
):
    from cct import lifecycle

    cfg = _boxcfg(tmp_path)  # acme is container
    monkeypatch.setattr(orgs, "org_of_fleet", lambda c, f: None)  # registry unreachable
    with pytest.raises(CctError, match="cannot tell which org"):
        lifecycle._container_gate(cfg, "opencode", "f1", True)
    with pytest.raises(CctError, match="cannot tell which org"):
        lifecycle._container_gate(cfg, "opencode", "", True, "/elsewhere/x")
    os.makedirs(f"{cfg.agent_root}/acme/p")
    inside = f"{cfg.agent_root}/acme/p"  # no fleet, but the folder names the org
    assert cr.launch_org(cfg, "", inside) == "acme"
    assert lifecycle._container_gate(cfg, "opencode", "", True, inside) is False
    # a host with NO container setting anywhere is untouched: unknown org stays scope
    plain = _cfg(tmp_path, sub="plain")
    assert cr.launch_org(plain, "", "/elsewhere/x") == ""
    assert lifecycle._container_gate(plain, "claude", "", True, "/elsewhere/x") is True
    # the key lookup never raises (it only decides where a key file is needed)
    assert cr.launch_org(cfg, "f1", "", strict=False) == ""


def test_crn_16_unreadable_settings_count_as_maybe_container(tmp_path, monkeypatch):
    from cct import settings

    cfg = _cfg(tmp_path)

    def boom(c):
        raise OSError("db down")

    monkeypatch.setattr(settings, "_rows", boom)
    assert cr._any_container(cfg) is True
    with pytest.raises(CctError, match="cannot tell which org"):
        cr.launch_org(cfg, "", "/elsewhere")


def test_crn_17_a_directory_under_the_root_but_in_no_org_folder_names_no_org(tmp_path):
    cfg = _boxcfg(tmp_path)
    os.makedirs(f"{cfg.agent_root}/stray/p")
    assert cr._org_of_cwd(cfg, f"{cfg.agent_root}/stray/p") == ""
    assert cr._org_of_cwd(cfg, "") == "" and cr._org_of_cwd(cfg, cfg.agent_root) == ""


def test_crn_18_existing_git_hooks_dirs_are_read_only_inside_the_box(tmp_path):
    org = tmp_path / "acme"
    for d in ("p1/.git/hooks", "p2/.git/hooks", "p3/src", ".git/hooks", ".hidden/.git/hooks"):
        (org / d).mkdir(parents=True)
    (org / "p4/.git").mkdir(parents=True)
    (org / "p4/.git/hooks").symlink_to(tmp_path)  # a symlinked hooks dir is never mounted
    got = cr.hook_overlays(str(org))
    assert got == [str(org / ".git/hooks"), str(org / "p1/.git/hooks"), str(org / "p2/.git/hooks")]
    a = cr.run_argv("u", str(org), "/h", {}, sockdir="/s")
    assert f"--volume={org}/p1/.git/hooks:{org}/p1/.git/hooks:ro" in a
    assert a.index(f"--volume={org}:{org}:rw,nosuid,nodev") < a.index(
        f"--volume={org}/p1/.git/hooks:{org}/p1/.git/hooks:ro"
    )
    assert cr.hook_overlays(str(tmp_path / "nowhere")) == []


def test_crn_18b_a_hooks_overlay_never_goes_through_a_symlink(tmp_path, capsys):
    org = tmp_path / "acme"
    out = tmp_path / "outside"
    for d in (org / "real/.git/hooks", org / "deep/er/.git/hooks", out / ".git/hooks"):
        d.mkdir(parents=True)
    (org / "link").symlink_to("real")
    (org / "nested").symlink_to(org / "deep/er")
    (org / "bad name/.git/hooks").mkdir(parents=True)  # not mountable, as before
    assert cr.hook_overlays(str(org)) == [f"{org}/real/.git/hooks", f"{org}/deep/er/.git/hooks"]
    assert capsys.readouterr().err == ""
    (org / "acme-2").symlink_to(f"{org}-2")  # a sibling that shares the prefix
    (tmp_path / "acme-2/.git/hooks").mkdir(parents=True)
    for i in range(3):
        (org / f"evil{i}").symlink_to(out)
    (org / "store/hooks").mkdir(parents=True)
    (org / "odd").mkdir()
    (org / "odd/.git").symlink_to("../store")  # inside, but not a .git/hooks
    argv = cr.run_argv("u", str(org), "/h", {}, sockdir="/s")
    assert [a for a in argv if a.endswith("/hooks:ro")] == [
        f"--volume={org}/{p}/.git/hooks:{org}/{p}/.git/hooks:ro" for p in ("real", "deep/er")
    ]
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "/acme-2/.git/hooks'" in err and "and 2 more: a symlink" in err


def test_crn_15_cell_launch_never_inherits_the_callers_cwd(tmp_path, monkeypatch):
    """P0: `sudo -u <cell user>` keeps the caller's cwd and the cell user has no access under /home.

    Spawn and revive both build the pane through `_launch_pane`; the `--ensure` hop runs in
    `prepare`. Run both from a caller cwd (stands in for /home/user) with a fake `sudo` / hop that
    records the cwd it was started with: it is `/`, never the caller's.
    """
    import shlex
    import subprocess
    import types

    from cct import lifecycle
    from cct.engines import ENGINES

    caller = tmp_path / "callerhome"
    caller.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    seen = tmp_path / "cwds.log"
    fake = bindir / "sudo"
    fake.write_text(f"#!/bin/sh\npwd -P >> {seen}\n")
    fake.chmod(0o755)
    hop = tmp_path / "hop"
    hop.write_text(f"#!/bin/sh\npwd -P >> {seen}\n")
    hop.chmod(0o755)
    cfg = _boxcfg(tmp_path, str(hop))
    monkeypatch.chdir(caller)
    cr.ContainerRunner(cfg).prepare("acme", "f1")  # the `--ensure` hop
    cmds = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: cmds.append(cmd),
        set_options=lambda n, o: None,
    )
    for _ in ("spawn", "revive"):  # both routes end in the same pane launch
        lifecycle._launch_pane(
            cfg, types.SimpleNamespace(tmux=tmux), "ag", f"{cfg.agent_root}/acme/p",
            ["/h/.opencode/bin/opencode", "-m", "x"], ENGINES["opencode"], {}, {}, "f1", "",
            "ptyident", model="x",
        )  # fmt: skip
    for cmd in cmds:  # what tmux would run, started from the caller's directory
        argv = [str(fake) if a == "sudo" else a for a in shlex.split(cmd)]
        subprocess.run(argv, cwd=caller, env={"PATH": "/usr/bin:/bin"}, check=True)
    got = seen.read_text().split()
    assert len(got) >= 3 and set(got) == {"/"}  # ensure hop + both pane hops, none in `caller`


SOCK = "/srv/cct-cells/f1/sock"
LIM = {"mem_max": 1 << 30, "pids": 100, "cpu_quota": 250}
ROOT_CAPS = "CHOWN,DAC_OVERRIDE,FOWNER,FSETID,SETUID,SETGID,SETFCAP,KILL"
_ARGS = ("cct-org-f1", "/srv/cct-cells/f1/project", "/home/cct-org-f1", LIM)
_PROXY = "http://127.0.0.1:3128"


def test_crn_20_golden_argv_without_root_is_unchanged_by_the_profile_args():
    assert cr.run_argv(*_ARGS, sockdir=SOCK, seccomp="/srv/cct-cells/f1/seccomp.json") == [
        "podman", "run", "--detach", "--init", "--name=cct-org-f1", "--read-only",
        "--cap-drop=all", "--security-opt=no-new-privileges",
        "--security-opt=seccomp=/srv/cct-cells/f1/seccomp.json", "--network=none",
        "--userns=keep-id", "--tmpfs=/tmp:rw,nosuid,nodev,size=512m",
        "--volume=/srv/cct-cells/f1/project:/srv/cct-cells/f1/project:rw,nosuid,nodev",
        "--volume=/home/cct-org-f1/state:/state:rw,nosuid,nodev", f"--volume={SOCK}:{SOCK}:ro",
        "--env=HOME=/state", f"--env=CCT_EGRESS_SOCK={SOCK}/proxy.sock",
        f"--env=HTTPS_PROXY={_PROXY}", f"--env=HTTP_PROXY={_PROXY}",
        "--env=NO_PROXY=127.0.0.1,localhost", f"--memory={1 << 30}", f"--memory-swap={1 << 30}",
        "--pids-limit=100", "--cpus=2.5", "cct-org-agent",
    ]  # fmt: skip


def test_crn_21_golden_argv_with_root_and_tools():
    a = cr.run_argv(
        *_ARGS, sockdir=SOCK, seccomp="/srv/cct-cells/f1/seccomp.json", root=True,
        tools=["build", "sqlite"],
    )  # fmt: skip
    label = toolscatalog.tools_hash(["sqlite", "build"])
    assert (
        re.fullmatch(r"[0-9a-f]{12}", label)
        and toolscatalog.tools_hash(["build", "sqlite"]) == label
    )
    # ONE hash: the container's label is the label the image build stamps (`image: OK`)
    assert f"--label=cct.tools={label}" in a
    assert f"--label cct.tools={label}" in toolscatalog.build_command("u", ["sqlite", "build"])
    assert a == [
        "podman", "run", "--detach", "--init", "--name=cct-org-f1",
        "--cap-drop=all", f"--cap-add={ROOT_CAPS}", "--security-opt=no-new-privileges",
        "--security-opt=seccomp=/srv/cct-cells/f1/seccomp.json", "--network=none",
        "--label=cct.profile=root", f"--label=cct.tools={label}",
        "--tmpfs=/tmp:rw,nosuid,nodev,size=512m",
        "--volume=/srv/cct-cells/f1/project:/srv/cct-cells/f1/project:rw,nosuid,nodev",
        "--volume=/home/cct-org-f1/state:/state:rw,nosuid,nodev", f"--volume={SOCK}:{SOCK}:ro",
        "--env=HOME=/state", f"--env=CCT_EGRESS_SOCK={SOCK}/proxy.sock",
        f"--env=HTTPS_PROXY={_PROXY}", f"--env=HTTP_PROXY={_PROXY}",
        "--env=NO_PROXY=127.0.0.1,localhost",
        f"--env=https_proxy={_PROXY}", f"--env=http_proxy={_PROXY}",
        "--env=no_proxy=127.0.0.1,localhost",
        f"--memory={1 << 30}", f"--memory-swap={1 << 30}", "--pids-limit=100", "--cpus=2.5",
        "cct-org-agent",
    ]  # fmt: skip
    # tools alone (root off) only adds the label; the tool list never reaches the argv as text
    t = cr.run_argv(*_ARGS, sockdir=SOCK, tools=["media"])
    assert f"--label=cct.tools={toolscatalog.tools_hash(['media'])}" in t and "--read-only" in t
    assert not [x for x in t if "media" in x]
    assert not [x for x in cr.run_argv(*_ARGS, sockdir=SOCK) if "label" in x]


def test_crn_22_root_never_mounts_a_host_socket_and_adds_no_other_privilege():
    for root in (False, True):
        a = cr.run_argv(*_ARGS, sockdir=SOCK, root=root, tools=["build"])
        vols = [x.split("=", 1)[1].split(":")[0] for x in a if x.startswith("--volume=")]
        assert vols == ["/srv/cct-cells/f1/project", "/home/cct-org-f1/state", SOCK]
        text = " ".join(a)
        for bad in ("docker.sock", "podman.sock", "/run/user", "/var/run", "/run/podman"):
            assert bad not in text
        assert "--network=none" in a and "--security-opt=no-new-privileges" in a
        assert not [x for x in a if x.startswith(("--privileged", "--device", "--pid=", "--net"))
                    and x != "--network=none"]  # fmt: skip
        assert "--userns=host" not in a and "--cap-add=ALL" not in a
        for cap in ("SYS_ADMIN", "NET_ADMIN", "NET_RAW", "SYS_PTRACE", "MKNOD", "SYS_CHROOT"):
            assert cap not in text
    assert [x for x in cr.run_argv(*_ARGS, sockdir=SOCK, root=True) if "cap-add" in x] == [
        f"--cap-add={ROOT_CAPS}"
    ]


def test_crn_23_tools_must_be_catalog_names():
    for bad in (["rm -rf"], ["python,evil"], ["../x"]):
        with pytest.raises(CctError, match="catalog names"):
            cr.run_argv(*_ARGS, sockdir=SOCK, tools=bad)


def _profile_cfg(tmp_path, hop, row):
    from cct import settings

    cfg = _boxcfg(tmp_path, hop)
    settings.set_value(cfg, "fleet", "f1", "isolation", row)
    return cfg


def test_crn_24_prepare_launches_the_cells_resolved_root_and_tools(tmp_path, broker_calls):
    hop, log = _hop(tmp_path)
    cfg = _profile_cfg(tmp_path, hop, {"state": "on", "root": True, "tools": ["build"]})
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    line = log.read_text()
    assert "--userns" not in line and f"--cap-add={ROOT_CAPS}" in line  # podman's rootless default
    assert "--read-only" not in line and "--label=cct.profile=root" in line
    assert f"--label=cct.tools={toolscatalog.tools_hash(['build'])}" in line
    log.write_text("")
    quiet = _profile_cfg(tmp_path, hop, {"state": "on"})
    cr.ContainerRunner(quiet).prepare("acme", "f1")
    line = log.read_text()
    assert "--read-only" in line and "--userns=keep-id " in line and "--label" not in line
    # a cell-wide `root` of the ORG row does not reach a legacy whole-org container (no cell)
    log.write_text("")
    org = _boxcfg(tmp_path, hop)
    cr.ContainerRunner(org).prepare("acme", "")
    assert "--read-only" in log.read_text() and "cap-add" not in log.read_text()


# ---- the devices plugin's grant: rows, marker, spec, argv (DEVICES-PLUGIN) -------------------


def _cells_root(tmp_path, monkeypatch, slug="acme--f1"):
    """A provisioned fleet cell under a sandbox CELLS_ROOT; returns its root dir."""
    from cct import isolation

    monkeypatch.setattr(isolation, "CELLS_ROOT", str(tmp_path / "cells"))
    root = tmp_path / "cells" / slug
    root.mkdir(parents=True, exist_ok=True)
    return root


def _dev_link(tmp_path, name="usb-Test_A-if00"):
    """A by-id style symlink to /dev/null: a real char device, stable name, no hardware."""
    byid = tmp_path / "byid"
    byid.mkdir(exist_ok=True)
    link = byid / name
    link.symlink_to("/dev/null")
    return link


def test_crn_25_run_argv_maps_devices_to_stable_inbox_paths_and_the_transmit_env():
    argv = cr.run_argv(
        "u",
        "/tmp/o",
        "/tmp/h",
        {},
        sockdir="/tmp/s",
        devices=("/dev/null",),
        transmit="filtered",
    )
    assert "--device=/dev/null:/dev/cct/dev0" in argv  # the node, at a STABLE in-box path
    assert "--env=CCT_DEVICES_TRANSMIT=filtered" in argv
    argv = cr.run_argv("u", "/tmp/o", "/tmp/h", {}, sockdir="/tmp/s")  # no grant
    assert not [a for a in argv if "--device" in a or "TRANSMIT" in a]
    with pytest.raises(CctError, match="transmit must be one of"):
        cr.run_argv("u", "/tmp/o", "/tmp/h", {}, sockdir="/tmp/s", transmit="sometimes")
    with pytest.raises(CctError, match="is not a plain absolute path"):
        cr.run_argv("u", "/tmp/o", "/tmp/h", {}, sockdir="/tmp/s", devices=("/dev/../x",))
    two = cr.run_argv(
        "u", "/tmp/o", "/tmp/h", {}, sockdir="/tmp/s", devices=("/dev/null", "/dev/zero")
    )
    assert "--device=/dev/null:/dev/cct/dev0" in two and "--device=/dev/zero:/dev/cct/dev1" in two


def test_crn_26_devices_rows_reads_every_fleet_and_skips_empty_ones(tmp_path):
    from cct import settings

    cfg = _cfg(tmp_path)
    settings.set_value(
        cfg,
        "fleet",
        "f1",
        "devices",
        {"paths": ["/dev/serial/by-id/usb-A-if00"], "transmit": "full"},
    )
    settings.set_value(cfg, "fleet", "f2", "devices", {"transmit": "full"})  # no paths: no grant
    rows = cr.devices_rows(cfg)
    assert set(rows) == {"f1"}
    assert rows["f1"] == {
        "paths": ["/dev/serial/by-id/usb-A-if00"],
        "transmit": "full",
    }


def test_crn_27_devices_marker_parses_and_fails_closed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    root = _cells_root(tmp_path, monkeypatch)
    assert cr.devices_marker(cfg, "acme", "f1") is None  # not provisioned: absent, not an error
    (root / "devices").write_text("# the devices plugin's marker\n/dev/serial/by-id/usb-A-if00\n")
    assert cr.devices_marker(cfg, "acme", "f1") == (
        ["/dev/serial/by-id/usb-A-if00"],
        "filtered",
    )  # no transmit line: the safe default
    (root / "devices").write_text("/dev/serial/by-id/usb-A-if00\ntransmit=full\n")
    assert cr.devices_marker(cfg, "acme", "f1") == (
        ["/dev/serial/by-id/usb-A-if00"],
        "full",
    )
    (root / "devices").write_text("transmit=sometimes\n")
    with pytest.raises(CctError, match="transmit must be one of"):
        cr.devices_marker(cfg, "acme", "f1")
    (root / "devices").write_text("not-a-path\n")
    with pytest.raises(CctError, match="neither an absolute device path"):
        cr.devices_marker(cfg, "acme", "f1")


def test_crn_28_the_spec_fails_closed_on_every_way_a_grant_can_be_wrong(tmp_path, monkeypatch):
    from cct import settings

    cfg = _cfg(tmp_path)
    root = _cells_root(tmp_path, monkeypatch)
    link = _dev_link(tmp_path)
    seen: list[list[str]] = []
    monkeypatch.setattr(cr, "_lockdown", lambda c, paths: seen.append(list(paths)))
    assert cr._devices_spec(cfg, "acme", "f1") is None  # no row: no grant, no refusal

    def _row(**kw):
        settings.set_value(cfg, "fleet", "f1", "devices", kw)

    _row(paths="nope")
    with pytest.raises(CctError, match="broken 'devices' settings row"):
        cr._devices_spec(cfg, "acme", "f1")
    _row(paths=[str(link)], transmit="sometimes")
    with pytest.raises(CctError, match="broken 'devices' settings row"):
        cr._devices_spec(cfg, "acme", "f1")
    _row(paths=[str(link)], transmit="filtered")
    with pytest.raises(CctError, match="root-owned devices marker is missing"):
        cr._devices_spec(cfg, "acme", "f1")
    (root / "devices").write_text("/dev/serial/by-id/usb-OTHER-if00\ntransmit=filtered\n")
    with pytest.raises(CctError, match="does not match the devices grant"):
        cr._devices_spec(cfg, "acme", "f1")
    (root / "devices").write_text(f"{link}\ntransmit=full\n")  # marker says full, row filtered
    with pytest.raises(CctError, match="does not match the devices grant"):
        cr._devices_spec(cfg, "acme", "f1")
    (root / "devices").write_text("/dev/serial/by-id/usb-GONE-if00\ntransmit=filtered\n")
    _row(paths=["/dev/serial/by-id/usb-GONE-if00"], transmit="filtered")
    with pytest.raises(CctError, match="not present as a device node"):
        cr._devices_spec(cfg, "acme", "f1")
    _row(paths=[str(link)], transmit="filtered")
    (root / "devices").write_text(f"{link}\ntransmit=filtered\n")
    assert cr._devices_spec(cfg, "acme", "f1") == (["/dev/null"], "filtered")
    # r1-1: the spec re-ran the LIVE hid-lockdown check for every present grant
    # (only the two rows whose marker matched even got that far: the earlier refusals
    # never pretend the host was checked)
    assert seen == [["/dev/serial/by-id/usb-GONE-if00"], [str(link)]]


def test_crn_29_prepare_mounts_the_granted_devices(tmp_path, monkeypatch, broker_calls):
    from cct import isolation, settings

    hop, log = _hop(tmp_path)
    cfg = _profile_cfg(tmp_path, hop, {"state": "on"})
    root = _cells_root(tmp_path, monkeypatch)
    link = _dev_link(tmp_path)
    monkeypatch.setattr(cr, "_lockdown", lambda c, paths: None)  # the live seam: test_dev_18
    settings.set_value(
        cfg,
        "fleet",
        "f1",
        "devices",
        {"paths": [str(link)], "transmit": "full"},
    )
    with pytest.raises(CctError, match="root-owned devices marker is missing"):
        cr.ContainerRunner(cfg).prepare("acme", "f1")  # the launch refuses, fail closed
    (root / "devices").write_text(f"{link}\ntransmit=full\n")
    cr.ContainerRunner(cfg).prepare("acme", "f1")
    line = log.read_text()
    assert "--device=/dev/null:/dev/cct/dev0" in line
    assert "--env=CCT_DEVICES_TRANSMIT=full" in line
    # an org cell (no cell of its own) never picks a fleet's devices up
    log.write_text("")
    org = _boxcfg(tmp_path, hop)
    settings.set_value(
        org,
        "fleet",
        "f1",
        "devices",
        {"paths": [str(link)], "transmit": "full"},
    )
    cr.ContainerRunner(org).prepare("acme", "")
    assert "--device" not in log.read_text()
    assert isolation.cell_fleet(org, "acme", "") == ""


def test_crn_gate_leaving_the_container_is_human_only(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path, "on")
    orgs.add_org_file(cfg, "other")
    orgs.add_fleet(cfg, "acme", "f1")
    cr.command(cfg, "set-runner", ["acme", "container"], "", False)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "under an agent")
    for new, fleet in (("scope", ""), ("clear", ""), ("scope", "f1")):
        with pytest.raises(CctError, match="out of the container"):
            cr.command(cfg, "set-runner", ["acme", new], fleet, False)
    assert cr.wanted(cfg, "acme", "f1")
    with pytest.raises(CctError, match="is not in org other"):
        cr.command(cfg, "set-runner", ["other", "scope"], "f1", False)
    with pytest.raises(CctError, match="out of the container"):  # unknown fleet: every org
        cr.command(cfg, "set-runner", ["other", "scope"], "ghost", False)
    # tightening, and writes that change nothing, stay free
    cr.command(cfg, "set-runner", ["acme", "container"], "f1", False)
    cr.command(cfg, "set-runner", ["other", "scope"], "", False)
    cr.command(cfg, "set-runner", ["acme", "clear"], "f1", False)  # it inherits `container`
    # a box stays a box whatever the runner row says, so clearing it opens nothing
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on"})
    cr.command(cfg, "set-runner", ["acme", "scope"], "f1", False)
    # a fleet that switched isolation off under a boxed org still relies on the org's runner row
    settings.set_value(cfg, "org", "acme", "isolation", {"state": "on"})
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "off"})
    settings.set_value(cfg, "fleet", "f1", "runner", {})
    with pytest.raises(CctError, match="takes acme/f1 out"):
        cr.command(cfg, "set-runner", ["acme", "clear"], "", False)
    capsys.readouterr()
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    cr.command(cfg, "set-runner", ["acme", "clear"], "", False)
    assert "warning" in capsys.readouterr().err


# ── every launch path asks the container gate ─────────────────────────────
def _fake_world(maps, live):
    """A world that records every tmux call that would start something."""
    started = []
    tmux = types.SimpleNamespace(
        new_session_detached=lambda n, cwd, cmd, env_pass=None: started.append(cmd),
        respawn_pane=lambda n, cmd, cwd="": started.append(cmd),
        set_options=lambda n, o: started.append(o),
        has_session=lambda n: n in live,
        display=lambda n, fmt: "claude",  # its start command: no sandbox, no scope
        # who asks (a fork is judged by its spawner): no tmux server, so no agent does
        run=lambda *a: types.SimpleNamespace(returncode=1, stdout="", stderr="no server running"),
    )
    world = types.SimpleNamespace(
        tmux=tmux, mapping=maps.get, has_live=lambda n: n in live, live_names=lambda: sorted(live)
    )
    return world, started


def _cell_parent(tmp_path, flag):
    """A claude session `par` in the fleet f1, whose runner is then set to `container`."""
    from cct import mapping

    cfg = _cfg(tmp_path, flag)
    orgs.add_fleet(cfg, "acme", "f1")
    cwd = f"{cfg.agent_root}/acme/p"
    os.makedirs(cwd, exist_ok=True)
    mapping.upsert(cfg, "par", cwd=cwd, uuid=str(uuid.uuid4()), engine="claude", fleet="f1")
    cr.command(cfg, "set-runner", ["acme", "container"], "f1", False)
    return cfg, cwd


def test_crn_30_branch_of_a_cell_refuses_like_spawn_and_leaves_nothing(tmp_path):
    from cct import branch, mapping

    cfg, _cwd = _cell_parent(tmp_path, "")
    world, started = _fake_world({}, {"par"})
    with pytest.raises(CctError, match="CCT_RUNNER_CONTAINER is not on here"):
        branch.branch(cfg, world, "topic", "", parent="par", no_brief=True)
    assert started == []
    assert not mapping.exists(cfg, "par-branch-topic")


def test_crn_31_the_one_launch_function_refuses_by_itself(tmp_path):
    from cct import lifecycle
    from cct.engines import ENGINES

    cfg, cwd = _cell_parent(tmp_path, "")
    world, started = _fake_world({}, set())
    with pytest.raises(CctError, match="Not starting an agent that would run unconfined"):
        lifecycle._launch_pane(
            cfg, world, "ag", cwd, ["claude"], ENGINES["claude"], {}, {}, "f1", ""
        )
    assert started == []


@pytest.mark.parametrize(
    ("flag", "match"),
    [("", "CCT_RUNNER_CONTAINER is not on here"), ("on", "would start its engine on the host")],
)
def test_crn_32_switch_never_respawns_a_cell_on_the_host(tmp_path, flag, match):
    from cct import lifecycle, mapping

    cfg, _cwd = _cell_parent(tmp_path, flag)
    world, started = _fake_world({"par": mapping.load(cfg, "par")}, {"par"})
    with pytest.raises(CctError, match=match):
        lifecycle.switch(cfg, world, "par", "a")
    assert started == []


def test_crn_33_switch_dry_run_of_a_dormant_cell_and_a_live_host_session(tmp_path, capsys):
    from cct import lifecycle, mapping

    cfg, _cwd = _cell_parent(tmp_path, "on")
    maps = {"par": mapping.load(cfg, "par")}
    world, started = _fake_world(maps, set())  # dormant: it goes through the gated spawn-resume
    world.cfg = cfg
    assert lifecycle.switch(cfg, world, "par", "a", dry_run=True) == 0
    assert "spawn-resume" in capsys.readouterr().out
    cr.command(cfg, "set-runner", ["acme", "clear"], "f1", False)
    world, started = _fake_world(maps, {"par"})  # not a cell: the in-place respawn stays
    world.cfg = cfg
    assert lifecycle.switch(cfg, world, "par", "a", dry_run=True) == 0
    assert "in-place respawn" in capsys.readouterr().out
    assert started == []


def _store(tmp_path, store, flag=""):
    """`_cfg`, with the settings in a file or in the database."""
    cfg = _cfg(tmp_path, flag)
    if store == "file":
        return cfg
    env = {**cfg.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "settings"}
    cfg = Config.from_env(env)
    db.init(cfg)
    return cfg


@pytest.mark.parametrize("store", ["file", "db"])
@pytest.mark.parametrize(
    "bad", ["scope", None, [], 0, {"kind": "Container"}, {"kind": []}, {"x": 1}]
)
def test_crn_90_a_damaged_runner_row_refuses_to_start(tmp_path, capsys, monkeypatch, store, bad):
    cfg = _store(tmp_path, store, "on")
    monkeypatch.setattr(settings, "_NOTED", set())
    assert not cr._any_container(cfg)
    for kind, scope, fleet in (("org", "acme", ""), ("fleet", "f1", "f1")):
        settings.set_value(cfg, kind, scope, "runner", bad)
        capsys.readouterr()
        assert cr.effective(cfg, "acme", fleet) == "container" and cr._any_container(cfg)
        assert cr.effective(cfg, "acme", fleet) == "container"
        assert capsys.readouterr().err.count(f"the runner row of {kind} {scope} is damaged") == 1
        for launch in (
            lambda f=fleet: cr.refusal(cfg, "claude", "acme", f),
            lambda f=fleet: sandbox.apply(cfg, "claude", ["claude"], "acme", f, 1),
        ):
            with pytest.raises(CctError, match=f"runner row of {kind} {scope} is damaged"):
                launch()
        settings.set_value(cfg, kind, scope, "runner", {})  # cleared: a good row again
        assert cr.refusal(cfg, "claude", "acme", fleet) == ""
        assert cr.effective(cfg, "acme", fleet) == "scope"
