"""The units of the nightly test call, and the block of the docs that installs them (fake root)."""

import hashlib
import os
import re
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ETC = REPO / "etc" / "calls"
SERVICE, TIMER = "cct-call-smoke.service", "cct-call-smoke.timer"


@pytest.fixture
def lab(tmp_path):
    """sudo, git, id and getent are stand-ins; nothing outside tmp_path is read or written."""
    docs = (REPO / "docs" / "CALLS-BRIDGE.md").read_text()
    part = docs[docs.index("### The nightly test") :]
    block = re.search(r"^   ```\n(.*?\))\n   ```$", part, re.MULTILINE | re.DOTALL)[1]
    root, src, tools = tmp_path / "root", tmp_path / "src", tmp_path / "tools"
    for d in (root / "etc/systemd/system", src, tools):
        d.mkdir(parents=True)
    block = re.sub(r"([ =])/etc/", rf"\1{root}/etc/", block)
    block = block.replace("<the reviewed commit>", "c0").replace("<the cct checkout>", "repo")
    for name in (SERVICE, TIMER):
        text = (ETC / name).read_bytes()
        (src / name).write_bytes(text)
        total = hashlib.sha256(text).hexdigest()
        block, n = re.subn(rf"<the sha256 of {re.escape(name)} [^>]*>", total, block)
        assert n == 1
    lab = types.SimpleNamespace(root=root, src=src, log=tmp_path / "log", spoil=":")
    lab.user, lab.cct, lab.home, lab.passed = "vox", "/opt/x/bin/cct", "/home/vox", True
    lab.users = {"vox": 1000, "toor": 0}
    lab.conf = root / "etc" / "cct-call-press.conf"

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/bash\n{body}\n")
        (tools / name).chmod(0o755)

    def run(conf=True):
        if conf:
            lab.conf.write_text(f"[press]\nuser = {lab.user}\ncct = {lab.cct}\n")
        ids = "".join(f"{name}) echo {uid};;\n" for name, uid in lab.users.items())
        tool("id", f'[ "$1" = -gn ] && echo staff && exit\ncase "$2" in\n{ids}*) exit 1;;\nesac')
        tool("getent", f'echo "$2:x:1:1::{lab.home}:/bin/sh"')
        tool("git", f'[ "$1 $2 $3" = "-C repo show" ] && cat "{src}/${{4#c0:etc/calls/}}"')
        start = "true" if lab.passed else '[ "$2" != start ]'
        put = f'cat >"${{@: -1}}"; {lab.spoil}'
        tool(
            "sudo", f'echo "$*" >>"{lab.log}"\nif [ "$1" = install ]; then {put}; else {start}; fi'
        )
        env = {"PATH": f"{tools}:{os.environ['PATH']}"}
        return subprocess.run(["bash", "-c", block], env=env, capture_output=True, text=True)

    lab.run = run
    return lab


def test_the_units_are_installed_and_tried_before_the_timer(lab):
    r = lab.run()
    assert (r.returncode, r.stderr) == (0, "")
    unit = (lab.root / "etc/systemd/system" / SERVICE).read_text()
    assert "@" not in unit
    assert (
        "ExecStart=/bin/sh -c '/usr/local/libexec/cct-call-smoke-ticket | /usr/bin/setpriv"
        " --reuid=vox --regid=staff --init-groups --no-new-privs --inh-caps=-all"
        " /usr/bin/env -i HOME=/home/vox PATH=/opt/x/bin:/usr/local/bin:/usr/bin:/bin"
        " LANG=C.UTF-8 /opt/x/bin/cct calls smoke --nightly'\n"
    ) in unit
    assert "KillMode" not in unit
    timer = (lab.root / "etc/systemd/system" / TIMER).read_bytes()
    assert timer == (ETC / TIMER).read_bytes()
    log = lab.log.read_text().splitlines()
    assert all("-o root -g root -m 0644" in ln for ln in log[:2])
    assert log[2:] == [
        "systemctl daemon-reload",
        "systemctl start cct-call-smoke.service",
        "systemctl enable --now cct-call-smoke.timer",
    ]


def test_a_test_call_that_fails_leaves_the_timer_off(lab):
    lab.passed = False
    r = lab.run()
    assert (r.returncode, "the test call did not pass" in r.stderr) == (1, True)
    assert "enable" not in lab.log.read_text()


@pytest.mark.parametrize(
    ("what", "value"),
    [
        ("cct", ""),
        ("cct", "bin/cct"),
        ("cct", "/x/cct;id"),
        ("cct", "/x/c ct"),
        ("cct", "/x/$(id)"),
        ("cct", "/x/%h/cct"),
        ("cct", "/x/cct\ncct = /y/cct"),
        ("home", "/home/a'b"),
        ("home", "home"),
        ("home", ""),
        ("user", ""),
        ("user", "a b"),
        ("user", "toor"),
        ("user", "gone"),
        ("user", "@CALL_USER@"),
        ("user", "vox\nuser = old"),
    ],
)
def test_nothing_a_root_shell_could_read_is_installed(lab, what, value):
    setattr(lab, what, value)
    r = lab.run()
    assert (r.returncode, r.stderr.startswith("STOP: ")) == (1, True)
    assert not lab.log.exists()  # no root command at all


def test_only_the_reviewed_files_of_a_set_up_host_are_installed(lab):
    assert "it comes first" in lab.run(conf=False).stderr
    for name in (SERVICE, TIMER):
        good = (lab.src / name).read_bytes()
        (lab.src / name).write_bytes(good + b"#\n")
        assert f"{name} is not the reviewed file" in lab.run().stderr
        (lab.src / name).write_bytes(good)
    assert not lab.log.exists()
    lab.spoil = 'echo >>"${@: -1}"'
    assert "is not what was to be installed" in lab.run().stderr
    assert "systemctl" not in lab.log.read_text()
