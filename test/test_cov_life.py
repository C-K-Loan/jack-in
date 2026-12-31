"""QA-03 branch-coverage grind for the `life` cluster.

Closes the residual line/branch gaps in lifecycle / heartbeat / accounts /
fleet / peek / tmuxctl that the section suites (test_rsm/test_hb/test_acc/
test_flt/test_pk_log) leave open. Every gap here is reached by a real (or
fault-injected) scenario — no race branch is pragma'd. X-07: every created name
goes through iso.name(...); everything stays on the isolated socket/sandbox.
"""

import io
import json
import os
import time
import types

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


# ── shared helpers ──────────────────────────────────────────────────────────
def spawn(iso, suffix):
    """A ready, detached dummy session; returns (name, uuid)."""
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    return name, iso.read_mapping(name)["uuid"]


def seed_dormant(iso, suffix, **fields):
    """Mapping + matching transcript for a dormant claude-shaped session."""
    name = iso.name(suffix)
    cwd = fields.pop("cwd", iso.agent_root)
    uuid, _ = iso.seed_transcript(cwd)
    iso.write_mapping(name, uuid=uuid, cwd=cwd, **fields)
    return name, uuid


# ════════════════════════════════════════════════════════════════════════════
# lifecycle.py
# ════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("engine", ["claude", "codex", "opencode", "agy"])
def test_life_resume_recorded_cwd_gone_refuses(iso, engine):
    # RELOC-18: every engine refuses before starting or writing any resume metadata.
    name = iso.name("gonecwd")
    gone = os.path.join(iso.agent_root, "vanished-subdir")  # never created
    uuid, _ = iso.seed_transcript(gone)  # transcript lives under projects/, cwd is bogus
    iso.write_mapping(name, uuid=uuid, cwd=gone, engine=engine)
    before = iso.read_mapping(name)
    r = iso.run(name, "--detach", check=1)
    assert "recorded cwd" in r.stderr and "is gone" in r.stderr
    assert gone in r.stderr
    assert "cct relocate <old> <new>" in r.stderr and "--cwd <dir>" in r.stderr
    assert iso.tmux("has-session", "-t", name).returncode != 0
    assert iso.launch_or_none(uuid) is None
    assert iso.read_mapping(name) == before


def test_life_resume_explicit_cwd_overrides_gone_record_and_is_saved(iso):
    # RELOC-19: an explicit cwd wins on resume and the writer persists it on both surfaces.
    from cct import ids, mapping

    name = iso.name("override-cwd")
    gone = os.path.join(iso.agent_root, "gone")
    target = iso.repo("resume-target")
    uuid, _ = iso.seed_transcript(target)
    iso.write_mapping(name, uuid=uuid, cwd=gone, engine="claude")
    iso.run(name, "--detach", "--cwd", target, check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="override resume launch")
    assert launch["resumed"] and launch["cwd"] == target
    assert iso.read_mapping(name)["cwd"] == target
    assert mapping.load(iso.cfg, name)["cwd"] == target
    assert ids.find_by_name(iso.cfg, name)["cwd"] == target


def test_life_no_engine_override_no_notice(iso):
    # 239->242: eng.override(cfg) is falsy -> the "engine cmd overridden" notice
    # is skipped. The harness always overrides claude, so drop the override and
    # resolve `claude` via a PATH shim to the dummy instead.
    from conftest import DUMMY

    shim = os.path.join(iso.state_dir, "shim")
    os.makedirs(shim, exist_ok=True)
    os.symlink(DUMMY, os.path.join(shim, "claude"))
    name = iso.name("noover")
    r = iso.run(
        name,
        "--detach",
        "--new",
        env={"CCT_ENGINE_CMD_CLAUDE": "", "PATH": shim + os.pathsep + iso.env["PATH"]},
        check=0,
    )
    assert "engine cmd overridden" not in r.stderr  # the false branch of `if ov:`
    iso.wait_ready(name)  # the shimmed dummy really booted


def test_life_rename_when_ready_blank_brief_not_injected(iso):
    # 337->342: a pending --brief that is whitespace-only is consumed (unlinked)
    # but NEVER sent (brief.strip() is empty).
    name, uuid = spawn(iso, "blankbrief")
    bp = os.path.join(iso.cct_dir, "briefs", name + ".txt")
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    with open(bp, "w", encoding="utf-8") as fh:
        fh.write("   \n")  # whitespace only
    iso.run("_rename-when-ready", "--cct-dir", iso.cct_dir, name, check=0)
    assert not os.path.isfile(bp)  # consumed exactly once (FLT-08)
    time.sleep(0.5)
    texts = [rec["text"] for rec in iso.dummy_received(uuid)]
    assert not any(t.strip() == "" for t in texts)  # blank body never delivered


def test_life_agy_trust_gate_auto_accepts(iso, monkeypatch):
    # 341/345-348: rename_when_ready auto-accepts agy's first-run trust modal
    # (sends Enter the moment it appears), then proceeds to ready. Synthetic
    # in-process driver — the real accept runs in a detached titler whose
    # subprocess coverage is timing-flaky, so per the determinism rule we mock
    # the race (booting -> trust modal -> ready) rather than chase the subprocess.
    from cct import lifecycle

    sends = []

    class _Tmux:
        def __init__(self):
            self.n = 0

        def has_session(self, name):
            return True

        def capture_pane(self, name, scrollback=None):
            # first capture shows the trust modal; every capture after the
            # accept shows the idle footer (the modal is dismissed).
            self.n += 1
            if self.n == 1:
                return "Do you trust the contents of this project?"
            return "? for shortcuts"

        def send_enter(self, name):
            sends.append(name)

    class _World:
        tmux = _Tmux()

        def mapping(self, name):
            return {"engine": "agy"}

    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)
    name = iso.name("agytrust")
    assert lifecycle.rename_when_ready(iso.cfg, _World(), name) == 0
    assert sends == [name]  # the trust modal was auto-accepted exactly once


def test_life_wait_ready_marker_found_then_timeout(iso, monkeypatch):
    # _wait_ready_marker (switch-in-place non-self wait): returns when the ready
    # marker appears, and exits cleanly on deadline if it never does. Synthetic
    # drivers cover both branches deterministically (no real sleeps/wall-clock).
    from cct import engines, lifecycle, monitor

    eng = engines.ENGINES["claude"]
    monkeypatch.setattr(lifecycle.time, "sleep", lambda *_a, **_k: None)

    class _FoundTmux:
        def __init__(self):
            self.n = 0

        def capture_pane(self, name, scrollback=None):
            self.n += 1
            return "booting…" if self.n == 1 else "❯ ready"

        def has_session(self, name):
            return True

    class _FoundWorld:
        tmux = _FoundTmux()

    assert lifecycle._wait_ready_marker(iso.cfg, _FoundWorld(), eng, iso.name("wr")) is None

    # timeout: never ready -> the while-deadline exits. Mock monotonic so the
    # deadline is crossed on the 2nd loop check (no real waiting).
    ticks = iter([0.0, 0.0, 1e9])  # deadline calc, 1st check (<), 2nd check (>=)
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: next(ticks))

    class _NeverTmux:
        def capture_pane(self, name, scrollback=None):
            return "still loading"

        def has_session(self, name):
            return True

    class _NeverWorld:
        tmux = _NeverTmux()

    monkeypatch.setattr(monitor, "classify", lambda *_a: "cooking")  # deadline -> what it shows
    assert lifecycle._wait_ready_marker(iso.cfg, _NeverWorld(), eng, iso.name("wr2")) == "cooking"


def test_tmuxctl_respawn_pane_variants(iso, monkeypatch):
    # respawn_pane: -c is added only when cwd is given, and a non-zero tmux exit
    # raises. Fake `run` so both branches + the raise are covered in-process.
    from cct.errors import CctError
    from cct.tmuxctl import Tmux

    t = Tmux(iso.cfg)
    seen = []

    class _Ok:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(t, "run", lambda *a: (seen.append(a), _Ok())[1])
    t.respawn_pane("x", "cmd")  # no cwd -> no -c
    assert "-c" not in seen[-1]
    t.respawn_pane("x", "cmd", cwd="/d")  # cwd -> -c /d
    assert "-c" in seen[-1] and "/d" in seen[-1]

    class _Err:
        returncode = 1
        stderr = "boom"

    monkeypatch.setattr(t, "run", lambda *a: _Err())
    with pytest.raises(CctError, match="respawn-pane"):
        t.respawn_pane("x", "cmd")


def test_life_switch_self_precheck_vanished(iso, monkeypatch):
    # switch SELF pre-check: the pane vanished between argv-resolution and the
    # durable write -> refuse (no stale label). Synthetic: has_session True (argv
    # resolution) then False (pre-check).
    from cct import lifecycle
    from cct.errors import CctError

    name = iso.name("vanish")

    class _Tmux:
        def __init__(self):
            self.n = 0

        def set_session_env(self, _n, _k, _v):
            """#40 token transport — inert here (real tmux no-ops on a dead session)."""

        def has_session(self, _n):
            self.n += 1
            return self.n == 1  # True first (argv), False on the pre-check

        def display(self, _n, _fmt):
            return "claude"  # its start command: no sandbox, no scope

    class _World:
        tmux = _Tmux()

        cfg = iso.cfg

        def mapping(self, _n):
            return {"engine": "claude", "uuid": "u123", "cwd": iso.agent_root}

        def live_names(self):
            return []

    # SND-ATTR-FALLBACK: switch reads the VERDICT now, so the stub moves with it —
    # patching the old name-only helper would leave the real walk running against a
    # stub tmux that has no run().
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *_a: (name, lifecycle.SELF_RESOLVED))
    with pytest.raises(CctError, match="vanished"):
        lifecycle.switch(iso.cfg, _World(), name, "a")


def test_life_spawn_relauncher_carries_account(iso, monkeypatch):
    # the detached relauncher forwards --account when given one (reachable via
    # the _relaunch CLI; the switch-self path no longer routes here post-in-place).
    from cct import lifecycle

    captured = {}

    monkeypatch.setattr(
        lifecycle, "_spawn_detached", lambda argv, env: captured.setdefault("argv", argv)
    )
    lifecycle._spawn_detached_relauncher(iso.cfg, iso.name("rl"), account="b")
    assert "--account" in captured["argv"] and "b" in captured["argv"]


def test_life_kill_and_wait_times_out(iso):
    # 389-390: kill issued but the session refuses to die within the timeout.
    from cct import lifecycle

    class _StuckTmux:
        def kill_session(self, name):
            return True

        def has_session(self, name):
            return True  # never goes away

    class _StuckWorld:
        tmux = _StuckTmux()

    assert lifecycle._kill_and_wait(_StuckWorld(), iso.name("stuck"), timeout=0.4) is False


def test_life_restart_no_uuid_refused(iso):
    # 404: a mapping with no recorded uuid cannot be restarted.
    name = iso.name("noid")
    iso.write_mapping(name, uuid="")
    r = iso.run("restart", name)
    assert r.returncode != 0
    assert "no recorded uuid" in r.stderr and "Traceback" not in r.stderr


def test_life_switch_no_uuid_refused(iso):
    # 447: switch refuses a claude mapping that has no uuid yet.
    name = iso.name("switchnoid")
    iso.write_mapping(name, uuid="", engine="claude")
    r = iso.run("switch", name, "b")
    assert r.returncode != 0
    assert "no recorded uuid yet" in r.stderr


def test_life_switch_to_default_account(iso):
    # 448->454: switching to a DEFAULT account ('a') skips the creds check.
    name, uuid = seed_dormant(iso, "switchdefault", account="b")
    r = iso.run("switch", name, "a", check=0)
    assert "account 'a'" in r.stderr  # reached the print at 454
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="switch resume")
    assert launch["resumed"] and launch["sid"] == uuid  # same transcript resumed
    assert "CLAUDE_CONFIG_DIR" not in launch["env"]  # 'a' == no account env


def test_life_relaunch_missing_mapping_returns_3(iso):
    # 472: _relaunch on a name with no mapping (or no uuid) exits 3.
    r = iso.run("_relaunch", "--cct-dir", iso.cct_dir, iso.name("ghost"))
    assert r.returncode == 3


def test_life_relaunch_kill_timeout_returns_3(iso, monkeypatch):
    # 476-477: the detached relauncher gives up (exit 3) if the kill never lands.
    from cct import lifecycle

    class _World:
        tmux = None
        cfg = iso.cfg

        def mapping(self, name):
            return {"uuid": "11111111-1111-4111-8111-111111111111"}

        def live_names(self):
            return []

    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *a, **k: False)
    assert lifecycle.relaunch(iso.cfg, _World(), iso.name("relaunchee")) == 3


def test_life_kill_exec_refuses_a_session_with_no_mapping(iso):
    # KILL-06: any caller can run the hidden verb, so it only ever kills a mapped session.
    gname = iso.name("fleeting-grid")
    iso.raw_session(gname)
    r = iso.run("_kill-exec", "--cct-dir", iso.cct_dir, gname, check=None)
    assert r.returncode != 0 and "no cct mapping" in r.stderr
    assert gname in iso.live_sessions()
    assert not any('"to": "' + gname + '"' in ln for ln in iso.bus_lines())  # no log


def test_life_restore_by_tag(iso):
    # 580-581: restore selects members by tag match.
    fleet = iso.name("tagfleet")
    keep, ku = seed_dormant(iso, "keeper", fleet=fleet, tags=["urgent"])
    skip, su = seed_dormant(iso, "chiller", fleet=fleet, tags=["chill"])
    iso.run("restore", "--tag", "urgent", check=0)
    wait_for(lambda: iso.launch_or_none(ku), desc="tagged member resumed")
    assert keep in iso.live_sessions()
    assert iso.launch_or_none(su) is None  # untagged member never launched
    assert skip not in iso.live_sessions()


def test_life_restore_skips_foreign_fleet_and_no_uuid(iso):
    # 582->571 (foreign fleet -> continue) + 598-600 (matched but no uuid -> skip)
    fleet = iso.name("realfleet")
    good, gu = seed_dormant(iso, "goodmember", fleet=fleet)
    seed_dormant(iso, "foreigner", fleet=iso.name("otherfleet"))  # different fleet
    nouuid = iso.name("uuidless")
    iso.write_mapping(nouuid, fleet=fleet, uuid="")  # in-fleet but unresumable
    r = iso.run("restore", fleet, check=0)
    wait_for(lambda: iso.launch_or_none(gu), desc="good member resumed")
    assert good in iso.live_sessions()
    assert "no uuid recorded" in r.stderr  # the uuid-less member was skipped
    assert nouuid not in iso.live_sessions()


# ════════════════════════════════════════════════════════════════════════════
# heartbeat.py
# ════════════════════════════════════════════════════════════════════════════
def test_hb_pid_alive_nonpositive():
    # 69: a zero/negative pid is never alive.
    from cct.heartbeat import _pid_alive

    assert _pid_alive(0) is False
    assert _pid_alive(-5) is False


def test_hb_kill_existing_zero_pid(iso, monkeypatch):
    # 82->85: a state file with pid<=0 -> no signal sent, state still unlinked.
    from cct import heartbeat
    from cct.heartbeat import _state

    signalled = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    name = iso.name("hbzero")
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(_state(iso.cfg, name), "w") as fh:
        json.dump({"pid": 0, "message": "x"}, fh)
    heartbeat._kill_existing(iso.cfg, name)
    assert signalled == []  # pid<=0 -> os.kill never invoked
    assert not os.path.isfile(_state(iso.cfg, name))  # state still removed


def test_hb_start_not_in_tmux(iso):
    # 93: heartbeat start needs a self target (must run inside tmux).
    r = iso.run("heartbeat", "hi", "1s", "10s")
    assert r.returncode != 0 and "not inside tmux" in r.stderr


def test_hb_start_blank_message_refused(iso):
    # 98: a blank message is refused.
    name, _ = spawn(iso, "hbblank")
    r = iso.run_in(name, "heartbeat", "   ", "1s", "10s")
    assert r.returncode != 0 and "message required" in r.stderr


def test_hb_stop_not_in_tmux(iso):
    # 181: heartbeat --stop needs a self target too.
    r = iso.run("heartbeat", "--stop")
    assert r.returncode != 0 and "not inside tmux" in r.stderr


def test_hb_stop_when_none_active(iso):
    # 184-185: --stop inside a session with no heartbeat is a friendly no-op.
    name, _ = spawn(iso, "hbnone")
    r = iso.run_in(name, "heartbeat", "--stop", check=0)
    assert "no active heartbeat" in r.stderr


def test_hb_list_no_dir_empty(iso):
    # 200-201 (listdir OSError) + 218 (no heartbeats message)
    r = iso.run("heartbeat", "--list", check=0)
    assert "no active heartbeats" in r.stderr


def test_hb_list_skips_nonjson_and_nondict(iso):
    # 204 (non-.json skip) + 207 (non-dict json skip)
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.hb_dir, "notes.txt"), "w") as fh:
        fh.write("ignore me")
    with open(os.path.join(iso.cfg.hb_dir, "bad.json"), "w") as fh:
        fh.write("[1, 2, 3]")  # valid json, not a dict
    real = iso.name("realhb")
    with open(os.path.join(iso.cfg.hb_dir, real + ".json"), "w") as fh:
        json.dump({"pid": 2_000_000_000, "interval_s": 1, "duration_s": 60}, fh)
    r = iso.run("heartbeat", "--list", check=0)
    assert real in r.stdout and "stale" in r.stdout


def test_hb_status_expired_prints_nothing(iso):
    # 237: a live-pid heartbeat whose window already elapsed prints nothing.
    from cct.heartbeat import _state

    name = iso.name("hbexpired")
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(_state(iso.cfg, name), "w") as fh:
        # our own (alive) pid, but started_at+duration is far in the past
        json.dump({"pid": os.getpid(), "started_at": 0, "duration_s": 1}, fh)
    r = iso.run("_hb-status", name, check=0)
    assert r.stdout.strip() == ""


def _hb_status_str(iso, monkeypatch, now, **state):
    """Drive hb_status with a FIXED state + controlled `now` (no wall-clock flake) -> its string."""
    from cct import heartbeat
    from cct.heartbeat import _state
    from cct.resolve import World

    name = iso.name("hbfmt")
    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(_state(iso.cfg, name), "w") as fh:
        json.dump({"pid": os.getpid(), **state}, fh)
    monkeypatch.setattr(heartbeat.time, "time", lambda: now)
    buf = io.StringIO()
    heartbeat.hb_status(iso.cfg, World(iso.cfg), name, out=buf)
    return buf.getvalue()


def test_tmx_03_hb_status_byte_matches_cct1_format(iso, monkeypatch):
    # TMX-03 [C]: _hb-status byte-matches cct1's '♥ <to-next-beat> ↻<interval> · <total>'. Proven
    # DETERMINISTICALLY (architect: a live capture ticks every second -> flaky): fixed state at a
    # controlled `now` -> the exact COMPUTED string, never a wall-clock snapshot.
    t0 = 1_000_000
    s = _hb_status_str(iso, monkeypatch, t0 + 2, started_at=t0, interval_s=1800, duration_s=28800)
    assert (
        s == "♥ 29m58s ↻30m · 7h59m\n"
    )  # the cct1 golden, computed (nxt=1798, iv=1800, rem=28798)


def test_tmx_03_hb_status_no_duration_omits_tail(iso, monkeypatch):
    # duration_s=0 -> no expiry, no ' · <total>' tail: just '♥ <nxt> ↻<iv>'.
    t0 = 1_000_000
    s = _hb_status_str(iso, monkeypatch, t0 + 2, started_at=t0, interval_s=1800, duration_s=0)
    assert s == "♥ 29m58s ↻30m\n" and " · " not in s


def test_tmx_03_hb_status_zero_interval(iso, monkeypatch):
    # interval_s=0 -> nxt clamps to 0 (no divide), duration_s=0 -> no tail: '♥ 0s ↻0s'.
    s = _hb_status_str(iso, monkeypatch, 1_000_000, started_at=0, interval_s=0, duration_s=0)
    assert s == "♥ 0s ↻0s\n"


def test_tmx_03_hb_fmt_branches():
    # _hb_fmt byte-fidelity across every branch of cct1's fmt().
    from cct.heartbeat import _hb_fmt

    assert _hb_fmt(7200) == "2h"  # exact hours
    assert _hb_fmt(7260) == "2h1m"  # hours + minutes
    assert _hb_fmt(1800) == "30m"  # exact minutes
    assert _hb_fmt(1798) == "29m58s"  # minutes + seconds
    assert _hb_fmt(45) == "45s"  # seconds only


# ════════════════════════════════════════════════════════════════════════════
# accounts.py
# ════════════════════════════════════════════════════════════════════════════
def test_acc_add_correct_symlink_when_creds_present(iso):
    # symlink already points at the shared store -> no repair; creds present -> "already has creds"
    # (engine-generic accounts.py no longer copies settings.json — that claude-only step was
    # dropped in the ACC-07..11 generalization).
    iso.setup_account("b")  # correct projects symlink + creds
    r = iso.run("account", "add", "b", check=0)
    assert "already has creds" in r.stderr
    assert "repaired" not in r.stderr  # correct symlink -> no repair


def test_acc_ensure_symlink_leaves_a_real_directory(iso):
    # accounts._ensure_symlink must NOT clobber a REAL directory sitting where the shared-subpath
    # link goes: only symlinks / non-dirs are repaired.
    from cct import accounts
    from cct.errors import CctError

    d = iso.claude_dir + "-c"
    realdir = os.path.join(d, "projects")
    os.makedirs(realdir)  # a real 'projects' dir (NOT a symlink), realpath != the shared store
    with pytest.raises(CctError, match="is a real directory"):  # said, not passed over
        accounts.add(iso.cfg, None, "c", out=io.StringIO())
    assert os.path.isdir(realdir) and not os.path.islink(realdir)  # left intact, never unlinked


def test_acc_add_swallows_oserror(iso):
    # 56-57 (repair unlink fails) + 65-66 (settings copy fails): both OSErrors
    # are swallowed, add still returns 0.
    from cct import accounts

    d = iso.claude_dir + "-ro"
    os.makedirs(d, exist_ok=True)
    os.symlink("/tmp/wrong-target-xyz", os.path.join(d, "projects"))  # needs repair
    with open(os.path.join(iso.claude_dir, "settings.json"), "w") as fh:
        fh.write("{}")
    os.chmod(d, 0o500)  # read-only dir: unlink + settings write both raise
    said = io.StringIO()
    try:
        rc = accounts.add(iso.cfg, None, "ro", out=said)
    finally:
        os.chmod(d, 0o700)
    # the account is added; only its transcript-keeping setting could not be written, and says so
    assert rc == accounts.EXIT_FAILED and "left as it is" in said.getvalue()
    assert not os.path.isfile(os.path.join(d, "settings.json"))  # copy really failed


def test_acc_ls_parent_missing(iso):
    # os.listdir(parent) raising OSError -> empty account list (still exits 0, prints the header).
    from cct.config import Config

    cfg = Config.from_env(
        {**iso.env, "CCT_CLAUDE_DIR": os.path.join(iso.state_dir, "no", "such", "claude")}
    )
    from cct import accounts

    buf = io.StringIO()
    rc = accounts.ls(cfg, None, out=buf)
    assert rc == 0 and "claude accounts:" in buf.getvalue()  # engine-generic header (lowercased)


def test_acc_ls_skips_non_dir_and_shows_fleet_map(iso):
    # 94 (sibling that isn't a dir -> skip) + 103-105 (fleet->account map printed)
    iso.setup_account("b")
    with open(iso.claude_dir + "-notadir", "w") as fh:  # basename starts with 'claude-'
        fh.write("x")
    iso.run("account", "set-fleet", iso.name("grove"), "b", check=0)
    out = iso.run("account", "ls", check=0).stdout
    assert "fleet → account map" in out
    assert iso.name("grove") in out and "→ b" in out
    assert "notadir" not in out  # the non-dir sibling was skipped


def test_acc_set_fleet_requires_both_args(iso):
    # 114: set_fleet refuses an empty fleet/account (CLI-unreachable guard).
    from cct import accounts
    from cct.errors import CctError

    with pytest.raises(CctError, match="account set-fleet <fleet>"):
        accounts.set_fleet(iso.cfg, None, "", "b")


# ════════════════════════════════════════════════════════════════════════════
# fleet.py
# ════════════════════════════════════════════════════════════════════════════
def test_flt_register_not_in_tmux(iso):
    # 47: register must run from inside a tmux-hosted agent.
    r = iso.run("register", "status here", "--project", iso.name("grove"))
    assert r.returncode != 0 and "not inside a tmux session" in r.stderr


def test_flt_register_recovers_uuid_from_title(iso):
    # 55-57 (uuid recovered from a matching transcript title) + 92->94 (no fleet
    # set -> the set-@fleet option is skipped).
    proj = iso.name("regproj")
    repo = iso.repo("regproj")
    name = iso.name("regproj-dev")
    uuid, _ = iso.seed_transcript(repo, title=name)  # title == session name
    iso.raw_session(name, "sleep 300")  # a live session for self-detection
    iso.write_mapping(name, uuid="", engine="claude")  # mapping lacks the uuid
    r = iso.run_in(name, "register", "recovering", "--project", proj, cwd=repo, check=0)
    assert f"id={uuid}" in r.stderr  # recovered
    assert "fleet=" + proj in r.stderr  # fleet_now empty -> defaulted to project


def test_flt_register_no_title_match_keeps_unknown(iso):
    # 56->59: the uuid-recovery lookup finds no (exactly-one) title match, so the
    # uuid stays unknown. Also re-exercises 92->94 (no fleet -> @fleet unset).
    proj = iso.name("norecov")
    repo = iso.repo("norecov")
    name = iso.name("norecov-dev")
    iso.raw_session(name, "sleep 300")  # live, for self-detection
    iso.write_mapping(name, uuid="", engine="claude")  # no uuid, no transcript
    r = iso.run_in(name, "register", "no id", "--project", proj, cwd=repo, check=0)
    assert "id=unknown" in r.stderr  # recovery found nothing


def test_flt_register_also_extra_repo(iso):
    # 71: --also registers into an additional repo.
    from cct import registry

    proj = iso.name("mainrepo")
    repo = iso.repo("mainrepo")
    extra = iso.name("extrarepo")
    iso.repo("extrarepo")
    name = iso.name("mainrepo-dev")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    iso.run_in(name, "register", "wide", "--project", proj, "--also", extra, cwd=repo, check=0)
    d = registry.load(iso.cfg, extra) or {}
    assert any(e.get("name") == name for e in d.get("agents", {}).values())


def test_flt_register_not_live_skips_fleet_option(iso):
    # 92->94: the @fleet tmux option is set only when the session is live. A
    # (fault-injected) not-live self-register skips it — set_option asserts if hit.
    import subprocess

    from cct import fleet
    from cct.config import Config

    proj = iso.name("optless")
    repo = iso.repo("optless")
    name = iso.name("optless-dev")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111", engine="claude")

    class _Tmux:
        # only self_session_name asks this on the not-live path (this process is the pane's);
        # set_option is deliberately absent so a regression that took the live arc would
        # AttributeError (falsifiability built in).
        def run(self, *args, check=False):
            return subprocess.CompletedProcess(args, 0, f"|{os.getpid()}|{name}\n", "")

        def trusted_panes(self, name):
            return self.run().stdout

    class _World:
        tmux = _Tmux()

        def cwd(self):
            return repo

        def has_live(self, n):
            return False

    cfg = Config.from_env(iso.env)
    assert fleet.register(cfg, _World(), "working", project=proj) == 0


def test_flt_grid_all_live_multi_member(iso):
    # 315->319 (no dormant -> skip the 'skipping' notice) + 341 (split-window for
    # the 2nd+ live member).
    fleet = iso.name("gridfleet")
    target = iso.name("gridfleet")
    iso.repo("gridfleet")
    a = iso.name("gridfleet-dev")
    b = iso.name("gridfleet-ops")
    for n in (a, b):
        iso.run(n, "--detach", "--new", "--fleet", fleet, check=0)
        iso.wait_ready(n)
        iso.run_in(n, "register", "w", "--project", target, "--fleet", fleet, check=0)
    r = iso.run("grid", target, check=0)
    gname = target + "-grid"
    assert gname in iso.live_sessions()
    assert "skipping" not in r.stderr  # no dormant members (315->319)
    panes = iso.tmux("list-panes", "-t", "=" + gname).stdout.splitlines()
    assert len(panes) == 2  # split-window ran for the 2nd live member (341)


def test_flt_grid_no_live_members_refused(iso):
    # 320: grid refuses when every member is dormant.
    from cct import registry

    target = iso.name("deadfleet")
    iso.repo("deadfleet")
    registry.upsert(iso.cfg, target, iso.name("deadfleet-dev"), fleet=target)  # never spawned
    r = iso.run("grid", target)
    assert r.returncode != 0 and "no live members" in r.stderr


# ════════════════════════════════════════════════════════════════════════════
# peek.py
# ════════════════════════════════════════════════════════════════════════════
def test_peek_no_window_activity(iso):
    # 65->68: window_activity() returning None leaves 'ago' as '?'.
    from cct import peek

    class _Tmux:
        def has_session(self, target):
            return True

        def capture_pane(self, target, scrollback=None):
            return "some output\n❯\n"

        def window_activity(self, target):
            return None

    class _World:
        tmux = _Tmux()

    buf = io.StringIO()
    rc = peek.peek(iso.cfg, _World(), iso.name("peektgt"), out=buf)
    assert rc == 0
    assert "🔎" in buf.getvalue()
    assert "last output ? ago" in buf.getvalue()


def test_log_skips_blank_lines(iso):
    # peek.py:95 — _iter_bus skips blank lines in the bus.
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "messages.jsonl")
    good = {
        "ts": "t1",
        "from": "a",
        "to": "b",
        "project": "px",
        "priority": "normal",
        "kind": "send",
        "text": "hello",
    }
    with open(bus, "w") as fh:
        fh.write(json.dumps(good) + "\n")
        fh.write("\n")  # blank line -> skipped
        fh.write("   \n")  # whitespace -> also skipped
        fh.write(json.dumps({**good, "text": "world"}) + "\n")
    r = iso.run("log", check=0)
    assert "hello" in r.stdout and "world" in r.stdout


# ════════════════════════════════════════════════════════════════════════════
# tmuxctl.py
# ════════════════════════════════════════════════════════════════════════════
def test_tmux_no_socket_base(iso):
    # 30->exit: no CCT_TMUX_SOCKET -> the base argv carries no -L. (Constructed
    # only; never used to run a command, so the real default socket is untouched.)
    from cct.config import Config
    from cct.tmuxctl import Tmux

    env = {k: v for k, v in iso.env.items() if k != "CCT_TMUX_SOCKET"}
    cfg = Config.from_env(env)
    assert not cfg.tmux_socket
    assert Tmux(cfg).base == ["tmux"]


def test_tmux_run_check_raises_clean(iso):
    # 49-50: a subprocess.SubprocessError (check=True on a failing command)
    # surfaces as a clean CctError, never a traceback.
    from cct.errors import CctError
    from cct.tmuxctl import Tmux

    t = Tmux(iso.cfg)  # isolated socket
    with pytest.raises(CctError, match="tmux kill-session failed"):
        t.run("kill-session", "-t", "=" + iso.name("nosuch"), check=True)


def test_tmux_run_is_bounded_a_wedged_server_fails_loud(iso, tmp_path, monkeypatch):
    """Tmux.run is the choke point for EVERY tmux call and had no timeout, so a wedged server
    hung every cct command forever. A `tmux` on PATH that never answers must come back as a
    clean rc-3 refusal naming the subcommand and the knob, within the configured ceiling."""
    import dataclasses
    import time

    from cct.config import Config
    from cct.errors import CctError
    from cct.tmuxctl import Tmux

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    wedged = stub_bin / "tmux"
    wedged.write_text("#!/bin/sh\n/bin/sleep 30\n")
    wedged.chmod(0o755)
    # subprocess resolves the bare `tmux` through THIS process's PATH (not the child env), so
    # the stub has to be first on both.
    monkeypatch.setenv("PATH", str(stub_bin))
    env = {**iso.env, "PATH": str(stub_bin), "CCT_TMUX_TIMEOUT": "0.3"}
    cfg = Config.from_env(env)
    assert cfg.tmux_timeout == 0.3  # the knob is read
    t0 = time.monotonic()
    with pytest.raises(CctError) as e:
        Tmux(cfg).run("list-sessions")
    assert time.monotonic() - t0 < 10  # bounded, not the stub's 30 s
    assert e.value.exit_code == 3
    assert "list-sessions" in str(e.value) and "CCT_TMUX_TIMEOUT" in str(e.value)
    assert "-L " + iso.cfg.tmux_socket in str(e.value)  # the hint names the isolated socket
    with pytest.raises(CctError) as e2:
        Tmux(dataclasses.replace(cfg, tmux_socket="")).run("info")
    assert "-L" not in str(e2.value)  # a default-socket hint carries no -L
    # 0 = unbounded (the legacy shape): no timeout is passed at all, so a healthy server is
    # never cut off by the knob being set to "off". Proven against the REAL tmux.
    monkeypatch.undo()
    off = dataclasses.replace(iso.cfg, tmux_timeout=0.0)
    assert Tmux(off).run("list-sessions").returncode in (0, 1)  # answered, no exception


def test_tmux_attach_execvp(iso, monkeypatch):
    # 139: attach() exec-replaces via os.execvp — driven with a mocked execvp so
    # no real terminal/attach is needed. #1354: attach auto-starts a server on a dead
    # socket, so with the key on (base_env opts the suite in) the exec carries the
    # setpriv --no-new-privs prefix; key off stays byte-identical.
    from cct import tmuxscope
    from cct.config import Config
    from cct.tmuxctl import Tmux

    calls = []
    monkeypatch.setattr(os, "execvp", lambda file, args: calls.append((file, args)))
    sp = "/usr/bin/setpriv"
    monkeypatch.setattr(tmuxscope.shutil, "which", lambda name, path=None: sp)
    t = Tmux(iso.cfg)
    name = iso.name("attachee")
    t.attach(name)
    assert calls == [(sp, [sp, "--no-new-privs", *t.base, "attach", "-t", "=" + name])]
    off = Tmux(Config.from_env({**iso.env, "CCT_TMUX_NO_NEW_PRIVS": "0"}))
    off.attach(name)
    assert calls[1] == ("tmux", [*off.base, "attach", "-t", "=" + name])


# ── ACC-12 — bulk fleet account move (switch --fleet) ────────────────────────
def test_acc_12_switch_fleet_moves_idle_skips_target_and_cooking(iso, monkeypatch):
    # ACC-12: an idle non-target member moves (via switch(), the choke point); a member already on
    # target is skipped (idempotent); a COOKING member is skipped without --force. Defaults update
    # WITH the move (no set-fleet/live split), and no ACC-13 hint (we ARE moving them).
    from cct import lifecycle, monitor
    from cct.resolve import World

    iso.setup_account("b")
    on_t = iso.name("m-ont")
    iso.write_mapping(on_t, fleet="f", account="b", uuid="u1")
    cook = iso.name("m-cook")
    iso.write_mapping(cook, fleet="f", account="", uuid="u2")
    idle = iso.name("m-idle")
    iso.write_mapping(idle, fleet="f", account="", uuid="u3")
    iso.write_mapping(iso.name("m-other"), fleet="g", account="", uuid="u4")  # other fleet
    monkeypatch.setattr(World, "has_live", lambda self, n: True)
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: "cooking" if n == cook else "idle")
    moved = []
    monkeypatch.setattr(lifecycle, "switch", lambda cfg, w, n, a: moved.append(n) or 0)
    buf = io.StringIO()
    rc = lifecycle.switch_fleet(iso.cfg, World(iso.cfg), "f", "b", out=buf)
    out = buf.getvalue()
    assert moved == [idle]  # only the idle non-target member; other-fleet excluded
    assert rc == 0 and "1 moved" in out and "2 skipped" in out
    assert "already on target" in out and "cooking" in out
    assert json.load(open(iso.cfg.acct_map)).get("f") == "b"  # default updated with the move
    assert "live members do NOT move" not in out  # hint suppressed inside switch_fleet


def test_acc_12_switch_fleet_force_cooking_and_failure_exit3(iso, monkeypatch):
    # cooking + --force -> switched (losing its turn); a member whose switch() fails -> exit 3.
    from cct import lifecycle, monitor
    from cct.errors import failed
    from cct.resolve import World

    iso.setup_account("b")
    cook = iso.name("c-cook")
    iso.write_mapping(cook, fleet="f", account="", uuid="u1")
    bad = iso.name("c-bad")
    iso.write_mapping(bad, fleet="f", account="", uuid="u2")
    monkeypatch.setattr(World, "has_live", lambda self, n: True)
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: "cooking" if n == cook else "idle")

    def fake_switch(cfg, w, n, a):
        if n == bad:
            raise failed("boom")
        return 0

    monkeypatch.setattr(lifecycle, "switch", fake_switch)
    buf = io.StringIO()
    rc = lifecycle.switch_fleet(iso.cfg, World(iso.cfg), "f", "b", force=True, out=buf)
    out = buf.getvalue()
    assert rc == 3 and "1 moved" in out and "1 failed" in out
    assert "LOSING its turn" in out and "FAIL" in out


class _BriefTmux:
    """A tmux double: records typing, shows `screen`, optionally 'lives' or dies."""

    def __init__(self, screen="", alive=True):
        self.calls, self.screen, self.alive = [], screen, alive

    def send_literal(self, name, s):
        self.calls.append(("lit", s))
        return True

    def send_enter(self, name):
        self.calls.append(("ent",))

    def has_session(self, name):
        return self.alive

    def capture_pane(self, name):
        return self.screen


def _bw(tmux):
    return type("_W", (), {"tmux": tmux})()


def test_deliver_brief_screen_witness_when_no_uuid(iso):
    # cct-29: no uuid (opencode/agy) -> the PANE is the witness. Brief visible -> typed once.
    from cct.lifecycle import _deliver_brief

    t = _BriefTmux(screen="> hello   world\n")
    _deliver_brief(iso.cfg, _bw(t), iso.name("nb"), "", "hello world")
    assert t.calls == [("lit", "hello world"), ("ent",)]


def test_deliver_brief_gone_session_is_not_retyped(iso):
    # verify window expires with the session GONE -> no re-type into nothing
    from cct.config import Config
    from cct.lifecycle import _deliver_brief

    uuid, _ = iso.seed_transcript(iso.agent_root)
    cfg0 = Config.from_env(dict(iso.env, CCT_SEND_VERIFY_TIMEOUT="0"))
    t = _BriefTmux(alive=False)
    _deliver_brief(cfg0, _bw(t), iso.name("nb"), uuid, "hello")
    assert t.calls == [("lit", "hello"), ("ent",)]


def _fast(iso):
    from cct.config import Config

    return Config.from_env(dict(iso.env, CCT_SEND_VERIFY_TIMEOUT="0", CCT_READY_TIMEOUT="0"))


def test_deliver_brief_eaten_is_loud_with_the_send_file_fallback(iso, capsys, monkeypatch):
    # cct-29: a FRESH spawn has no transcript (baseline 0, file never appears); the first typing
    # is eaten and the send path cannot deliver either -> WARNING + file + bus row, and the box
    # is cleared of our own remnant (never left holding the brief).
    from cct import messaging
    from cct.errors import failed
    from cct.lifecycle import _deliver_brief

    def refuse(*a, **k):
        raise failed("busy")

    cleared = []
    monkeypatch.setattr(messaging, "send", refuse)
    monkeypatch.setattr(messaging, "_clear_own_residue", lambda *a, **k: cleared.append(a[3]))
    name = iso.name("eaten")
    t = _BriefTmux()
    _deliver_brief(_fast(iso), _bw(t), name, "no-such-uuid-yet", "do the thing\nsecond line")
    assert t.calls == [("lit", "do the thing\nsecond line"), ("ent",)]  # typed ONCE: no C-u re-type
    assert cleared == ["do the thing\nsecond line"]
    err = capsys.readouterr().err
    assert "did NOT land after one retry" in err
    fb = err.split("cct send --file ", 1)[1].split(" ", 1)[0]
    assert fb.startswith(_fast(iso).cct_dir) and open(fb).read() == "do the thing\nsecond line"
    assert err.split(fb + " ", 1)[1].startswith(name)


def test_deliver_brief_lost_first_typing_arrives_exactly_once_via_the_send_path(
    iso, capsys, monkeypatch
):
    # a slow-starting TUI loses the first injection: the retry is the NORMAL send path, once
    from cct import messaging
    from cct.lifecycle import _deliver_brief

    sent = []
    monkeypatch.setattr(messaging, "send", lambda cfg, w, n, text, **k: sent.append(text) or 0)
    t = _BriefTmux()
    _deliver_brief(_fast(iso), _bw(t), iso.name("nb"), "", "go now")
    assert t.calls.count(("lit", "go now")) == 1 and sent == ["go now"]
    assert "did NOT land" not in capsys.readouterr().err
    assert "brief-resent" in open(os.path.join(iso.cfg.cct_dir, "messages.jsonl")).read()


def test_brief_resend_retries_until_ready_then_stops_at_the_deadline(iso, monkeypatch):
    from cct import lifecycle, messaging
    from cct.config import Config
    from cct.errors import failed

    cfg = Config.from_env(dict(iso.env, CCT_READY_TIMEOUT="30"))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda s: None)
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise failed("pane still booting")  # not queueable: retry
        return 6 if len(calls) == 2 else 0  # a contest verdict: retry; then delivered

    monkeypatch.setattr(messaging, "send", flaky)
    t = _BriefTmux()
    assert lifecycle._brief_resend(cfg, _bw(t), "x", "b", lambda: False) is True
    assert len(calls) == 3
    # rc 5 (reached the pane, unconfirmed) is delivered: never resent
    monkeypatch.setattr(messaging, "send", lambda *a, **k: 5)
    assert lifecycle._brief_resend(cfg, _bw(t), "x", "b", lambda: False) is True
    # a verdict that never turns good: gives up at the deadline
    cfg0 = Config.from_env(dict(iso.env, CCT_READY_TIMEOUT="0"))
    monkeypatch.setattr(messaging, "send", lambda *a, **k: 6)
    assert lifecycle._brief_resend(cfg0, _bw(t), "x", "b", lambda: False) is False


def test_brief_resend_never_duplicates_a_late_landing_or_a_queued_row(iso, monkeypatch):
    from cct import lifecycle, messaging
    from cct.errors import failed

    sent = []
    monkeypatch.setattr(messaging, "send", lambda *a, **k: sent.append(a))
    t = _BriefTmux()
    assert lifecycle._brief_resend(iso.cfg, _bw(t), "x", "b", lambda: True) is True  # landed late
    assert sent == []  # a late landing is never sent a second time

    def queued(*a, **k):
        e = failed("input line busy")
        e.queueable = True
        raise e

    monkeypatch.setattr(messaging, "send", queued)
    assert (
        lifecycle._brief_resend(iso.cfg, _bw(t), "x", "b", lambda: False) is True
    )  # outbox owns it


def test_brief_resend_gives_up_when_the_session_is_gone(iso, monkeypatch):
    from cct import lifecycle, messaging
    from cct.errors import failed

    def refuse(*a, **k):
        raise failed("no pane")

    monkeypatch.setattr(messaging, "send", refuse)
    t = _BriefTmux(alive=False)
    assert lifecycle._brief_resend(iso.cfg, _bw(t), "x", "b", lambda: False) is False


def test_brief_fallback_session_gone_parks_and_says_so(iso, capsys, monkeypatch):
    from cct import lifecycle, messaging

    sent = []
    monkeypatch.setattr(messaging, "send", lambda *a, **k: sent.append(a) or 0)
    t = _BriefTmux(alive=False)
    lifecycle._brief_fallback(_fast(iso), _bw(t), "x", "b", None, None, lambda: False)
    err = capsys.readouterr().err
    assert "pane died before the --brief was confirmed" in err and "cct send --file" in err
    assert sent == []  # the brief is parked, not sent into a pane that is gone


def test_brief_fallback_box_clear_failure_never_masks_the_loud_warning(iso, capsys, monkeypatch):
    from cct import lifecycle, messaging
    from cct.errors import failed

    def refuse(*a, **k):
        raise failed("busy")

    def odd(*a, **k):
        raise OSError("tmux gone")

    monkeypatch.setattr(messaging, "send", refuse)
    monkeypatch.setattr(messaging, "_clear_own_residue", odd)
    lifecycle._brief_fallback(_fast(iso), _bw(_BriefTmux()), "x", "b", None, None, lambda: False)
    assert "did NOT land after one retry" in capsys.readouterr().err


def test_await_tui_alive_waits_for_the_title_record_only_when_a_brief_waits(iso, monkeypatch):
    from cct import lifecycle, rename

    seen = []
    monkeypatch.setattr(rename, "_title_landed", lambda cfg, uuid, want, dl: seen.append(want))
    lifecycle._await_tui_alive(iso.cfg, "n", "", "/brief")  # no uuid: nothing to read back
    lifecycle._await_tui_alive(iso.cfg, "n", "u", None)  # no brief: no extra wait
    assert seen == []
    lifecycle._await_tui_alive(iso.cfg, "n", "u", "/brief")
    assert seen == ["n"]


def test_deliver_brief_unwritable_fallback_dir_prints_the_text(iso, capsys, monkeypatch):
    from cct import lifecycle

    monkeypatch.setattr(lifecycle.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    lifecycle._brief_undelivered(iso.cfg, iso.name("nb"), "SECRET-TEXT")
    err = capsys.readouterr().err
    assert "could not save a file" in err and err.count("SECRET-TEXT") == 1


def test_deliver_brief_blank_snippet_never_counts_as_landed():
    from cct.lifecycle import _brief_snippet

    assert _brief_snippet("\n  \n") == ""


def test_spawn_kill_hooks_fire_at_marked_points(iso, monkeypatch):
    """lifecycle X-04 kill-hook lines: os.kill is stubbed so each branch
    RECORDS instead of killing this in-process test — the real SIGKILL loses
    its own coverage data (same pattern as the SND-20 hook unit)."""
    import cct.lifecycle as lifecycle_mod
    from cct.config import Config
    from cct.resolve import Resolution, SpawnArgs

    class _T:
        def __init__(self):
            self.live = set()

        def new_session_detached(self, name, cwd, cmd, env_pass=None):
            self.live.add(name)  # the launch happened: the confirm reads a live session (P0)

        def set_options(self, *a):
            pass

        def run(self, *a):
            # SPN fleet inheritance widened what create_session asks of World: a fresh spawn
            # with no --fleet now walks the identity ladder for the SPAWNER, which reaches
            # _pane_table -> world.tmux.run("list-panes", ...). "no server running" is the
            # honest answer for a stub that has no panes, and it is POSITIVE evidence of
            # bareness (SELF_BARE), so the ladder resolves no spawner and inheritance
            # correctly contributes nothing here. This case is about the X-04 kill hooks; the
            # stub follows the product's contract rather than the test changing subject.
            return types.SimpleNamespace(returncode=1, stderr="no server running")

    _tmux = _T()

    class _W:
        tmux = _tmux

        def has_live(self, name):
            return name in _tmux.live

        def mapping(self, name):
            return None

    killed = []
    monkeypatch.setattr(lifecycle_mod.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(lifecycle_mod, "_spawn_detached", lambda *a, **k: None)
    for hook in ("mapping", "tmux"):
        killed.clear()
        cfg = Config.from_env(dict(iso.env, CCT_TEST_SPAWN_KILL_AFTER=hook))
        lifecycle_mod.create_session(
            cfg,
            _W(),
            Resolution(name=iso.name("hook-" + hook), mode="fresh", cwd=iso.agent_root),
            SpawnArgs(),
        )
        assert len(killed) == 1  # exactly the marked point fired


def test_deliver_brief_goes_through_the_carrier_when_the_session_has_one(iso, monkeypatch, capsys):
    """Fable #4: a pen/IPC session's brief is byte-exact through the carrier, never typed."""
    from cct import lifecycle
    from cct.config import Config

    cfg0 = Config.from_env(dict(iso.env, CCT_SEND_VERIFY_TIMEOUT="0"))
    got = []
    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *a: got.append)
    t = _BriefTmux()
    lifecycle._deliver_brief(cfg0, _bw(t), iso.name("pen"), "", "go now", {"engine": "claude"})
    assert got == ["go now"] and t.calls == []  # nothing typed
    # not verified (the screen never shows it) -> "not yet confirmed", never a resend invitation
    err = capsys.readouterr().err
    assert "delivered, not yet confirmed" in err and "Do NOT re-send" in err
    assert "cct send" not in err and "did NOT land" not in err
    assert got == ["go now"]


def test_deliver_brief_carrier_that_refuses_is_loud_and_parks_the_brief(iso, monkeypatch, capsys):
    from cct import lifecycle
    from cct.errors import failed

    def boom(text):
        raise failed("face not answering")

    t = _BriefTmux()
    monkeypatch.setattr(lifecycle, "_revive_carrier", lambda *a: boom)
    lifecycle._deliver_brief(iso.cfg, _bw(t), iso.name("pen2"), "", "hello", {})
    err = capsys.readouterr().err
    assert "could not be delivered: face not answering" in err and "cct send --file" in err
    assert t.calls == []

    def no_face(*a):
        raise failed("pen has no face")

    monkeypatch.setattr(lifecycle, "_revive_carrier", no_face)
    lifecycle._deliver_brief(iso.cfg, _bw(t), iso.name("pen3"), "", "hello", {})
    assert "pen has no face" in capsys.readouterr().err and t.calls == []


def test_deliver_brief_refused_keystrokes_are_loud_not_silent(iso, capsys, monkeypatch):
    """SND-TERM: tmux refusing the keystrokes must not also lose the brief silently."""
    from cct import lifecycle, messaging
    from cct.errors import failed

    def refuse(*a, **k):
        raise failed("busy")

    monkeypatch.setattr(messaging, "send", refuse)
    cfg0 = _fast(iso)
    t = _BriefTmux()
    t.send_literal = lambda name, s: False
    lifecycle._deliver_brief(cfg0, _bw(t), iso.name("ref"), "", "precious text")
    err = capsys.readouterr().err
    assert "tmux REFUSED the brief keystrokes" in err and "precious text" in err
