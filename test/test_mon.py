"""MON section — monitor / classify / nudge / title-drift (TEST_SPEC §9)."""

import json
import os
import time

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def monitor(iso, *flags, env=None):
    return iso.run(
        "monitor", "--once", *flags, env={"CCT_REAP": "off", **(env or {})}, check=None, timeout=40
    )


def states(out):
    """Parse '  MARK name  state' lines into {name: state}."""
    d = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] in "●✦✗○·!🔑":
            d[parts[1]] = parts[2]
    return d


def spawn(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def bus(iso, kind):
    return [json.loads(l) for l in iso.bus_lines() if f'"kind": "{kind}"' in l]


# ── MON-01 — classification matrix ──────────────────────────────────────────
def test_mon_01_classification_matrix(iso):
    idle = spawn(iso, "idle")
    cook = spawn(iso, "cook", wait=False, BUSY_FOREVER="1")
    rl = spawn(iso, "rl", wait=False, RATELIMIT="1")
    cap = spawn(iso, "cap", wait=False, USAGE_CAP="1")
    login = spawn(iso, "login", wait=False, LOGIN401="1")
    dlg = spawn(iso, "dlg", wait=False, DIALOG="1")
    for n in (cook, rl, cap, login, dlg):
        wait_for(lambda n=n: iso.pane_text(n).strip() != "", desc=f"{n} output")
    st = states(monitor(iso).stderr)
    assert st[idle] == "idle"
    assert st[cook] == "cooking"
    assert st[rl] == "rate_limited"
    assert st[cap] == "usage_capped"
    assert st[login] == "needs_login"
    assert st[dlg] == "blocked"


def test_mon_02_bottom_row_precedence(iso):
    from cct.engines import classify

    # busy marker on the bottom row wins over a stale ready marker above
    txt = "❯ old prompt\n· Cooking… (esc to interrupt)"
    assert classify("claude", txt) == "cooking"
    # inverse: ready on bottom, stale busy above -> idle
    txt2 = "· Cooking… (esc to interrupt)\n● done\n❯"
    assert classify("claude", txt2) == "idle"


def test_mon_agy_marker_table(iso):
    from cct.engines import classify

    # agy (Google Antigravity) markers (architect authed-TUI obs): idle footer
    # '? for shortcuts', busy footer 'esc to cancel'. Distinct from claude/codex
    # ('esc to interrupt') so a shared tail never cross-classifies.
    assert classify("agy", "welcome\n? for shortcuts") == "idle"
    assert classify("agy", "Generating...\nesc to cancel") == "cooking"
    # bottom-row precedence (MON-02) holds for agy: fresh ready under stale busy -> idle
    assert classify("agy", "esc to cancel\n● done\n? for shortcuts") == "idle"
    # and a stale ready above a fresh busy row -> cooking
    assert classify("agy", "? for shortcuts\nGenerating… (esc to cancel)") == "cooking"


# ── MON-03/04/05/07 — nudge discipline ──────────────────────────────────────
def test_mon_03_rate_limited_needs_two_passes(iso):
    rl = spawn(iso, "rl", wait=False, RATELIMIT="1")
    wait_for(lambda: "limiting" in iso.pane_text(rl), desc="rl up")
    r1 = monitor(iso, "--auto")  # pass 1: cnt=1, no nudge
    assert "nudged" not in r1.stderr
    assert bus(iso, "send") == []
    r2 = monitor(iso, "--auto")  # pass 2: cnt=2, nudge
    assert "nudged" in r2.stderr
    wait_for(lambda: "cleared" in iso.pane_text(rl), desc="nudge landed")


def test_mon_04_one_nudge_per_pass_fleetwide(iso):
    a = spawn(iso, "alpha", wait=False, RATELIMIT="1")
    b = spawn(iso, "bravo", wait=False, RATELIMIT="1")
    for n in (a, b):
        wait_for(lambda n=n: "limiting" in iso.pane_text(n), desc=f"{n}")
    monitor(iso, "--auto")  # both to cnt=1
    r = monitor(iso, "--auto")  # both cnt=2, only ONE nudged
    assert r.stderr.count("nudged") == 1


def test_mon_04b_nudge_cooldown_honored(iso):
    rl = spawn(iso, "rl", wait=False, RATELIMIT="1")
    wait_for(lambda: "limiting" in iso.pane_text(rl), desc="rl")
    monitor(iso, "--auto")
    r2 = monitor(iso, "--auto")
    assert "nudged" in r2.stderr  # first nudge
    # counter reset after nudge + cooldown active -> next passes don't re-nudge
    r3 = monitor(iso, "--auto")
    r4 = monitor(iso, "--auto")
    assert "nudged" not in r3.stderr and "nudged" not in r4.stderr


def test_mon_05_capped_and_login_never_nudged(iso):
    cap = spawn(iso, "cap", wait=False, USAGE_CAP="1")
    login = spawn(iso, "login", wait=False, LOGIN401="1")
    for n in (cap, login):
        wait_for(lambda n=n: iso.pane_text(n).strip() != "", desc=n)
    for _ in range(3):
        r = monitor(iso, "--auto")
        assert "nudged" not in r.stderr
    assert bus(iso, "send") == []


def test_mon_07_non_claude_never_nudged(iso):
    from conftest import DUMMY

    # opencode-engine session that reports rate_limited: never nudged
    name = iso.name("ocrl")
    iso.repo("p")
    iso.setup_fleet_key(iso.name("p"))
    iso.run(
        name,
        "--detach",
        "--engine",
        "opencode",
        "--project",
        iso.name("p"),
        env={"CCT_ENGINE_CMD_OPENCODE": DUMMY, "RATELIMIT": "1"},
        check=0,
    )
    wait_for(lambda: iso.pane_text(name).strip() != "", desc="oc up")
    for _ in range(3):
        r = monitor(iso, "--auto")
        assert "nudged" not in r.stderr


# ── MON-06 — needs_login alert + cooldown + re-alert ────────────────────────
def test_mon_06_needs_login_dm_cooldown_realert(iso):
    login = spawn(iso, "login", wait=False, LOGIN401="1")
    wait_for(lambda: "login" in iso.pane_text(login).lower(), desc="401")
    monitor(iso)  # first: one dm
    dms = bus(iso, "dm")
    assert len(dms) == 1
    assert dms[0]["to"] == "human" and dms[0]["priority"] == "high"
    assert "LOGIN NEEDED" in dms[0]["text"]
    monitor(iso)  # within cooldown: no new dm
    assert len(bus(iso, "dm")) == 1
    login_state = os.path.join(iso.cct_dir, "monitor", login + ".login")
    assert os.path.isfile(login_state)

    # recovery: USER re-logs-in, the session resumes HEALTHY (idle) -> state clears
    iso.tmux("kill-session", "-t", "=" + login)
    iso.run(login, "--detach", check=0)  # resume, no LOGIN401 -> idle
    iso.wait_ready(login)
    monitor(iso)
    assert not os.path.isfile(login_state)  # cleared on recovery
    assert len(bus(iso, "dm")) == 1  # no new alert on recovery

    # a NEXT 401 re-alerts even inside the 30-min window (state was cleared)
    iso.tmux("kill-session", "-t", "=" + login)
    iso.run(login, "--detach", env={"LOGIN401": "1"}, check=0)
    wait_for(lambda: "login" in iso.pane_text(login).lower(), desc="re-401")
    monitor(iso)
    assert len(bus(iso, "dm")) == 2  # re-alerted


# ── MON-08/09 — title-drift heal ────────────────────────────────────────────
def test_mon_08_title_drift_heals_after_two_stable_passes(iso):
    old = spawn(iso, "drift-old")
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("drift-new")
    # simulate a bare in-TUI /rename: transcript gets a new customTitle
    iso.tmux("send-keys", "-t", f"={old}:", "-l", f"/rename {new}")
    iso.tmux("send-keys", "-t", f"={old}:", "Enter")
    wait_for(lambda: f"Renamed to: {new}" in iso.pane_text(old), desc="renamed in TUI")

    now = time.time()
    monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})  # pass 1: record drift, no act
    assert old in iso.live_sessions() and new not in iso.live_sessions()
    # pass 2, >= stable window later: reconcile
    monitor(iso, env={"CCT_TEST_MON_NOW": str(now + 30)})
    assert new in iso.live_sessions()
    assert old not in iso.live_sessions()
    assert os.path.isfile(iso.mapping_path(new))
    assert not os.path.isfile(iso.mapping_path(old))
    heals = bus(iso, "rename")
    assert any(new in h["text"] for h in heals)
    # #50-B D3: the heal is COSMETIC — identity linkage rode through unbroken
    # (same conversation, same record; only the name field moved)
    m = iso.read_mapping(new)
    assert m["uuid"] == uuid
    assert m["cct_uuid"] == iso.find_id_record(new)[0]["cct_uuid"]
    assert iso.find_id_record(old) == []


def test_mon_08b_single_pass_flap_no_action(iso):
    old = spawn(iso, "flap-old")
    new = iso.name("flap-new")
    iso.tmux("send-keys", "-t", f"={old}:", "-l", f"/rename {new}")
    iso.tmux("send-keys", "-t", f"={old}:", "Enter")
    wait_for(lambda: f"Renamed to: {new}" in iso.pane_text(old), desc="renamed")
    monitor(iso)  # ONE pass only
    assert old in iso.live_sessions()  # no rename yet
    assert new not in iso.live_sessions()


def test_mon_09_drift_collision_skips(iso):
    old = spawn(iso, "col-old")
    new = iso.name("col-new")
    iso.raw_session(new)  # NEW already a live session
    iso.tmux("send-keys", "-t", f"={old}:", "-l", f"/rename {new}")
    iso.tmux("send-keys", "-t", f"={old}:", "Enter")
    wait_for(lambda: f"Renamed to: {new}" in iso.pane_text(old), desc="renamed")
    now = time.time()
    monitor(iso, env={"CCT_TEST_MON_NOW": str(now)})
    r = monitor(iso, env={"CCT_TEST_MON_NOW": str(now + 30)})
    assert "SKIPPED" in r.stderr
    assert old in iso.live_sessions()  # untouched
    assert iso.read_mapping(old)["tmux_name"] == old


# ── MON-10 — grid excluded ──────────────────────────────────────────────────
def test_mon_10_grid_excluded(iso):
    idle = spawn(iso, "idle")
    grid = iso.name("view-grid")
    iso.raw_session(grid)
    st = states(monitor(iso).stderr)
    assert idle in st
    assert grid not in st  # never classified


# ── MON-11 — survives tmux server death mid-run ─────────────────────────────
def test_mon_11_survives_server_death(iso):
    spawn(iso, "victim")
    iso.tmux("kill-server")  # server gone before the pass
    r = monitor(iso)
    assert r.returncode == 0  # clean, no traceback
    assert "Traceback" not in r.stderr


# ── MON-12 — state under MON_DIR only ───────────────────────────────────────
def test_mon_12_state_under_mon_dir_only(iso):
    rl = spawn(iso, "rl", wait=False, RATELIMIT="1")
    login = spawn(iso, "login", wait=False, LOGIN401="1")
    for n in (rl, login):
        wait_for(lambda n=n: iso.pane_text(n).strip() != "", desc=n)
    monitor(iso, "--auto")
    mon_dir = os.path.join(iso.cct_dir, "monitor")
    files = os.listdir(mon_dir)
    assert any(f.endswith(".cnt") for f in files)
    assert any(f.endswith(".login") for f in files)
    # nothing stray landed outside MON_DIR (sessions dir holds only mappings +
    # the #50-A identity-v2 store subdir + the FED-E identity journal, both deliberate
    # ids/-style siblings)
    for f in os.listdir(os.path.join(iso.cct_dir, "sessions")):
        assert f in ("ids", "journal") or f.endswith(".json") or f.endswith(".json.lock")
