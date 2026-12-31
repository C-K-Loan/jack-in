"""Install and operator scripts, run against a throwaway HOME, fake tools and a free port."""

import hashlib
import os
import pathlib
import shutil
import socket
import subprocess
import sys

import pytest
from conftest import wait_for

ROOT = pathlib.Path(__file__).resolve().parent.parent
BEGIN = "# >>> cct zsh completion >>>"


def _tool(bin_, name, body):
    bin_.mkdir(exist_ok=True)
    (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
    (bin_ / name).chmod(0o755)


def _sh(*argv, home, bin_=None, **env):
    path = f"{bin_}:/usr/bin:/bin" if bin_ else "/usr/bin:/bin"
    return subprocess.run(
        [str(a) for a in argv],
        env={"PATH": path, "HOME": str(home), **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---- etc/completion/install-zsh.sh ------------------------------------------------------------
ZSH = ROOT / "etc" / "completion" / "install-zsh.sh"


def test_scr_01_a_linked_private_zshrc_stays_a_link_and_private(tmp_path):
    real = tmp_path / "dot" / "zshrc"
    real.parent.mkdir()
    real.write_text("export A=1\n")
    real.chmod(0o600)
    rc = tmp_path / ".zshrc"
    rc.symlink_to("dot/zshrc")
    for _ in range(2):  # and it can run twice
        r = _sh("sh", ZSH, home=tmp_path)
        assert r.returncode == 0, r.stderr
    assert rc.is_symlink() and real.stat().st_mode & 0o777 == 0o600
    text = real.read_text()
    assert text.startswith("export A=1\n") and text.count(BEGIN) == 1
    assert (tmp_path / ".zshrc.cct-bak").read_text() == "export A=1\n"
    assert sorted(os.listdir(tmp_path)) == [".zshrc", ".zshrc.cct-bak", "dot"]  # no temp file left


def test_scr_02_a_failing_sed_leaves_the_zshrc_alone(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("export A=1\n")
    _tool(tmp_path / "bin", "sed", "exit 4")
    r = _sh("sh", ZSH, home=home, bin_=tmp_path / "bin")
    assert r.returncode == 4 and (home / ".zshrc").read_text() == "export A=1\n"
    assert sorted(os.listdir(home)) == [".zshrc", ".zshrc.cct-bak"]


@pytest.mark.skipif(os.getuid() == 0, reason="root can write a read-only file")
def test_scr_03_a_zshrc_that_cannot_be_written_keeps_the_new_text_and_says_where(tmp_path):
    (tmp_path / ".zshrc").write_text("export A=1\n")
    (tmp_path / ".zshrc").chmod(0o400)
    r = _sh("sh", ZSH, home=tmp_path)
    (kept,) = tmp_path.glob(".zshrc.cct-tmp.*")
    assert r.returncode == 1 and str(kept) in r.stderr
    assert kept.read_text().startswith("export A=1\n") and BEGIN in kept.read_text()
    assert (tmp_path / ".zshrc").read_text() == "export A=1\n"


# ---- scripts/tmux-patched/build.sh ------------------------------------------------------------
BUILD = ROOT / "scripts" / "tmux-patched" / "build.sh"


@pytest.mark.parametrize("local", [True, False])
def test_scr_04_an_archive_with_another_checksum_is_never_unpacked(tmp_path, local):
    bin_ = tmp_path / "bin"
    for name in ("gcc", "make", "bison", "autoconf", "automake", "pkg-config", "dpkg"):
        _tool(bin_, name, "exit 0")
    _tool(bin_, "tar", f"touch {tmp_path}/unpacked")
    evil = tmp_path / "evil.tar.gz"
    evil.write_bytes(b"not tmux")
    _tool(bin_, "curl", f'while [ "$1" != -o ]; do shift; done; cp {evil} "$2"')
    env = {"TMUX_TARBALL": str(evil)} if local else {}
    r = _sh("bash", BUILD, home=tmp_path, bin_=bin_, PREFIX=str(tmp_path / "out"), **env)
    assert r.returncode == 1 and "refusing" in r.stderr
    assert hashlib.sha256(b"not tmux").hexdigest() in r.stderr
    assert not (tmp_path / "unpacked").exists() and not (tmp_path / "out").exists()


# ---- _scripts/: no fixed names in /tmp ---------------------------------------------------------
def test_scr_05_prepush_removes_its_private_mypy_output_on_every_exit(tmp_path):
    out = tmp_path / "mypy.out"
    out.write_text("x")
    lib = ROOT / "_scripts" / "prepush_dmypy.sh"
    r = _sh("bash", "-c", f'. "{lib}"; MYPY_OUT={out}; exit 7', home=tmp_path)
    assert r.returncode == 7 and not out.exists()
    assert _sh("bash", "-c", f'. "{lib}"', home=tmp_path).returncode == 0  # nothing to remove
    assert "MYPY_OUT=$(mktemp)" in (ROOT / "_scripts" / "prepush.sh").read_text()


def test_scr_06_two_gate_legs_on_one_sha_get_their_own_private_clone_dir(tmp_path):
    text = (ROOT / "_scripts" / "gate.sh").read_text()
    leg = text.split("cat <<'LEG'\n", 1)[1]
    head = leg.split("git clone", 1)[0]  # everything before the clone, as the runner gets it
    old = tmp_path / ".cct-gate" / "work" / "old"
    old.mkdir(parents=True)
    os.utime(old, (1, 1))
    dirs = []
    for _ in range(2):
        r = _sh(
            "bash", "-c", head + 'echo "$W"', home=tmp_path, SHA="a" * 40, LEG="lint", RUNTAG="t"
        )
        assert r.returncode == 0, r.stderr
        dirs.append(pathlib.Path(r.stdout.strip()))
    assert dirs[0] != dirs[1] and all(d.is_dir() for d in dirs)  # the 2nd kept the 1st's clone
    assert {d.parent for d in dirs} == {old.parent} and not old.exists()
    assert dirs[0].stat().st_mode & 0o777 == 0o700
    assert "/tmp/cctgate" not in text


# ---- dash/run.sh ------------------------------------------------------------------------------
APP = """import os, socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(os.environ["CCT_DASH_PORT"])))
s.listen()
time.sleep(120)
"""
needs_ss = pytest.mark.skipif(
    not (shutil.which("ss") and shutil.which("setsid")), reason="needs Linux ss and setsid"
)


@pytest.fixture
def dash(tmp_path):
    """(run, folder): run.sh next to a fake app.py on a free port; its dashes end with the test."""
    folder = tmp_path / "dash"
    folder.mkdir()
    shutil.copy(ROOT / "dash" / "run.sh", folder)
    (folder / "app.py").write_text(APP)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = str(s.getsockname()[1])
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "python3").write_text(f'#!/bin/bash\nexec -a python3 {sys.executable} "$@"\n')
    (bin_ / "python3").chmod(0o755)
    pids = []

    def run(where=folder):
        r = _sh("sh", where / "run.sh", home=tmp_path, bin_=bin_, CCT_DASH_PORT=port)
        if r.returncode == 0:
            pids.append(int(r.stdout.split("(pid ")[1].split(",")[0]))
        return r, port, pids

    yield run, folder
    for pid in pids:
        if _alive(pid):
            os.kill(pid, 15)


def _alive(pid):
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


@needs_ss
def test_scr_07_run_sh_replaces_its_own_dash_and_logs_privately(dash, tmp_path):
    run, _ = dash
    r, port, pids = run()
    assert r.returncode == 0 and f"http://127.0.0.1:{port} " in r.stdout, r.stderr
    assert (tmp_path / ".cct" / "dash.log").stat().st_mode & 0o777 == 0o600
    r, _, pids = run()
    assert r.returncode == 0, r.stderr
    assert pids[0] != pids[1] and _alive(pids[1])
    wait_for(lambda: not _alive(pids[0]))


@needs_ss
def test_scr_08_run_sh_never_kills_another_program_on_the_port(dash, tmp_path):
    run, folder = dash
    other = tmp_path / "other"  # the same command line, from another folder
    shutil.copytree(folder, other)
    r, port, pids = run(other)
    assert r.returncode == 0, r.stderr
    r, _, _ = run()
    assert r.returncode == 1 and f"port {port} is used by pid {pids[0]}" in r.stderr
    assert _alive(pids[0])


@needs_ss
def test_scr_09_run_sh_fails_and_shows_the_log_when_the_dash_dies_at_start(dash):
    run, folder = dash
    (folder / "app.py").write_text("raise SystemExit('broken import')\n")
    r, _, pids = run()
    assert r.returncode == 1 and pids == [] and "cct-dash on" not in r.stdout
    assert "did not start" in r.stderr and "broken import" in r.stderr
