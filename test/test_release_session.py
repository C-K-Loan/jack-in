"""The release file alone starts a session: the install page's steps, in an empty HOME."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

from conftest import ACCOUNT_HOOK, REPO

sys.path.insert(0, os.path.join(REPO, "scripts"))
import release_file

REAL_ENGINES = ("claude", "codex", "opencode", "gemini", "vibe")
TOOLS = ("env", "install", "sh", "sha256sum", "tmux")


def test_the_installed_release_file_starts_a_session_that_answers(iso, tmp_path, monkeypatch):
    src, out, home = tmp_path / "src", tmp_path / "download", tmp_path / "home"
    subprocess.run(["git", "clone", "-q", "--shared", REPO, str(src)], check=True)
    # Our tree holds the private old names, so release() refuses it (test_release_file.py holds
    # that). This file never leaves tmp_path; deleting the names file would build a cct that
    # refuses to run where the account config says CCT_LEGACY_NAMES=required.
    monkeypatch.setattr(release_file, "LEGACY", "not-in-any-tree")
    monkeypatch.setattr(release_file, "MARK", "not-in-any-tree")  # open placeholders: same file
    assert release_file.main([str(out), "--root", str(src)]) == 0
    installed = home / ".local" / "bin" / "cct"
    # No system folder on PATH (a real engine can sit in /usr/bin): links to the tools the
    # steps use, and before them a fake of every real engine that leaves a mark if it is run.
    fakes, tools, mark = tmp_path / "fakes", tmp_path / "tools", tmp_path / "engine-was-run"
    fakes.mkdir()
    tools.mkdir()
    overrides = {}
    for engine in REAL_ENGINES:
        fake = fakes / engine
        fake.write_text(f"#!/bin/sh\necho {engine} >> '{mark}'\nexit 99\n")
        fake.chmod(0o755)
        overrides[f"CCT_ENGINE_CMD_{engine.upper()}"] = str(fake)
    for tool in TOOLS:
        (tools / tool).symlink_to(shutil.which(tool))
    (tools / "python3").symlink_to(sys.executable)
    path = os.pathsep.join([str(fakes), str(installed.parent), str(tools)])
    env = {**iso.env, **overrides, "HOME": str(home), "CCT_DIR": str(home / ".cct"), "PATH": path}
    env["SHELL"] = str(tools / "sh")
    env.pop("CCT_ENGINE_CMD_DUMMY")  # the fake engine inside the release file, not the test stub
    # The account's home is this HOME, never the real one. The folder holds that hook only,
    # nothing of the checkout.
    env["PYTHONPATH"] = ACCOUNT_HOOK
    env["CCTT_ACCOUNT_HOME"] = str(home)
    # The release file is an installed artefact, not our source: under the gate's coverage the
    # child would record files INSIDE the zip (…/.local/bin/cct/cct/cli.py), which `coverage
    # report` can never read ("No source for code") once the temp home is gone. No variable
    # that starts coverage in a child (the startup hook reads these) reaches it, nor the tmux
    # server and agents it starts.
    for key in [k for k in env if k.startswith(("COVERAGE", "COV_"))]:
        del env[key]
    env.pop("CCT_PROFILE")  # the settings file is the one a new user gets: ~/.cct/config

    def run(*argv, cwd=out, timeout=60):
        r = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        assert r.returncode == 0, f"{argv}: rc {r.returncode}\n{r.stdout}{r.stderr}"
        return r.stdout + r.stderr

    assert "cct.pyz: OK" in run("sha256sum", "-c", "SHA256SUMS")
    installed.parent.mkdir(parents=True)
    run("install", "-m", "755", "cct.pyz", str(installed))
    project = home / "project"
    project.mkdir()
    cct = str(installed)
    run(cct, "--version", cwd=project)
    run(cct, "doctor", cwd=project)
    run(cct, "init", "--yes", cwd=project)
    assert (home / ".cct" / "config").is_file()
    assert "GREEN" in run(cct, "selfcheck", cwd=project, timeout=400)
    name = iso.name("rel")
    run(cct, name, "--new", "--detach", "--engine", "dummy", cwd=project)
    assert "turn confirmed" in run(cct, "send", "--from", "me", name, "hello-release", cwd=project)
    assert "hello-release" in run(cct, "peek", "--full", name, cwd=project)  # the dummy: no prose
    (row,) = [
        r for r in json.loads(run(cct, "ls", "--json", cwd=project))["live"] if r["name"] == name
    ]
    assert row["engine"] == "dummy"
    run(cct, "kill", name, cwd=project)
    assert not mark.exists(), mark.read_text()
