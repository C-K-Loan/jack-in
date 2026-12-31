"""The single-file build (`cct.pyz`): it starts sessions, wires the kill guard, names itself.

A built zip has no `bin/cct` inside it, so every "run cct again" argv must name the zip itself.
The end-to-end tests build the file in a scratch dir and drive a dummy-engine session from it
under the isolated HOME, CCT_DIR and tmux socket of `iso`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import DUMMY, REPO

from cct import __version__, engines, killguard, mcp, outboxtimer, ptyhost, version

sys.path.insert(0, os.path.join(REPO, "scripts"))
import build_pyz


def _pyz_run(iso, pyz, *args, **env):
    # a RELATIVE path, as INSTALL.md types it: the loader's paths are then relative too
    return subprocess.run(
        [sys.executable, os.path.relpath(pyz, iso.agent_root), *args],
        cwd=iso.agent_root,
        env={**iso.env, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _ok(r):
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def test_pyz_starts_sends_to_and_kills_a_session(iso, tmp_path):
    pyz = build_pyz.build(Path(REPO) / "cct", tmp_path / "cct.pyz")
    pyz.chmod(0o644)  # a downloaded copy: `python3 cct.pyz` must not need the bit
    for suffix, extra in (("pty", []), ("plain", ["--no-pty"])):
        name = iso.name(suffix)
        _ok(_pyz_run(iso, pyz, name, "--new", "--detach", "--engine", "dummy", *extra))
        _ok(_pyz_run(iso, pyz, "send", "--from", "me", name, "hello"))
        _ok(_pyz_run(iso, pyz, "kill", name))


def test_pyz_runs_its_own_fake_engine_and_leaves_claude_code_alone(iso, tmp_path):
    pyz = build_pyz.build(Path(REPO) / "cct", tmp_path / "cct.pyz")
    name = iso.name("fake")
    home = tmp_path / "user"
    home.mkdir()
    env = {
        "CCT_ENGINE_CMD_DUMMY": "",  # the file needs no script from a checkout
        "HOME": str(home),
        "CCT_CLAUDE_DIR": str(home / ".claude"),  # its default, spelled out for the sandbox
    }
    _ok(_pyz_run(iso, pyz, name, "--new", "--detach", "--engine", "dummy", **env))
    sent = _ok(_pyz_run(iso, pyz, "send", "--from", "me", name, "hello", **env))
    assert "confirmed" in sent.stdout + sent.stderr
    _ok(_pyz_run(iso, pyz, "kill", name, **env))
    again = _ok(_pyz_run(iso, pyz, name, "--detach", **env))  # the same conversation
    assert "fresh" not in again.stdout + again.stderr
    _ok(_pyz_run(iso, pyz, "kill", name, **env))
    assert list(Path(iso.env["CCT_DIR"], "fake-engine").rglob("*.jsonl"))
    assert not (home / ".claude").exists() and not (home / ".claude.json").exists()


def test_pyz_selfcheck_is_green_on_its_own(iso, tmp_path):
    pyz = build_pyz.build(Path(REPO) / "cct", tmp_path / "cct.pyz")
    r = _ok(_pyz_run(iso, pyz, "selfcheck"))
    assert "GREEN:" in r.stdout and "nothing left behind" in r.stdout


def test_pyz_claude_launch_wires_a_working_kill_guard(iso, tmp_path):
    pyz = build_pyz.build(Path(REPO) / "cct", tmp_path / "cct.pyz")
    name = iso.name("guard")
    env = {"CCT_ENGINE_CMD_CLAUDE": DUMMY, "HOME": str(tmp_path)}
    r = _ok(_pyz_run(iso, pyz, name, "--new", "--detach", "--engine", "claude", **env))
    assert "could not wire" not in r.stderr
    settings = next(Path(iso.state_dir).rglob("settings.json"), None) or next(
        tmp_path.rglob("settings.json")
    )
    command = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    call = {"tool_name": "Bash", "tool_input": {"command": " ".join(["tmux", "kill-" + "server"])}}
    hook = subprocess.run(
        ["sh", "-c", command],  # the engine runs the settings entry through a shell
        input=json.dumps(call),
        env={**iso.env, **env},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert '"permissionDecision": "deny"' in hook.stdout, hook.stdout + hook.stderr
    _ok(_pyz_run(iso, pyz, "kill", name, **env))
    # the guard outlives the file it came from, moved or deleted
    moved = pyz.rename(tmp_path / "moved.pyz")
    for gone in (False, True):
        if gone:
            moved.unlink()
        again = subprocess.run(
            ["sh", "-c", command],
            input=json.dumps(call),
            env={**iso.env, **env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert '"permissionDecision": "deny"' in again.stdout, again.stdout + again.stderr


def test_entry_of_a_checkout_and_of_a_zipapp(tmp_path, monkeypatch):
    assert not version.is_zipapp()
    assert version.entry_argv() == [os.path.join(REPO, "bin", "cct")]
    pyz = tmp_path / "cct.pyz"
    pyz.write_bytes(b"")
    monkeypatch.setattr(version, "code_root", lambda: str(pyz))
    assert version.entry_argv() == [sys.executable, str(pyz)]
    assert ptyhost.cct_bin() == str(pyz)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ptyhost.stable_entry() == [sys.executable, str(pyz)]


def test_zipapp_drops_the_flags_that_name_files_it_does_not_carry(monkeypatch):
    vibe = engines.ENGINES["vibe"]
    assert "--add-dir" in vibe._flags()
    monkeypatch.setattr(engines, "is_zipapp", lambda: True)
    assert vibe._flags() == []
    assert engines.ENGINES["claude"]._flags() == list(engines.ENGINES["claude"].launch_flags)


def test_zipapp_mcp_registration_runs_the_zip(iso, tmp_path, monkeypatch):
    pyz = tmp_path / "cct.pyz"
    pyz.write_bytes(b"")
    monkeypatch.setattr(version, "code_root", lambda: str(pyz))
    got = json.loads(Path(mcp.ensure_config(iso.cfg)).read_text())["mcpServers"]["cct"]
    assert got["command"] == sys.executable and got["args"][0] == str(pyz)
    got = json.loads(Path(mcp.ensure_opencode_config(iso.cfg)).read_text())["mcp"]["cct"]
    assert got["command"][:2] == [sys.executable, str(pyz)]
    assert f"mcp_servers.cct.command={json.dumps(sys.executable)}" in mcp.codex_argv(iso.cfg)
    desk = mcp.desktop_entry()["mcpServers"][mcp.DESKTOP_KEY]  # Claude Desktop starts it too
    assert [desk["command"], *desk["args"]] == [
        sys.executable, str(pyz), "mcp", "--profile", "voice",
    ]  # fmt: skip
    iso.env["PATH"] = str(tmp_path)  # no installed `cct` on it
    assert outboxtimer._exe(iso.cfg) == str(pyz)
    unit = outboxtimer.unit_texts(iso.cfg)[0]
    assert f'ExecStart="{sys.executable}" "{pyz}" outbox --revive' in unit


def test_cct_pyz_daemon_is_protected_like_cct():
    assert killguard._is_cct_daemon(["python3", "/opt/cct.pyz", "daemon"])


# ---------------------------------------------------------------- what goes into a build


def _git(root, *args):
    base = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*base, "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def _tree(tmp_path):
    pkg = tmp_path / "src" / "cct"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "9.9.9"\n')
    (pkg / "cli.py").write_text("x = 1\n")
    (pkg / "version.py").write_text('_EMBEDDED_COMMIT = ""\n')
    plugin = tmp_path / "src" / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text("")
    return pkg, plugin


def _member(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name).decode()


def test_build_takes_tracked_files_and_names_its_commit(tmp_path, capsys):
    pkg, plugin = _tree(tmp_path)
    src = tmp_path / "src"
    _git(src, "init", "-q")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "base")
    (pkg / "scratch.py").write_text("x = 1\n")
    (plugin / "config.local.json").write_text("{}")
    pyz = build_pyz.build(pkg, tmp_path / "a.pyz")
    archive = build_pyz.build_plugin(src / "plugins", "demo", tmp_path / "demo.zip")
    sha = build_pyz.head_commit(src)
    assert sha and f'_EMBEDDED_COMMIT = "{sha}"' in _member(pyz, "cct/version.py")
    assert _member(archive, "demo/VERSION") == f"9.9.9 {sha}\n"
    with zipfile.ZipFile(pyz) as zf:
        assert "cct/scratch.py" not in zf.namelist()
        assert {i.compress_type for i in zf.infolist()} == {zipfile.ZIP_STORED}
    with zipfile.ZipFile(archive) as zf:
        assert "demo/config.local.json" not in zf.namelist()
    err = capsys.readouterr().err
    assert "scratch.py" in err and "config.local.json" in err


def test_build_outside_git_keeps_every_file_and_refuses_symlinks(tmp_path, monkeypatch):
    pkg, plugin = _tree(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))  # no git at all
    archive = build_pyz.build_plugin(tmp_path / "src" / "plugins", "demo", tmp_path / "demo.zip")
    assert _member(archive, "demo/VERSION") == "9.9.9\n"
    (pkg / "__init__.py").write_text("")
    archive = build_pyz.build_plugin(tmp_path / "src" / "plugins", "demo", tmp_path / "demo.zip")
    assert _member(archive, "demo/VERSION") == "unknown\n"
    (pkg / "__init__.py").unlink()
    archive = build_pyz.build_plugin(tmp_path / "src" / "plugins", "demo", tmp_path / "demo.zip")
    assert _member(archive, "demo/VERSION") == "unknown\n"
    (pkg / "linked.py").symlink_to(pkg / "cli.py")
    with pytest.raises(ValueError, match="symlink"):
        build_pyz.build(pkg, tmp_path / "a.pyz")


def test_build_cli_fails_instead_of_writing_a_broken_artifact(tmp_path, capsys):
    out = str(tmp_path / "x.pyz")
    assert build_pyz.main([out, "--pkg-root", str(tmp_path / "nope")]) == 2
    assert not os.path.exists(out)
    empty = ["--plugin", "all", str(tmp_path / "p"), "--plugins-root", str(tmp_path / "none")]
    assert build_pyz.main(empty) == 2
    with pytest.raises(SystemExit):
        build_pyz.main(["--plugin"])
    assert "not the cct package" in capsys.readouterr().err
    assert build_pyz.zip_date_time({"SOURCE_DATE_EPOCH": "4400000000"})[0] == 2107


def test_the_project_takes_its_version_from_the_package():
    text = (Path(REPO) / "pyproject.toml").read_text()
    assert not re.search(r'^version = "', text, re.MULTILINE)  # no second number to drift
    assert 'dynamic = ["version"]' in text
    assert 'version = {attr = "cct.__version__"}' in text
    assert version.is_semver(__version__)
