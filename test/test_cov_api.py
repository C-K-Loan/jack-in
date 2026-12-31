"""QA-03 branch-coverage grind — cluster `api`: remote.py (the Tracker client left with #64).

Closes the error/edge branches the section suites don't exercise:

  remote — ConnectTimeout clamp/parse, the tty (-t) attach vector, simple()
    output mirroring, hosts-check none-configured + bare no-cct.

All names go through iso.name(...) (X-07). The ssh transport is the Layer-A
argv-recorder stub (no sshd).
"""

import os
import re

import pytest

pytestmark = pytest.mark.integration


# ── localhost Tracker API stub (never a real backend) ─────────────────────────
# ═══════════════════════ remote.py ═══════════════════════════════════════════
def test_rmt_connect_timeout_clamped_and_parsed(iso):
    # >3 is clamped to 3 (remote 86-87); a non-int value falls back to 3 (88-89).
    from cct.config import Config
    from cct.remote import _ssh_base

    over = _ssh_base(Config.from_env({**iso.env, "CCT_SSH_CONNECT_TIMEOUT": "10"}))
    assert "ConnectTimeout=3" in over  # clamped down
    bad = _ssh_base(Config.from_env({**iso.env, "CCT_SSH_CONNECT_TIMEOUT": "abc"}))
    assert "ConnectTimeout=3" in bad  # ValueError -> default


def test_rmt_attach_execs_ssh_with_tty(iso, monkeypatch):
    # attach() builds a tty (-t) ssh vector (remote 108) and runs it as a child.
    from cct import remote

    captured = {}

    def fake_child(args):
        captured["file"] = args[0]
        captured["args"] = args
        return 0

    monkeypatch.setattr(remote, "_ssh_child", fake_child)
    name = iso.name("attach-target")
    remote.attach(iso.cfg, "somehost", name)
    argv = captured["args"]
    assert "-t" in argv  # tty requested (108)
    assert "somehost" in argv
    # remote command line: the attach id and the hop marker as an env prefix, no `--`
    assert re.fullmatch(rf"CCT_ATTACH_ID=[0-9a-f]{{32}} CCT_ROUTED=1 cct {name}", argv[-1])
    assert captured["file"] == argv[0]


def test_rmt_simple_mirrors_output(iso):
    # `who --host` routes through remote.simple, which mirrors remote stdout and
    # returns its exit code (remote 195-198).
    r = iso.run(
        "who", "--host", "somehost", env={"CCT_SSH": iso.ssh_recorder(stdout="hi-from-remote\n")}
    )
    assert r.returncode == 0
    assert "hi-from-remote" in r.stdout


def test_rmt_hosts_check_none_configured(iso):
    # No hosts file -> list_hosts empty -> the none-configured message, exit 0
    # (remote 219-221).
    r = iso.run("hosts", "check", check=0)
    assert "none configured" in r.stdout


def test_rmt_hosts_check_bare_no_cct(iso):
    # A host that answers non-255 with an EMPTY banner -> the bare no-cct else
    # branch (remote 236-237).
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "hosts"), "w") as fh:
        fh.write("gonehost\n")
    r = iso.run(
        "hosts",
        "check",
        env={"CCT_SSH": iso.ssh_recorder(per_arg={"gonehost": (127, "")})},
        check=None,
    )
    assert "no-cct" in r.stdout and "gonehost" in r.stdout
    assert r.returncode != 0
