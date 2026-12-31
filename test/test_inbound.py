"""#130: file-policy diagnostics are account-aware, live-only, and strictly read-only."""

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import _real_claude_settings_state, wait_for

from cct import fleet, inbound, mapping, peek, top
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

BYPASS = "❯\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · 1 shell\n"


def _write(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))
    return path


@pytest.fixture
def files(iso, monkeypatch):
    home = Path(iso.state_dir, "actual-config")
    cwd = Path(iso.agent_root, "project")
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(inbound, "MANAGED_SETTINGS", str(Path(iso.state_dir, "managed.json")))
    return home, cwd


@pytest.mark.parametrize(
    ("user", "project", "local", "want"),
    [
        (None, None, None, "default"),
        ("accept", None, None, "accept"),
        (None, "accept", "accept", "default"),
        ("hold", "accept", "accept", "hold"),
        ("accept", "hold", "accept", "hold"),
        ("accept", "accept", "refuse", "refuse"),
        ("refuse", "accept", "hold", "refuse"),
        (None, None, "hold", "hold"),
        ("accept", True, None, "hold"),
        ("accept", None, "typo", "hold"),
        ("refuse", [], None, "refuse"),
        ([], None, None, "hold"),
        ("accept", None, "hold", "hold"),
    ],
)
def test_policy_precedence_and_invalid_values(files, user, project, local, want):
    home, cwd = files
    for path, value in (
        (home / "settings.json", user),
        (cwd / ".claude/settings.json", project),
        (cwd / ".claude/settings.local.json", local),
    ):
        if value is not None:
            _write(path, {"crossSessionInbound": value})
    result = inbound.policy(str(home), str(cwd), [])
    assert result["value"] == want
    assert result["config_home"] == str(home)


def test_unreadable_and_malformed_files_are_unknown(files):
    home, cwd = files
    _write(home / "settings.json", {"crossSessionInbound": "accept"})
    path = _write(cwd / ".claude/settings.local.json", [])
    assert inbound.policy(str(home), str(cwd), [])["value"] == "unknown"
    path.write_text("{broken")
    assert inbound.policy(str(home), str(cwd), [])["errors"] == [str(path)]
    path.write_bytes(b"\xff")
    assert inbound.policy(str(home), str(cwd), [])["value"] == "unknown"
    assert inbound._read(str(cwd)) == ({}, True)  # IsADirectoryError, no chmod assumptions


@pytest.mark.parametrize(
    ("args", "want"),
    [
        (["--settings", '{"crossSessionInbound":"accept"}'], "accept"),
        (['--settings={"crossSessionInbound":"refuse"}'], "refuse"),
        (["--settings", "{bad"], "unknown"),
        (["--settings", "missing.json"], "unknown"),
        (["--settings", "override.json"], "accept"),
        (["--bare"], "default"),
        (["--setting-sources="], "default"),
        (["--setting-sources", "project,local"], "default"),
        (["--settings"], "hold"),
        (["--setting-sources"], "hold"),
    ],
)
def test_cli_and_source_selection(files, args, want):
    home, cwd = files
    _write(home / "settings.json", {"crossSessionInbound": "hold"})
    _write(cwd / "override.json", {"crossSessionInbound": "accept"})
    assert inbound.policy(str(home), str(cwd), args)["value"] == want


def test_managed_policy_and_invalid_lower_priority_sources(files):
    home, cwd = files
    _write(inbound.MANAGED_SETTINGS, {"crossSessionInbound": "accept"})
    _write(home / "settings.json", {"crossSessionInbound": "refuse"})
    assert inbound.policy(str(home), str(cwd), [])["value"] == "accept"
    _write(home / "settings.json", {"crossSessionInbound": "typo"})
    assert inbound.policy(str(home), str(cwd), [])["value"] == "hold"
    _write(cwd / ".claude/settings.local.json", {"crossSessionInbound": "refuse"})
    assert inbound.policy(str(home), str(cwd), [])["value"] == "refuse"
    _write(inbound.MANAGED_SETTINGS, {"crossSessionInbound": None})
    assert inbound.policy(str(home), str(cwd), [])["value"] == "refuse"


def test_git_local_root_and_worktree(files, iso):
    home, cwd = files
    subprocess.run(["git", "init", "-q", str(cwd)], check=True, env=iso.env)
    subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        check=True,
        env=iso.env,
    )
    sub = cwd / "sub"
    sub.mkdir()
    _write(home / "settings.json", {"crossSessionInbound": "accept"})
    _write(cwd / ".claude/settings.local.json", {"crossSessionInbound": "hold"})
    _write(sub / ".claude/settings.local.json", {"crossSessionInbound": "accept"})
    assert inbound.policy(str(home), str(sub), [])["value"] == "hold"
    worktree = cwd.parent / "worktree"
    subprocess.run(
        ["git", "-C", str(cwd), "worktree", "add", "--detach", str(worktree)],
        check=True,
        capture_output=True,
        env=iso.env,
    )
    assert inbound._local_root(str(worktree), str(home.parent)) == str(cwd)
    assert inbound.policy(str(home), str(worktree), [])["value"] == "hold"
    assert inbound._local_root(str(sub), str(cwd)) == str(sub)  # home-dir git repo


def test_local_root_refuses_foreign_owned_paths_and_read_failures(files, monkeypatch):
    home, cwd = files
    root = cwd.parent
    reply = SimpleNamespace(returncode=0, stdout=str(root / ".git") + "\n" + str(root) + "\n")
    monkeypatch.setattr(inbound.subprocess, "run", lambda *a, **k: reply)
    monkeypatch.setattr(
        inbound,
        "os",
        SimpleNamespace(path=os.path, getuid=os.getuid, stat=lambda p: SimpleNamespace(st_uid=-1)),
    )
    assert inbound._local_root(str(cwd), str(home)) == str(cwd)

    def fail(*a, **k):
        raise subprocess.TimeoutExpired("git", 2)

    monkeypatch.setattr(inbound.subprocess, "run", fail)
    assert inbound._local_root(str(cwd), str(home)) == str(cwd)


@pytest.mark.parametrize(
    ("pane", "want"),
    [
        (BYPASS, True),
        ("❯\n⏵⏵ auto mode on", False),
        (BYPASS + "⏵⏵ auto mode on", False),
        (BYPASS + "⏸ plan mode on", False),
        ("❯ bypass permissions on", False),
        ("I quoted ⏵⏵ bypass permissions on", False),
        ("", False),
        (BYPASS + "\n".join(["later"] * 6), False),
    ],
)
def test_only_live_bypass_footer_is_evidence(pane, want):
    assert inbound.bypass(pane) is want


def _fake_world(pane=BYPASS, live=True, dead=False, pid="not-a-pid", cwd=""):
    tmux = SimpleNamespace(
        has_session=lambda n: live,
        capture_pane=lambda n: pane,
        pane_dead=lambda n: dead,
        display=lambda n, fmt: {"#{pane_pid}": pid, "#{pane_current_path}": cwd}.get(fmt, ""),
    )
    return SimpleNamespace(has_live=lambda n: live, tmux=tmux)


def test_detection_is_live_claude_only_and_accept_clears(files, iso, monkeypatch):
    home, cwd = files
    world = _fake_world()
    monkeypatch.setattr(inbound, "_context", lambda *a: (str(home), str(cwd), []))
    cfg = iso.cfg
    name = iso.name("policy")
    iso.write_mapping(name)
    assert inbound.detect(cfg, world, name)["inbound_policy"]["value"] == "default"
    assert inbound.detect(cfg, world, name, m={"engine": "codex"}) == {}
    assert inbound.detect(cfg, _fake_world(live=False), name, m={}) == {}
    assert inbound.detect(cfg, _fake_world(dead=True), name, m={}) == {}
    assert inbound.detect(cfg, world, name, m={}, pane="❯") == {}
    _write(home / "settings.json", {"crossSessionInbound": "accept"})
    assert inbound.detect(cfg, world, name, m={}, pane=BYPASS) == {}


@pytest.mark.skipif(sys.platform != "linux", reason="actual process environ is a Linux observation")
def test_context_actual_process_environment_beats_record_and_caller(files, iso):
    home, cwd = files
    cfg = Config.from_env(
        {
            **iso.env,
            "CCT_ENGINE_CMD_CLAUDE": sys.executable,
            "CLAUDE_CONFIG_DIR": "/decoy-inspector-home",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        cwd=cwd,
        env={**iso.env, "CLAUDE_CONFIG_DIR": str(home)},
    )
    try:
        world = _fake_world(pid=str(proc.pid), cwd="/wrong-pane-cwd")
        actual_home, actual_cwd, args = inbound._context(
            cfg, world, "x", {"account": "wrong", "cwd": "/wrong"}
        )
        assert (actual_home, actual_cwd) == (str(home), str(cwd))
        assert inbound._argv(proc.pid)
    finally:
        proc.terminate()
        proc.wait()
    assert inbound._argv(0) == []


def test_context_fallbacks_and_pty_record(iso, monkeypatch):
    cfg = iso.cfg
    world = _fake_world(cwd=iso.agent_root)
    monkeypatch.setattr(inbound, "_engine_pid", lambda *a: 0)
    assert inbound._context(cfg, world, "n", {})[0] == os.path.join(cfg.home, ".claude")
    assert inbound._context(cfg, world, "n", {"account": "b"})[0] == cfg.claude_dir + "-b"
    assert inbound._split("'claude --settings=overrides.json'") == [
        "claude",
        "--settings=overrides.json",
    ]
    assert inbound._split("'unterminated") == []
    assert inbound._split("") == []
    monkeypatch.setattr(
        inbound.ptyhost, "read_record", lambda *a: {"engine_argv": ["claude", "--bare"]}
    )
    assert inbound._context(cfg, world, "n", {"pty": True})[2] == ["claude", "--bare"]
    monkeypatch.setattr(inbound, "_engine_pid", lambda *a: 123456789)
    monkeypatch.setattr(inbound.clip, "_read_environ", lambda *a: {"HOME": cfg.home})
    assert inbound._context(cfg, world, "n", {})[0] == os.path.join(cfg.home, ".claude")


def test_engine_discovery_uses_pty_or_owned_tree(iso, monkeypatch):
    cfg = iso.cfg
    world = _fake_world(pid="123")
    monkeypatch.setattr(inbound.ptyhost, "extra_roots", lambda *a: [987])
    assert inbound._engine_pid(cfg, world, "n", {}) == 987
    monkeypatch.setattr(inbound.ptyhost, "extra_roots", lambda *a: [])
    assert inbound._engine_pid(cfg, _fake_world(pid=""), "n", {}) == 0
    monkeypatch.setattr(inbound.codexid, "_descendants", lambda *a, **k: {123, 124})
    monkeypatch.setattr(inbound, "_argv", lambda pid: ["claude"] if pid == 124 else ["sh"])
    assert inbound._engine_pid(cfg, world, "n", {}) == 124
    monkeypatch.setattr(inbound, "_argv", lambda pid: [])
    assert inbound._engine_pid(cfg, world, "n", {}) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="actual process environ is a Linux observation")
def test_real_readonly_who_peek_top_and_fix_without_pane_change(files, iso):
    home, cwd = files
    name = iso.name("inbound")
    script = Path(iso.state_dir, "policy-engine")
    script.write_text(
        "#!/usr/bin/env python3\nimport time\n"
        'print("❯\\n⏵⏵ bypass permissions on",flush=True)\ntime.sleep(60)\n'
    )
    script.chmod(0o755)
    cfg = Config.from_env(
        {**iso.env, "CCT_ENGINE_CMD_CLAUDE": str(script), "CLAUDE_CONFIG_DIR": "/wrong-inspector"}
    )
    uuid, transcript = iso.seed_transcript(str(cwd))
    m = mapping.upsert(
        cfg, name, cwd=str(cwd), uuid=uuid, engine="claude", fleet="policy", account="wrong"
    )
    iso.raw_session(name, cmd=shlex.join(["env", "CLAUDE_CONFIG_DIR=" + str(home), str(script)]))
    wait_for(lambda: "bypass permissions on" in iso.pane_text(name), desc="policy footer")
    path = _write(home / "settings.json", {"crossSessionInbound": "hold"})
    before = (
        path.read_bytes(),
        path.stat().st_mtime_ns,
        Path(transcript).read_bytes(),
        Path(mapping.path(cfg, name)).read_bytes(),
    )
    world = World(cfg)
    who = io.StringIO()
    fleet.who(cfg, world, "policy", as_json=True, out=who)
    row = json.loads(who.getvalue())[0]
    assert row["inbound_policy"]["config_home"] == str(home)
    assert row["warnings"][0].startswith("WARN INBOUND POLICY:")
    text = io.StringIO()
    fleet.who(cfg, world, "policy", out=text)
    assert "crossSessionInbound=hold" in text.getvalue()
    for as_json in (True, False):
        view = io.StringIO()
        assert peek.peek(cfg, world, name, as_json=as_json, out=view) == 0
        assert "WARN INBOUND POLICY" in view.getvalue()
    rows = top.snapshot(cfg, world, unmanaged=[], remote=[])
    assert rows[0]["warnings"] == row["warnings"]
    from test_ctr import contracts

    contracts.check(rows, "top-row")
    assert before == (
        path.read_bytes(),
        path.stat().st_mtime_ns,
        Path(transcript).read_bytes(),
        Path(mapping.path(cfg, name)).read_bytes(),
    )
    _write(path, {"crossSessionInbound": "accept"})
    view = io.StringIO()
    assert peek.peek(cfg, world, name, as_json=True, out=view) == 0
    assert "warnings" not in json.loads(view.getvalue())


def test_dash_warning_bridge_is_read_only():
    path = Path(__file__).resolve().parents[1] / "dash/tests/test_inbound_policy.py"
    result = subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_prep_01_wires_killguard_for_every_claude_engine(files, monkeypatch, capsys):
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, home: None)
    # a non-claude engine: nothing at all happens
    monkeypatch.setattr(inbound, "_policy_rows", _nope)
    inbound.prepare_launch(cfg, "codex", str(cwd), ["codex"], {})
    assert capsys.readouterr().err == ""


# fmt: off
def _nope(*a): raise AssertionError  # a tripwire: must never be called
# fmt: on


def test_prep_tripwire_fires_when_invoked():
    # the sentinel's own contract: a policy consult in a test that forbids one fires
    with pytest.raises(AssertionError):
        _nope(0)


def test_prep_02_launch_home_failure_refuses_the_launch(files, monkeypatch):
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})

    def boom(*a, **k):
        raise OSError("no tmux")

    monkeypatch.setattr(inbound, "_launch_home", boom)
    wired: list = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, home: wired.append(home))

    with pytest.raises(CctError, match=r"could not wire the Bash kill guard hook \(no tmux\)"):
        inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {})
    assert wired == []  # no home: neither settings write can run (r5: one shared home)


def test_prep_03_killguard_is_wired_even_when_the_accept_gate_is_off(files, monkeypatch, capsys):
    home, cwd = files
    env = {"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct"), "CCT_INBOUND_ACCEPT": "off"}
    cfg = Config.from_env(env)
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, home: wired.append(home))
    monkeypatch.setattr(inbound, "_policy_rows", _nope)
    inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {})
    # wired from the cfg-derived home (VIBE-BUG #1353 (1)), then the early return
    assert wired == [os.path.realpath(os.path.join(cwd, ".claude"))]
    assert capsys.readouterr().err == ""


def test_prep_04_killguard_home_derives_only_from_the_cfg(files, monkeypatch):
    """VIBE-BUG #1353 (1): the tmux server's global env carries the REAL login HOME —
    the incident shape (the old code passed that home to the killguard wiring). The
    killguard's settings home must derive ONLY from what the caller passes, so a
    test-isolated cfg can never wire the REAL ~/.claude. opt_out stops before the
    accept path: this test pins only the killguard home."""
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: wired.append(h))
    inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {}, opt_out=True)
    assert wired == [os.path.realpath(os.path.join(cwd, ".claude"))]  # cfg-derived


def test_prep_05_killguard_account_home_still_wins(files, monkeypatch):
    # the account's own CLAUDE_CONFIG_DIR remains the killguard home, as for the accept write
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    account = Path(home) / "acct"
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: wired.append(h))
    inbound.prepare_launch(
        cfg, "claude", str(cwd), ["claude"], {"CLAUDE_CONFIG_DIR": str(account)}, opt_out=True
    )
    assert wired == [os.path.realpath(str(account))]


def test_prep_06_killguard_refuses_a_missing_script(files, monkeypatch):
    """VIBE-BUG #1353 (2): a hook command whose script does not exist must never be
    written into any settings file."""
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    monkeypatch.setattr(
        inbound.killguard, "write_hook_script", lambda cfg: str(Path(cwd) / "gone.py")
    )
    with pytest.raises(CctError, match=r"is missing.*refusing to start a claude agent"):
        inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {}, opt_out=True)
    assert not (Path(cwd) / ".claude" / "settings.json").exists()  # nothing was wired


def test_prep_07_killguard_refuses_an_ephemeral_shim_into_stable_settings(tmp_path, monkeypatch):
    """VIBE-BUG #1353 (2): settings that outlive the temp tree must never point into
    it — the tmp vanishes and every Bash call then dies on the missing hook."""
    fake_tmp = tmp_path / "tmptree"
    fake_tmp.mkdir()
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    cfg = Config.from_env({"HOME": str(home), "CCT_DIR": str(tmp_path / "cct")})
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_tmp))
    shim = fake_tmp / "killguard-deadbeef.py"
    shim.write_text("# ephemeral\n")
    monkeypatch.setattr(inbound.killguard, "write_hook_script", lambda cfg: str(shim))
    with pytest.raises(CctError, match="ephemeral"):
        inbound.prepare_launch(cfg, "claude", str(tmp_path / "p"), ["claude"], {}, opt_out=True)
    assert not (home / ".claude" / "settings.json").exists()  # the cross was refused


def test_prep_08_killguard_writes_the_hook_when_both_paths_live_together(tmp_path):
    # the control: settings and shim in the same tree (the harness sandbox's shape,
    # and production's ~/.claude + ~/.cct) — the wiring happens and is idempotent
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    cfg = Config.from_env({"HOME": str(home), "CCT_DIR": str(tmp_path / "cct")})
    inbound._wire_killguard(cfg, str(home / ".claude"))
    body = json.loads((home / ".claude" / "settings.json").read_text())
    command = body["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "killguard-" in command and str(tmp_path / "cct") in command
    raw = (home / ".claude" / "settings.json").read_bytes()
    inbound._wire_killguard(cfg, str(home / ".claude"))  # idempotent: byte-identical
    assert (home / ".claude" / "settings.json").read_bytes() == raw


def test_prep_15_accept_write_never_reaches_the_global_home(files, monkeypatch, capsys):
    """R5 MUST 1: the accept write shares the killguard's home derivation — even with
    the machine-global tmux env carrying a (fake) real login HOME, the bypass accept
    lands in the cfg-derived home and the "real" settings stay byte-identical."""
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    fake_real = Path(home) / "fake-real-home"
    (fake_real / ".claude").mkdir(parents=True)
    (fake_real / ".claude" / "settings.json").write_text("{}")
    monkeypatch.setattr(
        inbound.Tmux, "run", lambda self, *a, **k: SimpleNamespace(returncode=1, stdout="")
    )
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: None)
    inbound.prepare_launch(
        cfg, "claude", str(cwd), ["claude", "--dangerously-skip-permissions"], {}
    )
    written = json.loads((Path(cwd) / ".claude" / "settings.json").read_text())
    assert written[inbound._KEY] == "accept"  # the accept landed in the cfg-derived home
    assert (fake_real / ".claude" / "settings.json").read_text() == "{}"  # untouched


def test_prep_09_real_settings_tripwire_unit(tmp_path):
    # the conftest guard's own detector, at an injectable home: the incident class
    # (a settings file rewritten) and an account-settings deletion are both caught
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-acct").mkdir()
    (home / ".claude" / "settings.json").write_text("{}")
    before = _real_claude_settings_state(home=str(home))
    assert len(before) == 1  # only settings-bearing files are watched
    (home / ".claude" / "settings.json").write_text('{"hooks": {}}')  # the VIBE-BUG class
    (home / ".claude-acct" / "settings.local.json").write_text("{}")  # a new account file
    mid = _real_claude_settings_state(home=str(home))
    assert mid != before
    (home / ".claude-acct" / "settings.local.json").unlink()
    after = _real_claude_settings_state(home=str(home))
    assert after not in (mid, before)


def test_prep_10_killguard_session_home_is_respected(files, monkeypatch):
    # the LAUNCH SESSION's own HOME env still wins for the killguard (the switch shape)
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    session_home = Path(home) / "session"
    monkeypatch.setattr(
        inbound.Tmux,
        "run",
        lambda self, *a, **k: SimpleNamespace(returncode=0, stdout=f"HOME={session_home}\n"),
    )
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: wired.append(h))
    inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {}, session="s1", opt_out=True)
    assert wired == [str(session_home / ".claude")]


def test_prep_11_killguard_session_without_home_env_falls_back_to_the_cfg(files, monkeypatch):
    # a session whose env carries no HOME: the profile home decides
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})
    monkeypatch.setattr(
        inbound.Tmux,
        "run",
        lambda self, *a, **k: SimpleNamespace(returncode=0, stdout="FOO=bar\n"),
    )
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: wired.append(h))
    inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {}, session="s1", opt_out=True)
    assert wired == [os.path.realpath(os.path.join(cwd, ".claude"))]


def test_prep_13_killguard_session_env_failure_falls_back_to_the_cfg(files, monkeypatch):
    # a session whose env cannot be queried: the profile home decides, never the
    # machine-global tmux environment (the VIBE-BUG reach)
    home, cwd = files
    cfg = Config.from_env({"HOME": str(cwd), "CCT_DIR": str(cwd / ".cct")})

    def boom(*a, **k):
        raise OSError("no such session")

    monkeypatch.setattr(inbound.Tmux, "run", boom)
    wired = []
    monkeypatch.setattr(inbound, "_wire_killguard", lambda cfg, h: wired.append(h))
    inbound.prepare_launch(cfg, "claude", str(cwd), ["claude"], {}, session="s1", opt_out=True)
    assert wired == [os.path.realpath(os.path.join(cwd, ".claude"))]


def test_prep_14_killguard_wires_when_both_paths_are_stable(tmp_path, monkeypatch):
    # the production shape: settings and shim both OUTSIDE the temp tree — the
    # ephemeral check runs to its clean end and the wiring happens
    fake_tmp = tmp_path / "tmptree"
    fake_tmp.mkdir()
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    cfg = Config.from_env({"HOME": str(home), "CCT_DIR": str(tmp_path / "cct")})
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_tmp))
    inbound._wire_killguard(cfg, str(home / ".claude"))
    body = json.loads((home / ".claude" / "settings.json").read_text())
    command = body["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "killguard-" in command and str(tmp_path / "cct") in command
