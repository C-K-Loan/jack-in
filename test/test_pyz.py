"""The single-file build (`cct.pyz`): it starts sessions, wires the kill guard, names itself.

A built zip has no `bin/cct` inside it, so every "run cct again" argv must name the zip itself.
The end-to-end tests build the file in a scratch dir and drive a dummy-engine session from it
under the isolated HOME, CCT_DIR and tmux socket of `iso`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import zipfile
import zipimport
from pathlib import Path

import pytest
from conftest import DUMMY, REPO, wait_for

from cct import __version__, engines, killguard, mcp, outboxtimer, ptyhost, roles, version
from cct.config import Config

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


def _role_cfg(tmp_path):
    home = tmp_path / "rolehome"
    home.mkdir(exist_ok=True)
    return Config.from_env({"HOME": str(home), "CCT_DIR": str(home / ".cct")})


def test_zipapp_points_vibe_at_the_written_role_folder(tmp_path, monkeypatch):
    cfg = _role_cfg(tmp_path)
    vibe = engines.ENGINES["vibe"]
    assert vibe._flags(cfg) == ["--add-dir", os.path.join(REPO, "etc/roles")]
    monkeypatch.setattr(engines, "is_zipapp", lambda: True)
    monkeypatch.setattr(roles, "is_zipapp", lambda: True)
    here = os.path.join(cfg.cct_dir, "roles", f"shipped-{__version__}")
    assert vibe._flags(cfg) == ["--add-dir", here]
    monkeypatch.setattr(type(vibe), "session_file", lambda *_: "a session")
    resumed = vibe.resume_argv(cfg, session_id="11111111-2222-3333-4444-999999999999")
    assert resumed[resumed.index("--add-dir") + 1] == here
    assert os.path.isfile(os.path.join(here, "cct-agent.md"))
    # any other file under the code root is not in the archive: the flags are dropped
    other = dataclasses.replace(vibe, launch_flags=("--x", "{root}/etc/engines/x.json"))
    assert other._flags(cfg) == []
    assert engines.ENGINES["claude"]._flags(cfg) == list(engines.ENGINES["claude"].launch_flags)


def test_a_checkout_reads_the_role_docs_in_place(tmp_path):
    cfg = _role_cfg(tmp_path)
    assert roles.profiles(cfg)["orchestrator"][-1] == os.path.join(
        REPO, "etc", "roles", "orchestrator.md"
    )
    assert roles.shipped_dir(cfg) == os.path.join(REPO, "etc", "roles")
    assert not os.path.exists(os.path.join(cfg.cct_dir, "roles"))
    assert roles._shipped("no-such-doc.md") is None


def test_role_docs_are_written_once_and_repaired_when_they_differ(tmp_path, monkeypatch):
    cfg = _role_cfg(tmp_path)
    monkeypatch.setattr(roles, "is_zipapp", lambda: True)
    doc = Path(roles.profiles(cfg)["orchestrator"][-1])
    assert doc.parent == Path(cfg.cct_dir, "roles", f"shipped-{__version__}")
    shipped = Path(REPO, "etc", "roles", "orchestrator.md").read_bytes()
    assert doc.read_bytes() == shipped
    os.utime(doc, ns=(1, 1))
    roles.shipped_dir(cfg)
    assert doc.stat().st_mtime_ns == 1  # unchanged: not rewritten
    doc.write_text("edited")
    roles.shipped_dir(cfg)
    assert doc.read_bytes() == shipped


def test_an_update_that_replaces_the_archive_does_not_fail_a_profile(tmp_path, monkeypatch):
    cfg = _role_cfg(tmp_path)
    monkeypatch.setattr(roles, "is_zipapp", lambda: True)

    def replaced(*_):
        raise zipimport.ZipImportError("bad local file header")

    monkeypatch.setattr(roles.__spec__.loader, "get_data", replaced)
    with pytest.raises(ImportError):  # what reading the archive again would now do
        roles._shipped("cct-agent.md")
    doc = Path(roles.profiles(cfg)["orchestrator"][-1])
    assert doc.read_bytes() == Path(REPO, "etc", "roles", "orchestrator.md").read_bytes()


def test_an_unwritable_role_folder_warns_once_and_never_fails(tmp_path, monkeypatch, capsys):
    cfg = _role_cfg(tmp_path)
    os.makedirs(cfg.cct_dir)
    Path(cfg.cct_dir, "roles").write_text("a file where the folder goes")
    monkeypatch.setattr(roles, "is_zipapp", lambda: True)
    monkeypatch.setattr(roles, "_WARNED", [])
    assert roles.kickoff(cfg, "orchestrator") == ""
    err = capsys.readouterr().err
    assert err.count("role docs were not written to") == 1 and "is missing here" in err
    assert os.path.join(cfg.cct_dir, "roles", f"shipped-{__version__}") in err
    roles.shipped_dir(cfg)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("step", ["open", "replace"])
def test_a_failed_role_doc_write_leaves_no_tmp_file(tmp_path, monkeypatch, step):
    def full(*_, **__):
        raise OSError(28, "No space left on device")

    real_open = open
    if step == "replace":  # the tmp file exists and is removed
        monkeypatch.setattr(roles.os, "replace", full)
    else:  # there is no tmp file to remove
        monkeypatch.setattr(
            "builtins.open", lambda p, m="r", *a, **k: full() if m == "wb" else real_open(p, m)
        )
    with pytest.raises(OSError, match="No space"):
        roles._write_out(str(tmp_path / "d" / "x.md"), b"text")
    assert os.listdir(tmp_path / "d") == []


TASK_ROLES = (*roles.RECIPES, "research", "orchestrator")


def test_pyz_loads_the_shipped_roles(iso, tmp_path):
    pyz = build_pyz.build(Path(REPO) / "cct", tmp_path / "cct.pyz")
    Path(iso.env["CCT_DIR"], "roles.json").write_text("{}")  # a blank install's profiles
    listed = _ok(_pyz_run(iso, pyz, "roles")).stdout
    assert "MISSING" not in listed and "(no docs)" in listed  # only `empty` has none
    here = Path(iso.env["CCT_DIR"], "roles", f"shipped-{__version__}")
    for role in ("dev", "master", *TASK_ROLES):
        block = listed.split(f"\n{role}:\n", 1)[1]
        assert block.startswith(f"  ok      {here / 'cct-agent.md'}\n")
    for role in TASK_ROLES:
        doc = here / f"{role}.md"
        assert f"  ok      {doc}\n" in listed
        assert doc.read_bytes() == Path(REPO, "etc", "roles", f"{role}.md").read_bytes()
        name = iso.name(role)
        _ok(_pyz_run(iso, pyz, name, "--new", "--detach", "--engine", "dummy", "--role", role))
        sid = iso.read_mapping(name)["uuid"]
        wanted = f"Read these first (your role: {role}): {here / 'cct-agent.md'}, {doc}"
        wait_for(
            lambda w=wanted, s=sid: any(w in r["text"] for r in iso.dummy_received(s)),
            timeout=30,
            desc=f"the {role} kickoff",
        )
        _ok(_pyz_run(iso, pyz, "kill", name))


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
    (pkg / "version.py").write_text('_EMBEDDED_COMMIT = ""\n_EMBEDDED_COMMIT_ID = ""\n')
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
    stamped = _member(pyz, "cct/version.py")
    assert sha and f'_EMBEDDED_COMMIT = "{sha}"' in stamped
    head = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert len(head) == 40 and f'_EMBEDDED_COMMIT_ID = "{head}"' in stamped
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
