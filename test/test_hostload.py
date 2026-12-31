"""`--host auto`: a NEW agent goes to the awake host with the most headroom (fake host table)."""

from __future__ import annotations

import io
import subprocess
import threading

import pytest

from cct import cli, hostload, remote, remotels
from cct.config import Config
from cct.errors import CctError
from cct.hostload import HostStat
from cct.resolve import Resolution

GOOD = (
    "L\n0.50 0.40 0.30 1/200 999\nN\n8\n"
    "M\nMemTotal:       16777216 kB\nMemFree: 1 kB\nMemAvailable:   8388608 kB\n"
)


def _write_hosts(cfg, *names):
    import os

    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write("# fleet hosts\n" + "\n".join(names) + "\n")


def _s(host, load=1.0, ncpu=8, free=8192, total=16384, up=True, agents=0, note=""):
    return HostStat(host, up, load, ncpu, free, total, agents, note)


def test_parse_probe_reads_load_cpus_and_memory():
    assert hostload.parse_probe(GOOD) == (0.5, 8, 8192, 16384)


def test_parse_probe_survives_missing_and_garbage_parts():
    assert hostload.parse_probe("") == (None, None, None, None)
    assert hostload.parse_probe(None) == (None, None, None, None)  # type: ignore[arg-type]
    junk = "L\nbad\nN\nx\nM\nMemTotal:\nMemAvailable: many kB\nBuffers: 5 kB\n"
    assert hostload.parse_probe(junk) == (None, None, None, None)
    twice = "L\n1.0 x\n2.0 y\nN\n4\n6\n"  # only the first line of a section counts
    assert hostload.parse_probe(twice) == (1.0, 4, None, None)


def test_local_stat_reads_a_proc_tree(tmp_path):
    (tmp_path / "loadavg").write_text("2.00 1.00 1.00 1/9 5\n")
    (tmp_path / "meminfo").write_text("MemTotal: 4194304 kB\nMemAvailable: 1048576 kB\n")
    got = hostload.local_stat("me", str(tmp_path), ncpu=4)
    assert got == HostStat("me", True, 2.0, 4, 1024, 4096)
    assert hostload.local_stat("me", str(tmp_path)).ncpu  # os.cpu_count() when not given


def test_local_stat_without_proc_has_no_numbers(tmp_path):
    got = hostload.local_stat("me", str(tmp_path / "nope"), ncpu=2)
    assert got == HostStat("me", True, None, 2, None, None)


def test_probe_remote_answers(iso, monkeypatch):
    asked = []

    def run(cfg, host, args, **kw):
        asked.append((host, args, kw))
        return subprocess.CompletedProcess([], 0, GOOD, "")

    monkeypatch.setattr(remote, "run", run)
    assert hostload.probe_remote(iso.cfg, "box-a") == HostStat("box-a", True, 0.5, 8, 8192, 16384)
    assert asked == [("box-a", [], {"script": hostload.PROBE_SCRIPT})]


@pytest.mark.parametrize(
    ("rc", "out", "note"),
    [(255, "", "asleep or unreachable"), (1, "", "probe failed (rc 1)")],
)
def test_probe_remote_failures(iso, monkeypatch, rc, out, note):
    monkeypatch.setattr(remote, "run", lambda *a, **k: subprocess.CompletedProcess([], rc, out, ""))
    got = hostload.probe_remote(iso.cfg, "box-a")
    assert got.note == note and got.up is (rc != 255)


def test_probe_remote_deadline_is_no_answer(iso, monkeypatch):
    def run(*a, **k):
        raise CctError("stalled")

    monkeypatch.setattr(remote, "run", run)
    got = hostload.probe_remote(iso.cfg, "box-a")
    assert not got.up and "no answer in time (stalled)" in got.note


def test_probe_remote_empty_stdout_is_unknown(iso, monkeypatch):
    monkeypatch.setattr(remote, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, None, ""))
    assert hostload.headroom(hostload.probe_remote(iso.cfg, "mac")) is None


def test_headroom_is_the_smaller_free_share():
    assert hostload.headroom(_s("a", load=2.0, ncpu=8, free=8192, total=16384)) == 0.5
    assert hostload.headroom(_s("a", load=0.0, ncpu=8, free=4096, total=16384)) == 0.25
    assert hostload.headroom(_s("a", load=20.0, ncpu=8)) == 0.0  # overloaded: clamped
    assert hostload.headroom(_s("a", load=None, free=8192, total=16384)) == 0.5  # memory only
    assert hostload.headroom(_s("a", load=1.0, ncpu=4, free=None)) == 0.75  # cpu only
    assert hostload.headroom(_s("a", load=1.0, ncpu=None, free=None)) is None
    assert hostload.headroom(_s("a", load=None, free=9, total=None)) is None
    assert hostload.headroom(_s("a", load=None, free=99999, total=1024)) == 1.0


def test_candidates_are_the_hosts_file_minus_this_host(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    assert hostload.candidates(cfg) == []  # no hosts file
    _write_hosts(cfg, "box-a", "box-b", "box-c")
    assert hostload.candidates(cfg) == ["box-b", "box-c"]


def test_plan_picks_most_headroom_and_explains_every_host():
    stats = [
        _s("box-a", load=6.0, agents=4),
        _s("box-b", load=1.0, agents=2),
        _s("box-c", up=False, note="asleep or unreachable", load=None, ncpu=None, free=None),
        _s("box-d", load=0.1, free=512),
        _s("box-e", up=True, load=None, ncpu=None, free=None, total=None),
        _s("box-f", note="probe failed (rc 1)"),
    ]
    best, lines = hostload.plan(stats)
    assert best.host == "box-b"
    text = "\n".join(lines)
    assert "box-b" in text and "<- chosen" in text and text.count("<- chosen") == 1
    assert "asleep or unreachable (skipped; never woken)" in text
    assert "under 1024 MB free (skipped)" in text
    assert "no load data (skipped)" in text
    assert "probe failed (rc 1) (skipped)" in text
    assert "load 1.0/8 cpu, 8.0 GB free, 2 agents" in text


def test_plan_ties_go_to_fewer_agents_then_name():
    best, _ = hostload.plan([_s("box-b", agents=2), _s("box-a", agents=2), _s("box-c", agents=1)])
    assert best.host == "box-c"
    best, _ = hostload.plan([_s("box-b"), _s("box-a")])
    assert best.host == "box-a"


def test_plan_without_a_candidate_chooses_nothing():
    best, lines = hostload.plan([_s("box-a", up=False, note="asleep or unreachable")])
    assert best is None and "<- chosen" not in lines[0]


def test_detail_wording():
    assert (
        hostload._detail(_s("a", load=0.5, ncpu=None, free=None, agents=1)) == "load 0.5, 1 agent"
    )
    assert hostload._detail(_s("a", load=None, free=2048)) == "2.0 GB free, 0 agents"


def _fake_probes(table):
    return lambda cfg, host: table[host]


def test_pick_returns_a_remote_alias_and_says_why(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    _write_hosts(cfg, "box-b", "box-c")
    out = io.StringIO()
    table = {
        "box-b": _s("box-b", load=0.2),
        "box-c": _s("box-c", up=False, note="asleep or unreachable", load=None),
    }
    got = hostload.pick(
        cfg,
        out=out,
        probe=_fake_probes(table),
        local=lambda h: _s(h, load=7.0),
        agents={"box-a": 5},
    )
    text = out.getvalue()
    assert got == "box-b"
    assert "3 hosts checked" in text and "picks box-b: the most headroom" in text
    assert "box-c" in text and "never woken" in text
    assert "5 agents" in text  # the local row carries its agent count


def test_pick_returns_here_when_this_host_wins(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    _write_hosts(cfg, "box-b")
    got = hostload.pick(
        cfg,
        out=io.StringIO(),
        probe=_fake_probes({"box-b": _s("box-b", load=7.0)}),
        local=lambda h: _s(h, load=0.1),
        agents={},
    )
    assert got == hostload.HERE


def test_pick_with_nobody_eligible_fails_loudly_and_names_the_fix(iso, capsys):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    with pytest.raises(CctError, match="--host <alias>"):
        hostload.pick(cfg, probe=_fake_probes({}), local=lambda h: _s(h, free=10), agents={})
    err = capsys.readouterr().err  # default out is stderr; singular wording for one host
    assert "1 host checked" in err and "under 1024 MB free" in err


def test_agent_counts_come_from_the_replicated_mappings(iso, monkeypatch):
    rows = [{"host": "box-a"}, {"host": "box-b"}, {"host": "box-a"}]
    monkeypatch.setattr(
        remotels, "remote_agents", lambda cfg, **k: rows if k == {"all_hosts": True} else []
    )
    assert hostload._agent_counts(iso.cfg) == {"box-a": 2, "box-b": 1}
    monkeypatch.setattr(remotels, "remote_agents", lambda cfg, **k: [])
    assert hostload._agent_counts(iso.cfg) == {}


# ── the spawn flag ──────────────────────────────────────────────────────────
@pytest.fixture
def spawn(iso, monkeypatch):
    seen = {"remote": [], "local": [], "pick": []}
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name="newbie", mode="fresh", notes=[])
    )
    monkeypatch.setattr(cli, "_spawn_on_peer", lambda *a: None)
    monkeypatch.setattr(cli, "_route_mapped_peer", lambda *a: None)

    def spawn_hop(cfg, host, args, env):
        assert env == remote.ROUTED_ENV  # the hop is marked routed (#1409)
        seen["remote"].append((host, args))
        return 0

    monkeypatch.setattr(remote, "spawn_hop", spawn_hop)
    monkeypatch.setattr(
        cli.lifecycle, "create_session", lambda cfg, w, res, sa: seen["local"].append(res.name)
    )
    monkeypatch.setattr(cli.World, "mapping", lambda self, name: None)
    return iso.cfg, seen


def test_host_auto_sends_a_new_agent_to_the_picked_host(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(hostload, "pick", lambda c: seen["pick"].append(1) or "box-b")
    assert cli.cmd_spawn(cfg, ["newbie", "--new", "--host", "auto", "-d"]) == 0
    assert seen["remote"] == [("box-b", ["newbie", "--new", "-d"])]  # the flag is not forwarded
    assert seen["pick"] == [1] and seen["local"] == []


def test_host_auto_can_pick_this_host(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(hostload, "pick", lambda c: hostload.HERE)
    assert cli.cmd_spawn(cfg, ["newbie", "--new", "--host", "auto"]) == 0
    assert seen["remote"] == [] and seen["local"] == ["newbie"]


def test_host_auto_without_new_is_refused_before_any_probe(spawn, monkeypatch):
    cfg, seen = spawn
    monkeypatch.setattr(hostload, "pick", lambda c: seen["pick"].append(1) or "box-b")
    with pytest.raises(CctError, match="add --new"):
        cli.cmd_spawn(cfg, ["newbie", "--host", "auto"])
    assert seen["pick"] == [] and seen["remote"] == []


@pytest.mark.parametrize("registry", [(), ("box-b",)])
def test_auto_is_never_an_alias_outside_the_new_agent_spawn(iso, registry):
    if registry:
        _write_hosts(iso.cfg, *registry)
    with pytest.raises(CctError, match="only places a NEW agent"):
        remote.spawn_target(iso.cfg, "auto")


def test_host_auto_resolves_to_a_registered_host_that_the_spawn_rules_accept(spawn, iso):
    cfg, seen = spawn
    _write_hosts(cfg, "box-b")
    picked = hostload.pick(
        cfg,
        out=io.StringIO(),
        probe=_fake_probes({"box-b": _s("box-b", load=0.1)}),
        local=lambda h: _s(h, load=7.0),
        agents={},
    )
    assert remote.spawn_target(cfg, picked) == "box-b" and seen["remote"] == []


def test_pick_probes_side_by_side_under_one_deadline(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    _write_hosts(cfg, "box-b", "box-c", "box-d")
    release = threading.Event()
    started = []

    def probe(c, host):
        started.append(host)
        if host == "box-c":
            release.wait(10)  # a host that never answers in time
        if host == "box-d":
            raise RuntimeError("probe blew up")
        return _s(host, load=0.1)

    out = io.StringIO()
    try:
        got = hostload.pick(
            cfg, out=out, probe=probe, local=lambda h: _s(h, load=7.0), agents={}, deadline=1.0
        )
    finally:
        release.set()
    text = out.getvalue()
    assert got == "box-b" and sorted(started) == ["box-b", "box-c", "box-d"]
    assert text.count("no answer in 1 s (asleep or unreachable) (skipped; never woken)") == 2


def test_pick_with_no_remote_hosts_probes_nothing(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a"))
    got = hostload.pick(cfg, out=io.StringIO(), local=_s, agents={})
    assert got == hostload.HERE


def test_pick_never_probes_or_picks_an_excluded_host(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a", CCT_HOST_AUTO_EXCLUDE=" BOX-B, ,box-z"))
    _write_hosts(cfg, "box-b", "box-c")
    asked = []
    out = io.StringIO()
    got = hostload.pick(
        cfg,
        out=out,
        probe=lambda c, h: asked.append(h) or _s(h, load=0.1),
        local=lambda h: _s(h, load=7.0),
        agents={},
    )
    text = out.getvalue()
    assert got == "box-c" and asked == ["box-c"]
    assert "box-b          excluded (CCT_HOST_AUTO_EXCLUDE)" in text and "2 hosts checked" in text


def test_pick_excluding_this_host_does_not_read_or_choose_it(iso):
    cfg = Config.from_env(dict(iso.env, CCT_HOST="box-a", CCT_HOST_AUTO_EXCLUDE="box-a"))
    _write_hosts(cfg, "box-b")
    read = []
    out = io.StringIO()
    got = hostload.pick(
        cfg,
        out=out,
        probe=_fake_probes({"box-b": _s("box-b", load=7.0)}),
        local=read.append,
        agents={},
    )
    assert got == "box-b" and read == []
    assert "box-a          excluded (CCT_HOST_AUTO_EXCLUDE)" in out.getvalue()


def test_an_explicit_host_ignores_the_exclude_list(spawn, iso):
    _cfg, seen = spawn
    cfg = Config.from_env(dict(iso.env, CCT_HOST_AUTO_EXCLUDE="box-b"))
    assert cli.cmd_spawn(cfg, ["newbie", "--host", "box-b", "-d"]) == 0
    assert seen["remote"] == [("box-b", ["newbie", "-d"])]
