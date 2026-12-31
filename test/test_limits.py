"""RESOURCE ISOLATION PR 2: limits parse/default/merge, `cct org set-limits|limits`, apply."""

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_runner import fake_systemctl

from cct import dbcli, limits, orgs, runner
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError

GB = 1 << 30
ALL = frozenset({"memory", "pids", "cpu"})
MEM_PIDS = frozenset({"memory", "pids"})


def test_lim_01_sizes_and_percentages():
    assert limits.parse_size("8G", 64 * GB) == 8 * GB
    assert limits.parse_size("512m", 0) == 512 << 20
    assert limits.parse_size("1048576", 0) == 1048576
    assert limits.parse_size("40%", 100 * GB) == 40 * GB
    for bad in ("0", "-1G", "abc", "150%", "0%", "5X", ""):
        why = "must be between 0% and 100%" if bad.endswith("%") else "is not a size"
        with pytest.raises(CctError, match=why):
            limits.parse_size(bad, GB)


def test_lim_02_pairs_set_the_cap_and_derive_the_throttle_point():
    got = limits.parse_pairs(["mem=10G", "cpu=400%", "pids=4000", "weight=50"], 64 * GB)
    assert got == {
        "mem_max": 10 * GB,
        "mem_high": int(10 * GB * 0.9),
        "cpu_quota": 400,
        "pids": 4000,
        "cpu_weight": 50,
    }
    assert limits.parse_pairs(["mem=10G", "mem_high=5G", "swap=0"], 64 * GB) == {
        "mem_max": 10 * GB,
        "mem_high": 5 * GB,
        "swap_max": 0,
    }
    for bad, why in (
        (["mem"], "'mem' is not key=value"),
        (["mem="], "'mem=' is not key=value"),
        (["nope=1"], "unknown key 'nope'"),
        (["cpu=4"], "cpu='4' must look like"),
        (["pids=0"], "pids must be a number"),
        (["weight=0"], "weight must be a number"),
        (["pids=x"], "pids must be a number"),
    ):
        with pytest.raises(CctError, match=why):
            limits.parse_pairs(bad, GB)
    with pytest.raises(CctError, match="must not exceed"):
        limits.parse_pairs(["mem=1G", "mem_high=2G"], GB)


def test_lim_03_the_approved_defaults():
    assert limits.defaults(100 * GB) == {
        "mem_high": 40 * GB,
        "mem_max": 55 * GB,
        "swap_max": 0,
        "pids": 4000,
        "cpu_weight": 100,
    }
    guard = limits.host_defaults(100 * GB, 12)
    assert (guard["mem_high"], guard["mem_max"]) == (80 * GB, 88 * GB)
    assert (guard["pids"], guard["cpu_quota"]) == (16000, 1100)
    assert limits.host_defaults(GB, 1)["cpu_quota"] == 100  # never below one core


def test_lim_04_properties_only_for_delegated_controllers():
    lim = {**limits.defaults(100 * GB), "cpu_quota": 400}
    full = limits.properties(lim, ALL)
    assert "MemoryMax=%d" % (55 * GB) in full and "MemorySwapMax=0" in full
    assert "TasksMax=4000" in full and "CPUQuota=400%" in full and "CPUWeight=100" in full
    user = limits.properties(lim, MEM_PIDS)  # user: memory+pids delegated, no cpu
    assert not any(p.startswith("CPU") for p in user) and "TasksMax=4000" in user
    assert limits.properties(lim, frozenset()) == []


def test_lim_05_delegated_controllers_reads_the_user_manager(tmp_path):
    d = tmp_path / "user.slice" / "user-7.slice" / "user@7.service"
    d.mkdir(parents=True)
    (d / "cgroup.controllers").write_text("memory pids\n")
    assert limits.delegated_controllers(7, str(tmp_path)) == MEM_PIDS
    assert limits.delegated_controllers(8, str(tmp_path)) == frozenset()


def _cfg(iso, tmp_path, **extra):
    ctl, log = fake_systemctl(tmp_path, fail=extra.pop("fail", False))
    env = {**iso.env, "CCT_TEST_SYSTEMCTL": str(ctl), **extra}
    return Config.from_env(env), log


def test_lim_06_stored_limits_override_the_defaults_org_then_fleet(iso, tmp_path):
    from cct import settings

    cfg, _log = _cfg(iso, tmp_path)
    assert limits.effective(cfg, "acme", "f1", 100 * GB)["mem_max"] == 55 * GB
    settings.set_value(cfg, "org", "acme", "limits", {"mem_max": 8 * GB, "pids": 10})
    settings.set_value(cfg, "fleet", "f1", "limits", {"pids": 7, "bogus": 1})
    eff = limits.effective(cfg, "acme", "f1", 100 * GB)
    assert (eff["mem_max"], eff["pids"]) == (8 * GB, 7)  # fleet over org over default
    assert "bogus" not in eff
    assert limits.effective(cfg, "acme", "", 100 * GB)["pids"] == 10
    assert limits.fleet_has_limits(cfg, "f1") and not limits.fleet_has_limits(cfg, "f2")
    assert not limits.fleet_has_limits(cfg, "")


def test_lim_07_ensure_applies_at_every_launch_and_believes_no_note(iso, tmp_path, monkeypatch):
    """SWEEP-FAIL-OPEN P1-2: a note "already applied" in the state dir could be planted."""
    from cct import settings

    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: MEM_PIDS)
    cfg, log = _cfg(iso, tmp_path)
    limits.ensure(cfg, "acme")
    calls = log.read_text().splitlines()
    assert [c.split()[1] for c in calls] == ["start", "set-property", "start", "set-property"]
    assert calls[0].endswith("cct.slice") and "cct-acme.slice" in calls[2]
    assert "MemoryMax=" in calls[1] and "MemorySwapMax=0" in calls[3]
    assert not list(Path(cfg.cct_dir).glob("cache/cgroup-limits-*"))
    limits.ensure(cfg, "acme")
    assert log.read_text().splitlines()[4:] == calls
    settings.set_value(cfg, "org", "acme", "limits", {"mem_max": 8 * GB, "mem_high": 7 * GB})
    limits.ensure(cfg, "acme")
    assert "MemoryMax=%d" % (8 * GB) in log.read_text().splitlines()[-1]


def test_lim_08_a_failing_systemctl_refuses_and_names_every_slice(iso, tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: MEM_PIDS)
    cfg, log = _cfg(iso, tmp_path, fail=True)
    with pytest.raises(CctError, match="refusing to start an agent without its limits") as ei:
        limits.ensure(cfg, "acme")
    assert "limits of cct.slice; systemd did not take the limits of cct-acme.slice" in str(ei.value)
    assert ei.value.exit_code == EXIT_FAILED
    assert len(log.read_text().splitlines()) == 2  # both were tried


@pytest.mark.parametrize(
    ("have", "lost"),
    [((), "memory controller; the user manager has no pids"), (("cpu", "pids"), "memory")],
)
def test_lim_09_a_missing_memory_or_pids_controller_refuses(iso, tmp_path, monkeypatch, have, lost):
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: frozenset(have))
    cfg, log = _cfg(iso, tmp_path)
    with pytest.raises(CctError, match=f"has no {lost} controller"):
        limits.ensure(cfg, "acme")
    assert log.exists() is bool(have)  # what can be applied still is; nothing to set, no call


def test_lim_10_no_fake_systemctl_under_test_mode_means_the_real_one_is_never_run(iso):
    cfg = Config.from_env({**iso.env})
    assert cfg.test_mode and limits._systemctl(cfg) is None
    assert limits._apply_one(cfg, "cct.slice", ["MemoryMax=1"]) is False


def test_lim_11_a_fleet_with_limits_gets_its_own_slice_under_the_org(iso, tmp_path, monkeypatch):
    from cct import settings

    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: MEM_PIDS)
    cfg, log = _cfg(iso, tmp_path, CCT_CGROUP="on")
    r = runner.SystemdScopeRunner("/x/systemd-run", cfg)
    assert "--slice=cct-acme.slice" in r.wrap(["e"], "a", "acme", "f1")
    settings.set_value(cfg, "fleet", "f1", "limits", {"mem_max": 2 * GB, "mem_high": GB})
    assert "--slice=cct-acme-f1.slice" in r.wrap(["e"], "a", "acme", "f1")
    assert "--slice=cct-acme.slice" in r.wrap(["e"], "a", "acme", "f2")
    r.prepare("acme", "f1")
    assert any("cct-acme-f1.slice" in c for c in log.read_text().splitlines())


def test_lim_12_cli_set_limits_limits_and_clear(iso, tmp_path, capsys, monkeypatch):
    from cct import dbcli, isolation

    monkeypatch.setattr(isolation, "_not_human", lambda c: "")  # the human: clear is a raise

    cfg, _log = _cfg(iso, tmp_path)
    orgs.add_org_file(cfg, "acme")
    assert dbcli.cmd_org(cfg, ["set-limits", "acme", "mem=4G", "pids=500"]) == 0
    assert "mem high 3.6G / max 4.0G" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["limits", "acme"]) == 0
    out = capsys.readouterr().out
    assert "acme" in out and "set" in out and "pids 500" in out
    assert dbcli.cmd_org(cfg, ["limits", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert {r["org"]: r["source"] for r in doc["orgs"]}["acme"] == "set"
    assert "mem_max" in doc["host_guard"]
    assert dbcli.cmd_org(cfg, ["set-limits", "acme", "--fleet", "f1", "mem=1G"]) == 0
    assert limits.fleet_has_limits(cfg, "f1")
    assert dbcli.cmd_org(cfg, ["set-limits", "acme", "clear"]) == 0
    assert "cleared" in capsys.readouterr().out
    assert dbcli.cmd_org(cfg, ["limits", "acme"]) == 0
    assert "default" in capsys.readouterr().out
    for bad, why in (
        (["set-limits"], r"set-limits: <org> \[--fleet"),
        (["set-limits", "nope", "mem=1G"], "set-limits: no such org 'nope'"),
        (["set-limits", "acme"], "give key=value pairs"),
    ):
        with pytest.raises(CctError, match=why):
            dbcli.cmd_org(cfg, bad)
    with pytest.raises(CctError, match="org limits: no such org 'nope'"):
        dbcli.cmd_org(cfg, ["limits", "nope"])


def test_lim_13_unreadable_host_facts_degrade_to_finite_defaults(tmp_path):
    f = tmp_path / "meminfo"
    f.write_text("MemFree: 1 kB\nMemTotal:   2048 kB\n")
    assert limits.mem_total(str(f)) == 2048 * 1024
    f.write_text("MemFree: 1 kB\n")  # no MemTotal line
    assert limits.mem_total(str(f)) == 8 * GB
    f.write_text("MemTotal: lots kB\n")
    assert limits.mem_total(str(f)) == 8 * GB
    assert limits.mem_total(str(tmp_path / "absent")) == 8 * GB
    assert limits.mem_total() > 0
    with pytest.raises(CctError, match="'abc%' is not a size"):
        limits.parse_size("abc%", GB)


def test_lim_14_partial_limits_emit_only_what_is_set():
    assert limits.properties({"mem_max": 5}, ALL) == ["MemoryMax=5"]
    assert limits.properties({"cpu_quota": 100}, ALL) == ["CPUQuota=100%"]
    assert limits.properties({"cpu_weight": 7}, ALL) == ["CPUWeight=7"]
    assert limits.properties({"pids": 9}, ALL) == ["TasksMax=9"]


def test_lim_15_outside_test_mode_the_real_path_lookup_is_used(tmp_path):
    ctl, _log = fake_systemctl(tmp_path)
    sdr = tmp_path / "bin" / "systemd-run"
    sdr.write_text("#!/bin/sh\nexit 0\n")
    sdr.chmod(0o755)
    home = tmp_path / "h"
    home.mkdir()
    cfg = Config.from_env({"HOME": str(home), "PATH": str(ctl.parent), "CCT_CGROUP": "on"})
    assert not cfg.test_mode and limits._systemctl(cfg) == str(ctl)
    got = runner.get_runner(cfg)
    assert isinstance(got, runner.SystemdScopeRunner) and got.systemd_run == str(sdr)


def test_lim_16_a_systemctl_that_cannot_run_or_a_broken_registry_refuses(
    iso, tmp_path, monkeypatch
):
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: MEM_PIDS)
    cfg, _log = _cfg(iso, tmp_path)

    def boom(*a, **k):
        raise OSError("no exec")

    monkeypatch.setattr(limits.subprocess, "run", boom)
    assert limits._apply_one(cfg, "cct.slice", ["MemoryMax=1"]) is False
    monkeypatch.setattr(limits, "effective", lambda *a, **k: (_ for _ in ()).throw(CctError("x")))
    with pytest.raises(CctError, match=r"^x$"):
        limits.ensure(cfg, "acme")


def test_lim_17_set_limits_with_the_flag_on_applies_at_once_and_limits_notes_what_is_not_delegated(
    iso, tmp_path, monkeypatch, capsys
):
    from cct import dbcli, isolation

    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: frozenset({"pids"}))
    cfg, log = _cfg(iso, tmp_path, CCT_CGROUP="on")
    orgs.add_org_file(cfg, "acme")
    assert dbcli.cmd_org(cfg, ["set-limits", "acme", "pids=77"]) == 0
    assert any("TasksMax=77" in c for c in log.read_text().splitlines())
    err = capsys.readouterr().err
    assert "stored, but not in force yet" in err and "has no memory controller" in err
    assert dbcli.cmd_org(cfg, ["limits"]) == 0
    assert (
        "not delegated on this host (stored, not applied): cpu, memory" in capsys.readouterr().out
    )
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: ALL)
    assert dbcli.cmd_org(cfg, ["set-limits", "acme", "pids=76"]) == 0
    assert "not in force" not in capsys.readouterr().err
    assert dbcli.cmd_org(cfg, ["limits"]) == 0
    assert "not delegated" not in capsys.readouterr().out


def test_lim_settings_stored_is_the_one_public_reader(iso):
    from cct import settings

    cfg = iso.cfg
    assert settings.stored(cfg, "org", "nobody", "limits") == {}  # unset
    settings.set_value(cfg, "org", "acme", "limits", {"pids": 3})
    assert settings.stored(cfg, "org", "acme", "limits") == {"pids": 3}
    assert settings.stored(cfg, "fleet", "acme", "limits") == {}  # a different scope


@pytest.fixture
def seat(iso, tmp_path, monkeypatch):
    """(cfg, systemctl log, set-limits, who): orgs acme (fleet f1) and other; who[0]="" = human."""
    from cct import dbcli, isolation

    who = [""]
    monkeypatch.setattr(isolation, "_not_human", lambda c: who[0])
    monkeypatch.setattr(limits, "delegated_controllers", lambda *a: ALL)
    cfg, log = _cfg(iso, tmp_path, CCT_CGROUP="on")
    for org in ("acme", "other"):
        orgs.add_org_file(cfg, org)
    orgs.add_fleet(cfg, "acme", "f1")
    return cfg, log, lambda *args: dbcli.cmd_org(cfg, ["set-limits", *args]), who


def _sent(log, unit):
    lines = log.read_text().splitlines() if log.exists() else []
    return [c for c in lines if "set-property" in c and f"{unit} " in c]


def test_lim_gate_every_write_is_human_only(seat):
    cfg, log, run, who = seat
    assert run("acme", "mem=1G", "pids=100", "cpu=200%") == 0
    assert run("acme", "--fleet", "f1", "pids=70") == 0
    before = log.read_text()
    who[0] = "under an agent"
    for args, why in (
        (["other", "mem=1G", "pids=64"], "lowers mem_high; lowers mem_max; lowers pids"),
        (["acme", "pids=90"], "lowers pids"),
        (["other", "cpu=100%"], "lowers cpu_quota"),  # a bound where there was none
        (["acme", "pids=100"], "writes the limits row"),  # nothing changes: still not an agent's
        (["acme", "mem=2G"], "raises mem_max"),
        (["acme", "pids=200"], "raises pids"),
        (["acme", "cpu=400%"], "raises cpu_quota"),
        (["acme", "weight=500"], "raises cpu_weight"),
        (["acme", "swap=1G"], "raises swap_max"),
        (["acme", "clear"], "raises cpu_quota"),  # no quota at all is the highest there is
        (["acme", "--fleet", "f1", "clear"], "raises pids"),
        (["acme", "--fleet", "f1", "pids=65"], "lowers pids"),
        (["other", "--fleet", "f1", "pids=80"], "is not in org other"),
    ):
        with pytest.raises(CctError, match=why) as e:
            run(*args)
        if "is not in" not in why:
            assert "only the human may do that" in str(e.value)
            assert "No agent sets limits" in str(e.value) and "tighten" not in str(e.value)
    assert log.read_text() == before  # nothing refused ever reached systemd
    assert limits.effective(cfg, "acme", "f1")["pids"] == 70
    assert limits.effective(cfg, "other")["pids"] == 4000
    who[0] = ""
    assert run("acme", "clear") == 0


@pytest.mark.parametrize("store", ["file", "db"])
@pytest.mark.parametrize(
    "bad", ["8G", None, [], 0, {"mem": 8}, {"mem_max": "8G"}, {"pids": 0}, {"swap_max": -1}]
)
def test_lim_90_a_damaged_limits_row_refuses_to_start(iso, tmp_path, monkeypatch, store, bad):
    from cct import db, isolation, lifecycle, settings

    cfg, log = _cfg(iso, tmp_path)
    if store == "db":
        env = {**cfg.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "settings"}
        cfg = Config.from_env(env)
        db.init(cfg)
    orgs.add_org_file(cfg, "acme")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    for kind, scope, fleet in (("org", "acme", ""), ("fleet", "f1", "f1")):
        settings.set_value(cfg, kind, scope, "limits", bad)
        name = f"limits row of {kind} {scope} is damaged"
        with pytest.raises(CctError, match=name):
            limits.refuse_damaged(cfg, "acme", fleet)
        monkeypatch.setattr("cct.containerrunner.launch_org", lambda *a, **k: "acme")
        with pytest.raises(CctError, match=name):  # the preflight of spawn and restart
            lifecycle._container_gate(cfg, "claude", fleet, True)
        log.write_text("")
        with pytest.raises(CctError, match=name):
            limits.ensure(cfg, "acme", fleet)
        assert log.read_text() == ""  # a running slice is never reset to the defaults
        args = ["set-limits", "acme", "mem=1G"] + (["--fleet", fleet] if fleet else [])
        with pytest.raises(CctError, match="replaces a damaged limits row"):
            dbcli.cmd_org(cfg, args)  # what it held is unknown: not an agent's to replace
        with monkeypatch.context() as human:
            human.setattr(isolation, "_not_human", lambda cfg: "")
            assert dbcli.cmd_org(cfg, args) == 0
        limits.refuse_damaged(cfg, "acme", fleet)
        assert lifecycle._container_gate(cfg, "claude", fleet, True)  # set again: it starts


def test_lim_91_a_damaged_row_is_listed_and_stops_the_launch_itself(
    iso, tmp_path, capsys, monkeypatch
):
    from cct import lifecycle, settings

    cfg, _log = _cfg(iso, tmp_path)
    orgs.add_org_file(cfg, "acme")
    settings.set_value(cfg, "org", "acme", "limits", "torn")
    assert dbcli.cmd_org(cfg, ["limits", "acme"]) == 0
    assert "damaged" in capsys.readouterr().out
    src = inspect.getsource(lifecycle._pane_command)
    # the one pane command: refused before any write
    assert src.index("_launch_org(") < src.index("sandbox.apply(")
    # the launch refuses by itself too, with the preflight out of the way
    monkeypatch.setattr(lifecycle, "_container_gate", lambda *a: False)
    monkeypatch.setattr("cct.containerrunner.launch_org", lambda *a, **k: "acme")
    eng = SimpleNamespace(name="claude")  # nothing past the refusal could use it
    with pytest.raises(CctError, match="limits row of org acme is damaged"):
        lifecycle._launch_pane(cfg, None, "n1", str(tmp_path), [], eng, {}, {}, "", "")


@pytest.mark.parametrize(
    ("pair", "least"),
    [
        ("mem=8", "512M"),
        ("mem=0.5", "512M"),
        ("mem=100M", "512M"),
        ("mem_high=1M", "256M"),
        ("pids=1", "64"),
        ("cpu=1%", "10%"),
    ],
)
def test_lim_floor_a_value_no_agent_can_run_in_is_refused_for_the_human_too(seat, pair, least):
    cfg, log, run, _who = seat
    with pytest.raises(CctError, match=f"too low to run one agent; the least is {least}"):
        run("acme", pair)
    assert not log.exists() and limits.effective(cfg, "acme")["pids"] == 4000


def test_lim_clear_takes_the_limits_off_in_systemd(seat):
    _cfg_, log, run, _who = seat
    run("acme", "cpu=200%")
    run("acme", "--fleet", "f1", "pids=70")
    assert "CPUQuota=200%" in _sent(log, "cct-acme.slice")[-1]
    assert "TasksMax=70" in _sent(log, "cct-acme-f1.slice")[-1]
    run("acme", "--fleet", "f1", "clear")
    fleet = _sent(log, "cct-acme-f1.slice")[-1].split()
    assert {"TasksMax=infinity", "MemoryMax=infinity", "CPUQuota=", "CPUWeight="} <= set(fleet)
    run("acme", "clear")
    org = _sent(log, "cct-acme.slice")[-1].split()
    assert "CPUQuota=" in org and "TasksMax=4000" in org  # no quota again, the defaults back
    n = len(_sent(log, "cct-acme-f1.slice"))
    limits.ensure(_cfg_, "acme", "f1")  # asked at every launch: the cleared slice is lifted again
    limits.ensure(_cfg_, "acme", "never-limited")
    assert len(_sent(log, "cct-acme-f1.slice")) == n + 1
    assert _sent(log, runner.slice_name("acme", "never-limited")) == []  # none made for nothing


def test_lim_94_a_cleared_fleet_slice_that_cannot_be_lifted_only_warns(seat, capsys):
    """That launch goes into the org slice; the org's own failure still refuses."""
    cfg, log, run, _who = seat
    run("acme", "--fleet", "f1", "pids=70")
    run("acme", "--fleet", "f1", "clear")
    ctl = Path(cfg.env["CCT_TEST_SYSTEMCTL"])

    def breaks(unit):
        ctl.write_text(
            f'#!/bin/sh\necho "$*" >> {log}\n'
            f'case "$*" in *"set-property {unit} "*) exit 1;; esac\nexit 0\n'
        )

    breaks("cct-acme-f1.slice")
    capsys.readouterr()
    limits.ensure(cfg, "acme", "f1")
    assert "WARN: the cleared limits of cct-acme-f1.slice" in capsys.readouterr().err
    breaks("cct-acme.slice")
    with pytest.raises(CctError, match=r"did not take the limits of cct-acme\.slice"):
        limits.ensure(cfg, "acme", "f1")


def test_lim_percent_is_resolved_on_each_host(seat):
    cfg, _log, run, _who = seat
    run("acme", "mem=40%", "swap=10%")
    small, big = (limits.effective(cfg, "acme", "", n * GB) for n in (10, 100))
    assert (small["mem_max"], big["mem_max"]) == (4 * GB, 40 * GB)
    assert (small["mem_high"], big["swap_max"]) == (int(10 * GB * 36 / 100), 10 * GB)
    assert limits.effective(cfg, "acme", "", GB // 2)["mem_max"] == 512 << 20  # never under it
    odd = {"pids": 90, "pct": {"mem_max": 50}}  # a percent whose key is gone sets nothing
    assert limits._resolve(odd, 100 * GB) == {"pids": 90}
    run("acme", "mem=20%", "mem_high=15%")
    assert limits.effective(cfg, "acme", "", 100 * GB)["mem_high"] == 15 * GB
    run("acme", "mem=2G")  # a plain size replaces the percent, the other key keeps its own
    eff = limits.effective(cfg, "acme", "", 100 * GB)
    assert (eff["mem_max"], eff["swap_max"]) == (2 * GB, 10 * GB)


@pytest.mark.parametrize(
    "pct",
    [
        {"mem_max": 0},
        {"mem_max": 101},
        {"mem_max": "50"},
        {"mem_max": True},
        {"nosuch": 50},
        "40",
        [],
        None,
    ],
)
def test_lim_92_a_damaged_percent_beside_good_bytes_is_a_damaged_row(seat, pct):
    from cct import settings

    cfg, _log, run, _who = seat
    row = {"mem_max": GB, "mem_high": GB // 2, "pct": pct}
    settings.set_value(cfg, "org", "acme", "limits", row)
    with pytest.raises(CctError, match="limits row of org acme is damaged"):
        limits.refuse_damaged(cfg, "acme")  # the percent would have won over the good bytes
    assert limits.effective(cfg, "acme", "", 100 * GB)["mem_max"] == int(
        100 * GB * 0.55
    )  # no TypeError
    run(
        "acme", "mem=1G"
    )  # the human's repair replaces the row: the bad percent is not carried over
    assert settings.stored(cfg, "org", "acme", "limits") == {
        "mem_max": GB,
        "mem_high": int(GB * 0.9),
    }
    limits.refuse_damaged(cfg, "acme")


def test_lim_93_a_good_percent_is_not_a_damaged_row(seat):
    cfg, _log, run, _who = seat
    run("acme", "mem=40%")
    limits.refuse_damaged(cfg, "acme")
    assert limits.effective(cfg, "acme", "", 100 * GB)["mem_max"] == 40 * GB


def test_lim_mem_high_is_checked_against_the_cap_in_force(seat):
    cfg, _log, run, _who = seat
    run("acme", "mem=1G")
    for scope in ([], ["--fleet", "f1"]):
        with pytest.raises(
            CctError, match=r"mem_high must not exceed mem.*\(1\.0G in force under acme"
        ):
            run("acme", *scope, "mem_high=2G")
    assert limits.effective(cfg, "acme")["mem_high"] < GB


def test_lim_the_listing_shows_the_fleets_that_have_a_row(seat, capsys):
    from cct import dbcli

    cfg, _log, run, _who = seat
    run("acme", "--fleet", "f1", "pids=70")
    run("acme", "--fleet", "stray", "pids=80")  # a fleet no org has yet
    capsys.readouterr()

    def listed(*args):
        dbcli.cmd_org(cfg, ["limits", *args, "--json"])
        return [(r["org"], r["fleet"]) for r in json.loads(capsys.readouterr().out)["fleets"]]

    assert listed() == [("acme", "f1"), ("", "stray")]
    assert listed("acme") == [("acme", "f1")] and listed("other") == []
    assert listed("--fleet", "f1") == [("acme", "f1")]
    dbcli.cmd_org(cfg, ["limits"])
    out = capsys.readouterr().out
    assert "acme/f1" in out and "pids 70" in out and "?/stray" in out
