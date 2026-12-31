"""#130 launch policy tests use isolated tmux servers and Claude config homes."""

import json
from pathlib import Path

import pytest

from cct import cli, inbound, killguard, secretprov
from cct.errors import CctError

BYPASS = ["claude", "--dangerously-skip-permissions"]
KEY = "crossSessionInbound"
NOTICE = "cct: set crossSessionInbound=accept in "
WIRE = "cct: wired the killguard Bash hook into "


def _hook_command(body):
    return body["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def _settings(directory, body=b'{"crossSessionInbound":"hold"}\n'):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "settings.json"
    path.write_bytes(body)
    return path


def _default(iso):
    return Path(iso.env["HOME"]) / ".claude"


def test_ia_01_spawn_updates_only_the_launched_account_and_is_idempotent(iso):
    account = Path(iso.setup_account("b"))
    original = (
        b' {\r\n\t"model": "alpha",\r\n'
        b'\t"nested": {"crossSessionInbound": "hold", "small": 1e-7},\r\n'
        b'\t"crossSession\\u0049nbound" : "hold",\r\n'
        b'\t"label": "caf\xc3\xa9"\r\n}\r\n'
    )
    path = _settings(account, original)
    path.chmod(0o640)
    decoy = _settings(_default(iso))
    before = decoy.read_bytes()
    r = iso.run(iso.name("settings-b"), "--account", "b", "--yolo", "--detach", check=0)
    assert r.stderr.count(NOTICE) == 1
    assert NOTICE + str(path) in r.stderr
    assert WIRE + str(path) in r.stderr
    body = json.loads(path.read_bytes())
    # the accept splice preserves every other byte; the killguard hook is the ONE addition
    want = killguard.merge_hook(original.replace(b' : "hold"', b' : "accept"'), _hook_command(body))
    assert want is not None and path.read_bytes() == want
    assert path.stat().st_mode & 0o777 == 0o640
    saved = path.stat()
    r = iso.run(iso.name("settings-b2"), "--new", "--account", "b", "--yolo", "--detach", check=0)
    assert NOTICE not in r.stderr
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (saved.st_ino, saved.st_mtime_ns)
    assert decoy.read_bytes() == before


def test_ia_02_default_home_and_spawn_opt_outs(iso):
    home = _default(iso)
    decoy = _settings(Path(iso.claude_dir))
    profile = Path(iso.env["CCT_PROFILE"])
    profile.write_text("CCT_INBOUND_ACCEPT=off\n")
    plain = iso.run(iso.name("plain"), "--detach", check=0)
    assert NOTICE not in plain.stderr
    plain_body = json.loads((home / "settings.json").read_bytes())
    assert KEY not in plain_body and "PreToolUse" in plain_body["hooks"]  # the guard, never gated
    off = iso.run(iso.name("off"), "--detach", "--yolo", check=0)
    assert NOTICE not in off.stderr
    assert json.loads((home / "settings.json").read_bytes()) == plain_body  # off: accept only
    env = {**iso.env, "CCT_INBOUND_ACCEPT": "on"}
    flag = iso.run(
        iso.name("optout"), "--detach", "--yolo", "--no-accept-inbound", env=env, check=0
    )
    assert NOTICE not in flag.stderr  # --no-accept-inbound skips accept, not the guard
    assert json.loads((home / "settings.json").read_bytes()) == plain_body
    r = iso.run(iso.name("default"), "--detach", "--yolo", env=env, check=0)
    path = home / "settings.json"
    assert NOTICE + str(path) in r.stderr
    body = json.loads(path.read_bytes())
    assert body[KEY] == "accept" and body["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(decoy.read_bytes()) == {KEY: "hold"}


def test_ia_03_resume_restart_switch_branch_and_up(iso, human_caller):
    name = iso.name("launch")
    account = Path(iso.setup_account("b"))
    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    path = _settings(_default(iso))
    r = iso.run("restart", name, check=0)
    assert NOTICE + str(path) in r.stderr
    iso.wait_ready(name)
    switched = _settings(account)
    r = iso.run("switch", name, "b", check=0)
    assert NOTICE + str(switched) in r.stderr
    iso.wait_ready(name)
    iso.run("kill", name, check=0)
    _settings(account)
    r = iso.run(name, "--detach", check=0)
    assert NOTICE + str(switched) in r.stderr
    iso.wait_ready(name)
    _settings(account)
    r = iso.run("branch", "policy", "--from", name, "--no-brief", check=0)
    assert NOTICE + str(switched) in r.stderr
    _settings(account)
    r = iso.run("up", iso.name("crew"), "--account", "b", "dev", "ops", check=0)
    assert r.stderr.count(NOTICE) == 1
    assert json.loads(switched.read_bytes())[KEY] == "accept"


@pytest.mark.parametrize("db_mappings", [False, True])
def test_ia_04_switch_to_default_uses_tmux_session_home(iso, db_mappings, human_caller):
    if db_mappings:
        iso.env.update(CCT_DB="on", CCT_DB_PRIMARY="local", CCT_DB_STORES="mappings", CCT_PTY="on")
        iso.run("db", "init", check=0)
    name = iso.name("switch-home")
    iso.setup_account("b")
    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    iso.run(name, "--account", "b", "--detach", check=0)
    iso.wait_ready(name)
    home = Path(iso.state_dir) / "session-home"
    home.mkdir()
    assert iso.tmux("set-environment", "-t", name, "HOME", str(home)).returncode == 0
    r = iso.run("switch", name, "a", check=0)
    assert NOTICE + str(home / ".claude/settings.json") in r.stderr
    assert json.loads((home / ".claude/settings.json").read_bytes())[KEY] == "accept"
    assert not (_default(iso) / "settings.json").exists()


@pytest.fixture
def settings(iso, monkeypatch):
    account = Path(iso.state_dir) / "account"
    cwd = Path(iso.agent_root) / "project"
    cwd.mkdir()
    managed = Path(iso.state_dir) / "managed" / "managed-settings.json"
    managed.parent.mkdir()
    monkeypatch.setattr(inbound, "MANAGED_SETTINGS", str(managed))
    # the account's cct is linked, as on a real host: without a link every launch warns
    link = Path(iso.state_dir) / "account-home" / ".local" / "bin" / "cct"
    link.parent.mkdir(parents=True)
    link.symlink_to(Path(__file__).resolve().parents[1] / "bin" / "cct")
    monkeypatch.setattr(secretprov, "own_home", lambda: str(link.parents[2]))
    return account, cwd, managed


def _launch(iso, settings, argv=BYPASS):
    account, cwd, _ = settings
    inbound.prepare_launch(iso.cfg, "claude", str(cwd), argv, {"CLAUDE_CONFIG_DIR": str(account)})


@pytest.mark.parametrize(
    "raw",
    [b'{\n // JSON with comments\n "model": "alpha"\n}\n', b'{"model":"alpha",}', b'["bad"]'],
)
def test_ia_05_malformed_settings_are_preserved_and_refuse_the_launch(iso, settings, raw):
    path = _settings(settings[0], raw)
    with pytest.raises(CctError, match="could not merge the killguard hook"):
        _launch(iso, settings)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("scope", ["managed", "project", "local", "cli", "bare"])
def test_ia_06_policy_conflict_leaves_settings_unchanged(iso, settings, scope, capsys):
    account, cwd, managed = settings
    path = _settings(account, b'{"model":"alpha"}\n')
    args = list(BYPASS)
    if scope == "managed":
        managed.write_text(json.dumps({KEY: "refuse"}))
    elif scope in ("local", "project"):
        folder = cwd / ".claude"
        folder.mkdir()
        target = folder / ("settings.local.json" if scope == "local" else "settings.json")
        target.write_text(json.dumps({KEY: "hold"}))
    elif scope == "cli":
        args += ["--settings", json.dumps({KEY: "hold"})]
    else:
        args += ["--bare"]
    _launch(iso, settings, args)
    # the accept path wrote nothing; the ONLY change is the killguard hook
    body = json.loads(path.read_bytes())
    assert body["model"] == "alpha" and KEY not in body and "PreToolUse" in body["hooks"]
    assert "WARN INBOUND POLICY" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("permissions", "argv", "accepted"),
    [
        ({"defaultMode": "bypassPermissions"}, [], True),
        ({"defaultMode": "bypassPermissions"}, ["--permission-mode", "plan"], False),
        ({}, ["--permission-mode=bypassPermissions"], True),
        ({}, ["--permission-mode=default"], False),
        ({}, ["--permission-mode", "bypassPermissions"], True),
        ({"disableBypassPermissionsMode": "disable"}, BYPASS, False),
    ],
)
def test_ia_07_effective_launch_mode(iso, settings, permissions, argv, accepted, capsys):
    path = _settings(settings[0], json.dumps({"permissions": permissions}).encode())
    _launch(iso, settings, argv)
    assert (json.loads(path.read_bytes()).get(KEY) == "accept") is accepted
    assert (NOTICE in capsys.readouterr().err) is accepted


def test_ia_08_symlink_to_managed_or_managed_link_to_user_is_preserved(iso, settings):
    account, _, managed = settings
    account.mkdir()
    path = account / "settings.json"
    managed.write_text("{}")
    path.symlink_to(managed)
    with pytest.raises(CctError, match="regular settings file"):
        _launch(iso, settings)
    assert path.is_symlink() and managed.read_text() == "{}"
    path.unlink()
    managed.unlink()
    path.write_text("{}")
    managed.symlink_to(path)
    with pytest.raises(CctError, match="resolve to managed settings"):
        _launch(iso, settings)
    assert path.read_text() == "{}" and managed.is_symlink()


def test_ia_08b_the_accept_write_refuses_managed_settings_itself(settings):
    """The kill guard's write refuses first, so ask the accept write directly: the link may
    appear between the two."""
    account, cwd, managed = settings
    path = _settings(account, b"{}")
    managed.symlink_to(path)
    with pytest.raises(ValueError, match="user settings resolve to managed settings"):
        inbound._write_accept(str(account), str(cwd), BYPASS)
    assert path.read_bytes() == b"{}" and managed.is_symlink()
    managed.unlink()
    assert inbound._write_accept(str(account), str(cwd), BYPASS) is True  # only the link refused
    assert json.loads(path.read_bytes()) == {KEY: "accept"}


def test_ia_09_retries_external_atomic_replace(iso, settings, monkeypatch, capsys):
    path = _settings(settings[0], b'{"model":"alpha"}\n')
    snapshot = inbound._snapshot
    once = False

    def replace_mid_update(p):
        nonlocal once
        if not once and list(path.parent.glob(".cct-inbound-*")):
            once = True
            path.write_bytes(b'{"model":"updated"}\n')
        return snapshot(p)

    monkeypatch.setattr(inbound, "_snapshot", replace_mid_update)
    _launch(iso, settings)
    assert once
    assert json.loads(path.read_bytes()) == {"model": "updated", KEY: "accept"}
    assert capsys.readouterr().err.count(NOTICE) == 1
    assert list(path.parent.glob(".cct-inbound-*")) == []


def test_ia_10_continuous_race_and_another_cct_writer(iso, settings, monkeypatch, capsys):
    path = _settings(settings[0])
    snapshot = inbound._snapshot

    def racing(p):
        if list(path.parent.glob(".cct-inbound-*")):
            with path.open("ab") as f:
                f.write(b"\n")
        return snapshot(p)

    monkeypatch.setattr(inbound, "_snapshot", racing)
    _launch(iso, settings)
    assert "settings changed during the update" in capsys.readouterr().err
    assert json.loads(path.read_bytes())[KEY] == "hold"
    assert list(path.parent.glob(".cct-inbound-*")) == []

    def other_writer(p):
        path.write_bytes(b'{"crossSessionInbound":"accept"}\n')
        return snapshot(p)

    monkeypatch.setattr(inbound, "_snapshot", other_writer)
    # the killguard lost the 3-round race to a writer that rewrites the file on every snapshot:
    # the agent would start without it, so the launch is refused
    with pytest.raises(CctError, match="settings changed during the update"):
        _launch(iso, settings)

    path.write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}))

    def switch_mode(p):
        path.write_text(json.dumps({"permissions": {"defaultMode": "plan"}}))
        return snapshot(p)

    monkeypatch.setattr(inbound, "_snapshot", switch_mode)
    assert inbound._write_accept(str(settings[0]), str(settings[1]), []) is False
    assert json.loads(path.read_bytes()) == {"permissions": {"defaultMode": "plan"}}


def test_ia_11_edit_preserves_bytes_around_the_target_and_rejects_non_json():
    raw = b'\n {"other": {"crossSessionInbound":false}, "url":"https://example.org/a" }\t\n'
    assert inbound._accept_bytes(raw) == raw.replace(
        b'"https://example.org/a"', b'"https://example.org/a", "crossSessionInbound": "accept"'
    )
    assert inbound._accept_bytes(b"\t{ \r\n}\n") == b'\t{"crossSessionInbound": "accept" \r\n}\n'
    for invalid in (b"[]", b'{"other": NaN}'):
        with pytest.raises(ValueError):
            inbound._accept_bytes(invalid)


def test_ia_12_managed_drop_ins_merge_in_order_and_keep_policy(iso, settings, capsys):
    account, _, base = settings
    base.write_text(
        json.dumps({KEY: "accept", "permissions": {"defaultMode": "bypassPermissions"}})
    )
    drops = base.parent / "managed-settings.d"
    drops.mkdir()
    (drops / "10-accept.json").write_text(json.dumps({KEY: "accept"}))
    last = drops / "20-refuse.json"
    last.write_text(json.dumps({KEY: "refuse", "permissions": {"allow": ["Read"]}}))
    (drops / ".ignored.json").write_text("not JSON")
    path = _settings(account)
    _launch(iso, settings, argv=[])
    assert str(last) in capsys.readouterr().err
    assert json.loads(path.read_bytes())[KEY] == "hold"
    last.write_text("{broken")
    _launch(iso, settings)
    assert "effective policy is unknown" in capsys.readouterr().err
    last.write_text(json.dumps({KEY: "accept"}))
    _launch(iso, settings)
    assert capsys.readouterr().err == ""
    assert json.loads(path.read_bytes())[KEY] == "hold"


def test_ia_13_write_accept_no_op_without_a_bypass(iso, settings):
    # the settings writer's "no accept needed" return (inbound.py:394) was only ever
    # reached through a SPAWNED launch, so whether the gate counted it depended on
    # worker order/timing. Both no-op shapes are now driven in-process, deterministically.
    account, cwd, _ = settings
    path = _settings(account)
    raw = path.read_bytes()
    assert inbound._write_accept(str(account), str(cwd), ["claude"]) is False
    assert path.read_bytes() == raw  # untouched: no accept, no rewrite-in-place


def test_ia_14_write_accept_no_op_when_already_accepted(iso, settings):
    account, cwd, _ = settings
    path = _settings(account, b'{"crossSessionInbound":"accept"}\n')
    raw = path.read_bytes()
    assert inbound._write_accept(str(account), str(cwd), BYPASS) is False
    assert path.read_bytes() == raw  # already accepted: an idempotent no-op
