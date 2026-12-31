"""W2-CORE — wave-2 coverage audit (KILL/RES-27/ADP-09/NAM-08/MON-13/RP-11/
RSM-17/LOG-03/BKP-06/SPN-13b). Touches certified sections; fix-revert applies."""

import json
import os
import subprocess
import time

import pytest
from conftest import wait_for

from cct.errors import EXIT_BLOCKED, CctError

pytestmark = pytest.mark.integration


def _spawn(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def bus(iso, kind):
    return [json.loads(l) for l in iso.bus_lines() if f'"kind": "{kind}"' in l]


# ── KILL-01..05 ─────────────────────────────────────────────────────────────
def test_kill_01_kill_keeps_mapping_resumable(iso):
    name = _spawn(iso, "killme")
    uuid = iso.read_mapping(name)["uuid"]
    iso.run("kill", name, check=0)
    assert name not in iso.live_sessions()
    assert iso.read_mapping(name)["uuid"] == uuid  # mapping intact
    recs = bus(iso, "kill")
    assert len(recs) == 1 and recs[0]["to"] == name
    iso.run(name, "--detach", check=0)  # resumes
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="resume")
    assert launch["sid"] == uuid


def test_kill_02_kill_nonexistent_clean_error(iso):
    r = iso.run("kill", iso.name("ghost"))
    assert r.returncode != 0 and "no live session" in r.stderr
    assert "Traceback" not in r.stderr


def test_kill_03_self_kill_detached(iso):
    name = _spawn(iso, "selfkill")
    # drive self-kill from inside the session -> detached executor
    iso.run_in(name, "kill", name, check=0)
    wait_for(
        lambda: name not in iso.live_sessions(), timeout=10, desc="self-kill removes the session"
    )
    # the DETACHED executor (_kill-exec) writes the kill record AFTER kill_session — strictly
    # LATER than the session-removal we waited on — so wait for the bus record itself instead
    # of reading it the instant the session vanishes (SND-19-class race, §0).
    wait_for(lambda: bus(iso, "kill"), timeout=8, desc="kill record from detached executor")
    assert bus(iso, "kill")  # logged by the executor


def test_kill_04_grid_viewer_no_member_log(iso, human_caller):
    from cct import lifecycle
    from cct.resolve import World

    grid = iso.name("view-grid")
    iso.raw_session(grid)  # a viewer has no mapping, so its kill is the human's (KILL-06)
    assert lifecycle.kill(iso.cfg, World(iso.cfg), grid) == 0
    assert grid not in iso.live_sessions()
    assert bus(iso, "kill") == []  # viewer kill = no log


# ── RES-27 reserved names (new-spawn-only, grandfathered) ───────────────────
def test_res_27_reserved_names_refused_on_spawn(iso):
    from cct import names
    from cct.errors import CctError

    # the VALIDATOR (choke point) refuses the whole reserved class
    for reserved in ("send", "ls", "kill", "human", "updates", "all", "monitor", "myproj-grid"):
        with pytest.raises(CctError, match=f"'{reserved}' is a reserved name"):
            names.validate_spawn_name(reserved)
    with pytest.raises(CctError, match="'cctt123-x' is a reserved name"):  # cctt prefix (prod)
        names.validate_spawn_name("cctt123-x", test_mode=False)
    # CLI: a hyphenated fresh name ending in -grid (reserved convention) is
    # refused on spawn (bare words become <X>-dev, never verbatim reserved)
    r = iso.run(iso.name("proj") + "-grid", "--detach", "--new")
    assert r.returncode != 0 and "reserved name" in r.stderr
    # rename-TO a reserved name is refused
    live = _spawn(iso, "renamer")
    r2 = iso.run("rename", live, "human")
    assert r2.returncode != 0 and "reserved name" in r2.stderr
    assert live in iso.live_sessions()  # untouched
    # adopt --as a reserved name is refused
    uuid, _ = iso.seed_transcript(iso.agent_root, title="")
    r3 = iso.run("adopt", uuid, "--as", "updates")
    assert r3.returncode != 0 and "reserved name" in r3.stderr


def test_res_27_grandfathered_existing_resolves(iso):
    # a pre-seeded mapping named like a reserved word STILL resolves/resumes
    # (never-lost, CCT_SPEC 1.3) — validation is new-spawn-only. Write the
    # mapping file directly (the reserved name can't go through the cctt- helper).
    repo = iso.repo("gf")
    uuid, _ = iso.seed_transcript(repo)
    mp = os.path.join(iso.cct_dir, "sessions", "updates.json")
    os.makedirs(os.path.dirname(mp), exist_ok=True)
    with open(mp, "w") as fh:
        json.dump(
            {
                "tmux_name": "updates",
                "cwd": repo,
                "uuid": uuid,
                "engine": "claude",
                "model": "",
                "resume_status": "none",
                "project": "",
                "fleet": "",
                "account": "",
                "started_at": 1,
                "tags": [],
            },
            fh,
        )
    # `cct updates` reaches the resolver -> dormant mapping uuid -> RESUME
    # (grandfathered: no reserved refusal on the resume path)
    iso.run("updates", "--detach", check=0, timeout=30)
    launch = wait_for(
        lambda: iso.launch_or_none(uuid, resumed=True), desc="grandfathered reserved-name resumes"
    )
    assert launch["sid"] == uuid


# ── RP-11 attached-client never reaped ──────────────────────────────────────
def test_rp_11_attached_never_reaped(iso):
    from cct.monitor import reap_ok
    from cct.resolve import World

    name = _spawn(iso, "attached")
    import cct.mapping as m

    m.set_fields(iso.cfg, name, uuid="11111111-1111-4111-8111-111111111111")
    # attach a client in the background — needs a controlling tty, so give it
    # a pty (a human looking at the session)
    import pty

    mfd, sfd = pty.openpty()
    p = subprocess.Popen(
        ["tmux", "-L", iso.socket, "attach", "-t", "=" + name],
        env=iso.env,
        stdin=sfd,
        stdout=sfd,
        stderr=sfd,
    )
    os.close(sfd)
    try:
        wait_for(
            lambda: (
                iso.tmux(
                    "display-message", "-p", "-t", f"={name}:", "#{session_attached}"
                ).stdout.strip()
                == "1"
            ),
            desc="client attached",
        )
        assert reap_ok(iso.cfg, World(iso.cfg), name, protect=()) is False
    finally:
        p.terminate()
        os.close(mfd)


# ── RSM-17 corrupt mapping skipped, others restored ─────────────────────────
def test_rsm_17_corrupt_mapping_skipped(iso):
    fleet = iso.name("fl")
    good = _spawn(iso, "fl-good")
    import cct.mapping as m

    m.set_fields(iso.cfg, good, fleet=fleet)
    guuid = iso.read_mapping(good)["uuid"]
    iso.tmux("kill-session", "-t", "=" + good)
    # a corrupt member mapping in the same fleet
    bad = iso.name("fl-bad")
    with open(iso.mapping_path(bad), "w") as fh:
        fh.write("{ CORRUPT JSON >>>")
    r = iso.run("restore", fleet, check=0)
    assert "corrupt mapping" in r.stderr and bad in r.stderr
    assert good in iso.live_sessions()  # good one restored
    wait_for(lambda: iso.launch_or_none(guuid, resumed=True), desc="good resumed")


# ── LOG-03 bus write failure: delivery stands + loud warn ───────────────────
def test_log_03_bus_write_failure_delivery_stands(iso):
    name = _spawn(iso, "logfail")
    uuid = iso.read_mapping(name)["uuid"]
    # make the bus path unwritable (a directory where the file should be)
    os.makedirs(iso.cfg.bus, exist_ok=True)  # bus path is now a dir
    r = iso.run(
        "send",
        name,
        "delivered anyway",
        env={
            "CCT_SEND_SETTLE_TIMEOUT": "8",
            "CCT_SEND_TOTAL_TIMEOUT": "12",
            "CCT_SEND_VERIFY_TIMEOUT": "3",
            "CCT_SEND_TRANSPORT": "scrape",
        },
        timeout=40,
    )
    assert r.returncode == 0  # delivery STANDS
    assert "WARNING" in r.stderr and "bus write failed" in r.stderr
    wait_for(
        lambda: any(x["text"].endswith("delivered anyway") for x in iso.dummy_received(uuid)),
        desc="delivered",
    )


# ── SPN-13b yolo off + corrupt state = OFF ──────────────────────────────────
def test_spn_13b_yolo_off_and_corrupt_failsafe(iso, human_caller):
    from cct import cli

    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    assert iso.run("yolo", "status", check=0).stdout.strip() == "forever"
    iso.run("yolo", "off", check=0)
    assert iso.run("yolo", "status", check=0).stdout.strip() == "off"
    # corrupt state -> treated as OFF (fail-safe)
    with open(os.path.join(iso.cct_dir, "yolo"), "w") as fh:
        fh.write("garbage-not-forever")
    from cct.lifecycle import yolo_forever, yolo_state_corrupt

    assert yolo_forever(iso.cfg) is False  # NOT yolo-on from garbage
    assert yolo_state_corrupt(iso.cfg) is True
    # no yolo file -> not corrupt (holding pin: yolo_state_corrupt is dead in prod since DESLOP-1)
    os.unlink(os.path.join(iso.cct_dir, "yolo"))
    assert yolo_state_corrupt(iso.cfg) is False


def _yolo_rows(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def test_spn_13c_yolo_forever_is_human_only(iso, monkeypatch, capsys):
    from cct import cli, isolation

    path = os.path.join(iso.cct_dir, "yolo")
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    with pytest.raises(CctError, match=r"cct yolo forever: refused: .*inside a cct session") as e:
        cli.cmd_yolo(iso.cfg, ["forever"])
    assert e.value.exit_code == EXIT_BLOCKED
    assert not os.path.exists(path)  # nothing changed
    (row,) = _yolo_rows(iso.cfg)
    assert (row["verb"], row["to"], row["by"], row["verdict"]) == (
        "yolo",
        "forever",
        "agent",
        "refused",
    )
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    assert open(path).read() == "forever\n"
    assert _yolo_rows(iso.cfg)[-1]["verdict"] == "ok"
    # raising it again, and looking, stay open to an agent and are not audited
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "inside a cct session")
    assert cli.cmd_yolo(iso.cfg, ["status"]) == 0
    assert capsys.readouterr().out.strip() == "forever"
    assert cli.cmd_yolo(iso.cfg, ["off"]) == 0
    assert not os.path.exists(path) and len(_yolo_rows(iso.cfg)) == 2


def test_spn_13d_the_real_check_refuses_an_agent_pane(iso):
    r = iso.run_under_server("yolo", "forever", check=EXIT_BLOCKED)
    assert "only the human may do that" in r.stdout + r.stderr
    assert not os.path.exists(os.path.join(iso.cct_dir, "yolo"))


# ── NAM-08 rename while cooking defers /rename ──────────────────────────────
def test_nam_08_rename_while_cooking_defers_tui(iso):
    name = _spawn(iso, "cooker", wait=False, BUSY_FOREVER="1")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="cooking")
    new = iso.name("renamed")
    iso.run("rename", name, new, check=0)
    # surfaces updated IMMEDIATELY even though cooking (tmux + mapping)
    assert new in iso.live_sessions() and name not in iso.live_sessions()
    assert os.path.isfile(iso.mapping_path(new))
    assert iso.read_mapping(new)["tmux_name"] == new
    # NAM-08 core: /rename is NOT injected into the busy input box (deferred to
    # idle). If it weren't deferred, the cooking pane would show a typed /rename.
    import time

    time.sleep(1.5)
    assert "/rename" not in iso.pane_text(new)
    # the busy target is still cooking (never interrupted), and the deferred
    # titler is the shared rename-when-ready machinery (convergence proven by
    # MON-08 drift-heal); here we assert the deferral, not re-prove the titler.
    assert "esc to interrupt" in iso.pane_text(new)


def test_nam_08b_defer_rename_argv_carries_real_name(iso, monkeypatch):
    # AND-CLAUSE completion of NAM-08 (the deferred-titler bug hid in this gap):
    # the deferred child must carry <name> where the dispatcher reads it. cli.main
    # strips `--cct-dir <val>` then reads argv[1] as the name, so the child argv
    # must put <name> BEFORE any flag. Fix-revert: the pre-fix order (--force before
    # name) makes the dispatched argv[1] == '--force' and this assert fails.
    from cct.rename import _defer_rename

    captured = {}
    from cct import lifecycle

    monkeypatch.setattr(
        lifecycle, "_spawn_detached", lambda argv, env: captured.setdefault("argv", argv)
    )
    _defer_rename(iso.cfg, iso.name("realname"))
    cct_argv = captured["argv"][len(lifecycle.helper_argv()) :]  # drop the entry prefix
    ci = cct_argv.index("--cct-dir")
    dispatched = cct_argv[:ci] + cct_argv[ci + 2 :]  # what cli.main dispatches post-strip
    assert dispatched[1] == iso.name("realname")  # the real name, NOT '--force'


def test_nam_08c_deferred_rename_lands_after_idle(iso):
    # The half the original NAM-08 test left unasserted: a session that cooks
    # BRIEFLY then idles must have its deferred /rename actually LAND once idle.
    # Fix-revert: the mis-ordered argv made the deferred child target a session
    # named '--force' -> nothing lands -> this wait_for times out.
    name = _spawn(iso, "briefcook", wait=False, BUSY_SECONDS="3")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="cooking")
    new = iso.name("landed")
    iso.run("rename", name, new, check=0)
    uuid = iso.read_mapping(new)["uuid"]
    wait_for(
        lambda: any(f"/rename {new}" in r["text"] for r in iso.dummy_received(uuid)),
        desc="deferred /rename lands after idle",
        timeout=25,
    )


def test_nam_08d_rename_when_ready_refuses_flaglike_name(iso):
    # The internal _rename-when-ready dispatcher validates its name like a public
    # entrypoint: a flag arriving as the name is a LOUD nonzero refusal, not a
    # silent no-op (RES-23). Fix-revert: drop the validate_name call and a
    # flag-shaped name slips through to a no-op instead of failing.
    r = iso.run("_rename-when-ready", "--cct-dir", iso.cct_dir, "--force", check=None)
    assert r.returncode != 0


# ── BKP-06 backup under active writes ───────────────────────────────────────
def test_bkp_06_backup_under_active_writes(iso):
    import threading

    iso.write_mapping(iso.name("s1"), uuid="22222222-2222-4222-8222-222222222222")
    os.makedirs(iso.cct_dir, exist_ok=True)
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            with open(os.path.join(iso.cct_dir, "messages.jsonl"), "a") as fh:
                fh.write(
                    '{"ts":"t","from":"a","to":"b","project":"p",'
                    f'"priority":"normal","kind":"send","text":"m{i}"}}\n'
                )
            i += 1
            time.sleep(0.005)

    # seed one COMPLETE bus line before the snapshot so the backup's messages.jsonl
    # is deterministically present and non-empty (no pre-first-write race).
    with open(os.path.join(iso.cct_dir, "messages.jsonl"), "a") as fh:
        fh.write(
            '{"ts":"t","from":"a","to":"b","project":"p",'
            '"priority":"normal","kind":"send","text":"seed"}\n'
        )
    th = threading.Thread(target=writer)
    th.start()
    try:
        r = iso.run("backup", env={"CCT_TEST_BACKUP_STAMP": "20260101-000000"}, check=0)
    finally:
        stop.set()
        th.join()
    # snapshot completed; every file in it is crash-consistent (valid to read)
    snap = os.path.join(iso.cct_dir, "backups", "snap-20260101-000000")
    assert os.path.isdir(snap)
    busfile = os.path.join(snap, "messages.jsonl")
    assert os.path.exists(busfile)  # seeded before the snapshot -> always present
    for line in open(busfile):
        json.loads(line)  # crash-consistent: every whole line parses


# ── MON-13 second monitor instance refuses ──────────────────────────────────
def test_mon_13_second_monitor_refuses(iso):
    from cct.monitor import _acquire_monitor_lock

    lock = _acquire_monitor_lock(iso.cfg)  # hold it (instance 1)
    try:
        r = iso.run("monitor", "--once", env={"CCT_REAP": "off"}, timeout=20)
        assert r.returncode != 0
        assert "another monitor is already running" in r.stderr
    finally:
        lock.close()
    # released -> a monitor runs fine again
    assert (
        iso.run("monitor", "--once", env={"CCT_REAP": "off"}, check=None, timeout=20).returncode
        == 0
    )


# ── ADP-09 adopt refuses when transcript is held by a live process ──────────
def test_adp_09_adopt_refuses_open_transcript(iso):
    repo = iso.repo("adoptlock")
    uuid, jf = iso.seed_transcript(repo)
    # a process holding an open fd to the transcript (the suite's fake process tree)
    held = os.path.join(iso.env["CCT_TEST_PROC"], "1", "fd", "3")
    os.symlink(jf, held)
    r = iso.run("adopt", uuid, "--as", iso.name("adopted"))
    assert r.returncode != 0
    assert "OPEN by a live process" in r.stderr
    assert not os.path.isfile(iso.mapping_path(iso.name("adopted")))
    # once released, adopt succeeds
    os.unlink(held)
    assert iso.run("adopt", uuid, "--as", iso.name("adopted"), check=0)


def _title(iso, uuid):
    from cct.transcripts import find_transcript, scan_transcript

    jf = find_transcript(iso.cfg, uuid)
    return scan_transcript(jf)[0] if jf else None


def test_w2_cov_title_helper(iso):
    # _title: a seeded transcript resolves to its custom title; an unknown uuid
    # (find_transcript None) resolves to None (386-389, both ternary arms).
    title = iso.name("t")
    uuid, _jf = iso.seed_transcript(iso.agent_root, title=title)
    assert _title(iso, uuid) == title
    assert _title(iso, "no-such-uuid-0000") is None


def test_rsm_18_one_refused_member_does_not_abort_the_fleet_restore(iso):
    """create_session RAISES for a launch it will not make, and that exception used to escape
    the restore loop: a fleet restored up to its first bad record and stopped, with no line
    saying which members were never attempted. The rest must still come up, the bad one must
    be named, and the exit code must say the restore was partial (rc 3)."""
    fleet = iso.name("fl")
    good = _spawn(iso, "fl-good")
    import cct.mapping as m

    m.set_fields(iso.cfg, good, fleet=fleet)
    guuid = iso.read_mapping(good)["uuid"]
    iso.tmux("kill-session", "-t", "=" + good)
    # a member whose mapping names an engine cct does not know: engines.get refuses it with a
    # usage error at the top of create_session, deterministically and with no tmux involved
    bad = iso.name("fl-bad-engine")
    iso.write_mapping(
        bad, uuid="55555555-5555-4555-8555-555555555555", fleet=fleet, engine="no-such-engine"
    )
    r = iso.run("restore", fleet, check=None)
    assert r.returncode == 3, r.stderr  # partial: loud, not silent, not a traceback
    assert "Traceback" not in r.stderr
    assert f"{bad}: NOT resumed" in r.stderr and "no-such-engine" in r.stderr
    assert "1 FAILED" in r.stderr and bad in r.stderr.split("FAILED")[-1]
    assert "1 resumed" in r.stderr
    assert good in iso.live_sessions()  # the good member still came up
    wait_for(lambda: iso.launch_or_none(guuid, resumed=True), desc="good resumed")
    assert bad not in iso.live_sessions()
