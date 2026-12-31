"""`cct init` / `cct doctor`: checks, one idempotent profile write, no side effects."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import shutil
import socket
import sys

import pytest

from cct import initcmd, killguard
from cct.errors import CctError


def _cfg(iso, tmp_path):
    from cct.config import Config

    return Config.from_env({**iso.env, "CCT_PROFILE": str(tmp_path / "home" / ".cct" / "config")})


def test_doctor_prints_the_checks_and_writes_nothing(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)
    out = io.StringIO()
    initcmd.doctor(cfg, [], out)
    text = out.getvalue()
    for label in ("python", "tmux", "engine", "state dir", "profile", "permissions"):
        assert label in text
    # SWEEP-FAIL-OPEN P1-4: the engines without the hook are named, as a note that fails nothing
    assert "note kill guard  only claude agents have the Bash kill guard" in text
    assert not os.path.exists(initcmd.profile_path(cfg))


def test_init_writes_a_profile_once_and_leaves_an_existing_one_alone(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(initcmd, "checks", lambda c: [("tmux", True, "3.4", True)])
    out = io.StringIO()
    assert initcmd.init(cfg, ["--human", "alice", "--root", str(tmp_path)], out) == 0
    prof = initcmd.profile_path(cfg)
    text = open(prof).read()
    assert "CCT_HUMAN=alice" in text and f'CCT_ROOT="{tmp_path}"' in text
    open(prof, "a").write("CCT_X=1\n")
    out = io.StringIO()
    assert initcmd.init(cfg, ["--human", "bob"], out) == 0
    assert "left untouched" in out.getvalue()
    assert "CCT_HUMAN=alice" in open(prof).read() and "bob" not in open(prof).read()


def test_init_writes_nothing_when_a_required_check_fails(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(initcmd, "checks", lambda c: [("tmux", False, "not found on PATH", True)])
    out = io.StringIO()
    assert initcmd.init(cfg, ["--human", "alice"], out) == 1
    assert not os.path.exists(initcmd.profile_path(cfg))
    assert "FAIL" in out.getvalue()


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["--human", "Alice B"], "--human must be 1-32 characters"),
        (["--root", "relative"], "--root must be an absolute path"),
        (["--bogus"], "usage: cct init"),
    ],
)
def test_init_refuses_bad_arguments(iso, tmp_path, argv, why):
    with pytest.raises(CctError, match=why):
        initcmd.init(_cfg(iso, tmp_path), argv, io.StringIO())


def test_the_init_verb_exists_and_never_spawns_an_agent(iso):
    before = iso.live_sessions()
    r = iso.run("init", "--yes", "--human", "alice", check=None)
    assert r.returncode in (0, 1)
    assert "cct init:" in r.stdout
    assert iso.live_sessions() == before


def test_python_check_uses_the_310_floor(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(initcmd.sys, "version_info", (3, 9, 18, "final", 0))
    row = next(r for r in initcmd.checks(cfg) if r[0] == "python")
    assert row[1] is False and "need >= 3.10" in row[2]
    monkeypatch.setattr(initcmd.sys, "version_info", (3, 10, 0, "final", 0))
    assert next(r for r in initcmd.checks(cfg) if r[0] == "python")[1] is True


def test_tmux_version_is_none_without_tmux_or_when_it_cannot_run(iso, tmp_path, monkeypatch):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(initcmd.shutil, "which", lambda _n: None)
    assert initcmd._tmux_version(cfg) is None
    monkeypatch.setattr(initcmd.shutil, "which", lambda _n: "/bin/tmux")

    def boom(*_a, **_k):
        raise OSError("no exec")

    monkeypatch.setattr(initcmd.subprocess, "run", boom)
    assert initcmd._tmux_version(cfg) is None


def test_doctor_and_init_refuse_stray_arguments(iso, tmp_path):
    cfg = _cfg(iso, tmp_path)
    with pytest.raises(CctError, match="usage: cct doctor"):
        initcmd.doctor(cfg, ["x"], io.StringIO())
    with pytest.raises(CctError, match="usage: cct init"):
        initcmd.init(cfg, ["--bogus"], io.StringIO())
    with pytest.raises(CctError, match="--human must be"):
        initcmd.init(cfg, ["--human", "Bad Name"], io.StringIO())
    with pytest.raises(CctError, match="--root must be an absolute"):
        initcmd.init(cfg, ["--root", "rel/dir"], io.StringIO())


def test_doctor_runs_a_registered_plugin_subcheck(iso, tmp_path, monkeypatch):
    """PLG-01/DEVICES-PLUGIN: `cct doctor <plugin check>` dispatches to the plugin's fn."""
    import io

    from cct import plugins

    cfg = _cfg(iso, tmp_path)
    seen = []

    def fake_check(c, out):
        seen.append(c is cfg)
        print("hid-lockdown ok", file=out)
        return 1

    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {"hid-lockdown": fake_check})
    out = io.StringIO()
    assert initcmd.doctor(cfg, ["hid-lockdown"], out) == 1
    assert seen == [True] and "hid-lockdown ok" in out.getvalue()
    # an extra argument is still a usage error, and the usage names the registered checks
    with pytest.raises(CctError, match="usage: cct doctor \\[tmux-cgroup\\|hid-lockdown\\]"):
        initcmd.doctor(cfg, ["hid-lockdown", "x"], io.StringIO())
    # with nothing registered the message is the plain core one
    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    with pytest.raises(CctError, match="usage: cct doctor \\[tmux-cgroup\\]"):
        initcmd.doctor(cfg, ["hid-lockdown"], io.StringIO())


def test_default_human_comes_from_user_or_falls_back(monkeypatch):
    monkeypatch.setenv("USER", "Alice_B")
    assert initcmd._default_human() == "alice-b"
    monkeypatch.setenv("USER", "")
    assert initcmd._default_human() == "human"


def test_ask_human_takes_the_default_an_answer_or_refuses_a_bad_one(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _p: "")
    assert initcmd._ask_human("dflt") == "dflt"
    monkeypatch.setattr("builtins.input", lambda _p: "bob")
    assert initcmd._ask_human("dflt") == "bob"
    monkeypatch.setattr("builtins.input", lambda _p: "Bad Name!")
    with pytest.raises(CctError, match="label must be"):
        initcmd._ask_human("dflt")


def test_init_on_a_tty_asks_for_the_label_and_a_failing_check_writes_nothing(
    iso, tmp_path, monkeypatch
):
    cfg = _cfg(iso, tmp_path)
    monkeypatch.setattr(initcmd, "checks", lambda c: [("tmux", True, "3.4", True)])
    monkeypatch.setattr(initcmd.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _p: "carol")
    assert initcmd.init(cfg, [], io.StringIO()) == 0
    assert "CCT_HUMAN=carol" in open(initcmd.profile_path(cfg)).read()
    os.remove(initcmd.profile_path(cfg))
    monkeypatch.setattr(initcmd, "checks", lambda c: [("tmux", False, "missing", True)])
    out = io.StringIO()
    assert initcmd.init(cfg, ["--yes"], out) == 1
    assert "fix the FAIL lines" in out.getvalue()
    assert not os.path.exists(initcmd.profile_path(cfg))


@pytest.mark.parametrize(("mode", "warns"), [(0o700, False), (0o755, False), (0o775, True)])
def test_doctor_warns_about_an_open_state_dir_and_never_changes_it(iso, tmp_path, mode, warns):
    cfg = _cfg(iso, tmp_path)
    os.makedirs(cfg.cct_dir, exist_ok=True)
    os.chmod(cfg.cct_dir, mode)
    out = io.StringIO()
    initcmd.doctor(cfg, [], out)
    assert ("state perms" in out.getvalue()) is warns
    assert os.stat(cfg.cct_dir).st_mode & 0o7777 == mode


def test_doctor_says_when_the_strict_human_proof_is_missing(iso, tmp_path, monkeypatch):
    from cct import humanproof

    cfg = _cfg(iso, tmp_path)
    for strict, want in ((False, "strict proof NOT installed"), (True, "strict (root-issued)")):
        monkeypatch.setattr(humanproof, "strict", lambda s=strict: s)
        row = next(r for r in initcmd.checks(cfg) if r[0] == "human proof")
        assert (row[1], row[3]) == (strict, False) and want in row[2]


def _clean_path(tmp_path, monkeypatch, *engine_names):
    """A PATH holding only python, tmux and the named stub engines, which record any start."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    (bindir / "tmux").symlink_to(shutil.which("tmux"))
    ran = tmp_path / "engine-ran"
    for name in engine_names:
        (bindir / name).write_text(f"#!/bin/sh\necho {name} >> '{ran}'\n")
        (bindir / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    # opencode's default is an absolute path on a host that has ~/.opencode/bin, past any PATH
    opencode = dataclasses.replace(initcmd.engines.ENGINES["opencode"], binary_default="opencode")
    monkeypatch.setitem(initcmd.engines.ENGINES, "opencode", opencode)
    return ran


def _fresh(iso, tmp_path, **env):
    """An empty HOME with no engine override: what a new user has."""
    from cct.config import Config

    home = tmp_path / "newhome"
    home.mkdir()
    return Config.from_env(
        {
            **iso.env,
            "HOME": str(home),
            "CCT_DIR": str(home / ".cct"),
            "CCT_PROFILE": "",
            "CCT_ENGINE_CMD_CLAUDE": "",
            "CCT_ENGINE_CMD_DUMMY": "",
            **env,
        }
    )


def _init(cfg, *argv):
    out = io.StringIO()
    assert initcmd.init(cfg, list(argv), out) == 0
    return out.getvalue()


def _tree(root):
    """Every path under `root` with its size, mode and mtime."""
    found = {}
    for base, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            st = os.lstat(os.path.join(base, name))
            found[os.path.join(base, name)] = (st.st_size, st.st_mode, st.st_mtime_ns)
    return found


def test_init_without_an_engine_finishes_and_points_at_the_demo(iso, tmp_path, monkeypatch):
    _clean_path(tmp_path, monkeypatch)
    cfg = _fresh(iso, tmp_path)
    monkeypatch.setattr(initcmd.sys.stdin, "isatty", lambda: False, raising=False)
    old = os.umask(0o277)  # a narrow umask must not change the profile's mode either
    try:
        os.mkdir(cfg.cct_dir)
        os.chmod(cfg.cct_dir, 0o700)
        text = _init(cfg)
    finally:
        os.umask(old)
    assert "note engine      none installed (looked for claude, " in text
    assert "FAIL" not in text and "login" not in text
    assert text.splitlines()[-1] == (f"next: cd <your project> && {initcmd._DEMO}   then: cct ls")
    assert os.stat(initcmd.profile_path(cfg)).st_mode & 0o7777 == 0o600


def test_without_an_engine_or_a_dummy_the_hint_says_to_install_one(iso, tmp_path, monkeypatch):
    _clean_path(tmp_path, monkeypatch)
    monkeypatch.setattr(
        initcmd.engines, "_shipped_dummy", lambda cct_dir: None
    )  # the single-file build
    text = _init(_fresh(iso, tmp_path), "--yes")
    assert "dummy" not in text
    assert text.splitlines()[-1] == "next: install an engine and sign in, then run `cct doctor`"


def test_engines_without_a_login_are_named_with_what_to_do(iso, tmp_path, monkeypatch):
    ran = _clean_path(tmp_path, monkeypatch, "claude", "codex", "agy")
    cfg = _fresh(iso, tmp_path)
    open(os.path.join(cfg.home, ".claude.json"), "w").close()
    text = _init(cfg, "--yes")
    assert "ok   engine      claude, codex, agy" in text
    assert "note login       claude: unknown (~/.claude.json alone does not show a login)" in text
    assert "note login       codex: not found: start `codex` once and sign in" in text
    assert "note login       agy: unknown (cct does not know where it keeps its login)" in text
    # claude reads unknown, which beats codex's "not found": no flag, it is the default
    assert 'cct dev1 --brief "say hello"' in text.splitlines()[-1]
    assert not ran.exists()


def test_the_hint_names_the_engine_that_has_a_login(iso, tmp_path, monkeypatch):
    _clean_path(tmp_path, monkeypatch, "claude", "codex")
    text = _init(_fresh(iso, tmp_path, OPENAI_API_KEY="sk-not-read"), "--yes")
    assert "ok   login       codex: found ($OPENAI_API_KEY), not tested" in text
    assert "sk-not-read" not in text
    assert 'cct dev1 --engine codex --brief "say hello"' in text.splitlines()[-1]


def test_only_python_tmux_and_the_state_dir_are_required(iso, tmp_path, monkeypatch):
    _clean_path(tmp_path, monkeypatch)
    cfg = _fresh(iso, tmp_path)
    assert {row[0] for row in initcmd.checks(cfg) if row[3]} == {"python", "tmux", "state dir"}
    os.mkdir(cfg.cct_dir)
    os.chmod(cfg.cct_dir, 0o600)  # writable but not searchable: nothing can be made in it
    row = next(r for r in initcmd.checks(cfg) if r[0] == "state dir")
    os.chmod(cfg.cct_dir, 0o700)
    assert row[1] is (os.geteuid() == 0)


def test_init_opens_no_socket(iso, tmp_path, monkeypatch):
    _clean_path(tmp_path, monkeypatch, "claude")
    cfg = _fresh(iso, tmp_path)
    opened = []
    # a recorder, not a raising guard: its body only runs if init opens a socket
    monkeypatch.setattr(socket.socket, "__init__", lambda self, *a, **k: opened.append(a))
    _init(cfg, "--yes")
    assert opened == []


def test_the_verb_in_an_empty_home_starts_no_engine_and_a_second_run_writes_nothing(
    iso, tmp_path, monkeypatch
):
    ran = _clean_path(tmp_path, monkeypatch, "claude", "gemini", "opencode")
    home = tmp_path / "newhome"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CCT_DIR": str(home / ".cct"),
        "CCT_PROFILE": "",
        "CCT_ENGINE_CMD_CLAUDE": "",
        "CCT_ENGINE_CMD_DUMMY": "",
    }
    iso.run("init", env=env, check=0)
    before = _tree(home)
    assert str(home / ".cct" / "config") in before
    second = iso.run("init", env=env, check=0)
    assert "left untouched" in second.stdout
    assert _tree(home) == before
    assert not ran.exists()


def test_doctor_runs_the_wired_kill_guard_and_says_when_it_is_dead(iso, tmp_path):
    """B8: a hook whose interpreter is gone says nothing, and every Bash call is unguarded."""
    cfg = _cfg(iso, tmp_path)

    def rows():
        return {
            detail.split("/")[-2]: (ok, detail)
            for label, ok, detail, _req in initcmd.checks(cfg)
            if label == "kill guard" and "/" in detail  # not the note on other engines
        }

    def wire(account, text):
        os.makedirs(os.path.join(cfg.home, account), exist_ok=True)
        with open(os.path.join(cfg.home, account, "settings.json"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def entry(command):
        return json.dumps({"hooks": {"PreToolUse": [json.loads(killguard.hook_entry(command))]}})

    wire(".claude", '{"statusLine": {"command": "date"}}')
    assert rows() == {}  # nothing wired, nothing to say
    script = killguard.write_hook_script(cfg)
    log = os.path.join(cfg.cct_dir, "killguard.log")
    with open(log, "a+", encoding="utf-8") as fh:  # no line outside a checkout (an export)
        fh.seek(0)
        written = fh.read()  # which checkout the hook protects
    wire(".claude", entry(f"{sys.executable} {script}"))
    wire(".claude-b", entry(f"{tmp_path}/gone/python {script}"))
    wire(".claude-c", entry(f"{sys.executable} {tmp_path}/gone/killguard-deadbeef.py"))
    found = rows()
    assert found[".claude"][0] is True and "works" in found[".claude"][1]
    for account in (".claude-b", ".claude-c"):
        ok, detail = found[account]
        assert ok is False and "does NOT work" in detail
    with open(log, encoding="utf-8") as fh:
        assert fh.read() == written  # doctor's probes add no line
