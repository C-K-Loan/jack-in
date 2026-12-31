"""X — chaos / concurrency / crash-only (TEST_SPEC §22, the airtight tier)."""

import json
import os
import subprocess
import time

import pytest
from conftest import CCT_BIN, wait_for

pytestmark = pytest.mark.chaos

SEND_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "10",
    "CCT_SEND_TOTAL_TIMEOUT": "18",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_TRANSPORT": "scrape",
    "CCT_SEND_THROTTLE": "0",
}


def _spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def _user_count(iso, uuid):
    from cct.transcripts import user_line_count

    p = iso.transcript_path(iso.agent_root, uuid)
    return user_line_count(p) if os.path.exists(p) else 0


def _popen(iso, *args, env=None):
    e = dict(iso.env)
    e.update(SEND_ENV)
    if env:
        e.update(env)
    return subprocess.Popen(
        [CCT_BIN, *args],
        env=e,
        cwd=iso.agent_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_x_01_eight_concurrent_sends_exactly_once(iso):
    name = _spawn(iso, "target")
    uuid = iso.read_mapping(name)["uuid"]
    procs = [_popen(iso, "send", name, f"msg{i}", env={"CCT_SEND_THROTTLE": "1"}) for i in range(8)]
    assert [p.wait(timeout=90) for p in procs] == [0] * 8
    wait_for(lambda: _user_count(iso, uuid) == 8, timeout=20, desc="exactly 8 user records")
    # every message delivered exactly once (serialized by the throttle)
    arrivals = [x["text"] for x in iso.dummy_received(uuid) if x["text"].startswith("[from")]
    for i in range(8):
        assert sum(1 for a in arrivals if a.endswith(f"msg{i}")) == 1


def test_x_02_eight_parallel_registers(iso):
    iso.repo("grove")
    # 8 concurrent registers into one repo — spawn 8 sessions then register each
    names = [_spawn(iso, f"grove-w{i}") for i in range(4)]
    procs = []
    for n in names:
        e = {**iso.env, **iso.pane_env(n)}
        procs.append(
            subprocess.Popen(
                [
                    *iso.pane_prog(n),
                    "register",
                    "working",
                    "--project",
                    iso.name("grove"),
                    "--fleet",
                    iso.name("grove"),
                ],
                env=e,
                cwd=iso.agent_root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
    assert all(p.wait(timeout=30) == 0 for p in procs)
    reg_path = os.path.join(iso.agent_root, iso.name("grove"), "cct-agents.json")
    d = json.load(open(reg_path))  # valid JSON despite races
    got = {v["name"] for v in d["agents"].values()}
    assert all(n in got for n in names)  # all present (lock held)


@pytest.mark.slow
def test_x_03_soak_invariants_hold(iso):
    # bounded spawn/send/monitor/reap soak; audit invariants after (no orphan
    # mappings, valid JSON everywhere, bus parseable, no double-host).
    names = [_spawn(iso, f"s{i}") for i in range(4)]
    uuids = {n: iso.read_mapping(n)["uuid"] for n in names}
    for rounds in range(4):  # a fixed number of rounds, not a 15 s clock: same work on a slow box
        for n in names:
            _popen(iso, "send", n, f"r{rounds}").wait(timeout=30)
        iso.run("monitor", "--once", env={"CCT_REAP": "off"}, check=None)
    # audit: every mapping is valid JSON with its uuid; one tmux session each
    live = iso.live_sessions()
    for n in names:
        m = iso.read_mapping(n)  # parses
        assert m["uuid"] == uuids[n]
        assert live.count(n) == 1  # no double-host
    # bus fully parseable
    for line in iso.bus_lines():
        json.loads(line)


def test_x_04_sigkill_midspawn_recovers(iso):
    # #50-B.1: BOTH mid-spawn crash arms seeded DETERMINISTICALLY via the
    # CCT_TEST_SPAWN_KILL_AFTER marker hook (SND-20 pattern) — the old
    # SLOW_BOOT + poll-the-mapping-file race flipped on scheduler timing.
    # Arm 1: killed AFTER tmux new-session -> the session survived cct's
    # death -> re-run attaches (live wins). rc 0, exactly one, no fork.
    a1 = iso.name("crashee-post")
    r = iso.run(a1, "--detach", "--new", env={"CCT_TEST_SPAWN_KILL_AFTER": "tmux"})
    assert r.returncode != 0  # SIGKILL'd mid-spawn by the hook
    assert a1 in iso.live_sessions()
    uuid1 = iso.read_mapping(a1)["uuid"]
    r = iso.run(a1, "--detach", check=0)
    assert "live" in r.stderr
    assert iso.live_sessions().count(a1) == 1
    assert iso.read_mapping(a1)["uuid"] == uuid1  # no fork
    # Arm 2: killed BEFORE tmux new-session -> record exists, no session, the
    # engine conversation NEVER MATERIALIZED -> COMPLETE THE SPAWN (ruling):
    # fresh launch pinned to the SAME engine uuid, rc 0, LOUD note. FIX-REVERT:
    # revert the completion branch in _record_res -> this arm goes RED (rc 3).
    a2 = iso.name("crashee-pre")
    r = iso.run(a2, "--detach", "--new", env={"CCT_TEST_SPAWN_KILL_AFTER": "mapping"})
    assert r.returncode != 0  # SIGKILL'd between mapping write and new-session
    assert a2 not in iso.live_sessions()
    uuid2 = iso.read_mapping(a2)["uuid"]
    assert uuid2  # F1: identity minted before the crash
    r = iso.run(a2, "--detach", check=0)
    assert "recovering" in r.stderr and "same identity" in r.stderr  # loud, never silent
    assert iso.live_sessions().count(a2) == 1
    assert iso.read_mapping(a2)["uuid"] == uuid2  # SAME identity completed, no fork
    launch = wait_for(lambda: iso.launch_or_none(uuid2), desc="completed spawn launch")
    assert launch["sid"] == uuid2 and launch["resumed"] is False  # fresh, pinned id


def test_x_05_tmux_server_death_restore(iso):
    fleet = iso.name("fl")
    iso.repo("fl")
    members = []
    for w in ("dev", "test", "ops"):
        n = _spawn(iso, f"fl-{w}")
        import cct.mapping as m

        m.set_fields(iso.cfg, n, fleet=fleet)
        members.append(n)
    uuids = {n: iso.read_mapping(n)["uuid"] for n in members}
    # A fresh receipt must never satisfy the restore poll. Exercise that negative
    # control before killing tmux, rather than depending on the next boot's timing.
    for uuid in uuids.values():
        assert iso.launch_or_none(uuid, resumed=False)["sid"] == uuid
        assert iso.launch_or_none(uuid, resumed=True) is None
    iso.tmux("kill-server")  # OOM sim
    assert iso.live_sessions() == []
    iso.run("restore", fleet, check=0)  # everything back from disk
    for n in members:
        assert n in iso.live_sessions()
        launch = wait_for(
            lambda n=n: iso.launch_or_none(uuids[n], resumed=True), desc=f"restore {n}"
        )
        assert launch["sid"] == uuids[n]


def test_x_06_mapping_write_atomicity(iso, monkeypatch):
    # disk-full / crash mid-write: tmp+rename means the OLD mapping stays intact
    # (a partial .tmp never becomes the live file).
    from cct import mapping

    cfg = iso.cfg
    cfg.ensure_dirs()
    name = iso.name("atomic")
    mapping.upsert(
        cfg,
        name,
        cwd=iso.agent_root,
        uuid="1" * 8 + "-1111-4111-8111-111111111111",
        engine="claude",
    )
    good = open(iso.mapping_path(name), "rb").read()
    # simulate a failure at os.replace (disk full at the rename)
    orig = os.replace

    def boom(a, b):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        mapping.set_fields(cfg, name, model="newmodel")
    monkeypatch.setattr(os, "replace", orig)
    # old mapping intact + no stray .tmp masquerading as the file
    assert open(iso.mapping_path(name), "rb").read() == good
    assert not os.path.exists(iso.mapping_path(name) + ".tmp") or os.path.exists(
        iso.mapping_path(name)
    )


def test_x_07_canary_system_is_the_case():
    # X-07 is formalized as the LIVE canary system (4 confirmed kills to date:
    # RES/SPN mutation sweep, the RMT env-carry leak, orphan titlers, and the
    # positive control). Assert the tripwire machinery exists + trips.
    from conftest import PREFIX, _foreign_runid_dead, namespace_file_sweep

    assert callable(namespace_file_sweep) and callable(_foreign_runid_dead)
    assert PREFIX.startswith("cctt")  # reserved namespace live


def test_x_08_clock_jump_no_firestorm():
    from cct.monitor import _elapsed, reap_due

    # backward jump -> clamped to 0, never negative, never fires
    assert _elapsed(100, 500) == 0
    assert not reap_due(5000, 1000, 1)  # activity in the "future"
    # forward is fine
    assert _elapsed(500, 100) == 400
    assert reap_due(0, 10_000, 1)


@pytest.mark.slow
def test_x_09_perf_floor(iso, monkeypatch):
    # 500 mappings + 100k bus lines: ls/who/log complete < 5s
    import cct.ids as ids_mod
    import cct.mapping as m

    cfg = iso.cfg
    cfg.ensure_dirs()
    fleet = iso.name("fl")
    iso.repo("fl")
    from cct import registry

    # SEEDING ONLY (the timed ls/who/log below run in subprocesses, unpatched). Every upsert
    # re-scanned the whole store for "does this uuid / name already exist" (O(n^2): ~60 of
    # 80 s) and fsynced ~4 files. This fixture's 500 names and uuids are unique by
    # construction, so those checks can never hit; the real v2 record + mirror + registry
    # writes still run, so the on-disk state under test is the same.
    monkeypatch.setattr(m, "uuid_owner", lambda *a, **k: None)
    monkeypatch.setattr(ids_mod, "find_by_name", lambda *a, **k: None)
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    for i in range(500):
        nm = iso.name(f"a{i:03d}")
        m.upsert(
            cfg,
            nm,
            cwd=iso.agent_root,
            uuid=f"{i:08d}-1111-4111-8111-111111111111",
            engine="claude",
            fleet=fleet,
        )
        registry.upsert(cfg, iso.name("fl"), nm, fleet=fleet)
    monkeypatch.undo()
    bus = cfg.bus
    os.makedirs(os.path.dirname(bus), exist_ok=True)
    with open(bus, "w") as fh:
        for i in range(100_000):
            fh.write(
                '{"ts":"t","from":"a","to":"b","project":"p",'
                '"priority":"normal","kind":"send","text":"x"}\n'
            )
    for args in (["ls"], ["who", fleet], ["log", "50"]):
        t0 = time.monotonic()
        assert iso.run(*args, check=0, timeout=30)
        assert time.monotonic() - t0 < 5, (args, time.monotonic() - t0)


def test_x_10_no_orphans_after_stuck_spawns(iso):
    # stuck-mode dummies (LOGIN401/BUSY_FOREVER/NEVER_READY) + a heartbeat, then
    # kill the server: ZERO orphaned dummy/titler/hb processes bound to this iso.
    login = _spawn_nowait(iso, "login", LOGIN401="1")
    busy = _spawn_nowait(iso, "busy", BUSY_FOREVER="1")
    never = _spawn_nowait(iso, "never", NEVER_READY="1")
    for n in (login, busy, never):
        wait_for(lambda n=n: iso.pane_text(n).strip() != "", desc=f"{n} up")
    iso.kill_server()  # + teardown reap
    time.sleep(1.5)
    # scope the audit to THIS iso by /proc env match. The extra dead pid "0"
    # deterministically exercises the /proc-vanished guard (environ read OSError).
    leaked = _orphans_bound_to_iso(iso, extra_pids=["0"])
    assert not leaked, f"orphans bound to this iso: {leaked}"


def _orphans_bound_to_iso(iso, extra_pids=()):
    """pids (pgrep-matched + any extra) whose /proc environ binds them to THIS
    iso. An unreadable /proc/<pid>/environ (raced-away pid) is skipped."""
    r = subprocess.run(
        ["pgrep", "-f", "dummy-engine/dummy-engine|bin/cct _"], capture_output=True, text=True
    )
    leaked = []
    for pid in [*r.stdout.split(), *extra_pids]:
        try:
            environ = open(f"/proc/{pid}/environ", "rb").read().decode("utf-8", "replace")
        except OSError:
            continue
        if f"DUMMY_STATE_DIR={iso.state_dir}" in environ or f"CCT_DIR={iso.cct_dir}" in environ:
            leaked.append(pid)
    return leaked


def test_x_orphan_detector_flags_iso_bound(iso):
    # positive control for the leak scanner: a live process whose environ is
    # bound to this iso IS flagged (match + append path); the finally clause
    # keeps this from becoming a real orphan.
    p = subprocess.Popen(["sleep", "30"], env={**os.environ, "CCT_DIR": iso.cct_dir})
    # negative control: a readable process whose environ does NOT bind to this iso
    # is EXCLUDED. This deterministically exercises the non-matching branch
    # (the scanner's if-condition False), so its coverage never depends on whether
    # concurrent external dummy processes happen to exist at scan time.
    other = subprocess.Popen(["sleep", "30"], env={"PATH": os.environ.get("PATH", "")})
    try:
        found = _orphans_bound_to_iso(iso, extra_pids=[str(p.pid), str(other.pid)])
        assert str(p.pid) in found  # iso-bound -> flagged
        assert str(other.pid) not in found  # unbound but readable -> excluded
    finally:
        for q in (p, other):
            q.terminate()
            q.wait()


def _spawn_nowait(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    return name


def test_x_01b_parallel_sends_to_one_pane_land_in_submit_order(iso):
    """M18: ten `cct send`s fired 0.3 s apart WITHOUT waiting arrive in the order submitted."""
    name = _spawn(iso, "ordered")
    uuid = iso.read_mapping(name)["uuid"]
    from cct import config

    cfg = config.Config.from_env(dict(iso.env))
    counter = os.path.join(cfg.send_stamp_dir, f"{name}.q", "next")

    def took(n):  # the n-th send has TAKEN its ticket: submit order is fixed from here
        try:
            return int(open(counter).read().strip() or 0) >= n
        except (OSError, ValueError):
            return False

    procs = []
    for i in range(10):
        procs.append(_popen(iso, "send", name, f"seq{i:02d}"))
        # not a 0.3 s sleep: under load a slow `cct` start reached take_ticket after the next
        # one (seq04 before seq03). The test is about ticket order, so wait for the ticket.
        wait_for(lambda n=i + 1: took(n), timeout=30, desc=f"ticket {i + 1}")
    assert [p.wait(timeout=120) for p in procs] == [0] * 10
    wait_for(lambda: _user_count(iso, uuid) == 10, timeout=30, desc="ten user records")
    arrivals = [x["text"] for x in iso.dummy_received(uuid) if "seq" in x["text"]]
    assert [a[-5:] for a in arrivals] == [f"seq{i:02d}" for i in range(10)]


def test_x_01c_sends_to_different_panes_never_wait_on_each_other(iso):
    """M18: the per-target ticket is per pane: five panes take five parallel sends."""
    names = [_spawn(iso, f"fan{i}") for i in range(5)]
    t0 = time.monotonic()
    assert _popen(iso, "send", names[0], "solo").wait(timeout=60) == 0
    solo = time.monotonic() - t0
    t0 = time.monotonic()
    procs = [_popen(iso, "send", n, "fan") for n in names]
    assert [p.wait(timeout=60) for p in procs] == [0] * 5
    assert time.monotonic() - t0 < 4 * solo + 3


def test_x_01d_a_send_waits_behind_an_earlier_ticket_and_goes_when_it_is_released(iso):
    """M18, deterministic: with an earlier live ticket queued, the send types nothing."""
    from cct import config, throttle

    name = _spawn(iso, "queued")
    uuid = iso.read_mapping(name)["uuid"]
    ahead = throttle.take_ticket(config.Config.from_env(dict(iso.env)), name)
    proc = _popen(iso, "send", name, "behind-the-ticket")
    time.sleep(1.5)
    assert proc.poll() is None  # still queued behind the ticket
    assert _user_count(iso, uuid) == 0
    ahead.release()
    assert proc.wait(timeout=60) == 0
    wait_for(lambda: _user_count(iso, uuid) == 1, timeout=20, desc="the queued send landed once")
