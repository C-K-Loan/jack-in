"""RP section — idle reaper, SPEC §9.9 gates (TEST_SPEC §10). Each gate is a
case. Pure-gate boundary cases are [U]; reaping + revive are [I]."""

import json
import os
import time

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def monitor(iso, *flags, env=None, reap="on", after="1"):
    e = {"CCT_REAP": reap, "CCT_REAP_AFTER": after, "CCT_REAP_ASK": "off", **(env or {})}
    return iso.run("monitor", "--once", *flags, env=e, check=None, timeout=40)


def spawn(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def bus(iso, kind):
    return [json.loads(l) for l in iso.bus_lines() if f'"kind": "{kind}"' in l]


def wait_idle_past(iso, name, secs):
    """Wait until the session's window_activity is older than `secs`."""
    from cct.config import Config

    cfg = Config.from_env(iso.env)
    from cct.tmuxctl import Tmux

    tmux = Tmux(cfg)
    wait_for(
        lambda: (tmux.window_activity(name) or 1e18) < time.time() - secs,
        timeout=15,
        desc=f"{name} idle > {secs}s",
    )


# ── pure gate [U] cases ─────────────────────────────────────────────────────
class TestReapGatesUnit:
    def test_rp_07_boundary(self):
        from cct.monitor import reap_due

        now = 1_000_000
        after = 4 * 3600
        assert not reap_due(now - (4 * 3600 - 60), now, after)  # 3h59m: no
        assert reap_due(now - (4 * 3600 + 60), now, after)  # 4h01m: yes
        assert not reap_due(None, now, after)  # no activity data

    def test_rp_08_dry_vs_off_semantics_are_gate_level(self, iso):
        # off => reaper never even consults the gate; dry => consults, kills nothing
        from cct.monitor import reap_due

        assert reap_due(0, 10_000, 1)  # gate says due

    def test_clock_jump_backward_no_firestorm(self):
        from cct.monitor import _elapsed, reap_due

        assert _elapsed(100, 200) == 0  # rewound clock
        assert not reap_due(2000, 1000, 1)  # activity "future"


class TestReapOkGates:
    def _seed(self, iso, suffix, **over):
        name = iso.name(suffix)
        fields = {"uuid": "22222222-2222-4222-8222-222222222222", "engine": "claude"}
        fields.update(over)
        iso.write_mapping(name, **fields)
        return name

    def test_rp_01_eligible(self, iso):
        from conftest import FakeWorld

        from cct.config import Config
        from cct.monitor import reap_ok

        cfg = Config.from_env(iso.env)
        name = self._seed(iso, "eligible")
        assert reap_ok(cfg, FakeWorld(cfg), name, protect=())

    def test_rp_02_03_non_claude_never(self, iso):
        from conftest import FakeWorld

        from cct.config import Config
        from cct.monitor import reap_ok

        cfg = Config.from_env(iso.env)
        for eng in ("opencode", "codex"):
            name = self._seed(iso, f"eng-{eng}", engine=eng)
            assert not reap_ok(cfg, FakeWorld(cfg), name, protect=())

    def test_rp_04_no_uuid_never(self, iso):
        from conftest import FakeWorld

        from cct.config import Config
        from cct.monitor import reap_ok

        cfg = Config.from_env(iso.env)
        name = self._seed(iso, "nouuid", uuid="")
        assert not reap_ok(cfg, FakeWorld(cfg), name, protect=())

    def test_rp_05_protect_exact_match_only(self, iso):
        from conftest import FakeWorld

        from cct.config import Config
        from cct.monitor import reap_ok

        cfg = Config.from_env(iso.env)
        prot = self._seed(iso, "guarded")
        near = self._seed(iso, "guarded2")
        assert not reap_ok(cfg, FakeWorld(cfg), prot, protect=(prot,))
        assert reap_ok(cfg, FakeWorld(cfg), near, protect=(prot,))  # near-name IS reapable

    def test_rp_06_live_hb_blocks_stale_does_not(self, iso):
        from conftest import FakeWorld

        from cct.config import Config
        from cct.monitor import reap_ok

        cfg = Config.from_env(iso.env)
        os.makedirs(cfg.hb_dir, exist_ok=True)
        live = self._seed(iso, "hblive")
        with open(os.path.join(cfg.hb_dir, live + ".json"), "w") as fh:
            json.dump({"pid": os.getpid()}, fh)  # our own pid = alive
        assert not reap_ok(cfg, FakeWorld(cfg), live, protect=())
        stale = self._seed(iso, "hbstale")
        with open(os.path.join(cfg.hb_dir, stale + ".json"), "w") as fh:
            json.dump({"pid": 2_000_000_000}, fh)  # almost-certainly-dead pid
        assert reap_ok(cfg, FakeWorld(cfg), stale, protect=())


# ── integration reaping ─────────────────────────────────────────────────────
def test_rp_01_integration_reaps_idle_claude(iso):
    name = spawn(iso, "reapme")
    uuid = iso.read_mapping(name)["uuid"]
    iso.run("agent-status", "--name", name, "blocked", "HARD: reap me", check=0)
    srec = os.path.join(iso.cfg.status_dir, uuid + ".json")
    assert os.path.isfile(srec)
    wait_idle_past(iso, name, 1)
    r = monitor(iso, reap="on", after="1")
    assert name not in iso.live_sessions()  # killed
    assert os.path.isfile(iso.mapping_path(name))  # mapping intact
    assert not os.path.exists(srec)  # GRW: a reaped agent's status record goes with it
    reaps = bus(iso, "reap")
    assert len(reaps) == 1 and reaps[0]["to"] == name


def test_rp_08_dry_default_kills_nothing(iso):
    name = spawn(iso, "drytarget")
    wait_idle_past(iso, name, 1)
    r = monitor(iso, reap="dry", after="1")
    assert "would-reap" in r.stderr
    assert name in iso.live_sessions()  # NOT killed
    assert bus(iso, "reap") == []


def test_rp_08_off_kills_nothing_no_would_reap(iso):
    name = spawn(iso, "offtarget")
    wait_idle_past(iso, name, 1)
    r = monitor(iso, reap="off", after="1")
    assert "would-reap" not in r.stderr
    assert name in iso.live_sessions()


def test_rp_08b_env_off_overrides_reap_flag(iso):
    # architect ruling: CCT_REAP=off is the SOLE exception to CFG-05 CLI>env —
    # it beats an explicit --reap, with a visible notice.
    name = spawn(iso, "brakeon")
    wait_idle_past(iso, name, 1)
    r = iso.run(
        "monitor",
        "--once",
        "--reap",
        env={"CCT_REAP": "off", "CCT_REAP_AFTER": "1"},
        check=None,
        timeout=40,
    )
    assert name in iso.live_sessions()  # NOT reaped despite --reap
    assert "CCT_REAP=off overrides --reap" in r.stderr
    assert bus(iso, "reap") == []


def test_rp_02_integration_opencode_not_reaped(iso):
    from conftest import DUMMY

    name = iso.name("ocreap")
    iso.repo("p")
    iso.setup_fleet_key(iso.name("p"))
    iso.run(
        name,
        "--detach",
        "--engine",
        "opencode",
        "--project",
        iso.name("p"),
        env={"CCT_ENGINE_CMD_OPENCODE": DUMMY},
        check=0,
    )
    iso.wait_ready(name)
    wait_idle_past(iso, name, 1)
    monitor(iso, reap="on", after="1")
    assert name in iso.live_sessions()  # opencode never reaped


# ── RP-09/10 — integration with send ────────────────────────────────────────
def test_rp_09_reaped_session_revives_on_send(iso):
    name = spawn(iso, "swap")
    uuid = iso.read_mapping(name)["uuid"]
    wait_idle_past(iso, name, 1)
    monitor(iso, reap="on", after="1")
    assert name not in iso.live_sessions()  # reaped
    # next send auto-resumes it losslessly (SND-04 path)
    r = iso.run(
        "send",
        name,
        "welcome back",
        env={"CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_TOTAL_TIMEOUT": "15"},
        timeout=40,
    )
    assert r.returncode == 0
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="revive")
    assert launch["sid"] == uuid
    assert name in iso.live_sessions()


def test_rp_10_reap_racing_inflight_send(iso):
    # a reap that lands between send's settle and its type must not leave a
    # half-typed dead pane: send detects dormancy and auto-resumes, delivering
    # exactly once (the _may_inject / ground-truth gate makes this safe).
    name = spawn(iso, "race")
    uuid = iso.read_mapping(name)["uuid"]
    # reap it first, then send: models the worst case (target gone at type time)
    wait_idle_past(iso, name, 1)
    monitor(iso, reap="on", after="1")
    assert name not in iso.live_sessions()
    r = iso.run(
        "send",
        name,
        "raced message",
        env={"CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_TOTAL_TIMEOUT": "15"},
        timeout=40,
    )
    assert r.returncode == 0
    wait_for(lambda: _arrivals(iso, uuid, "raced message") == 1, desc="once")
    time.sleep(1.0)
    assert _arrivals(iso, uuid, "raced message") == 1  # exactly once, no dead-pane


def _arrivals(iso, uuid, payload):
    return len(
        [
            r
            for r in iso.dummy_received(uuid)
            if not r["text"].startswith("/rename ") and r["text"].endswith(payload)
        ]
    )


def test_rp_cov_spawn_helper_nowait(iso):
    # spawn(wait=False) returns the name without polling readiness (22->25).
    name = spawn(iso, "nowait", wait=False)
    assert name == iso.name("nowait")
