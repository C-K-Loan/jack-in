"""PRV: every revive adopts the PTY default unless a boolean was recorded."""

import json
import shlex
import time
from pathlib import Path

import pytest
from conftest import CCT_BIN, DUMMY, wait_for

from cct import mapping, ptyhost, remote
from cct.resolve import World


def _seed(iso, suffix, mode=None, **fields):
    name = iso.name(suffix)
    uuid, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(name, uuid=uuid, **({"pty": mode} if mode is not None else {}), **fields)
    return name, uuid


def _live(iso, name, uuid):
    iso.tmux(
        "new-session",
        "-d",
        "-s",
        name,
        "-c",
        iso.agent_root,
        shlex.join([DUMMY, "--resume", uuid]),
    )
    iso.wait_ready(name)


def _resumed(iso, name, uuid, enabled):
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    assert m["uuid"] == uuid and m["pty"] is enabled
    assert iso.dummy_launch(uuid)["resumed"]
    command = iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_start_command}").stdout
    assert ("pty-host" in command) == enabled
    if enabled:
        ident = mapping.session_ident(m, name)
        record = wait_for(
            lambda: (
                (r := ptyhost.read_record(iso.cfg, ident)) and r.get("state") == "attached" and r
            ),
            desc="revived supervisor attached under durable identity",
        )
        assert record["engine_pid"] == iso.dummy_launch(uuid)["pid"]
    return m


@pytest.mark.parametrize("knob", ["on", "off"])
@pytest.mark.parametrize("mode", [None, False, True])
def test_prv_01_plain_revive_uses_presence_not_truthiness(iso, knob, mode):
    iso.env["CCT_PTY_DEFAULT"] = knob
    name, uuid = _seed(iso, "plain", mode)
    iso.run(name, "--detach", check=0)
    _resumed(iso, name, uuid, mode if mode is not None else knob == "on")


@pytest.mark.parametrize("route", ["restart", "send", "reap", "up"])
@pytest.mark.parametrize("mode", [None, False])
def test_prv_02_all_revive_routes_keep_the_conversation_and_opt_out(iso, route, mode):
    iso.env["CCT_PTY_DEFAULT"] = "on"
    name, uuid = _seed(iso, "revive-dev", mode, engine="dummy")
    if route in ("restart", "reap"):
        _live(iso, name, uuid)
    if route == "restart":
        iso.run("restart", name, check=0)
    elif route == "up":
        iso.repo("revive")
        iso.run("up", iso.name("revive"), "dev", check=0)
    else:
        if route == "reap":
            tmux = World(iso.cfg).tmux
            wait_for(
                lambda: time.time() - (tmux.window_activity(name) or time.time()) > 1,
                desc="idle before reap",
                timeout=15,
            )
            # The reaper supports Claude's precise transcript resume.
            mapping.set_fields(iso.cfg, name, engine="claude")
            iso.run(
                "monitor",
                "--once",
                env={"CCT_REAP": "on", "CCT_REAP_AFTER": "1", "CCT_REAP_ASK": "off"},
                check=0,
            )
            assert name not in iso.live_sessions()
        iso.run(
            "send",
            name,
            "revive this conversation",
            env={"CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_TOTAL_TIMEOUT": "15"},
            timeout=40,
            check=0,
        )
        rows = [json.loads(line) for line in iso.bus_lines()]
        row = next(r for r in rows if r["text"] == "revive this conversation")
        assert (row["target_state"] == "pty") == (mode is None)
    m = _resumed(iso, name, uuid, mode is None)
    if route == "up":
        assert m["engine"] == "dummy"  # omission must not switch a recorded engine to Claude


def test_prv_03_restore_after_server_death_replays_a_mixed_fleet(iso):
    iso.env["CCT_PTY_DEFAULT"] = "on"
    fleet = iso.name("mixed")
    members = [
        _seed(iso, f"member-{i}", mode, fleet=fleet) for i, mode in enumerate([None, False, True])
    ]
    for name, _ in members:
        iso.raw_session(name)
    iso.tmux("kill-server")
    iso.run("restore", fleet, check=0)
    for (name, uuid), enabled in zip(members, [True, False, True]):
        _resumed(iso, name, uuid, enabled)


@pytest.mark.parametrize("self_switch", [False, True])
@pytest.mark.parametrize("mode", [None, False])
def test_prv_04_in_place_switch_uses_default_and_persists_mode(iso, self_switch, mode):
    iso.env["CCT_PTY_DEFAULT"] = "on"
    iso.setup_account("b")
    name, uuid = _seed(iso, "switch", mode)
    _live(iso, name, uuid)
    old_pid = iso.dummy_launch(uuid)["pid"]
    pane = iso.pane_id(name)
    run = (
        (lambda *args: iso.run_in(name, *args, check=0))
        if self_switch
        else (lambda *args: iso.run(*args, check=0))
    )
    run("switch", name, "b")
    wait_for(lambda: iso.dummy_launch(uuid)["pid"] != old_pid, desc="new account process")
    m = _resumed(iso, name, uuid, mode is None)
    assert m["account"] == "b" and iso.pane_id(name) == pane
    assert iso.dummy_launch(uuid)["env"]["CLAUDE_CONFIG_DIR"] == iso.claude_dir + "-b"


def _loopback_ssh(iso):
    """Exercise the real remote argv and CLI, with a sandboxed process as the peer."""
    script = Path(iso.state_dir, "peer-ssh")
    log = Path(iso.state_dir, "peer-argv.jsonl")
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, shlex, sys\n"
        "assert sys.argv[-2] == 'peer'\n"
        "args = shlex.split(sys.argv[-1])\n"
        "pre = {}\nwhile '=' in args[0].split('/')[-1] and args[0] != 'cct':\n"
        "    k, _, v = args.pop(0).partition('=')\n    pre[k] = v\n"
        "assert args[0] == 'cct'\n"
        f"with open({str(log)!r}, 'a') as f: f.write(json.dumps(args) + '\\n')\n"
        "env = {**os.environ, **pre}\nenv['CCT_PTY_DEFAULT'] = 'on'\n"
        f"os.execve({CCT_BIN!r}, [{CCT_BIN!r}, *args[1:]], env)\n"
    )
    script.chmod(0o755)
    return {"CCT_SSH": str(script)}, log


@pytest.mark.parametrize("route", ["attach", "send"])
@pytest.mark.parametrize("mode", [None, False])
def test_prv_05_remote_revive_uses_peer_default_and_recorded_opt_out(iso, route, mode):
    # The caller's default is OFF; the peer's is ON. No local policy may cross the hop.
    name, uuid = _seed(iso, "remote", mode)
    env, log = _loopback_ssh(iso)
    args = [f"peer:{name}"] if route == "attach" else ["send", f"peer:{name}", "hello peer"]
    iso.run(*args, env=env, timeout=45, check=0)
    _resumed(iso, name, uuid, mode is None)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert any(name in call for call in calls)


@pytest.mark.parametrize("enabled", [False, True])
def test_prv_06_remote_attach_forwards_explicit_overrides(iso, enabled):
    name, uuid = _seed(iso, "override", not enabled)
    env, log = _loopback_ssh(iso)
    flag = "--pty" if enabled else "--no-pty"
    iso.run(f"peer:{name}", flag, env=env, timeout=45, check=0)
    _resumed(iso, name, uuid, enabled)
    assert json.loads(log.read_text().splitlines()[-1]) == ["cct", name, flag]


@pytest.mark.parametrize("idv2", ["on", "off"])
def test_prv_07_mapping_merge_preserves_absence_and_explicit_false(iso, idv2):
    iso.env["CCT_IDV2"] = idv2
    name = iso.name("merge")
    m = mapping.upsert(iso.cfg, name, cwd=iso.agent_root)
    assert "pty" not in m
    for mode in (True, False):
        m = mapping.upsert(iso.cfg, name, cwd=iso.agent_root, pty=mode)
        assert m["pty"] is mode
        m = mapping.upsert(iso.cfg, name, cwd=iso.agent_root, model="kept")
        assert m["pty"] is mode and iso.read_mapping(name)["pty"] is mode
        assert mapping.load(iso.cfg, name)["pty"] is mode
        if idv2 == "on":
            assert iso.read_id_record(m["cct_uuid"])["pty"] is mode


def test_prv_08_up_refuses_a_broken_member_instead_of_replacing_history(iso):
    iso.repo("broken")
    name = iso.name("broken-dev")
    iso.write_mapping(name, pty=False)
    before = Path(iso.mapping_path(name)).read_bytes()
    result = iso.run("up", iso.name("broken"), "dev")
    assert result.returncode == 3 and "BROKEN" in result.stderr
    assert Path(iso.mapping_path(name)).read_bytes() == before
    assert name not in iso.live_sessions()


@pytest.mark.parametrize("enabled", [False, True])
def test_prv_09_up_explicit_override_wins_over_recorded_mode(iso, enabled):
    iso.repo("fleet-override")
    name, uuid = _seed(iso, "fleet-override-dev", not enabled)
    flag = "--pty" if enabled else "--no-pty"
    iso.run("up", iso.name("fleet-override"), "dev", flag, check=0)
    _resumed(iso, name, uuid, enabled)


def test_prv_10_attach_argv_preserves_both_overrides_and_omission(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(remote, "_ssh_child", lambda argv: seen.append(argv) or 0)
    name = iso.name("peer-argv")
    for mode, flags in ((None, []), (False, ["--no-pty"]), (True, ["--pty"])):
        remote.attach(iso.cfg, "peer", name, pty=mode)
        assert "-t" in seen[-1] and seen[-1][-2] == "peer"
        assert shlex.split(seen[-1][-1])[1:] == ["CCT_ROUTED=1", "cct", name, *flags]
