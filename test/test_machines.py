"""MACH: friendly host names come from ~/.cct/machines (none built in); host keys never change."""

import io
import os
import types

from test_remotels import _cfg, _remote_mapping

from cct import db, fleet, initcmd, machines, remote
from cct.config import Config
from cct.lsfilter import LsFilter


def _write_machines(cfg, text="box-a=host-a\nbox-b=host-b\n"):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(f"{cfg.cct_dir}/machines", "w") as fh:
        fh.write(text)


def test_mach_01_override_and_unknown_pass_through(iso):
    cfg = iso.cfg
    assert machines.DEFAULTS == {}  # nothing built in: a fresh HOME names no host
    assert machines.friendly(cfg, "box-a") == "box-a"  # no file yet: shown as is
    _write_machines(cfg, "# comment\nbox-c = laptop  # trailing\nbroken line\n=x\nBOX-A=main\n")
    assert machines.friendly(cfg, "box-c") == "laptop" and machines.friendly(cfg, "box-a") == "main"
    assert machines.friendly(cfg, "mac") == "mac"  # unregistered: shown as is, never guessed
    assert machines.friendly(cfg, "") == ""


def test_mach_02_machine_line_names_this_host(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    assert machines.machine_line(cfg) == "machine: box-a"  # no registry line: the raw key
    _write_machines(cfg)
    assert machines.machine_line(cfg) == "machine: host-a"


def test_mach_03_ls_shows_friendly_names_but_keeps_the_host_key(iso):
    cfg = _cfg(iso, CCT_HOST="box-a")
    _write_machines(cfg)
    db.init(cfg)
    _remote_mapping(cfg, "far-dev", "c1", "box-b", cwd="/srv/a", fleet="infra")
    world = types.SimpleNamespace(
        tmux=types.SimpleNamespace(
            list_session_names=list,
            run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""),
        ),
        cwd=lambda: "/",
    )
    plain, tbl = io.StringIO(), io.StringIO()
    fleet.ls(cfg, world, table=False, out=plain)
    assert "host=host-b" in plain.getvalue() and "box-b" not in plain.getvalue()
    fleet.ls(cfg, world, table=True, out=tbl)
    assert "machine: host-a" in tbl.getvalue() and "@host-b" in tbl.getvalue()
    assert "box-a" not in tbl.getvalue()
    js = io.StringIO()
    fleet.ls(cfg, world, as_json=True, flt=LsFilter(cfg, host="host-b"), out=js)
    assert '"host": "box-b"' in js.getvalue() and '"machine": "host-b"' in js.getvalue()


def _machines_row(cfg):
    return [c for c in initcmd.checks(cfg) if c[0] == "machines"]


def test_mach_04_doctor_warns_for_a_referenced_host_without_an_entry(iso):
    cfg = _cfg(iso, CCT_HOST="box-a")
    db.init(cfg)
    assert _machines_row(cfg) == []  # one machine, nothing referenced: quiet
    assert machines.unregistered(cfg) == []
    _remote_mapping(cfg, "far-dev", "c1", "box-b", cwd="/srv/a", fleet="infra")
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write("# registry\nbox-c\n\n")
    assert machines.referenced_hosts(cfg) == ["box-b", "box-c"]
    (row,) = _machines_row(cfg)
    label, ok, detail, required = row
    assert (ok, required) == (False, False)  # a note, never a failure
    assert "box-a, box-b, box-c" in detail and "machines" in detail
    _write_machines(cfg, "box-a=host-a\nBOX-B=host-b\n")
    assert machines.unregistered(cfg) == ["box-c"]
    _write_machines(cfg, "box-a=host-a\nbox-b=host-b\nbox-c=host-c\n")
    assert _machines_row(cfg) == [] and machines.unregistered(cfg) == []


def test_mach_05_fresh_home_ships_no_host_or_domain(iso):
    """A fresh HOME carries no host or domain of its own: every key shows raw."""
    for key in ("host-a-os", "host-b", "host-b2"):
        assert machines.friendly(iso.cfg, key) == key
    assert machines.referenced_hosts(iso.cfg) == [] and machines.unregistered(iso.cfg) == []
    assert not os.path.exists(f"{iso.cfg.cct_dir}/machines")
