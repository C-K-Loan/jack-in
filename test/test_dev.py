"""DEV: the devices plugin — the hid-lockdown check, the grant verbs, the loader wiring.

Fakes only: no real device (the /dev/null char node stands in), no /dev/serial, no udev or
USBGuard state on this host — the lockdown check reads a fake usbguard runner or a fake
root-written status file, and the sysfs ground truth is a fixture tree. Real serials/IDs
never appear: synthetic ones only (usb-Test_A-if00, serial-a, 1234:5678).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import REPO

from cct import isolation, orgs, plugins, settings
from cct.config import Config
from cct.errors import CctError

PLUGIN_DIR = Path(REPO) / "plugins" / "devices"


def _load_lockdown():
    """The lockdown module standalone (it has no relative imports)."""
    spec = importlib.util.spec_from_file_location(
        "devices_lockdown_under_test", PLUGIN_DIR / "lockdown.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _restore_registries(monkeypatch):
    """The loader mutates process-wide registries; every test starts and ends clean."""
    from cct import cli as cli_mod
    from cct import commands, names

    monkeypatch.setattr(commands, "COMMANDS", commands.COMMANDS)
    monkeypatch.setattr(cli_mod, "_DISPATCH", dict(cli_mod._DISPATCH))
    monkeypatch.setattr(cli_mod, "_KNOWN_SUBCOMMANDS", cli_mod._KNOWN_SUBCOMMANDS)
    monkeypatch.setattr(cli_mod, "USAGE_TEXT", cli_mod.USAGE_TEXT)
    monkeypatch.setattr(names, "RESERVED", names.RESERVED)
    monkeypatch.setattr(names, "RESERVED_NAMES", names.RESERVED_NAMES)
    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", dict(plugins.DOCTOR_CHECKS))
    yield
    for attr in [a for a in dir(cli_mod) if a.startswith("plugin_cmd_")]:
        delattr(cli_mod, attr)
    for mod in [k for k in sys.modules if k.startswith("cct_plugin_")]:
        del sys.modules[mod]
    plugins._loaded.clear()
    plugins._warned.clear()
    plugins._refused.clear()


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env(
        {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_PLUGINS": "devices",
            **env,
        }
    )
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    return cfg


def _cell(tmp_path, monkeypatch, **env):
    """A fleet with its own provisioned cell under a sandbox CELLS_ROOT."""
    monkeypatch.setattr(isolation, "CELLS_ROOT", str(tmp_path / "cells"))
    (tmp_path / "cells" / "acme--f1").mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path, **env)
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on"})
    return cfg


def _dev(tmp_path, monkeypatch, grant_mod):
    """A by-id symlink to /dev/null, under the sandbox BY_ID_ROOT; returns its path."""
    byid = tmp_path / "byid"
    byid.mkdir(exist_ok=True)
    link = byid / "usb-Test_A-if00"
    link.symlink_to("/dev/null")
    monkeypatch.setattr(grant_mod, "BY_ID_ROOT", str(byid))
    return str(link)


def _load(cfg):
    assert plugins.load(cfg) == ["devices"]
    return sys.modules["cct_plugin_devices"]


def _human(monkeypatch, why=""):
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: why)


def _lock_ok(monkeypatch, lock_mod, ok=True, warns=()):
    seen = []

    def fake(paths):
        seen.append(list(paths))
        return (
            lock_mod.Result(ok, [], list(warns), "usbguard IPC")
            if ok
            else lock_mod.Result(
                False, ["the implicit target is 'allow'"], list(warns), "usbguard IPC"
            )
        )

    monkeypatch.setattr(lock_mod, "check", fake)
    return seen


def _audit_rows(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [json.loads(x) for x in fh.read().splitlines() if x]


# ── hid-lockdown: the rule parser and the operator semantics (decision a) ──────────────────


def test_dev_01_parse_rule_conditions_and_prefixes():
    m = _load_lockdown()
    r = m.parse_rule(
        '7: allow 1234:5678 serial "serial-a" name "kb" hash "h" '
        'via-port "1-2" with-interface equals { 02:*:* 0a:*:* }'
    )
    assert r.target == "allow" and r.vidpid == "1234:5678" and r.serial == "serial-a"
    assert r.port == "1-2" and r.operator == "equals" and r.ifaces == ("02:*:*", "0a:*:*")
    assert m.parse_rule("# comment") is None and m.parse_rule("") is None
    assert m.parse_rule("block with-interface all-of { 03:*:* }").target == "block"
    # an `if` runtime condition ends the static part; what came before still parses
    r = m.parse_rule('allow serial "s" if localtime(...)')
    assert r.serial == "s" and r.unparseable is False


@pytest.mark.parametrize(
    ("text", "unparseable"),
    [
        ("allow with-interface equals { 02:*:* }", False),
        ("allow with-interface equals-ordered { 02:*:* 0a:*:* }", False),
        # r1-S2: match-all is NOT a usbguard operator; unknown/unsafe either way
        ("allow with-interface match-all { 02:*:* }", True),
        ("allow with-interface all-of { 02:*:* }", False),  # unsafe, but parseable
        ("allow with-interface one-of { 02:*:* 03:*:* }", False),
        ("allow with-interface none-of { 02:*:* }", False),
        ("allow with-interface { 02:*:* }", False),  # bare set: `equals` as list-rules prints it
        ("allow with-interface 02:*:*", False),  # bare single: `equals` with one item
        ("allow with-interface equals", True),  # operator with no set
        ("allow with-interface equals { }", True),  # empty set
        ("allow with-interface equals { nope }", True),  # not a triple
        ("allow with-interface equals { 02:*:*", True),  # unterminated set
        ("allow frobnicate 02:*:*", True),  # unknown condition word
        ("allow serial", True),  # a keyword with no value
        ('allow serial "unterminated', True),  # broken quote
        ("frobnicate allow 02", True),  # not even a target word
    ],
)
def test_dev_02_parse_rule_shapes(text, unparseable):
    m = _load_lockdown()
    r = m.parse_rule(text)
    assert r.unparseable is unparseable


@pytest.mark.parametrize(
    ("iface", "is_door"),
    [
        ("equals { 02:02:01 0a:00:00 }", False),  # CDC-ACM + CDC-data: the safe serial shape
        ("equals-ordered { 02:02:00 0a:*:* }", False),
        ("equals { 09:00:00 }", False),  # a hub: usbguard authorizes what is behind it
        ("match-all { 02:02:01 0a:00:00 }", True),
        # decision a: these all let a composite CDC+HID re-enumeration match
        ("all-of { 02:02:01 0a:00:00 }", True),
        ("one-of { 02:02:01 }", True),
        ("none-of { 02:02:01 }", True),
        ("{ 02:02:01 0a:00:00 }", False),  # how list-rules prints `equals`
        ("02:02:01", False),  # and `equals` with one item
        ("09:00:00", False),
        ("03:01:01", True),
        ("{ 02:02:01 03:01:01 }", True),
        # `equals` looks each rule item up in the device's set: two items that can match the
        # same interface leave another one unseen. Position by position is fine.
        ("equals { 02:02:01 0a:00:00 02:02:01 0a:00:00 }", True),
        ("{ 02:02:00 02:02:00 }", True),
        ("equals { 02:02:01 0a:*:* 0a:00:00 }", True),
        ("equals { 02:02:01 0A:0B:00 0a:0b:00 }", True),
        ("equals { 02:02:01 0a:00:00 0a:00:01 }", False),
        ("equals-ordered { 02:02:01 0a:00:00 02:02:01 0a:00:00 }", False),
        ("equals { 02:02:01 03:00:00 }", True),  # HID in the set itself
        ("equals { 02:*:* 0a:*:* }", True),  # S2: also matches CDC-ECM/NCM network cards
        ("equals { 02:06:00 0a:00:00 }", True),  # CDC-ECM
        ("equals { 02:02:* 0a:00:00 }", True),  # the protocol wildcard includes RNDIS
        ("equals { 02:02:ff 0a:00:00 }", True),  # RNDIS
        ("equals { 08:06:50 }", True),  # a USB stick
        ("equals { e0:01:03 }", True),
        ("equals { ff:ff:ff }", True),
        ("equals { *:*:* }", True),
    ],
)
def test_dev_03_which_interface_conditions_are_a_door(iface, is_door):
    m = _load_lockdown()
    assert m.door(m.parse_rule("allow id 1234:5678 with-interface " + iface)) is is_door


@pytest.mark.parametrize(
    "text",
    [
        "allow",
        "allow id 1234:5678",  # no interface condition
        "allow with-interface equals { 02:02:01 0a:00:00 }",  # no vid:pid: any driver by id
        "allow id 1234:* with-interface equals { 02:02:01 0a:00:00 }",
        "allow id *:* with-interface 09:00:00",
    ],
)
def test_dev_03b_a_rule_without_an_exact_id_or_interfaces_is_a_door(text):
    m = _load_lockdown()
    assert m.door(m.parse_rule(text)) is True


def test_dev_03c_an_escaped_quote_never_forges_an_interface_condition(tmp_path):
    """S2 repro -> test: the device string holds a quote and the text of a safe condition.
    usbguard sees id + serial + name only, so the rule is an open door."""
    m = _load_lockdown()
    raw = (
        'allow id 1234:5678 serial "X\\" via-port 1-2 with-interface equals { 02:02:01 } if \\""'
        ' name "Test"'
    )
    r = m.parse_rule(raw)
    assert r.serial == 'X" via-port 1-2 with-interface equals { 02:02:01 } if "'
    assert (r.port, r.operator, r.ifaces, r.unparseable) == ("", "", (), False)
    res = m.check([], runner=_runner(rules=[raw]), sys_root=_sys(tmp_path, []))
    assert not res.ok and "not scoped to serial + physical port" in res.fails[0]


def test_dev_03d_escapes_decode_to_the_string_sysfs_shows():
    m = _load_lockdown()
    r = m.parse_rule('allow serial "a\\\\b\\x41\\xc3\\xa9" via-port "1-2"')
    assert r.serial == "a\\bA\u00e9" and r.port == "1-2" and not r.unparseable


@pytest.mark.parametrize(
    "text",
    [
        r'allow serial "a\q"',  # an escape usbguard does not write
        "allow serial a\\",  # a backslash outside a string
        'allow serial "a"via-port "1-2"',  # a quote that touches the next word
        'allow serial "a\nb"',  # a raw control character
        "allow serial a",  # a string value must be quoted
        'allow "if"',  # a quoted string is never a word of the syntax
        'allow serial "a" serial "b"',  # a repeated attribute: which one counts?
        "allow with-interface equals { 02:02:01 } with-interface equals { 03:00:00 }",
        "allow with-interface equals { 3:*:* }",  # classes are two digits or one star
        "allow with-interface equals { **:*:* }",
        "allow id 12:5678",
        "allow id",
        "allow id 1234:5678 1234:5678",
        'allow serial "x" with-interface equals { 02:02:01 } "unterminated',
        "match 1234:5678",  # not a target this check knows
    ],
)
def test_dev_03e_a_rule_that_cannot_be_read_fails_the_check(tmp_path, text):
    m = _load_lockdown()
    assert m.parse_rule(text).unparseable
    res = m.check([], runner=_runner(rules=[text]), sys_root=_sys(tmp_path, []))
    assert not res.ok or "\n" in text  # the IPC reader splits on newlines: two lines
    assert m._rule_failures([m.parse_rule(text)], [], [])


# ── hid-lockdown: the check, over a fake usbguard and a fixture /sys ──────────────────────


def _runner(implicit="block", rules=(), fail=False):
    def run(cmd):
        if fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="IPC denied")
        if cmd[1] == "get-parameter":
            return SimpleNamespace(returncode=0, stdout=implicit + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="\n".join(rules) + "\n", stderr="")

    return run


def _sys(tmp_path, devices):
    """A fixture /sys, real-shaped: devices = [(serial, kernel name, vid, pid, [classes])].

    The directory name IS the kernel name (`1-2`) — usbguard's via-port form and a valid
    udev KERNELS value; the `devpath` ATTRIBUTE a real kernel writes there is only the hub
    port NUMBER (`2`), so the fixture writes that (r2-1: a check reading `devpath` can
    never match a via-port rule on a real host).
    """
    base = tmp_path / "sys" / "bus" / "usb" / "devices"
    for serial, port, vid, pid, ifaces in devices:
        d = base / port
        d.mkdir(parents=True)
        (d / "idVendor").write_text(vid)
        (d / "idProduct").write_text(pid)
        (d / "serial").write_text(serial)
        # what a real kernel writes: the devpath ATTRIBUTE is the hub port path with the
        # bus number stripped ("1-3" -> "3", "1-2.3" -> "2.3") — never the kernel name
        (d / "devpath").write_text(port.split("-", 1)[-1])
        for i, cls in enumerate(ifaces):
            ifd = d / f"{port}:1.{i}"
            ifd.mkdir()
            (ifd / "bInterfaceClass").write_text(cls)
    return str(tmp_path / "sys")


def _tty(tmp_path, sys_root, node, port, *, char="null", below=""):
    """Map a /dev node name at its fixture USB device, like real /sys/class/tty does:
    <tty>/device is the INTERFACE dir (its parent is the USB device), or for a converter the
    `below` port dir under it. `/dev/<char>` stands in for the device node (tests cannot
    mknod), so the sysfs entry carries that node's name and major:minor."""
    usb = Path(sys_root) / "bus" / "usb" / "devices" / port
    st = os.stat(f"/dev/{char}")
    tdir = Path(sys_root) / "class" / "tty" / char
    tdir.mkdir(parents=True)
    (tdir / "dev").write_text(f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}\n")
    target = usb / f"{port}:1.0" / below
    target.mkdir(exist_ok=True)
    (tdir / "device").symlink_to(target)
    dev = tmp_path / "dev" / node
    dev.parent.mkdir(exist_ok=True)
    dev.symlink_to(f"/dev/{char}")
    return str(dev)


KB = 'allow 0123:0001 serial "serial-kb" via-port "1-3" with-interface equals { 03:00:01 }'
FLIP_CDC = (
    'allow 1234:5678 serial "serial-a" via-port "1-2" with-interface equals { 02:02:01 0a:00:00 }'
)


def test_dev_04_the_passing_layout(tmp_path):
    m = _load_lockdown()
    sys_root = _sys(
        tmp_path,
        [
            ("serial-kb", "1-3", "0123", "0001", ["03"]),
            ("serial-a", "1-2", "1234", "5678", ["02", "0a"]),
        ],
    )
    dev = _tty(tmp_path, sys_root, "ttyFAKE0", "1-2")
    res = m.check([dev], runner=_runner(rules=[KB, FLIP_CDC]), sys_root=sys_root)
    assert res.ok and res.source == "usbguard IPC" and res.fails == [] and res.warns == []


def test_dev_04b_the_port_pin_is_the_kernel_name_not_the_devpath_attribute(tmp_path):
    """r2-1 repro -> test: a real kernel writes devpath='3' for the device named '1-3';
    a correctly pinned via-port rule must match, and the devpath-attribute form must not
    (it is not usbguard syntax, so the daemon could never bind it either)."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("serial-kb", "1-3", "0123", "0001", ["03"])])
    assert (Path(sys_root) / "bus" / "usb" / "devices" / "1-3" / "devpath").read_text() == "3"
    pinned = 'allow 0123:0001 serial "serial-kb" via-port "1-3" with-interface equals { 03:00:01 }'
    res = m.check([], runner=_runner(rules=[pinned]), sys_root=sys_root)
    assert res.ok and res.fails == []
    attr = 'allow 0123:0001 serial "serial-kb" via-port "3" with-interface equals { 03:00:01 }'
    res = m.check([], runner=_runner(rules=[attr]), sys_root=sys_root)
    assert not res.ok and any("matches no currently present device" in f for f in res.fails)
    # and a half-probed /sys entry (empty idVendor or serial — real hosts have them
    # mid-enumeration) is not ground truth: present_devices skips it and device_of
    # says None, so no rule can ever be pinned to it. Root hubs (usb1…) carry a serial
    # too (r3-N2): they are skipped as well — only <bus>-<port> device names count.
    sys_root = _sys(
        tmp_path / "half",
        [
            ("serial-kb", "1-3", "0123", "0001", ["03"]),
            ("", "1-4", "0123", "0001", []),
            ("serial-c", "1-5", "", "0001", []),
            ("serial-rh", "usb1", "1bda", "0002", []),
        ],
    )
    assert [(d.serial, d.port) for d in m.present_devices(sys_root)] == [("serial-kb", "1-3")]
    half = _tty(tmp_path / "half", sys_root, "ttyFAKE1", "1-4")  # its serial file is empty
    assert m.device_of(half, sys_root) is None


def _trusted_fs(monkeypatch, owners):
    """Fake ownership for the status-file trust read: owners = {path: (uid, mode)}.

    The real open/fstat still run; only the uid/mode of the NAMED paths are overridden —
    the check reads them from the fstat of the fd it opened (r2-2), so the fake keys on
    the opened fd's path: exactly what a swapped or symlinked file cannot control. The
    file is opened RELATIVE to its dir fd (openat, r3-N1), so a dir_fd open is keyed by
    the dir it was opened against — the dir fd's own recorded path.
    """
    real_open, real_fstat = os.open, os.fstat
    opened = {}

    def fake_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        key = str(path)
        if kwargs.get("dir_fd") is not None:  # openat: resolve the key against the dir fd
            key = os.path.join(opened.get(kwargs["dir_fd"], ""), str(path))
        opened[fd] = key
        return fd

    def fake_fstat(fd):
        p = opened.get(fd)
        if p in owners:
            uid, mode = owners[p]
            return SimpleNamespace(st_uid=uid, st_mode=mode)
        return real_fstat(fd)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "fstat", fake_fstat)


def _trusted(monkeypatch, sf):
    """A root-owned, non-writable status file AND directory (the test user is not root)."""
    _trusted_fs(
        monkeypatch,
        {str(sf): (0, 0o100644), str(Path(sf).parent): (0, 0o100755)},
    )


def test_dev_05_implicit_deny_and_daemon_state(tmp_path, monkeypatch):
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [])
    res = m.check([], runner=_runner(implicit="allow", rules=[]), sys_root=sys_root)
    assert not res.ok and any("implicit target is 'allow'" in f for f in res.fails)
    # source B: the root-written status file, fresh, and its daemon state is checked
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted(monkeypatch, sf)
    res = m.check([], runner=_runner(fail=True), sys_root=sys_root, status_file=str(sf))
    assert res.ok and res.source == str(sf)
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "stopped",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    res = m.check([], runner=_runner(fail=True), sys_root=sys_root, status_file=str(sf))
    assert not res.ok and any("daemon is not active" in f for f in res.fails)


@pytest.mark.parametrize(
    ("file_uid", "file_mode", "dir_uid", "dir_mode", "which"),
    [
        (1000, 0o100644, 0, 0o100755, "status file"),  # not root-owned file
        (0, 0o100664, 0, 0o100755, "status file"),  # group-writable file
        (0, 0o100646, 0, 0o100755, "status file"),  # world-writable file
        (0, 0o100644, 1000, 0o100755, "its directory"),  # not root-owned dir
        (0, 0o100644, 0, 0o100777, "its directory"),  # world-writable dir
    ],
)
def test_dev_05b_an_untrusted_status_file_is_refused(
    tmp_path, monkeypatch, file_uid, file_mode, dir_uid, dir_mode, which
):
    """r1-2 + r2-2 repro -> test: root-owned file AND directory (checked through its own
    dir fd), no group/world write bits — else the status file is not a state source at
    all: refused, fail closed, never trusted, and never read through a second path
    resolution."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [])
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted_fs(
        monkeypatch,
        {
            str(sf): (file_uid, file_mode),
            str(tmp_path): (dir_uid, dir_mode),
        },
    )
    res = m.check([], runner=_runner(fail=True), sys_root=sys_root, status_file=str(sf))
    assert not res.ok and res.source == "unreadable" and len(res.fails) == 1
    assert f"{which} is not root-owned/non-writable" in res.fails[0]
    assert "ask infra for read-only IPC" in res.fails[0]


def test_dev_05d_a_symlinked_status_file_is_refused_outright(tmp_path, monkeypatch):
    """r2-2's symlink leg -> test: O_NOFOLLOW refuses a symlink at the trusted path even
    when its TARGET has a perfectly trusted shape — the trust check and the read are the
    same fd, so there is nothing to swap between them."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [])
    target = tmp_path / "target.json"
    target.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted(monkeypatch, target)  # even a root-shaped target saves nothing
    link = tmp_path / "status.json"
    link.symlink_to(target)
    res = m.check([], runner=_runner(fail=True), sys_root=sys_root, status_file=str(link))
    assert not res.ok and res.source == "unreadable" and len(res.fails) == 1
    assert "ask infra for read-only IPC" in res.fails[0]


def test_dev_05c_a_missing_usbguard_cli_falls_back_to_the_status_file(tmp_path, monkeypatch):
    """r1-3 repro -> test: no usbguard binary (or dead IPC) is a FALLBACK to the status
    file, never a traceback; with neither source it is the clear ask-infra refusal."""

    def no_cli(cmd):
        raise FileNotFoundError(cmd[0])

    m = _load_lockdown()
    sys_root = _sys(tmp_path, [])
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted(monkeypatch, sf)
    res = m.check([], runner=no_cli, sys_root=sys_root, status_file=str(sf))
    assert res.ok and res.source == str(sf)  # the fallback answered
    res = m.check([], runner=no_cli, sys_root=sys_root, status_file=str(tmp_path / "nope.json"))
    assert not res.ok and res.source == "unreadable" and len(res.fails) == 1


def test_dev_05e_an_unvouched_directory_falls_through_to_the_real_fstat(tmp_path, monkeypatch):
    """The trust seam's fall-through arm: a directory the fake does NOT vouch for is
    stat'd for REAL — the test user's own tmp dir is not root-owned, so even a
    perfectly root-shaped file in it is refused by the directory check."""
    m = _load_lockdown()
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted_fs(monkeypatch, {str(sf): (0, 0o100644)})  # the file only, never its dir
    res = m.check([], runner=_runner(fail=True), sys_root=_sys(tmp_path, []), status_file=str(sf))
    assert not res.ok and res.source == "unreadable" and len(res.fails) == 1
    assert "its directory is not root-owned/non-writable" in res.fails[0]
    assert "ask infra for read-only IPC" in res.fails[0]  # neither source: the exact ask


def test_dev_06_an_unreadable_state_is_a_fail_closed_refusal_naming_the_ask(tmp_path, monkeypatch):
    m = _load_lockdown()
    res = m.check(
        [],
        runner=_runner(fail=True),
        sys_root=_sys(tmp_path, []),
        status_file=str(tmp_path / "missing.json"),
    )
    assert not res.ok and res.source == "unreadable"
    assert len(res.fails) == 1 and "ask infra for read-only IPC" in res.fails[0]
    # a stale status file is as good as none
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": "2020-01-01T00:00:00",
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    _trusted(monkeypatch, sf)  # r1-2: trusted shape, so the STALENESS is what fails
    res = m.check(
        [],
        runner=_runner(fail=True),
        sys_root=_sys(tmp_path, []),
        status_file=str(sf),
        now=time.mktime(time.strptime("2020-01-02T00:00:00", "%Y-%m-%dT%H:%M:%S")),
    )
    assert not res.ok and "ask infra" in res.fails[0]
    # a FUTURE ts is fabricated, not fresh (r2-2): a negative age must not count as valid
    sf.write_text(
        json.dumps(
            {
                "ts": "2021-01-01T00:00:00",
                "daemon": "active",
                "implicit_target": "block",
                "rules": [],
            }
        )
    )
    res = m.check(
        [],
        runner=_runner(fail=True),
        sys_root=_sys(tmp_path, []),
        status_file=str(sf),
        now=time.mktime(time.strptime("2020-01-02T00:00:00", "%Y-%m-%dT%H:%M:%S")),
    )
    assert not res.ok and "dated in the future" in res.fails[0]
    assert "IPC did not answer either" in res.fails[0]  # r2-N2: the stale leg says why


@pytest.mark.parametrize(
    ("rules", "needle"),
    [
        # clause 3: a HID-capable rule must be serial+port pinned to a PRESENT device
        (["allow with-interface equals { 03:00:01 }"], "not scoped to serial + physical port"),
        (
            [
                'allow 0123:0001 serial "serial-kb" via-port "9-9"'
                " with-interface equals { 03:00:01 }"
            ],
            "no currently present device",
        ),
        # clause 4, decision a: the granted device itself must have NO HID door, not even a
        # pinned one -- and the loose operators count as HID doors even with CDC classes
        (
            [
                'allow 1234:5678 serial "serial-a" via-port "1-2" with-interface one-of { 02:*:* }',
            ],
            "network interface of granted device",
        ),
        (
            [
                'allow 1234:5678 serial "serial-a" via-port "1-2"'
                " with-interface all-of { 02:02:01 0a:00:00 }"
            ],
            "network interface of granted device",
        ),
        (
            [
                'allow 1234:5678 serial "serial-a" via-port "1-2"'
                " with-interface equals { 02:*:* 03:*:* }"
            ],
            "network interface of granted device",
        ),
        # S2: the wildcard CDC class lets the granted device come back as a network card
        (
            [
                'allow 1234:5678 serial "serial-a" via-port "1-2"'
                " with-interface equals { 02:*:* 0a:*:* }"
            ],
            "network interface of granted device",
        ),
        (["allow with-interface equals { 08:06:50 }"], "not scoped to serial + physical port"),
        (["allow with-interface equals { 02:*:* } frobnicate"], "cannot parse"),
    ],
)
def test_dev_07_every_escape_shape_fails(tmp_path, rules, needle):
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("serial-a", "1-2", "1234", "5678", ["02", "0a"])])
    dev = _tty(tmp_path, sys_root, "ttyFAKE0", "1-2")
    res = m.check([dev], runner=_runner(rules=rules), sys_root=sys_root)
    assert not res.ok and any(needle in f for f in res.fails), res.fails


def test_dev_08_warns_for_the_absent_device_and_the_missing_cdc_rule(tmp_path):
    m = _load_lockdown()
    sys_root = _sys(
        tmp_path,
        [
            ("serial-kb", "1-3", "0123", "0001", ["03"]),
            ("serial-a", "1-2", "1234", "5678", ["02", "0a"]),
        ],
    )
    dev = _tty(tmp_path, sys_root, "ttyFAKE0", "1-2")
    # no CDC rule at all: the grant is SAFE (implicit deny holds) but the cell gets nothing
    res = m.check([dev], runner=_runner(rules=[KB]), sys_root=sys_root)
    assert res.ok and any("no safe CDC allow rule" in w for w in res.warns)
    # an unplugged granted device is a warning, not a failure
    res = m.check([str(tmp_path / "gone")], runner=_runner(rules=[]), sys_root=sys_root)
    assert res.ok and any("not present right now" in w for w in res.warns)


def test_dev_09_doctor_prints_the_verdict_and_reads_every_grant(tmp_path, monkeypatch):
    pkg = _load(_cfg(tmp_path))
    m = sys.modules["cct_plugin_devices.lockdown"]
    out_lines = []

    def fake_check(paths):
        assert paths == []  # no grants in the settings store: the whole-host view
        return m.Result(True, [], [], "usbguard IPC")

    monkeypatch.setattr(m, "check", fake_check)
    cfg = _cfg(tmp_path)
    out = io.StringIO()
    assert m.doctor(cfg, out) == 0
    out_lines = out.getvalue()
    assert "PASS" in out_lines and "state source: usbguard IPC" in out_lines
    settings.set_value(
        cfg,
        "fleet",
        "f1",
        "devices",
        {"paths": ["/dev/serial/by-id/usb-A-if00"], "transmit": "full"},
    )
    out = io.StringIO()
    monkeypatch.setattr(
        m, "check", lambda p: m.Result(False, ["the implicit target is 'allow'"], [], "f")
    )
    assert m.doctor(cfg, out) == 1
    assert "FAIL: the implicit target is 'allow'" in out.getvalue()
    # a PASSING check with warns prints them too (the usability tier is visible)
    out = io.StringIO()
    monkeypatch.setattr(
        m, "check", lambda p: m.Result(True, [], ["no safe CDC allow rule for /x"], "f")
    )
    assert m.doctor(cfg, out) == 0
    got = out.getvalue()
    assert "WARN: no safe CDC allow rule for /x" in got and "PASS" in got


# ── the grant verbs: human gate, audit, marker step, transmit toggle ─────────────────────


def test_dev_10_the_loader_registers_the_verb_and_the_doctor_check(tmp_path):
    from cct import commands

    cfg = _cfg(tmp_path)
    assert "devices" not in commands.all_names()
    _load(cfg)
    assert "devices" in commands.all_names()  # a plugin verb never spawns a session
    assert "hid-lockdown" in plugins.DOCTOR_CHECKS
    # and the disabled stub answers with the hint
    hint = plugins.disabled_verb_hint(_cfg(tmp_path, CCT_PLUGINS=""), "devices")
    assert "needs plugin 'devices'" in hint


def test_dev_11_a_human_grant_writes_the_row_prints_the_marker_step_and_audits(
    tmp_path, monkeypatch, capsys
):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod, lock_mod = pkg.grant, sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _human(monkeypatch)
    calls = _lock_ok(monkeypatch, lock_mod)
    rc = grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    assert rc == 0
    assert calls == [[dev]]  # the precondition ran with the granted paths
    out = capsys.readouterr().out
    assert f"acme/f1 granted {dev}" in out
    assert "transmit=filtered" in out  # decision e: FILTERED is the default
    assert "sudo tee" in out and "transmit=filtered" in out  # the root-owned marker step
    row = settings.stored(cfg, "fleet", "f1", "devices")
    assert row["paths"] == [dev] and row["transmit"] == "filtered" and "checked" not in row
    assert "ADVISORY only" in out  # r1-5: the grant itself says the filter is not a boundary
    assert [r["verb"] for r in _audit_rows(cfg)] == ["devices grant"]
    assert _audit_rows(cfg)[0]["by"] == "unverified" and _audit_rows(cfg)[0]["verdict"] == "ok"


def test_dev_12_an_agent_may_only_tighten(tmp_path, monkeypatch, capsys):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod, lock_mod = pkg.grant, sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _lock_ok(monkeypatch, lock_mod)
    _human(monkeypatch, "this process runs under an agent session")
    with pytest.raises(CctError, match="grants the cell USB device access"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    capsys.readouterr()
    # a refused attempt is still audited
    assert [r["verdict"] for r in _audit_rows(cfg)] == ["refused"]
    assert [r["by"] for r in _audit_rows(cfg)] == ["agent"]
    # transmit=full is a loosening too: the human may, an agent may not
    _human(monkeypatch)
    grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    _human(monkeypatch, "agent session")
    with pytest.raises(CctError, match="unfilters transmit-capable RPCs"):
        grant_mod.command(
            cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}", "transmit=full"]
        )
    # r1-4 repro -> test: an IDENTICAL re-grant is a loosening in time — the human's only
    with pytest.raises(CctError, match="grants the cell USB device access"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    rows = _audit_rows(cfg)
    assert rows[-1]["by"] == "agent" and rows[-1]["verdict"] == "refused"
    # clear is tightening: an agent may run it, audited
    rc = grant_mod.command(cfg, ["clear", "acme", "--fleet", "f1"])
    assert rc == 0
    assert settings.stored(cfg, "fleet", "f1", "devices") == {}
    rows = _audit_rows(cfg)
    assert rows[-1]["verb"] == "devices clear" and rows[-1]["by"] == "agent"
    # clearing again is a no-op
    capsys.readouterr()
    rc = grant_mod.command(cfg, ["clear", "acme", "--fleet", "f1"])
    assert rc == 0 and "nothing to clear" in capsys.readouterr().out


def test_dev_13_the_lockdown_precondition_refuses_the_grant(tmp_path, monkeypatch, capsys):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod, lock_mod = pkg.grant, sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _human(monkeypatch)
    _lock_ok(monkeypatch, lock_mod, ok=False, warns=["no safe CDC allow rule for it"])
    with pytest.raises(CctError, match="hid-lockdown check failed"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    assert "WARN: no safe CDC allow rule" in capsys.readouterr().out
    assert settings.stored(cfg, "fleet", "f1", "devices") in (None, {})


def test_dev_14_grant_validation_and_cell_preconditions(tmp_path, monkeypatch, capsys):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    gone = os.path.join(os.path.dirname(dev), "usb-GONE-if00")
    lock_mod = sys.modules["cct_plugin_devices.lockdown"]
    _lock_ok(monkeypatch, lock_mod)
    _human(monkeypatch)
    bad = [
        (["grant", "acme", "--fleet", "f1"], "devices=<by-id path"),
        (["grant", "acme", "--fleet", "f1", "devices=/dev/ttyACM0"], "/dev/serial/by-id/"),
        (["grant", "acme", "--fleet", "f1", f"devices={gone}"], "not plugged in"),
        (
            ["grant", "acme", "--fleet", "f1", f"devices={dev}", "transmit=sometimes"],
            "transmit= must be one of",
        ),
        (["grant", "acme", "--fleet", "f1", f"devices={dev}", "frobnicate=1"], "is not devices="),
        (["grant", "nosuch", "--fleet", "f1", f"devices={dev}"], "no such org"),
        (["grant", "acme", f"devices={dev}"], "needs --fleet"),
        (["grant", "acme", "--fleet", "f1", "devices=a,b"], "/dev/serial/by-id/"),
        (["frobnicate", "acme"], "unknown subcommand"),
        (["clear", "acme", "--fleet", "f1", "devices=x"], "exactly one org"),
    ]
    for args, needle in bad:
        with pytest.raises(CctError, match=needle):
            grant_mod.command(cfg, args)
        capsys.readouterr()
    # a fleet without its own cell, or one not provisioned, gets no devices
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "off"})
    with pytest.raises(CctError, match="has no cell of its own"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "on"})
    (tmp_path / "cells" / "acme--f1").rmdir()
    with pytest.raises(CctError, match="not provisioned at its cell root"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])


def test_dev_15_reattach_is_human_only_and_prints_the_recreate_step(tmp_path, monkeypatch, capsys):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    lock_mod = sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _lock_ok(monkeypatch, lock_mod)
    _human(monkeypatch)
    grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    before = settings.stored(cfg, "fleet", "f1", "devices")
    capsys.readouterr()
    # an agent is refused even though reattach loosens nothing: it recreates the cell
    _human(monkeypatch, "agent session")
    with pytest.raises(CctError, match="refused"):
        grant_mod.command(cfg, ["reattach", "acme", "--fleet", "f1"])
    rows = _audit_rows(cfg)
    assert rows[-1]["verb"] == "devices reattach" and rows[-1]["verdict"] == "refused"
    # the human re-verifies and refreshes the lockdown stamp
    _human(monkeypatch)
    rc = grant_mod.command(cfg, ["reattach", "acme", "--fleet", "f1"])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"{dev} -> /dev/null now" in out
    assert "podman rm -f cct-org-acme--f1" in out
    assert settings.stored(cfg, "fleet", "f1", "devices") == before  # r1-1: no stamp to refresh
    assert _audit_rows(cfg)[-1]["verdict"] == "ok"
    assert _audit_rows(cfg)[-1]["by"] == "unverified"  # no strict proof on this host
    # nothing granted: nothing to reattach
    grant_mod.command(cfg, ["clear", "acme", "--fleet", "f1"])
    capsys.readouterr()
    with pytest.raises(CctError, match="has no devices grant"):
        grant_mod.command(cfg, ["reattach", "acme", "--fleet", "f1"])


def test_dev_16_ls_shows_grants_and_marker_state(tmp_path, monkeypatch, capsys):
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    lock_mod = sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _lock_ok(monkeypatch, lock_mod)
    _human(monkeypatch)
    capsys.readouterr()
    rc = grant_mod.command(cfg, ["ls"])
    assert rc == 0 and "no devices grants" in capsys.readouterr().out
    grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"])
    capsys.readouterr()
    rc = grant_mod.command(cfg, ["ls"])
    out = capsys.readouterr().out
    assert rc == 0 and f"acme/f1  {dev}" in out
    assert "transmit=filtered" in out and "[no marker (run the grant's step)]" in out
    assert "checked" not in out
    (tmp_path / "cells" / "acme--f1" / "devices").write_text(f"{dev}\ntransmit=filtered\n")
    capsys.readouterr()
    grant_mod.command(cfg, ["ls"])
    assert "[marker matches]" in capsys.readouterr().out
    (tmp_path / "cells" / "acme--f1" / "devices").write_text(f"{dev}\ntransmit=full\n")
    capsys.readouterr()
    grant_mod.command(cfg, ["ls"])
    assert "[marker DIFFERS from the grant]" in capsys.readouterr().out
    # json output carries the same facts
    capsys.readouterr()
    rc = grant_mod.command(cfg, ["ls", "--json"])
    rows = json.loads(capsys.readouterr().out)["grants"]
    assert rows[0]["fleet"] == "f1" and rows[0]["marker"].startswith("marker DIFFERS")
    # an org filter and an unknown org
    capsys.readouterr()
    rc = grant_mod.command(cfg, ["ls", "acme"])
    assert rc == 0 and "acme/f1" in capsys.readouterr().out
    with pytest.raises(CctError, match="no such org"):
        grant_mod.command(cfg, ["ls", "nosuch"])


def test_dev_17_the_verb_dispatches_end_to_end(iso):
    r = iso.run("devices", "ls", env={"CCT_PLUGINS": "devices"}, check=0)
    assert "no devices grants" in r.stdout
    # a disabled plugin answers the stub, never a spawn
    r = iso.run("devices", env={"CCT_PLUGINS": ""}, check=1)
    assert "needs plugin 'devices'" in r.stderr


def test_dev_18_the_spawn_rechecks_hid_lockdown_live(tmp_path, monkeypatch):
    """r1-1 repro -> test: hid-lockdown runs at EVERY spawn of a granted cell, no cached pass."""
    from cct import containerrunner as cr
    from cct import settings

    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    lock_mod = sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    settings.set_value(cfg, "fleet", "f1", "devices", {"paths": [dev], "transmit": "filtered"})
    (tmp_path / "cells" / "acme--f1" / "devices").write_text(f"{dev}\ntransmit=filtered\n")
    # USBGuard went bad AFTER the grant: the very next launch refuses
    monkeypatch.setattr(
        lock_mod,
        "check",
        lambda p: lock_mod.Result(False, ["the implicit target is 'allow'"], [], "f"),
    )
    with pytest.raises(CctError, match="hid-lockdown FAILED at spawn"):
        cr._devices_spec(cfg, "acme", "f1")
    # host fine again: the same call resolves the node
    monkeypatch.setattr(lock_mod, "check", lambda p: lock_mod.Result(True, [], [], "usbguard IPC"))
    assert cr._devices_spec(cfg, "acme", "f1") == (["/dev/null"], "filtered")


def test_dev_18b_a_grant_without_the_plugin_refuses_every_launch(tmp_path, monkeypatch):
    """r1-1's other half: no plugin -> no check -> no launch (fail closed, never silent)."""
    from cct import containerrunner as cr
    from cct import settings

    cfg = _cell(tmp_path, monkeypatch, CCT_PLUGINS="")
    settings.set_value(
        cfg,
        "fleet",
        "f1",
        "devices",
        {"paths": ["/dev/serial/by-id/usb-A-if00"], "transmit": "filtered"},
    )
    (tmp_path / "cells" / "acme--f1" / "devices").write_text(
        "/dev/serial/by-id/usb-A-if00\ntransmit=filtered\n"
    )
    with pytest.raises(CctError, match="devices plugin is not loaded"):
        cr._devices_spec(cfg, "acme", "f1")


def test_dev_18d_an_enabled_but_absent_plugin_refuses_every_launch(tmp_path, monkeypatch, capsys):
    """An absent plugin is only a warning to the loader: the device bind must refuse itself."""
    from cct import containerrunner as cr
    from cct import settings
    from cct.errors import EXIT_BLOCKED

    monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "no-repo-plugins")
    cfg = _cell(tmp_path, monkeypatch)
    # a lockdown module left in sys.modules must not stand in for a loaded plugin
    monkeypatch.setitem(sys.modules, "cct_plugin_devices.lockdown", _load_lockdown())
    settings.set_value(
        cfg, "fleet", "f1", "devices", {"paths": ["/dev/null"], "transmit": "filtered"}
    )
    (tmp_path / "cells" / "acme--f1" / "devices").write_text("/dev/null\ntransmit=filtered\n")
    with pytest.raises(CctError, match="devices plugin is not loaded") as e:
        cr._devices_spec(cfg, "acme", "f1")
    assert e.value.exit_code == EXIT_BLOCKED
    assert "'devices' (CCT_PLUGINS) was not found" in capsys.readouterr().err


def test_dev_18e_doctor_hid_lockdown_never_passes_without_the_plugin(tmp_path, monkeypatch, capsys):
    import io

    from cct import initcmd

    monkeypatch.setattr(plugins, "_REPO_PLUGINS", tmp_path / "no-repo-plugins")
    monkeypatch.setattr(plugins, "DOCTOR_CHECKS", {})
    cfg = _cfg(tmp_path)
    assert plugins.load(cfg) == []
    out = io.StringIO()
    with pytest.raises(CctError, match="usage: cct doctor"):
        initcmd.doctor(cfg, ["hid-lockdown"], out)
    assert "PASS" not in out.getvalue()


def test_dev_18c_a_plugin_without_its_lockdown_module_or_with_warns(tmp_path, monkeypatch, capsys):
    """Both spawn-recheck arms of containerrunner._lockdown: a plugin that loaded but
    left no lockdown module in sys.modules (a broken install) refuses with EXIT_BLOCKED
    — never a silent skip — and a passing check's warns are surfaced on stderr."""
    from cct import containerrunner as cr
    from cct import settings
    from cct.errors import EXIT_BLOCKED

    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    lock_mod = sys.modules["cct_plugin_devices.lockdown"]
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    settings.set_value(cfg, "fleet", "f1", "devices", {"paths": [dev], "transmit": "filtered"})
    (tmp_path / "cells" / "acme--f1" / "devices").write_text(f"{dev}\ntransmit=filtered\n")
    # the module vanished from sys.modules after the load (the loader is idempotent and
    # will not re-import): the spawn refuses, fail closed
    del sys.modules["cct_plugin_devices.lockdown"]
    with pytest.raises(CctError, match="lockdown module is missing") as e:
        cr._devices_spec(cfg, "acme", "f1")
    assert e.value.exit_code == EXIT_BLOCKED
    # back in place: a PASSING check whose warns reach the operator's stderr, then the
    # launch proceeds
    sys.modules["cct_plugin_devices.lockdown"] = lock_mod
    monkeypatch.setattr(
        lock_mod,
        "check",
        lambda p: lock_mod.Result(True, [], ["no safe CDC allow rule for /x"], "usbguard IPC"),
    )
    assert cr._devices_spec(cfg, "acme", "f1") == (["/dev/null"], "filtered")
    assert "cct: devices WARN: no safe CDC allow rule for /x" in capsys.readouterr().err


def test_dev_19_the_helper_cli_reads_the_marker_fail_closed(tmp_path, monkeypatch, capsys):
    """r2-3 -> test: the cct-enter leg (`cct-devices-lockdown --marker <file>`) parses the
    root-owned marker itself (the cell user has no settings store) and refuses on any bad
    marker shape, unreadable marker or failed check; only a live pass is a 0."""
    m = _load_lockdown()
    marker = tmp_path / "devices"
    marker.write_text("# the devices marker\n/dev/serial/by-id/usb-A-if00\ntransmit=filtered\n")
    monkeypatch.setattr(m, "check", lambda p: m.Result(True, [], [], "usbguard IPC"))
    assert m._main(["cct-devices-lockdown", "--marker", str(marker)]) == 0
    # warns do not fail the check (they are the usability tier), but they are reported
    monkeypatch.setattr(
        m, "check", lambda p: m.Result(True, [], ["no safe CDC allow rule for /x"], "f")
    )
    capsys.readouterr()
    assert m._main(["cct-devices-lockdown", "--marker", str(marker)]) == 0
    assert "WARN: no safe CDC allow rule for /x" in capsys.readouterr().err
    monkeypatch.setattr(
        m, "check", lambda p: m.Result(False, ["the implicit target is 'allow'"], [], "f")
    )
    capsys.readouterr()
    assert m._main(["cct-devices-lockdown", "--marker", str(marker)]) == 65
    assert "FAIL: the implicit target is 'allow'" in capsys.readouterr().err
    for bad in ("not-a-path\n", "/dev/ok /dev/../evil\n", "/dev/a b\n"):
        marker.write_text(bad)
        assert m._main(["cct-devices-lockdown", "--marker", str(marker)]) == 65, bad
    assert m._main(["cct-devices-lockdown", "--marker", str(tmp_path / "nope")]) == 65
    assert m._main(["cct-devices-lockdown", "--marker"]) == 2  # a usage error, not a pass
    assert m._main(["cct-devices-lockdown", "--wrong", str(marker)]) == 2


def test_dev_20_the_default_runner_resolves_usbguard_through_a_fixed_path(tmp_path, monkeypatch):
    """r3-S1 -> test: the installed helper runs in whatever environment sudo left, and on
    a host without sudoers secure_path the CALLER controls PATH — a fake usbguard there
    would make the gate fail open. The lookup uses SECURE_PATH, never the caller's."""
    m = _load_lockdown()
    evil = tmp_path / "evil-bin"
    evil.mkdir()
    fake = evil / "usbguard"
    fake.write_text("#!/bin/sh\nexit 0\n")  # a fake that would answer "fine"
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(evil))  # the attacker-controlled PATH
    p = m._run(["/bin/sh", "-c", 'printf %s "$PATH"'])
    assert p.stdout == m.SECURE_PATH  # the child env is the fixed path, not the caller's
    with pytest.raises(FileNotFoundError):  # the fake usbguard is NEVER resolved
        m._run(["usbguard", "get-parameter", "ImplicitTarget"])


def test_dev_21_a_present_non_serial_path_is_a_fail_never_a_warn(tmp_path):
    """r3-S3 + r4-S2 repro -> test: a marker or row path that EXISTS but is not a serial
    device — a hidraw node, a raw disk, or a whole DIRECTORY like /dev that would bind
    the tree — must FAIL the check: the old \"not present\" warn made clause 4 vacuous for
    exactly the riskiest entries, and cct-enter would have bound raw HID (or all of /dev)
    into the cell."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [])
    for p in ("/dev/null", "/dev", "/dev/serial"):  # a char node, dirs
        res = m.check([p], runner=_runner(rules=[]), sys_root=sys_root)
        assert not res.ok, p
        assert any("exists but is not a serial device" in f for f in res.fails), p
    # a path that is simply absent (a replug) keeps the honest warn
    res = m.check([str(tmp_path / "gone")], runner=_runner(rules=[]), sys_root=sys_root)
    assert res.ok and any("not present right now" in w for w in res.warns)


def test_dev_22_the_reader_arms_between_parse_and_clauses(tmp_path):
    """Arms of the rule and /sys readers the matrices reach only via repro: a
    `with-interface` with no value (an unparseable ALLOW rule fails closed), a block
    rule (harmless — only allow rules are doors), a /sys entry that cannot be read
    (never ground truth), and a vanished device dir (no interface classes)."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("serial-a", "1-2", "1234", "5678", ["02", "0a"])])
    # a devices-dir entry that is a FILE: kernel-name-shaped, unreadable as a dir
    (Path(sys_root) / "bus" / "usb" / "devices" / "1-9").write_text("junk")
    assert [(d.serial, d.port) for d in m.present_devices(sys_root)] == [("serial-a", "1-2")]
    assert m._classes_of(str(tmp_path / "gone")) == ()  # a vanished dir: no classes
    res = m.check([], runner=_runner(rules=["allow 1234:5678 with-interface"]), sys_root=sys_root)
    assert not res.ok and any("cannot parse" in f for f in res.fails)
    # a block rule never fails the check: only allow rules can be doors
    res = m.check([], runner=_runner(rules=["block 1234:5678"]), sys_root=sys_root)
    assert res.ok and res.fails == []


def test_dev_23_the_grant_cli_fails_closed_on_every_bad_shape(tmp_path, monkeypatch):
    """Every refusal arm of the grant CLI the happy-path tests never take: a --fleet
    without a value, a duplicate path, a by-id path to a non-device, an empty argv, a
    grant with no org, an unknown org for clear, the ls filters skipping other orgs'
    and other fleets' rows, and the loosening reason for a filtered (paths-only) grant."""
    cfg = _cell(tmp_path, monkeypatch)
    pkg = _load(cfg)
    grant_mod = pkg.grant
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    with pytest.raises(CctError, match="--fleet needs a value"):
        grant_mod.command(cfg, ["ls", "--fleet"])
    with pytest.raises(CctError, match="listed twice"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev},{dev}"])
    plain = Path(dev).parent / "usb-FILE-if00"
    plain.write_text("junk")  # a by-id path whose target is a plain file, not a device
    with pytest.raises(CctError, match="not a device node"):
        grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={plain}"])
    with pytest.raises(CctError, match="cct devices grant <org>"):
        grant_mod.command(cfg, [])
    with pytest.raises(CctError, match="exactly one org"):
        grant_mod.command(cfg, ["grant", "--fleet", "f1", f"devices={dev}"])
    with pytest.raises(CctError, match="no such org"):
        grant_mod.command(cfg, ["clear", "nosuchorg"])
    # the ls filters: f9 belongs to no org (skipped by the org filter); a fleet nobody
    # granted skips every row
    settings.set_value(cfg, "fleet", "f1", "devices", {"paths": [dev], "transmit": "filtered"})
    settings.set_value(cfg, "fleet", "f9", "devices", {"paths": [dev], "transmit": "filtered"})
    assert grant_mod.command(cfg, ["ls", "acme"]) == 0
    assert grant_mod.command(cfg, ["ls", "--fleet", "f7"]) == 0
    # a filtered grant loosens by the paths alone (no transmit reason); a transmit-only
    # change names the transmit reason alone
    assert grant_mod._loosens({"paths": [dev], "transmit": "filtered"}) == [
        "grants the cell USB device access to " + dev
    ]
    assert grant_mod._loosens({"transmit": "full"}) == [
        "unfilters transmit-capable RPCs (transmit=full)"
    ]


# ── the plugins sweep of 2026-12-24: S2, S3, B7-B10 ──────────────────────────────────────


def test_dev_24_a_usb_serial_converter_can_be_granted(tmp_path):
    """B9: a ttyUSB's sysfs device link points at a port dir BELOW the interface, and its
    interface is vendor-specific. An exact vid:pid + serial + port rule is safe for it."""
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("serial-c", "1-4", "1234", "abcd", ["ff"])])
    dev = _tty(tmp_path, sys_root, "ttyUSB0", "1-4", below="ttyUSB0")
    assert m.device_of(dev, sys_root) == ("serial-c", "1-4", "1234:abcd", ("ff",))
    pin = 'serial "serial-c" via-port "1-4" with-interface equals'
    good = f"allow id 1234:ABCD {pin} {{ ff:ff:ff }}"
    res = m.check([dev], runner=_runner(rules=[good]), sys_root=sys_root)
    assert res.ok and res.warns == []
    for bad in (
        f"allow id 1234:abcd {pin} {{ ff:ff:ff ff:ff:ff }}",  # one could hide a keyboard
        'allow id 1234:abcd via-port "1-4" with-interface ff:ff:ff',  # not pinned to serial
        f"allow {pin} {{ ff:ff:ff }}",  # no vid:pid: any vendor driver could bind
        f"allow id 1234:* {pin} {{ ff:ff:ff }}",
        f"allow id 1234:abcd {pin} {{ ff:*:* }}",
        f"allow id 1234:abcd {pin} {{ ff:ff:ff 03:00:00 }}",
    ):
        res = m.check([dev], runner=_runner(rules=[bad]), sys_root=sys_root)
        assert not res.ok and "network interface of granted device" in res.fails[0], bad


def test_dev_25_a_path_that_only_shares_the_name_of_a_tty_is_not_that_device(tmp_path):
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("serial-a", "1-2", "1234", "5678", ["02", "0a"])])
    dev = _tty(tmp_path, sys_root, "ttyFAKE0", "1-2")
    assert m.device_of(dev, sys_root).serial == "serial-a"
    plain = tmp_path / "null"  # the same basename, but a plain file
    plain.write_text("")
    assert m.device_of(str(plain), sys_root) is None
    tty = Path(sys_root) / "class" / "tty" / "null"
    (tty / "dev").write_text("250:7")  # the name matches, the device number does not
    assert m.device_of(dev, sys_root) is None
    # a serial port with no USB device above it (an on-board UART)
    st = os.stat("/dev/null")
    (tty / "dev").write_text(f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}")
    (tty / "device").unlink()
    (tty / "device").symlink_to(tmp_path)
    assert m.device_of(dev, sys_root) is None


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"implicit_target": None}, "no 'implicit_target'"),
        ({"daemon": None}, "no 'daemon'"),
        ({"rules": None}, "no 'rules'"),
        ({"rules": "allow"}, "not a list of rule strings"),
        ({"rules": [7]}, "not a list of rule strings"),
    ],
)
def test_dev_26_a_status_file_without_the_right_keys_is_the_exact_ask(
    tmp_path, monkeypatch, change, needle
):
    """B10: these were a KeyError/AttributeError traceback."""
    m = _load_lockdown()
    data = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "daemon": "active",
        "implicit_target": "block",
        "rules": [],
        **change,
    }
    sf = tmp_path / "status.json"
    sf.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
    _trusted(monkeypatch, sf)
    res = m.check([], runner=_runner(fail=True), sys_root=_sys(tmp_path, []), status_file=str(sf))
    assert not res.ok and needle in res.fails[0]
    assert "ask infra for read-only IPC" in res.fails[0] and "IPC did not answer" in res.fails[0]


def test_dev_27_a_status_file_rule_cannot_hide_behind_a_newline(tmp_path, monkeypatch):
    m = _load_lockdown()
    sf = tmp_path / "status.json"
    sf.write_text(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "daemon": "active",
                "implicit_target": "block",
                "rules": ["block 1234:5678\nallow"],
            }
        )
    )
    _trusted(monkeypatch, sf)
    res = m.check([], runner=_runner(fail=True), sys_root=_sys(tmp_path, []), status_file=str(sf))
    assert not res.ok and "not scoped to serial + physical port: allow" in res.fails[0]


def test_dev_28_the_marker_line_carries_no_stored_string(tmp_path, monkeypatch, capsys):
    """S3 repro -> test: any same-uid agent can write the settings store, and the human pastes
    the printed line into a root shell."""
    cfg = _cell(tmp_path, monkeypatch)
    grant_mod = _load(cfg).grant
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _lock_ok(monkeypatch, sys.modules["cct_plugin_devices.lockdown"])
    _human(monkeypatch)
    evil = "filtered' | sudo tee /etc/sudoers.d/x; echo '"
    settings.set_value(cfg, "fleet", "f1", "devices", {"paths": [dev], "transmit": evil})
    assert grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"]) == 0
    out = capsys.readouterr().out
    assert "sudoers" not in out
    assert settings.stored(cfg, "fleet", "f1", "devices")["transmit"] == "filtered"
    # a valid stored value is still kept
    settings.set_value(cfg, "fleet", "f1", "devices", {"paths": [dev], "transmit": "full"})
    assert grant_mod.command(cfg, ["grant", "acme", "--fleet", "f1", f"devices={dev}"]) == 0
    assert "transmit=full" in capsys.readouterr().out
    # and the line itself is quoted, whatever a row holds: the shell writes it back verbatim
    line = grant_mod._marker_step(cfg, "acme", "f1", {"paths": [dev], "transmit": evil})
    printed = subprocess.run(
        ["sh", "-c", line.rpartition(" | sudo tee ")[0]],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert printed == f"{dev}\ntransmit={evil}\n"


def test_dev_29_clear_works_when_the_cell_is_off_or_gone(tmp_path, monkeypatch, capsys):
    """B7: a tightening is never blocked by the state of the cell."""
    cfg = _cell(tmp_path, monkeypatch)
    grant_mod = _load(cfg).grant
    _human(monkeypatch, "agent session")
    row = {"paths": ["/dev/serial/by-id/usb-Test_A-if00"], "transmit": "filtered"}
    (tmp_path / "cells" / "acme--f1").rmdir()
    settings.set_value(cfg, "fleet", "f1", "devices", row)
    assert grant_mod.command(cfg, ["clear", "acme", "--fleet", "f1"]) == 0
    settings.set_value(cfg, "fleet", "f1", "isolation", {"state": "off"})
    settings.set_value(cfg, "fleet", "f1", "devices", row)
    assert grant_mod.command(cfg, ["clear", "acme", "--fleet", "f1"]) == 0
    assert settings.stored(cfg, "fleet", "f1", "devices") == {}
    assert [r["verdict"] for r in _audit_rows(cfg)] == ["ok", "ok"]
    with pytest.raises(CctError, match="--fleet is required"):
        grant_mod.command(cfg, ["clear", "acme"])
    # but never another org's fleet: the audit row would name the wrong cell
    orgs.add_org_file(cfg, "other")
    with pytest.raises(CctError, match="belongs to acme, not other"):
        grant_mod.command(cfg, ["clear", "other", "--fleet", "f1"])


def test_dev_30_an_attempt_refused_before_the_gate_is_audited(tmp_path, monkeypatch):
    """B8: an unplugged device or a failing hid-lockdown left no audit row."""
    cfg = _cell(tmp_path, monkeypatch)
    grant_mod = _load(cfg).grant
    dev = _dev(tmp_path, monkeypatch, grant_mod)
    _lock_ok(monkeypatch, sys.modules["cct_plugin_devices.lockdown"], ok=False)
    _human(monkeypatch, "agent session")
    base = ["grant", "acme", "--fleet", "f1"]
    for args, why in (
        ([*base, f"devices={dev}-gone"], "not plugged in"),
        ([*base, f"devices={dev}"], "hid-lockdown check failed"),
        ([*base], "is required"),
        (["reattach", "acme", "--fleet", "f1"], "has no devices grant"),
    ):
        with pytest.raises(CctError, match=why):
            grant_mod.command(cfg, args)
        row = _audit_rows(cfg)[-1]
        assert why in row["why"] and (row["by"], row["verdict"]) == ("agent", "refused")
        assert row["verb"] == f"devices {args[0]}" and row["scope"] == "acme/f1"
    assert _audit_rows(cfg)[1]["to"] == [f"devices={dev}"] and len(_audit_rows(cfg)) == 4


# ── review round 1 of #1447 ──────────────────────────────────────────────────────────────

# `usbguard list-rules` lines, shaped as Rule::toString prints them (made-up ids): `equals` is
# left out, and so are the braces around a single value.
LISTED = (
    '4: allow id 1234:5678 serial "serial-a" name "Test \\"A\\"" hash "aGFzaA=" parent-hash "cGFy="'
    ' via-port "1-2" with-interface {} with-connect-type "hotplug"'
)
LISTED_HUB = (
    '1: allow id 0123:0002 serial "0000:00:14.0" name "Host Controller" hash "aGFzaB="'
    ' parent-hash "cGFz=" via-port "usb1" with-interface 09:00:00 with-connect-type ""'
)


def _granted(tmp_path):
    sys_root = _sys(tmp_path, [("serial-a", "1-2", "1234", "5678", ["02", "0a"])])
    return sys_root, _tty(tmp_path, sys_root, "ttyFAKE0", "1-2")


@pytest.mark.parametrize(
    "ifaces",
    [
        "{ 02:02:01 0a:00:00 }",
        "equals-ordered { 02:02:01 0a:00:00 }",
        "equals-ordered { 02:02:01 0a:00:00 02:02:01 0a:00:00 }",  # a two-port device
    ],
)
def test_dev_31_the_rule_as_list_rules_prints_it_passes(tmp_path, ifaces):
    m = _load_lockdown()
    sys_root, dev = _granted(tmp_path)
    rules = [LISTED_HUB, LISTED.format(ifaces)]
    res = m.check([dev], runner=_runner(rules=rules), sys_root=sys_root)
    assert res.ok and res.fails == [] and res.warns == []


@pytest.mark.parametrize(
    "rule",
    [
        # `equals` with a repeated item also matches { 02:02:01 0a:00:00 03:01:01 08:06:50 }
        LISTED.format("{ 02:02:01 0a:00:00 02:02:01 0a:00:00 }"),
        LISTED.format("{ 02:02:01 0a:*:* 0a:00:00 }"),
        LISTED.format("{ 02:02:01 03:01:01 }"),
        LISTED.format("03:01:01"),
        LISTED.format("one-of { 02:02:01 0a:00:00 }"),
        # no exact vid:pid: the device can come back with the id of any driver
        'allow serial "serial-a" via-port "1-2" with-interface { 02:02:01 0a:00:00 }',
        'allow id 1234:* serial "serial-a" via-port "1-2" with-interface { 02:02:01 0a:00:00 }',
        'allow id 0123:4567 via-port "1-2" with-interface { 02:02:01 0a:00:00 }',
        'allow id 1234:5678 serial "other" via-port "1-2" with-interface { 02:02:01 0a:00:00 }',
        "allow with-interface { 02:02:01 0a:00:00 }",
        "allow with-interface 09:00:00",
    ],
)
def test_dev_32_a_granted_device_gets_no_other_way_in(tmp_path, rule):
    m = _load_lockdown()
    sys_root, dev = _granted(tmp_path)
    res = m.check([dev], runner=_runner(rules=[rule]), sys_root=sys_root)
    assert not res.ok and len(res.fails) == 1 and rule.split("allow", 1)[1] in res.fails[0]


def test_dev_33_a_device_string_that_is_not_utf8_is_no_traceback(tmp_path):
    m = _load_lockdown()
    sys_root = _sys(tmp_path, [("x", "1-5", "0123", "0001", ["03"])])
    serial = Path(sys_root) / "bus" / "usb" / "devices" / "1-5" / "serial"
    serial.write_bytes(b"\xffbad\n")
    rule = 'allow id 0123:0001 serial "\\xffbad" via-port "1-5" with-interface 03:01:01'
    assert m.check([], runner=_runner(rules=[rule]), sys_root=sys_root).ok
