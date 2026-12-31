"""LSF: `cct ls --role/--active/--host/--org/--fleet`, combinable and free of per-row I/O.

The roster is built from the mapping scan, the tmux session list and the LOCAL DB replica, so
a filter is a predicate over rows already in hand. What is pinned here: each filter selects the
right rows, they AND together, the dormant classifier / adoptable scan / ssh never run for rows a
filter already excluded, and the CLI refuses a filter that has nothing to narrow.
"""

import io
import json
import os
import types

import pytest
from test_cwm import _orgs
from test_remotels import _cfg, _remote_mapping, _status

from cct import adopt, cli, db, fleet, remote
from cct.errors import CctError
from cct.lsfilter import LsFilter


class _Tmux:
    def __init__(self, live):
        self.live = list(live)

    def list_session_names(self):
        return self.live


def _world(live=()):
    return types.SimpleNamespace(tmux=_Tmux(live), cwd=lambda: "/")


def _seed(iso):
    cfg = _orgs(
        iso,
        [
            {"org": "CCT", "folder": "cct", "fleets": ["cct-fleet"]},
            {"org": "ORG-H", "folder": "org-h", "fleets": ["org-h-fleet"]},
        ],
    )
    rows = {}
    for key, fl, cwd in (
        ("a", "cct-fleet", "cct"),
        ("b", "cct-fleet", "cct"),
        ("c", "org-h-fleet", "org-h"),
        ("d", "stray", "org-h"),  # fleet owned by no org; its CWD is under the org-h folder
    ):
        n = iso.name("x-" + key)
        uuid, _ = iso.seed_transcript(os.path.join(iso.agent_root, cwd))
        iso.write_mapping(n, uuid=uuid, fleet=fl, cwd=os.path.join(iso.agent_root, cwd))
        rows[key] = n
    return cfg, rows


def _ls(cfg, live=(), **flt):
    out = io.StringIO()
    fleet.ls(cfg, _world(live), table=False, flt=LsFilter(cfg, **flt), out=out)
    return out.getvalue()


def _has(text, rows, *keys):
    return {k for k, n in rows.items() if n in text} == set(keys)


def test_lsf_01_fleet_org_role_filter_live_and_dormant_rows(iso):
    cfg, rows = _seed(iso)
    live = [rows["a"], rows["c"]]
    assert _has(_ls(cfg, live), rows, "a", "b", "c", "d")  # no filter: everything
    assert _has(_ls(cfg, live, fleet="cct-fleet"), rows, "a", "b")
    assert _has(_ls(cfg, live, org="cct"), rows, "a", "b")
    assert _has(_ls(cfg, live, org="ORG-H"), rows, "c", "d")  # d: fleet unowned, cwd in the folder
    assert _has(_ls(cfg, live, role="c"), rows, "c")  # role = name suffix
    assert _has(_ls(cfg, live, org="nope"), rows)  # an unknown org matches nothing


def test_lsf_02_filters_combine_and_active_means_live_only(iso, monkeypatch):
    cfg, rows = _seed(iso)
    live = [rows["a"], rows["c"]]
    assert _has(_ls(cfg, live, org="cct", active=True), rows, "a")
    assert _has(_ls(cfg, live, fleet="cct-fleet", role="b"), rows, "b")
    assert _has(_ls(cfg, live, fleet="cct-fleet", role="c"), rows)  # AND, not OR
    # --active has no dormant bucket to build, so the classifier (a transcript stat per row)
    # is never asked
    monkeypatch.setattr(fleet, "classify_dormant", lambda *a, **k: pytest.fail("classified"))
    assert _has(_ls(cfg, live, active=True), rows, "a", "c")


def test_lsf_03_role_field_beats_the_name_suffix(iso):
    cfg, rows = _seed(iso)
    old = iso.read_mapping(rows["b"])
    iso.write_mapping(
        rows["b"], fleet="cct-fleet", role="reviewer", uuid=old["uuid"], cwd=old["cwd"]
    )
    assert _has(_ls(cfg, [], role="reviewer"), rows, "b")


def test_lsf_04_a_filtered_ls_does_no_adoptable_scan_and_no_ssh(iso, monkeypatch):
    cfg, rows = _seed(iso)
    monkeypatch.setattr(adopt, "unmanaged_all", lambda *a, **k: pytest.fail("adoptable scan"))
    monkeypatch.setattr(remote, "run", lambda *a, **k: pytest.fail("ssh"))
    text = _ls(cfg, [rows["a"]], fleet="cct-fleet")
    assert "# adoptable (0)" in text
    out = io.StringIO()
    fleet.ls(cfg, _world([rows["a"]]), as_json=True, flt=LsFilter(cfg, fleet="cct-fleet"), out=out)
    doc = json.loads(out.getvalue())
    assert doc["schema"] == 1 and doc["adoptable"] == [] and doc["remote"] == []
    assert [r["name"] for r in doc["live"]] == [rows["a"]]
    assert {r["name"] for r in doc["dormant"]} == {rows["b"]}


def test_lsf_05_the_unfiltered_json_envelope_is_unchanged(iso):
    cfg, rows = _seed(iso)
    out = io.StringIO()
    fleet.ls(cfg, _world([rows["a"]]), as_json=True, out=out)
    assert "remote" not in json.loads(out.getvalue())  # additive key only while filtering


def test_lsf_06_host_filters_local_and_remote_rows_from_the_replica(iso):
    cfg = _cfg(iso)
    db.init(cfg)
    _remote_mapping(cfg, "host-b-dev", "c1", "host-b", cwd="/srv/a", fleet="infra")
    _remote_mapping(cfg, "gpu-host-dev", "c2", "gpu-host", cwd="/srv/b", fleet="other")
    _remote_mapping(cfg, "host-b-idle", "c3", "host-b", cwd="/srv/c", fleet="infra")
    _status(cfg, "host-b-dev", "host-b", state="working", at="2099-01-01T00:00:00Z")
    _status(cfg, "host-b-idle", "host-b", state="done", at="2099-01-01T00:00:00Z")
    here = iso.name("here")
    iso.write_mapping(here, fleet="infra", cwd=iso.agent_root, uuid="")

    def names(**f):
        text = _ls(cfg, [here], **f)
        return {n for n in ("host-b-dev", "gpu-host-dev", "host-b-idle", here) if n in text}

    assert names(host="host-b") == {"host-b-dev", "host-b-idle"}  # another host: no local rows
    assert names(host="gpu-host") == {"gpu-host-dev"}
    assert names(host="me") == {here}  # this host: no remote rows
    # (in this DB-mode config the file-only local mapping is not in the scan, so it has no fleet)
    assert names(fleet="infra") == {"host-b-dev", "host-b-idle"}
    assert names(host="host-b", active=True) == {"host-b-dev"}  # 'done' is not active
    assert names(host="host-b", fleet="other") == set()


def test_lsf_07_cli_refuses_a_valueless_filter_and_a_filter_with_nothing_to_narrow(iso):
    cfg = iso.cfg
    for argv, msg in (
        (["ls", "--fleet"], "--fleet needs a value"),
        (["ls", "--role", "r", "--org"], "--org needs a value"),
        (["ls", "--names", "--fleet", "f"], "do not combine"),
        (["ls", "--all", "--role", "r"], "do not combine"),
        (["ls", "--archived", "--active"], "do not combine"),
        (["ls", "--nope"], "unknown flag"),
    ):
        with pytest.raises(CctError) as e:
            cli.cmd_ls(cfg, argv)
        assert msg in str(e.value), (argv, str(e.value))


def test_lsf_08_cli_end_to_end_filters_through_the_binary(iso):
    cfg, rows = _seed(iso)
    r = iso.run("ls", "--fleet", "cct-fleet", "--role", "b", "--plain", check=0)
    assert r.returncode == 0 and rows["b"] in r.stdout and rows["a"] not in r.stdout
    assert "# adoptable (0)" in r.stdout
    j = json.loads(iso.run("ls", "--json", "--org", "org-h", check=0).stdout)
    assert {r["name"] for r in j["dormant"]} >= {rows["c"], rows["d"]}
    assert rows["a"] not in json.dumps(j)


def _hosts(iso, text):
    with open(os.path.join(iso.cfg.cct_dir, "hosts"), "w") as fh:
        fh.write(text)


def test_lsf_10_host_without_a_replica_asks_that_host(iso):
    """No central database: `ls --host` printed an empty list, rc 0, for a host with agents."""
    _hosts(iso, "box label=box-name\n")
    live = "# live (1)\n  ● far-dev                      dummy  fleet=web\n"
    env = {"CCT_SSH": iso.ssh_recorder(stdout=live)}
    r = iso.run("ls", "--host", "box", "--fleet", "web", "--no-subfleets", env=env, check=0)
    assert r.stdout == live
    (argv,) = iso.ssh_argv_lines()
    assert argv[-2:] == ["box", "cct ls --fleet web --no-subfleets"]
    iso.run("ls", "--json", "--host", "box-name", env=env, check=0)  # its label is its alias
    assert iso.ssh_argv_lines()[-1][-2:] == ["box", "cct ls --json"]


def test_lsf_11_a_host_that_cannot_answer_is_an_error_not_an_empty_list(iso):
    _hosts(iso, "box\n")
    down = iso.run("ls", "--host", "box", env={"CCT_SSH": iso.ssh_recorder(255)}, check=3)
    assert "cannot reach host 'box'" in down.stderr and "# live" not in down.stdout
    before = len(iso.ssh_argv_lines())
    typo = iso.run("ls", "--host", "bxo", env={"CCT_SSH": iso.ssh_recorder()}, check=1)
    assert "'bxo' is not a listed host" in typo.stderr
    assert len(iso.ssh_argv_lines()) == before  # refused before any ssh


def test_lsf_12_the_replica_still_answers_without_ssh_when_it_knows_the_host(iso, monkeypatch):
    cfg = _cfg(iso)
    db.init(cfg)
    _remote_mapping(cfg, "host-b-dev", "c1", "host-b", cwd="/srv/a", fleet="infra")
    assert not LsFilter(cfg, host="host-b").unanswered()
    assert LsFilter(cfg, host="gpu-host").unanswered()
    assert not LsFilter(cfg, host="me").unanswered()
    assert not LsFilter(cfg, fleet="infra").unanswered()
    hops = []
    monkeypatch.setattr(remote, "simple", lambda _c, host, argv: hops.append((host, argv)) or 0)
    seen = []
    monkeypatch.setattr(cli, "_ls_roster", lambda _c, _a, flt, *_r: seen.append(flt.host) or 0)
    assert cli.cmd_ls(cfg, ["ls", "--host", "host-b"]) == 0
    assert (hops, seen) == ([], ["host-b"])
    # no row does not empty the filter either: a fleet the known host lacks stays a local answer
    assert cli.cmd_ls(cfg, ["ls", "--host", "host-b", "--fleet", "other"]) == 0
    assert hops == []
    assert cli.cmd_ls(cfg, ["ls", "--host", "gpu-host"]) == 0
    assert hops == [("gpu-host", ["ls"])]


def test_lsf_13_another_name_of_this_machine_is_listed_here(iso, monkeypatch):
    cfg = _cfg(iso, CCT_HOST_ALIASES="My-Alias")
    monkeypatch.setattr(remote, "simple", lambda *_a: pytest.fail("ssh to itself"))
    seen = []
    monkeypatch.setattr(cli, "_ls_roster", lambda _c, _a, flt, *_r: seen.append(flt) or 0)
    assert cli.cmd_ls(cfg, ["ls", "--host", "My-Alias"]) == 0
    assert seen[0].local_wanted and not seen[0].remote_wanted


@pytest.mark.parametrize(
    ("flags", "sent"), [([], ["--table"]), (["--plain"], ["--plain"]), (["--json"], ["--json"])]
)
def test_lsf_14_a_terminal_gets_the_table_unless_a_format_was_asked(iso, monkeypatch, flags, sent):
    hops = []
    monkeypatch.setattr(remote, "simple", lambda _c, host, argv: hops.append((host, argv)) or 0)
    monkeypatch.setattr(cli.sys, "stdout", types.SimpleNamespace(isatty=lambda: True))
    assert cli.cmd_ls(iso.cfg, ["ls", "--host", "box", *flags]) == 0
    assert hops == [("box", ["ls", *sent])]


def test_lsf_09_a_bare_filter_object_is_inert(iso):
    f = LsFilter(iso.cfg)
    assert not f.any and f.local_wanted and f.remote_wanted
