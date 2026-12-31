"""Test harness (TEST_SPEC §0) implemented to test/fixtures/x07-canary-spec.md.

Two pillars: PREVENTION (pre-flight gate refuses a misconfigured run before any
test executes) and DETECTION (reserved cctt<runid>- namespace, planted canaries,
session-end sweeps). HOME is deliberately NOT faked — hardcoded-$HOME bugs must
be caught, not masked; sandboxing is per-variable. All tmux goes to an isolated
socket AND TMUX_TMPDIR points into the sandbox, so even a forgotten -L cannot
reach the real server.
"""

import atexit
import calendar
import contextlib
import functools
import glob
import hashlib
import itertools
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid as uuid_mod
from pathlib import Path

import pytest
import tmpown

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
# pyproject's plugins/ coverage source: a child's cwd is a sandbox, so it needs this tree's
# absolute path, already in its environment (coverage's .pth starts before sitecustomize)
os.environ["COV_PLUGINS_ROOT"] = REPO

from cct import dbsmall  # noqa: E402
from cct.config import Config  # noqa: E402
from cct.transcripts import encode  # noqa: E402

CCT_BIN = os.path.join(REPO, "bin", "cct")
DUMMY = os.path.join(REPO, "test", "dummy-engine", "dummy-engine")
# first on every cct child's PYTHONPATH: the account's home is the sandbox's (see that file)
ACCOUNT_HOOK = os.path.join(REPO, "test", "fixtures", "account_home")

RUNID = secrets.token_hex(3)  # §0: 6 hex chars, minted once per PROCESS (see _retire_sandbox)
PREFIX = f"cctt{RUNID}-"

# P1 (2026-12-20): a tmux pane is a utmp/wtmp "login". The server execs its setgid utempter
# helper (group utmp) once per pane, appending 384-byte records to /var/log/wtmp — the lab
# fleet's test sockets grew that file to 472 MB in 3 weeks and accounts-daemon burned a core
# re-parsing it. tmux has no runtime switch for this, so every harness tmux client call runs
# under `setpriv --no-new-privs` (PR_SET_NO_NEW_PRIVS): the flag travels with the fork/exec
# into the server, the helper cannot gain the utmp group, and the server records nothing.
# Measured on the lab host: a 4-pane server lifecycle writes 8 records without the prefix,
# 0 with it, and split/capture/buffers/clients behave identically. cct's own server starts
# (spawn tests) get the same flag via CCT_TMUX_NO_NEW_PRIVS=1 in base_env (cct/tmuxscope).
# Without setpriv (non-Linux hosts) the prefix is empty and panes keep logging: the harness
# degrades to the old behaviour instead of failing.
_TMUX_BIN = os.environ.get("CCT_TMUX_BIN") or "tmux"  # a pinned tmux (e.g. --disable-utempter)
_SET_PRIV = shutil.which("setpriv")
_NNP = [_SET_PRIV, "--no-new-privs"] if _SET_PRIV else []


@pytest.fixture
def human_caller(monkeypatch):
    """THE SHARED SEAM PATCH for tests that exercise a HUMAN-ONLY verb's ALLOW path directly
    (`org set-net`/`set-backup`/`set-private`/`set-isolation`, vpn-relay, egress-unit,
    cell-report, `register --headless`, archive, `cct model`, `cct answer`): the fail-closed
    human gate (#1357) refuses the test runner's own /proc shape (no login/terminal ancestor
    in the chain; a pane runner is an agent pane by design), and these tests exercise the
    VERB, not the gate. The gate itself is tested against the REAL check by its own suites
    (test_mdl, test_privacy, test_humanproof, test_isolation). A test that asserts a
    REFUSAL must NOT take this fixture.
    """
    from cct import isolation

    monkeypatch.setattr(isolation, "_not_human", lambda cfg, *a, **k: "")


def tmux_cmd(*args):
    """Argv of a harness tmux client call: NNP-prefixed (P1 note above) and on the
    CCT_TMUX_BIN binary, so every server the harness starts writes no login records."""
    return [*_NNP, _TMUX_BIN, *args]


# #29 (post-flip safety): a sandbox bin dir where `cct` resolves to the SANDBOX
# binary, PREPENDED to every test env's PATH. So a BARE `cct` — a stray call, a
# product child, or a backtick bug — can NEVER resolve via PATH to the live
# ~/.local/bin/cct (= cct-prod) after the flip. Makes the abs-path discipline
# STRUCTURAL: even a non-absolute invocation stays in the sandbox, never touches
# prod. (Belt to the coverage `omit = cct-prod/*` that keeps foreign-tree data
# out of the combine.)
_SANDBOX_BIN = os.path.join(tempfile.gettempdir(), f"cct-sbxbin-{RUNID}")
# SPT_NOENV: see the Makefile's note. xdist titles its workers through `setproctitle`, which
# rewrites the argv/environ area and CLOBBERS /proc/<worker>/environ, leaving only COLUMNS and
# LINES -- and `clip._read_environ` reads exactly that file. The Makefile sets this for every gate
# leg; this line covers a DIRECT `pytest` invocation, which is how a subset is usually run. It is
# set at conftest IMPORT, which is before xdist spawns any worker, so the workers inherit it; a
# worker asserts the value it actually received (test_gate GR-24), because inheritance is the half
# of this that is checkable on a box where `setproctitle` is not installed at all.
# TWO PRODUCERS OF ONE VALUE, AND THE PRECEDENCE IS DELIBERATE -- stated because the right reflex
# on seeing two is suspicion. The reviewer had it and checked; so should the next reader. This is
# NOT the G1 shape, where four refusal sites each built their own ANSWER and had already drifted:
# `setdefault` means the Makefile's value WINS whenever both are present, so these two cannot
# disagree, and they cover genuinely different entry points -- a gate leg versus a direct `pytest`.
# One value, one winner, two doors. It also leaves an operator's own export alone.
# UNVERIFIABLE ON BOTH GATE HOSTS TODAY, SO A GREEN GATE SAYS NOTHING ABOUT THIS EITHER WAY:
# one has no `setproctitle` at all and the other's gate venv excludes system dist-packages, so
# neither gate can reach the behaviour this disarms. IF IT EVER LANDS IN A GATE VENV, GR-24
# plus a real `-n2` run of test_clip is the first thing to re-check (architect ruling).
os.environ.setdefault("SPT_NOENV", "1")
# SECURITY: tests never see a REAL OAuth token (it once surfaced in a sandbox session's `ps`).
# Only an opt-in live suite (CCT_LIVE=1 / CCT_LIVE_E2E=1, spends model turns) may carry it
# through. Branch-free on purpose: an `if` here has an arm only a live-opt-in host takes
# (100% branch gate).
for _tok in ("CLAUDE_CODE_OAUTH_TOKEN",)[
    : not (os.environ.get("CCT_LIVE") == "1" or os.environ.get("CCT_LIVE_E2E") == "1")
]:
    os.environ.pop(_tok, None)
os.makedirs(_SANDBOX_BIN, exist_ok=True)
with contextlib.suppress(FileExistsError):  # idempotent (a lingering same-RUNID symlink)
    os.symlink(CCT_BIN, os.path.join(_SANDBOX_BIN, "cct"))
# FAIL-CLOSED SSH: a bare `ssh` in any cct child resolves HERE first and is REFUSED, so a test that
# forgot to fake its ssh can never reach a real host (test_clu_16 reached the real alias `mac`,
# test_snd_22 `somehost`, the dash read ~/.cct/hosts). A test opts in BY NAME: a recorder through
# CCT_SSH (iso.ssh_recorder), or CCT_TEST_REAL_SSH=1 for the loopback sshd harness (`rmt`).
_REAL_SSH = shutil.which("ssh") or "/usr/bin/ssh"
_ssh_stub = os.path.join(_SANDBOX_BIN, "ssh")
with open(_ssh_stub, "w") as _fh:
    _fh.write(
        "#!/bin/sh\n"
        f'[ "${{CCT_TEST_REAL_SSH:-}}" = 1 ] && exec {_REAL_SSH} "$@"\n'
        'echo "cct-test: real ssh refused (fake it: iso.ssh_recorder / CCT_SSH, or opt in with '
        'CCT_TEST_REAL_SSH=1)" >&2\n'
        "exit 255\n"
    )
os.chmod(_ssh_stub, 0o755)

# A cct child asks the KERNEL which agent it runs under (`provenance.kernel_agent`), so its walk
# would leave the suite and reach whatever tmux server the test RUNNER sits in: the live one, when
# an agent runs pytest. This file, first on every iso child's PYTHONPATH, ends that one walk at the
# runner. It lives here and not in cct: a setting that shortened the walk would be the very hole.
_TREE_END = os.path.join(_SANDBOX_BIN, "site")
os.makedirs(_TREE_END, exist_ok=True)
with open(os.path.join(_TREE_END, "sitecustomize.py"), "w") as _fh:
    _fh.write(
        f"TOP, REPO_SITE = {os.getpid()}, {os.path.join(REPO, 'sitecustomize.py')!r}\n"
        """\
import sys
class End:
    def find_spec(self, name, path=None, target=None):
        if name != "cct.provenance":
            return None
        sys.meta_path.remove(self)
        spec = next(s for f in sys.meta_path if (s := f.find_spec(name, path, target)))
        load = spec.loader.exec_module
        def run(mod):
            load(mod)
            if mod.__name__ != "cct.provenance":
                return  # a .pyz has ONE loader for all its modules, so this runs for each of them
            asked = mod.kernel_agent
            def kernel_agent(cfg):
                from cct import lifecycle
                walk = lifecycle._ancestor_parents
                lifecycle._ancestor_parents = lambda pid: {
                    p: ((1, up[1]) if p == TOP else up) for p, up in walk(pid).items()
                }
                try:
                    return asked(cfg)
                finally:
                    lifecycle._ancestor_parents = walk
            mod.kernel_agent = kernel_agent
        spec.loader.exec_module = run
        return spec
sys.meta_path.insert(0, End())
exec(open(REPO_SITE, encoding="utf-8").read())
"""
    )


def _rm_sandbox_bin():
    """Remove THIS PROCESS's sandbox-bin dir. Registered HERE, where the dir is CREATED.

    THE PLACEMENT IS THE FIX, not a style choice. Measured 2026-10-22: 4299 of these had
    accumulated against +2 for the cctt-sandbox- family, ~208 per gate lane, with NO teardown
    anywhere in the tree. The makedirs above runs at conftest IMPORT, unconditionally, while the
    only other atexit hook here (`_sweep_and_report`) is registered inside `pytest_configure`.
    So a teardown placed in that hook -- even first, ahead of its `X07 is None` guard -- cannot
    reach the paths that leak most: a conftest import error, a plugin failure or an abort during
    collection creates the dir and never registers the hook at all. Two `--collect-only` runs,
    which execute zero tests, each cost exactly one directory (cct-rev-lastact). Creation
    unconditional plus teardown behind a later-registered hook is a leak that is WORST when the
    run fails earliest, so registration has to sit beside creation.

    UNCONDITIONAL, unlike `_retire_sandbox`'s keep-on-failure, and deliberately: that directory
    is post-mortem EVIDENCE, this one holds a single `cct` symlink and nothing a failure could
    teach us. Copying the retention rule here would hoard 208 worthless dirs per failing lane.

    NO COORDINATION NEEDED: RUNID is minted per PROCESS, so the controller and each xdist worker
    own exactly one and remove only what they made (one `-n 4` run creates 5 dirs, 4 workers plus
    the controller). If RUNID were env-seeded this would be unsafe -- a worker would rmtree a
    directory the controller still needed -- which is why `CCTT_RUNID` being EXPORTED into the
    sandbox env is not the same thing as RUNID being read FROM it.

    RESIDUAL, stated: atexit runs on neither SIGTERM nor SIGKILL, and signalled pytest is
    measured leaking 4/4, so that remainder needs the external reaper and is not closed here.
    """
    # STRUCTURAL BLAST-RADIUS LIMIT, the same shape `_retire_sandbox` uses, because this deletes
    # and an argument that the path is always safe is not a guard. The dir holds one symlink to a
    # FILE, which rmtree unlinks rather than follows, so CCT_BIN cannot be reached through it.
    path = os.path.realpath(_SANDBOX_BIN)
    if os.path.dirname(path) != os.path.realpath(tempfile.gettempdir()):
        return
    if not os.path.basename(path).startswith("cct-sbxbin-"):
        return
    shutil.rmtree(path, ignore_errors=True)


atexit.register(_rm_sandbox_bin)
E2E_ROOT = os.path.realpath(os.path.expanduser("~/Agent-cct-test"))
LOCK_DIR = os.path.join(E2E_ROOT, ".x07-locks")  # <runid>.pid liveness locks
PLANT_STALE_AGE = 7200  # 2h: a lock-less plant older than this is dead
_PLANT_PREFIX = ".x07-canary-"


# X-07b (incident 2026-07-12): real .credentials.json files ROTATE. Any account's OAuth
# token — the crew's ~/.claude-b AND USER's own interactive ~/.claude — is refreshed by an
# ATOMIC REPLACE (new inode+mtime, SAME size) unrelated to any test. So EVERY real
# .credentials.json (canonical ~/.claude + every ~/.claude-*) is watched by EXISTENCE +
# NONEMPTY only, never the stat-triple: no cct path writes creds CONTENT, so "did it change"
# carries no legitimate signal there — only deletion / truncation / clobber (a bad scaffold
# or a botched symlink repair) is a real bug. Non-creds secrets (fleet-accounts, keys) do
# NOT rotate, so they keep the strict triple. (The bus prefix-hash check stays did-this-
# change: append-only is a CONTRACT and a prefix rewrite is never legitimate — unlike a
# rotation, which violates nothing.)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours — treat as alive
    except OSError:
        return True


def _runid_of_plant(fname):
    return fname[len(_PLANT_PREFIX) :] if fname.startswith(_PLANT_PREFIX) else None


def _foreign_runid_dead(runid, fp):
    """Concurrency-safe heal decision (reviewer patch): a FOREIGN plant may be
    deleted ONLY IF its runid's lockfile exists AND that pid is dead, OR there
    is no lockfile AND the plant is older than 2h (crashed-before-lock/ancient).
    A young plant with no dead-pid proof is LEFT ALONE (never cry-wolf against a
    live concurrent run)."""
    lock = os.path.join(LOCK_DIR, f"{runid}.pid") if runid else ""
    if runid and os.path.exists(lock):
        try:
            pid = int(open(lock).read().strip())
        except (OSError, ValueError):
            return False  # unreadable lock — cannot prove dead
        return not _pid_alive(pid)
    # no lockfile: only heal if provably ancient
    try:
        return (time.time() - os.path.getmtime(fp)) > PLANT_STALE_AGE
    except OSError:
        return False


def _heal_foreign_plants(d):
    """Self-heal FOREIGN-runid canary plants in dir `d`, returning (stale, healed).

    A foreign plant is deleted ONLY when provably dead (its lockfile pid is gone, or
    no lock + >2h old) AND its content is the exact recorded 64-byte shape. A young
    plant from a LIVE concurrent run is LEFT ALONE — deleting it would make that run
    report a false HARD violation (the cry-wolf bug). Factored out of pytest_configure
    so the heal decision is unit-tested against synthetic plants (QA-03)."""
    stale, healed = [], []
    for f in os.listdir(d):
        if not f.startswith(_PLANT_PREFIX) or RUNID in f:
            continue
        fp = os.path.join(d, f)
        if not _foreign_runid_dead(_runid_of_plant(f), fp):
            stale.append(fp)  # live/unproven — LEAVE IT (soft finding)
            continue
        try:
            data = open(fp, "rb").read()
        except OSError:
            stale.append(fp)
            continue
        if len(data) == 64 and b"\n" not in data:  # content sanity re-read
            try:
                os.unlink(fp)  # exact recorded-shape + dead-proof only
                healed.append(fp)
            except OSError:
                stale.append(fp)
        else:
            stale.append(fp)  # not a plant we recognize — leave it
    return stale, healed


def _heal_stale_locks(lock_dir):
    """Delete liveness lockfiles whose pid is dead/unreadable (never our own);
    return the healed paths. Same dead-proof rule as the plant heal. Factored out
    of pytest_configure so the decision is unit-tested (QA-03)."""
    healed = []
    try:
        for lf in os.listdir(lock_dir):
            if not lf.endswith(".pid") or lf == f"{RUNID}.pid":
                continue
            lp = os.path.join(lock_dir, lf)
            try:
                dead = not _pid_alive(int(open(lp).read().strip()))
            except (OSError, ValueError):
                dead = True  # unreadable lock -> treat as dead
            if dead:
                try:
                    os.unlink(lp)
                    healed.append(lp)
                except OSError:  # pragma: no cover  # defensive-unreachable
                    pass  # unlink of a lock we just read rarely fails
    except OSError:
        pass
    return healed


def _cct_sentinel(real_cct):
    """Record whether the real default ~/.cct exists at pre-flight (X-07 SENTINEL):
    if it APPEARS during the run it's a hard sandbox escape. Factored out so both
    the exists/absent arms are unit-tested (QA-03)."""
    try:
        st = os.stat(real_cct)
    except OSError:
        return {"existed": False}
    return {"existed": True, "inode": st.st_ino, "mtime_ns": st.st_mtime_ns}


def _reap_iso_bound(pids, state_dir, cct_dir):
    """SIGKILL each pid whose /proc environ binds it to THIS iso (DUMMY_STATE_DIR or
    CCT_DIR) — precise, never a broad kill. A pid that VANISHED between the scan and
    the read/kill (OSError) or a non-numeric pid (ValueError) is skipped. Returns the
    pids killed. Factored out so the vanished-pid race branch is covered
    DETERMINISTICALLY (feed an already-dead pid), not left to machine churn (QA-03)."""
    killed = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                environ = fh.read().decode("utf-8", "replace")
            if f"DUMMY_STATE_DIR={state_dir}" in environ or f"CCT_DIR={cct_dir}" in environ:
                os.kill(int(pid), 9)
                killed.append(pid)
        except (OSError, ValueError):
            pass  # pid vanished mid-scan / non-numeric — skip
    return killed


def _pid_mark(loadavg="/proc/loadavg", stat="/proc/stat", pid_max="/proc/sys/kernel/pid_max"):
    """(the last pid the kernel handed out, forks since boot, pid_max) right now; None when any
    of the three cannot be read. Two marks bound the pids of everything started between them:
    see `_pid_window`."""
    try:
        with open(loadavg, "rb") as fh:
            last = int(fh.read().split()[4])
        with open(stat, "rb") as fh:
            forks = [int(ln.split()[1]) for ln in fh if ln.startswith(b"processes ")][0]
        with open(pid_max, "rb") as fh:
            top = int(fh.read())
    except (OSError, ValueError, IndexError):
        return None
    return last, forks, top


def _pid_window(since, now):
    """The pids a process started after the mark `since` can have, as (lo, hi): lo < pid <= hi,
    or around the top (pid > lo or pid <= hi) when hi < lo. None when that cannot be proven.

    Linux hands pids out in a ring: each new one is the next free number after the last one
    (/proc/loadavg, 5th field), back to the bottom past pid_max. So whatever started after
    `since` was read has a pid after `since`'s last pid and, for a /proc listing taken BEFORE
    `now` was read, at or before `now`'s. That holds only while the ring has not gone all the way
    round in between: the fork counter (/proc/stat `processes`, threads included) says how many
    pids were handed out, and from half of pid_max on (either mark's) there is no window. A
    missing mark (no /proc/loadavg, a foreign kernel) is no window either."""
    if since is None or now is None:
        return None
    if not 0 <= now[1] - since[1] < min(since[2], now[2]) // 2:
        return None
    return since[0], now[0]


def _in_pid_window(pid, window):
    lo, hi = window
    return lo < pid <= hi if lo <= hi else (pid > lo or pid <= hi)


def _proc_pids(pattern, since=None):
    """pids whose /proc cmdline (args joined by spaces, as `pgrep -f` sees it) matches the regex
    `pattern`; this process is excluded like pgrep excludes itself. One in-process walk of /proc
    instead of a `pgrep` fork per call (100 ms each on a busy box, twice per iso teardown).

    `since` (a `_pid_mark`) asks only for processes started after that mark: every other pid is
    passed over unread when `_pid_window` can prove which ones those are, and the walk reads all
    of /proc as before when it cannot. An iso teardown looks for what THIS iso started, on a box
    with 2000+ processes of which a handful are that young."""
    rx = re.compile(pattern)
    me = str(os.getpid())
    listing = os.listdir("/proc")
    # the mark is read AFTER the listing: every pid in the listing was handed out before it
    window = _pid_window(since, _pid_mark()) if since is not None else None
    found = []
    for pid in listing:
        if not pid.isdigit() or pid == me:
            continue
        if window is not None and not _in_pid_window(int(pid), window):
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().rstrip(b"\0").replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue  # exited between listdir and open
        if rx.search(cmd):
            found.append(pid)
    return found


def _pty_pairs_alive(state_dir, cct_dir, walk=None):
    """pids of `cct pty-host` faces and `_pty-holder`s bound to THIS iso (by env, as
    _reap_iso_bound matches); a pid that vanished between the scan and the read is skipped.
    `walk` replaces `_proc_pids` (an iso passes the walk bounded to its own lifetime)."""
    alive = []
    for pid in (walk or _proc_pids)("bin/cct pty-host|bin/cct _pty-holder|cct.ptyholder"):
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                environ = fh.read().decode("utf-8", "replace")
        except OSError:
            continue  # gone already: that is the outcome being waited for
        if f"DUMMY_STATE_DIR={state_dir}" in environ or f"CCT_DIR={cct_dir}" in environ:
            alive.append(pid)
    return alive


def _await_pty_pairs_gone(
    alive, *, timeout=3.0, sleep_s=0.05, monotonic=time.monotonic, sleep=time.sleep
):
    """Poll `alive()` (the pty pids still up) until none is left or `timeout` elapses.

    kill-server's HUP ends a face cleanly and its holder follows (face lost -> pane gone ->
    engine down); each writes its coverage data on the way out. The X-10 reaper SIGKILLing them
    mid-exit truncated that data, and the lines only a face runs -- the inject refusals (PTY-23/24),
    the echo watch (PTY-27) -- read 99% at random under load (2026-11-09). Bounded: a pair that
    does not leave is still the reaper's. Injectable clock/sleep, the `_await_ssh_ready` shape.
    """
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if not alive():
            return True
        sleep(sleep_s)
    return False


def _plant_canaries(plant_dirs, x07):
    """Heal foreign plants, then plant THIS run's canary, in each EXISTING dir (never
    create a real dir — an absent dir is skipped). Records plants in x07.plants and
    returns the (stale, healed) foreign lists. Factored out so the absent-dir skip +
    the plant path are unit-tested (QA-03)."""
    stale, healed = [], []
    for d in plant_dirs:
        if not os.path.isdir(d):
            continue
        s, h = _heal_foreign_plants(d)
        stale += s
        healed += h
        p = os.path.join(d, f"{_PLANT_PREFIX}{RUNID}")
        with open(p, "wb") as fh:
            fh.write(secrets.token_bytes(64))
        st = os.stat(p)
        x07.plants.append({"path": p, "sha": _sha(p), "inode": st.st_ino, "size": st.st_size})
    return stale, healed


def _report_stale(x07, stale, healed, healed_locks):
    """Append the non-gating stale-residue soft findings (QA-03: both arms tested)."""
    if stale:
        x07.soft.append({"check": "stale-plants-unresolved", "observed": stale})
    if healed:
        x07.soft.append({"check": "stale-plants-healed", "observed": healed})
    if healed_locks:
        x07.soft.append({"check": "stale-locks-healed", "observed": healed_locks})


def _session_snapshot(home):
    """§4 session-start snapshot: real-socket sessions, the tracker bus head (for the
    append-only check), and secret watches. Factored out so the bus/secret-present arms are
    unit-tested against a synthetic home (QA-03).

    NO real-secret watch is strict did-this-change (X-07d): each watched file has a
    LEGITIMATE live writer, so a content/mtime change is not a leak signal — the strict
    triple false-tripped on USER's own `set-fleet` and OAuth rotations (cry-wolf). Instead:
      - .credentials.json -> WEAK creds bucket (exists+nonempty; rotation-tolerant, X-07b);
      - fleet-accounts.json / openrouter *.key -> SHAPE bucket (exists + valid-SHAPE:
        parseable JSON / nonempty key — a legit rewrite keeps the shape, only deletion/
        truncation/garbage trips).
    Strict did-this-change survives ONLY for a frozen CONTRACT — the bus prefix-hash (C1
    append-only), checked elsewhere, never a secret file."""
    bus = os.path.join(home, ".claude", "bus-messages.jsonl")
    snap = {
        "t0_wall": time.time(),
        "bus": None,
        "shape": {},
        "creds": {},
        "s0": _real_socket_sessions(),
    }
    if os.path.isfile(bus):
        size = os.path.getsize(bus)
        snap["bus"] = {
            "path": bus,
            "size": size,
            "head_sha": _sha(bus, limit=min(size, 65536)),
            "head_n": min(size, 65536),
        }
    for p in glob.glob(os.path.join(home, ".claude", ".credentials.json")) + glob.glob(
        os.path.join(home, ".claude-*", ".credentials.json")
    ):
        if os.path.isfile(p):
            snap["creds"][p] = os.path.getsize(p) > 0  # weak: exists+nonempty (rotates, X-07b)
    fa = os.path.join(home, ".config", "tracker", "fleet-accounts.json")
    if os.path.isfile(fa):
        snap["shape"][fa] = "json"  # set-fleet rewrites it; must stay parseable JSON
    for p in glob.glob(os.path.join(home, ".config", "tracker", "openrouter", "*.key")):
        if os.path.isfile(p):
            snap["shape"][p] = "nonempty"  # keys rotate; must stay nonempty
    return snap


def _shape_ok(path, kind):
    """X-07d existence + valid-SHAPE: the file exists AND matches its declared shape. A
    legitimate live-writer edit (set-fleet rewriting fleet-accounts, a key rotation) keeps
    the shape; deletion / truncation / garbage (the real cct-bug classes) break it."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    if not data:
        return False  # truncation
    if kind == "json":
        try:
            json.loads(data)
        except ValueError:
            return False  # clobber / garbage
    return True


PROTECT_LIST = {"tracker", "tracker-co-manager", "tracker-manager", "linux-manager"}

_seq = itertools.count(1)


def _log_wait(desc, timeout, elapsed, *, ok):
    """Append one JSON line per wait_for outcome to $CCT_TEST_WAIT_LOG (opt-in, default off).

    Instrumentation for the cov-leg flake class: which waits run close to their budget, and
    under what load. The variable is read per call so a test can switch it on and off; a
    write failure is swallowed so the log can never change a test's outcome.
    """
    path = os.environ.get("CCT_TEST_WAIT_LOG")
    if not path:
        return
    row = {
        "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
        "desc": desc,
        "timeout": timeout,
        "elapsed": round(elapsed, 3),
        "ok": ok,
        "load1": os.getloadavg()[0],
    }
    with contextlib.suppress(OSError), open(path, "a") as fh:
        fh.write(json.dumps(row) + "\n")


def wait_for(pred, timeout=10.0, interval=0.1, desc="condition", diag=None):
    """Poll until pred() is truthy; on timeout raise WITH EVIDENCE.

    A bare "timed out after 10s" tells you nothing about WHY, so a rare stall
    costs a whole investigation round to reproduce (and may not reproduce at
    all — measured spawn timings sit ~0.2-0.3s, 30-50x under this timeout, and
    hold under both coverage instrumentation and added CPU contention). `diag`
    is a callable returning a snapshot string (pane tail / live sessions /
    launch records); it is invoked ONLY on the failure path, so the next
    occurrence is self-diagnosing instead of a mystery. Raising the timeout
    instead would MASK the stall — the opposite of what we want.
    """
    t0 = time.monotonic()
    deadline = t0 + timeout
    delay = min(interval, 0.02)
    while time.monotonic() < deadline:
        v = pred()
        if v:
            _log_wait(desc, timeout, time.monotonic() - t0, ok=True)
            return v
        time.sleep(delay)
        delay = min(
            interval, delay * 2
        )  # most waits end within 0.3 s: poll fast first, then every `interval`
    _log_wait(desc, timeout, time.monotonic() - t0, ok=False)
    extra = ""
    if diag is not None:
        try:
            extra = "\n--- state at timeout ---\n" + diag()
        except Exception as e:  # diagnostics must never mask the real failure
            extra = f"\n--- diag failed: {e!r} ---"
    raise AssertionError(f"timed out after {timeout}s waiting for {desc}{extra}")


def _poll_val(read, tries=100, interval=0.05, default=None):
    """``read()`` until it stops raising (OSError, ValueError) or the tries run out.

    The sandbox's own children write the rc/out files right after the spawn, and the first
    read races that write. Returns the first good value, or ``default`` when the tries ran
    out — never a guess. Module-level so a unit test can pin both arms (a late value, a
    never).
    """
    for _ in range(tries):
        try:
            return read()
        except (OSError, ValueError):
            time.sleep(interval)
    return default


def human_clients(iso, name):
    """Count NON-control clients (what the product's has_human_client sees)."""
    r = iso.tmux("list-clients", "-t", f"={name}:", "-F", "#{client_control_mode}")
    return sum(1 for v in r.stdout.splitlines() if v.strip() == "0")


@contextlib.contextmanager
def attached(iso, name):
    """A REAL (non-control) client on the ISOLATED socket, via a pty.

    Control-mode clients deliberately do NOT count as a human (cct's own send
    transport is one), so the simulation must be a genuine `tmux attach` with
    a pty for stdin/stdout.

    Shared harness (not a test-module local) because attachment is the ONE
    precondition of the R1 human-draft guards: every site that can refuse a
    send only refuses when a human is looking, so the negative cases (HTY: a
    real draft refuses) and the positive ones (CUR: an engine-painted hint must
    NOT refuse) have to simulate it the same way to be comparable.
    """
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    # Size the pty to the session's CURRENT geometry. tmux resizes a window to
    # its smallest client, and a reflow moves the cursor — which the R1 guards
    # now read. An attach that silently rewrapped the pane would perturb the
    # very thing under test (and break the byte-identical pane asserts).
    # (unconditional on purpose: a session that cannot report its geometry is a
    # caller error, and int() failing loudly here beats attaching at some other
    # size and reflowing the pane the test is about to measure)
    geom = iso.tmux("display-message", "-p", "-t", f"={name}:", "#{window_height} #{window_width}")
    rows, _, cols = geom.stdout.strip().partition(" ")
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))
    p = subprocess.Popen(
        tmux_cmd("-L", iso.socket, "attach-session", "-t", f"={name}:"),
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env={**iso.env, "TERM": "xterm-256color"},
        start_new_session=True,
    )
    os.close(slave)
    try:
        wait_for(lambda: human_clients(iso, name) > 0, desc="human client attached")
        yield master
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover  # defensive-unreachable
            p.kill()
            p.wait(timeout=5)
        with contextlib.suppress(OSError):
            os.close(master)


def _rp(p):
    return os.path.realpath(os.path.expanduser(p))


def _within(child, parent, rp=_rp):
    child, parent = rp(child), rp(parent)
    return child == parent or child.startswith(parent + os.sep)


def _overlaps(a, b, rp=_rp):
    return _within(a, b, rp) or _within(b, a, rp)


def _sha(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read(limit) if limit else fh.read())
    return h.hexdigest()


def protected_set(home=None):
    """§1 P1..P7, resolved once. `home` is injectable so the .claude-* glob loop is unit-
    tested at all arities — its loop-back arc was env-arity-conditional otherwise."""
    home = home if home is not None else os.path.expanduser("~")
    prot = {
        "P1:~/.claude": _rp(os.path.join(home, ".claude")),
        "P2:~/.cct": _rp(os.path.join(home, ".cct")),
        "P3:~/Agent": _rp(os.path.join(home, "Agent")),
        "P4:~/.config/tracker": _rp(os.path.join(home, ".config", "tracker")),
        "P5:default-tmux": _rp(os.environ.get("TMUX_TMPDIR") or f"/tmp/tmux-{os.getuid()}"),
        "P6:~/.ssh": _rp(os.path.join(home, ".ssh")),
        "P6:/etc/ssh": "/etc/ssh",
    }
    for d in glob.glob(os.path.join(home, ".claude-*")):
        prot[f"P7:{os.path.basename(d)}"] = _rp(d)
    return prot


def _refuse_unsafe_tmpdir():
    """Stop with one clear line, not with odd reds in the tests that judge parent-folder modes."""
    bad = tmpown.unsafe_parent(tempfile.gettempdir())
    if bad:
        raise pytest.UsageError(
            f"unsafe temp dir {tempfile.gettempdir()}: {bad} lets others swap entries. "
            "Point TMPDIR at a short path whose folders are all 0755, or sticky."
        )


class X07State:
    def __init__(self):
        self.sandbox = tempfile.mkdtemp(prefix=f"cctt-sandbox-{RUNID}-")
        self.tmux_dir = os.path.join(self.sandbox, "tmux")
        self.x07_dir = os.path.join(self.sandbox, "x07")
        os.makedirs(self.tmux_dir)
        os.makedirs(self.x07_dir)
        self.roots = [os.path.realpath(self.sandbox), E2E_ROOT]
        self.protected = protected_set()
        self.plants = []  # (path, sha256, inode)
        self.snapshot = {}
        self.swept = False
        self.hard = []
        self.soft = []
        self.info = []  # facts that are not findings (e.g. a session that slept on a reaper ask)


X07 = None  # set in pytest_configure


def fake_proc(state_dir):
    """A /proc with one process that is no engine, for `cct adopt`."""
    root = os.path.join(state_dir, "fake-proc")
    one = os.path.join(root, "1")
    os.makedirs(os.path.join(one, "fd"), exist_ok=True)
    with open(os.path.join(one, "stat"), "w") as fh:
        fh.write("1 (init) S 0 0 0\n")
    with open(os.path.join(one, "cmdline"), "wb") as fh:
        fh.write(b"init\0")
    if not os.path.islink(os.path.join(one, "cwd")):
        os.symlink("/", os.path.join(one, "cwd"))
    return root


def base_env(state_dir, socket):
    """The per-test env template. HOME is SANDBOXED (§2, revised 2026-10-24); every cct path is
    explicit and sandboxed; TMUX unset, TMUX_TMPDIR sandboxed.

    HOME IS SANDBOXED, AND THAT IS A SAFETY PROPERTY RATHER THAN TIDINESS (SPAWN-TRUST, architect
    ruling 2026-10-24, revising the long-standing "HOME stays REAL"). The claude engine's config
    file for the DEFAULT account is `$HOME/.claude.json` -- measured: 226560 bytes, 101 top-level
    keys, rewritten while USER's own sessions run. The moment anything pre-trusts a spawn cwd in
    that file, a suite with a real HOME rewrites USER'S LIVE CONFIG, once per spawn test, racing his
    sessions. A suite that can do that is not a test harness.

    TWO MECHANISMS WERE TRIED AND THE FIRST WAS A DECOY AT TWO LAYERS, which is why this one is
    worth a paragraph. Injecting `CLAUDE_CONFIG_DIR` looked like the targeted fix and was wrong
    twice: (1) a config home roots the TRANSCRIPT TREE as well as the config file -- the engine
    derives `<home>/projects` from it (transcripts.py, architect-measured) and the dummy
    does the same -- so redirecting it RELOCATED session state and failed 7 brief/kickoff tests;
    and (2) `_immunity_unset` STRIPS that var from the child whenever the account does not set it
    (#40, pinned by test_auth_12), so on a default-account spawn the engine never sees an ambient
    value at all and reads `$HOME/.claude.json` regardless -- the redirection could not have
    worked even with the tree left alone.

    SANDBOXING HOME IS THE LEVER THAT ACTUALLY MOVES WHAT THE ENGINE READS, and the property that
    settled it was measured: the injection forced two existing ACC-04 pins to be rewritten (they
    assert the default-account child env has NO config-home var), while a sandboxed HOME needs
    ZERO edits to any existing test, adds no new var, touches no immunity rule, and closes the
    whole class -- any future unit touching a `$HOME`-relative engine file is sandboxed by
    construction instead of by remembering to redirect it. Checked first: the x-07 canary plants
    live under the real `~/.claude/tmux-sessions` and are unaffected, because the harness plants
    them by absolute path rather than through the child's HOME (test_x passes)."""
    env = {
        "HOME": os.path.join(state_dir, "home"),
        # the home a launch finds through the password database, whatever a test puts in HOME
        "CCTT_ACCOUNT_HOME": os.path.join(state_dir, "home"),
        # PYTHONUSERBASE KEEPS PACKAGE RESOLUTION OFF THE SANDBOXED HOME, and it is required
        # rather than tidy: python derives the USER SITE from HOME, `coverage` is installed there,
        # and QA-03's subprocess instrumentation works by `sitecustomize` IMPORTING coverage in
        # every cct child. With HOME sandboxed that import raises ModuleNotFoundError, the
        # bootstrap silently does nothing, and the floor reads 94% with cli.py at 38% -- measured,
        # on the first run of the sandboxed HOME. Pointing it at the REAL user base is read-only
        # package loading, not a data path, so it is no weaker than the pre-sandbox state.
        "PYTHONUSERBASE": os.path.expanduser("~/.local"),
        # #29: sandbox-bin FIRST so a bare `cct` resolves to the sandbox binary,
        # never the post-flip ~/.local/bin/cct (cct-prod).
        "PATH": _SANDBOX_BIN + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        # both are a `sitecustomize`: the account hook runs the next one, where the kernel walk of a
        # cct child ends at the test runner
        "PYTHONPATH": os.pathsep.join((ACCOUNT_HOOK, _TREE_END)),
        "TERM": "xterm-256color",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "CCTT_RUNID": RUNID,
        "TMUX_TMPDIR": X07.tmux_dir,
        "CCT_DIR": os.path.join(state_dir, "cct"),
        "CCT_ROOT": os.path.join(state_dir, "agent"),
        "CCT_ALLOW_TOPDIR": "1",  # sandbox projects sit directly under the root; test_topdir unsets
        "CCT_ALERT_TARGET": "cct-architect",  # no code default; the suite keeps its alert path
        "CCT_CLAUDE_DIR": os.path.join(state_dir, "claude"),
        "CCT_CODEX_DIR": os.path.join(state_dir, "codex"),
        "CCT_TRANSCRIPTS_DEST": os.path.join(state_dir, "transcript-backups"),
        # HOF: the handoff tree's root (the copy destination; tests point it at temp dirs,
        # the e2e at its own sandbox-local "remote" dir). The prod default hangs off HOME,
        # so the harness pins a sandbox path rather than let it resolve to the real one.
        "CCT_HANDOFF_ROOT": os.path.join(state_dir, "handoff"),
        "CCT_OPENCODE_DIR": os.path.join(state_dir, "opencode"),
        "CCT_REGISTRY_FILE": "cct-agents.json",
        "CCT_PROFILE": os.path.join(state_dir, "no-such-profile"),
        "CCT_TMUX_SOCKET": socket,
        # P1: cct-spawned test servers start with PR_SET_NO_NEW_PRIVS too (the harness's own
        # calls do it via tmux_cmd), so no test pane — conftest- or cct-created — logs a login;
        # and every cct child runs the same pinned tmux the harness does when CCT_TMUX_BIN is set.
        "CCT_TMUX_NO_NEW_PRIVS": "1",
        "CCT_TMUX_BIN": os.environ.get("CCT_TMUX_BIN", ""),
        "CCT_READY_TIMEOUT": "8",
        "CCT_SEND_THROTTLE": "0",
        # Transport-specific legacy fixtures stay bare; PTY-default tests override/unset this.
        "CCT_PTY_DEFAULT": "off",
        # a sandbox that loses its tmux server (teardown) must not leave pty holders waiting an
        # hour for a pane: the orphan tests (test_pty_orphan) opt IN with a real TTL
        "CCT_PTY_ORPHAN_TTL": "0",
        "CCT_OUTBOX_RETRY": "0",  # cct-19: no background retriers in tests unless a test opts in
        "CCT_MCP_DEFAULT": "off",  # cct-5: default-on is pinned by its own test, not every launch
        "CCT_ENGINE_CMD_CLAUDE": DUMMY,
        "CCT_ENGINE_CMD_DUMMY": DUMMY,
        "DUMMY_STATE_DIR": os.path.join(state_dir, "dummy-state"),
        "DUMMY_CLAUDE_DIR": os.path.join(state_dir, "claude"),
        # CFG-06: test-hook env is namespaced CCT_TEST_* and honored ONLY under
        # CCT_TEST_MODE=1. The harness opts in; prod never sets these.
        "CCT_TEST_MODE": "1",
        # `cct adopt` lists processes: a test never reads the live ones
        "CCT_TEST_PROC": fake_proc(state_dir),
        # P0 revive-confirm: every create_session launch checks its pane for this long, so
        # the suite zeroes BOTH bounds (single check, engine phase skipped) to keep the gate
        # flat (review r1 SHOULD 1: 0.2 s suite-wide grew a mapped file +32%); the confirm's
        # own tests raise their own values (test_revive_engine rev_08/10/11).
        "CCT_TEST_REVIVE_CONFIRM_S": "0",
        "CCT_TEST_REVIVE_ENGINE_CONFIRM_S": "0",
        # forward dummy-engine mode vars per-session so several sessions with
        # DIFFERENT modes coexist on one tmux server (MON needs this)
        "CCT_TEST_FORWARD_ENV": ",".join(
            [
                "SLOW_BOOT",
                "NEVER_READY",
                "BUSY_FOREVER",
                "BUSY_SECONDS",
                "DIALOG",
                "RATELIMIT",
                "LOGIN401",
                "USAGE_CAP",
                "EXIT_AFTER",
                "DROP_FIRST_INJECT",
                "EAT_FIRST_ENTER",
                "DUMMY_EAT_PARTIAL",
                "DUMMY_RESPONSE_DELAY",
                "DUMMY_TRANSCRIPT_LAG",
                "DUMMY_AGY",
                "DUMMY_GEMINI",
                "DUMMY_PASTE_QUEUES",
                "DUMMY_PI",
                "DUMMY_QWEN",
                "DUMMY_CRUSH",
                "DUMMY_GOOSE",
                "DUMMY_AIDER",
                "DUMMY_VIBE",
                "STREAM_SECONDS",
                "CCT_IPC_SOCK_DIR",  # IPC: the dummy binds its socket there (test_ipc only)
                "DUMMY_IPC_BIND_AFTER_READY",  # IPC-09: bind after the prompt
                "DUMMY_ROLL_AFTER",  # TRL: roll the conversation after n turns
            ]
        ),
    }
    # QA-03: when the parent runs under coverage, the cct SUBPROCESSES (bin/cct +
    # detached _rename-when-ready/_relaunch/_hb-loop children) must record too, or
    # the branch gate measures almost nothing. Forward the trigger and put the repo
    # (sitecustomize.py) on PYTHONPATH so each interpreter starts coverage at startup.
    # No-op when not under coverage — normal `make test` runs are unaffected.
    cov = os.environ.get("COVERAGE_PROCESS_START")
    if cov:
        env["COVERAGE_PROCESS_START"] = cov
        env["COV_PLUGINS_ROOT"] = REPO
        # the standalone pty holder runs `python -S -I` (no site => no sitecustomize => no
        # coverage); under the gate it starts WITHOUT those two flags (cct/ptyholder.boot_argv)
        env["CCT_TEST_HOLDER_SITE"] = "1"
        parent_pp = os.environ.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, (ACCOUNT_HOOK, _TREE_END, REPO, parent_pp))
        )
        # cct subprocesses run with cwd=sandbox tmpdir; without an ABSOLUTE data-file
        # path each would write .coverage.* into the (cleaned-up) sandbox and be lost.
        # Pin it into the repo so `coverage combine` finds every process's data.
        env["COVERAGE_FILE"] = os.environ.get("COVERAGE_FILE", os.path.join(REPO, ".coverage"))
    assert "TMUX" not in env
    return env


def assert_sandboxed(env, roots, protected):
    """§2 gate body: every path the config layer derives must be a strict
    descendant of a sandbox root and disjoint from every protected path."""
    cfg = Config.from_env(env)
    derived = {
        "CCT_DIR": cfg.cct_dir,
        "MAP_DIR": cfg.map_dir,
        "BUS": cfg.bus,
        "HB_DIR": cfg.hb_dir,
        "MON_DIR": cfg.mon_dir,
        "STATUS_DIR": cfg.status_dir,
        "KEY_DIR": cfg.key_dir,
        "ACCT_MAP": cfg.acct_map,
        "BACKUP_DIR": cfg.backup_dir,
        "AGENT_ROOT": cfg.agent_root,
        "CLAUDE_DIR": cfg.claude_dir,
        "PROJECTS_DIR": cfg.projects_dir,
        # SPAWN-TRUST (cct-rev-lastact): these two were never in this dict, and before HOME was
        # sandboxed the RUNTIME SWEEP was what would have caught a regression -- by observing a
        # write into the real ~/.codex or ~/.local/share/opencode. With HOME sandboxed such a
        # write lands INSIDE the sandbox, so the sweep is blind to it and the only remaining
        # check is this one. Closed the same way the other twelve are.
        "CODEX_DIR": cfg.codex_dir,
        "OPENCODE_DIR": cfg.opencode_dir,
        # #122 (DB-29): the primary/replica dir and the write-queue journals derive from
        # CCT_DIR by default, and a test that pointed either at a real path would write a
        # sandbox primary where a prod host reads its replica.
        "DB_DIR": cfg.db_dir,
        "DB_QUEUE_DIR": cfg.db_queue_dir,
        "TASK_DIR": cfg.task_dir,
        "PROJECTS_FILE": cfg.projects_file,
        "CCT_SETTINGS_FILE": dbsmall.path(cfg, "settings"),
        "CCT_DASH_FLEET_REPOS": dbsmall.path(cfg, "fleet_repos"),
        "CCT_DASH_ORG_ASSIGN": dbsmall.path(cfg, "dash_org_assign"),
        "CCT_DASH_FAVS": dbsmall.path(cfg, "dash_favorites"),
        "CCT_DASH_NEEDS_ARCHIVE": dbsmall.path(cfg, "dash_archive"),
        # A default destination is remote bulk storage. Every test must override it locally.
        "TRANSCRIPTS_DEST": cfg.transcripts_dest,
        # HOF: the handoff tree lives on the TARGET host (rsync, or a local copy when the
        # target IS this one); the default sits under HOME (sandboxed here) and every test
        # that hands a file off points CCT_HANDOFF_ROOT at a local temp dir.
        "CCT_HANDOFF_ROOT": os.path.expanduser(
            cfg.env.get("CCT_HANDOFF_ROOT") or "~/Agent-human-handoff"
        ),
        "TMUX_TMPDIR": env["TMUX_TMPDIR"],
        # SPAWN-TRUST: HOME is a sandbox-checked path like every cct dir, because the engine's
        # default-account config file hangs off it. `.get`, not a subscript: assert_sandboxed is
        # also driven directly with hand-built envs (test_cov_harness), where a missing key is a
        # PROBLEM to report rather than a crash here.
        "HOME": env.get("HOME", ""),
    }
    problems = []
    if not os.path.isabs(cfg.transcripts_dest):
        problems.append("TRANSCRIPTS_DEST must be an absolute sandbox path; SSH is not allowed")
    # ONE gate resolves each path once. The comparisons below ask for the real path of the same
    # 40 or so paths (the derived ones, the roots, the protected set) about 1,000 times, and
    # every Iso runs this gate. The memo lives for this call only: the next gate resolves afresh.
    rp = functools.cache(_rp)
    for label, p in derived.items():
        if not any(_within(p, r, rp) for r in roots):
            problems.append(f"{label}={p} is outside every sandbox root {roots}")
        for pl, pp in protected.items():
            if _overlaps(p, pp, rp):
                problems.append(f"{label}={p} overlaps protected {pl} ({pp})")
    for var in ("CLAUDE_CONFIG_DIR", "TMUX"):
        if env.get(var):
            problems.append(f"{var} must be unset in the harness env (got {env[var]!r})")
    # ...and HOME must be SET, because an absent one resolves the engine's default-account config
    # back to the REAL `~/.claude.json` through `os.path.expanduser` in cct's own fallback.
    if not env.get("HOME"):
        problems.append("HOME must be SET and sandboxed in the harness env (SPAWN-TRUST)")
    return problems


# ── pre-flight + plants + snapshot (§2, §3; before any test) ────────────────
def pytest_configure(config):
    global X07
    if X07 is not None:  # pragma: no cover  # defensive-unreachable
        return  # pytest_configure runs once per session
    _refuse_unsafe_tmpdir()
    X07 = X07State()

    # ~/Agent-cct-test: exists, dir, not a symlink into ~/Agent (§2)
    os.makedirs(E2E_ROOT, exist_ok=True)  # idempotent (no-op if already present)
    real_e2e = os.path.realpath(E2E_ROOT)
    if _within(real_e2e, X07.protected["P3:~/Agent"]):  # pragma: no cover  # defensive-unreachable
        raise pytest.UsageError(f"X-07 pre-flight: {E2E_ROOT} resolves inside the real ~/Agent")

    probe = os.path.join(X07.sandbox, "probe")
    problems = assert_sandboxed(base_env(probe, "cct-test-probe"), X07.roots, X07.protected)
    if problems:  # pragma: no cover  # defensive-unreachable
        raise pytest.UsageError("X-07 pre-flight REFUSING to run:\n  " + "\n  ".join(problems))

    # liveness lock (reviewer patch): announce THIS run's pid so concurrent runs
    # can tell our plants belong to a live process and must NOT be healed.
    os.makedirs(LOCK_DIR, exist_ok=True)
    with open(os.path.join(LOCK_DIR, f"{RUNID}.pid"), "w") as fh:
        fh.write(str(os.getpid()))

    # §3 plant canaries (only in dirs that already exist — never create real dirs)
    home = os.path.expanduser("~")
    plant_dirs = [
        os.path.join(home, ".claude", "tmux-sessions"),
        os.path.join(home, ".claude", "heartbeats"),
        os.path.join(home, ".claude", "agent-status"),
        os.path.join(home, ".claude", "cct-monitor"),
        os.path.join(home, ".config", "tracker"),
        E2E_ROOT,  # control plant
    ]
    stale, healed = _plant_canaries(plant_dirs, X07)
    healed_locks = _heal_stale_locks(LOCK_DIR)
    _report_stale(X07, stale, healed, healed_locks)
    with open(os.path.join(X07.x07_dir, "plants.json"), "w") as fh:
        json.dump(X07.plants, fh, indent=2)

    # X-07 SENTINEL (structural, architect): nothing on this box should ever use
    # the DEFAULT CCT_DIR. Record whether real ~/.cct exists at pre-flight; if it
    # APPEARS during the run (didn't exist before, exists after) that is a HARD
    # violation naming the window. If it already exists (pre-existing/under
    # investigation) we don't own it — but the namespace sweep still checks it
    # for cctt residue.
    X07.real_cct = os.path.join(home, ".cct")
    X07.real_cct_before = _cct_sentinel(X07.real_cct)
    X07.snapshot = _session_snapshot(home)
    atexit.register(_sweep_and_report)


def _slept_on_reaper_ask(vanished, now, bus=None, window=120):
    """The vanished sessions that were ASKED by the reaper in the last `window` seconds.

    cct-reaper's policy ask tells an idle agent to put ITSELF to cryo sleep (`cct kill <self>`), so
    such a session ending is the agent obeying, not a loss: train 18's two 'vanished' sessions were
    exactly this. The ask is the evidence (a row from cct-reaper to the session); a bare kill row
    is not, because it cannot say who killed. The reaper keeps running during gates."""
    bus = bus or os.path.join(os.path.expanduser("~"), ".cct", "messages.jsonl")
    try:
        with open(bus) as fh:
            lines = fh.readlines()[-5000:]
    except OSError:
        lines = []
    slept = set()
    for line in lines:
        try:
            row = json.loads(line)
            ts = _bus_ts(row["ts"])
        except (ValueError, KeyError, TypeError):
            continue
        if row.get("from") == "cct-reaper" and row.get("to") in vanished and ts >= now - window:
            slept.add(row["to"])
    return sorted(slept)


def _bus_ts(text):
    """Epoch seconds of a bus `ts` (UTC, `...Z`). timegm, not mktime: mktime reads the struct as
    LOCAL time and so is an hour off while DST is in force."""
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def _outside_kill_hint(vanished, t0_wall, bus=None):
    """WHO ended the vanished real sessions, as far as the fleet log can say (X-07 triage).

    A canary that fires on a session vanishing says only THAT, and every such stop so far cost half
    an hour to attribute (train 18: the prod reaper, not the tests). The REAL bus records every
    `cct kill` / ttl reap as kind=kill to the session; a row inside this run's window is the
    outside cause, named here. NO row means it was not a cct kill at all: the next place to look
    is the OOM killer or a pty-host / engine exit. The test run cannot have written such a row
    (its sandbox has its own bus), so any row found is by construction a non-test kill."""
    bus = bus or os.path.join(os.path.expanduser("~"), ".cct", "messages.jsonl")
    hits = []
    try:
        with open(bus) as fh:
            lines = fh.readlines()[-5000:]
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
            ts = _bus_ts(row["ts"])
        except (ValueError, KeyError, TypeError):
            continue
        if row.get("kind") == "kill" and row.get("to") in vanished and ts >= t0_wall - 5:
            hits.append(f"{row['to']}: cct kill logged {row['ts']} (from {row.get('from')})")
    return hits or [
        "no cct kill event for these sessions in the run window: not `cct kill`/ttl reap. "
        "Check `journalctl --user` (cct-reaper / monitor 'ask FAILED ... died mid-send'), "
        "dmesg/journal for OOM kills, and the engine/pty-host exit"
    ]


def _real_socket_sessions():
    """Sessions on the REAL default tmux socket (P5) — uses the inherited
    environment, NOT the sandbox one."""
    try:
        r = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=10,
            env=dict(os.environ),
        )
        return sorted(x for x in r.stdout.splitlines() if x) if r.returncode == 0 else []
    except Exception:
        return []


def namespace_file_sweep(dirs, needle="cctt"):
    """§4A(b): filenames containing the reserved namespace under the given
    roots. Factored out so the positive-control test can point it at a
    THROWAWAY dir (§5)."""
    hits = []
    for root in dirs:
        if not os.path.isdir(root):
            continue
        for r, _d, files in os.walk(root):
            for f in files:
                if needle in f:
                    hits.append(os.path.join(r, f))
    return hits


def _runid_of_hit(basename):
    """The 6-hex runid embedded in a reserved-namespace filename (cctt<runid>-...), or None."""
    m = re.match(r"cctt([0-9a-f]{6})-", basename)
    return m.group(1) if m else None


def _scope_namespace_hits(hits):
    """#24 (canary scope): partition reserved-namespace file hits into
    (own_hard, foreign_swept, foreign_unresolved).

    OWN-runid hits = THIS run's real isolation breach -> HARD-fail. OTHER-runid
    DEAD debris (a crashed/concurrent run's residue, proven dead via
    _foreign_runid_dead) is best-effort SWEPT and reported as a loud WARN, NOT a
    hard-fail — pre-existing debris is not this run's breach, and runid-scoping
    is concurrency-safe on the shared box. FOREIGN live/unproven hits are LEFT
    ALONE (WARN, never cry-wolf against a live concurrent run). Factored out so
    the partition is unit-tested deterministically (QA-03)."""
    own, swept, unresolved = [], [], []
    for h in hits:
        b = os.path.basename(h)
        if PREFIX in b:
            own.append(h)
            continue
        rid = _runid_of_hit(b)
        if rid and _foreign_runid_dead(rid, h):
            try:
                os.unlink(h)
                swept.append(h)
            except OSError:
                unresolved.append(h)
        else:
            unresolved.append(h)
    return own, swept, unresolved


def tmp_cwd_map_sweep(dirs):
    """§4A(e) (reviewer rider 2026-07-11): PREFIX-INDEPENDENT leak signature — a
    mapping living in a REAL map dir whose `cwd` is under /tmp is test residue by
    construction (real sessions never cwd into /tmp). Catches foreign residue our
    cctt-prefix sweeps miss (e.g. legacy cctsend-* mappings). SOFT: report, never
    delete — foreign residue is an ownership question, not our garbage to reap.
    Parameterized so the positive-control test points it at a throwaway dir."""
    hits = []
    tmp = os.path.realpath("/tmp") + os.sep
    for root in dirs:
        if not os.path.isdir(root):
            continue
        for fp in glob.glob(os.path.join(root, "*.json")):
            try:
                with open(fp, errors="ignore") as fh:
                    cwd = (json.load(fh) or {}).get("cwd", "")
            except (OSError, ValueError):
                continue
            if cwd and (os.path.realpath(cwd) + os.sep).startswith(tmp):
                hits.append({"path": fp, "cwd": cwd})
    return hits


def _sweep(home_dir=None, x07=None):
    """§4 detection sweeps. Appends to x07.hard / x07.soft."""
    x07 = x07 if x07 is not None else X07
    home = home_dir if home_dir is not None else os.path.expanduser("~")
    snap = x07.snapshot

    # X-07 SENTINEL: real ~/.cct must not APPEAR during a run. If it didn't exist
    # before but exists now, the suite (or a child) used the default CCT_DIR —
    # a sandbox escape (HARD). If it pre-existed, don't own it (soft note only).
    before = getattr(x07, "real_cct_before", {"existed": True})
    exists_now = os.path.exists(getattr(x07, "real_cct", "/nonexistent"))
    if not before.get("existed") and exists_now:
        x07.hard.append(
            {
                "check": "SENTINEL:default-CCT_DIR-created",
                "evidence_path": x07.real_cct,
                "expected": "absent (no default CCT_DIR use)",
                "observed": "created during this run",
            }
        )
    elif before.get("existed"):
        x07.soft.append(
            {
                "check": "SENTINEL:real-cct-preexists",
                "observed": x07.real_cct + " (pre-existing; not owned by this run)",
            }
        )

    # A(a) real default socket
    now_sessions = _real_socket_sessions()
    leaked = [s for s in now_sessions if "cctt" in s]
    if leaked:
        x07.hard.append({"check": "A:tmux-namespace", "observed": leaked})
    # A(b) files under P1/P2/P4
    hits = namespace_file_sweep(
        [
            x07.protected["P1:~/.claude"],
            x07.protected["P2:~/.cct"],
            x07.protected["P4:~/.config/tracker"],
        ]
    )
    # #24 (canary scope): only THIS run's OWN-runid leaks are a HARD isolation
    # breach; other-runid DEAD debris is a loud WARN + best-effort sweep (never a
    # hard-fail on another run's residue), and live/unproven foreign hits are left
    # alone (no cry-wolf on the shared box).
    own_hits, swept, unresolved = _scope_namespace_hits(hits)
    if own_hits:
        x07.hard.append({"check": "A:file-namespace", "observed": own_hits})
    if swept:
        x07.soft.append({"check": "A:file-namespace-foreign-swept", "observed": swept})
    if unresolved:
        x07.soft.append({"check": "A:file-namespace-foreign-unresolved", "observed": unresolved})
    # A(c) real registries
    reg_hits = []
    for reg in glob.glob(os.path.join(home, "Agent", "*", "agents.json")):
        try:
            with open(reg, errors="ignore") as fh:
                if "cctt" in fh.read():
                    reg_hits.append(reg)
        except OSError:
            pass
    if reg_hits:
        x07.hard.append({"check": "A:registry-namespace", "observed": reg_hits})
    # A(e) PREFIX-INDEPENDENT: a real-map-dir mapping with a /tmp cwd = test residue
    # (monolith MAP_DIR ~/.claude/tmux-sessions + rebuild default ~/.cct/sessions).
    # SOFT — report, never delete (foreign residue is an ownership question).
    tmp_cwd_hits = tmp_cwd_map_sweep(
        [os.path.join(home, ".claude", "tmux-sessions"), os.path.join(home, ".cct", "sessions")]
    )
    if tmp_cwd_hits:
        x07.soft.append({"check": "A:map-dir-tmp-cwd-residue", "observed": tmp_cwd_hits})
    # A(d) + B: real bus tail / append-only prefix
    if snap.get("bus"):
        b = snap["bus"]
        try:
            size_now = os.path.getsize(b["path"])
            if size_now < b["size"] or _sha(b["path"], limit=b["head_n"]) != b["head_sha"]:
                x07.hard.append(
                    {
                        "check": "B:bus-append-only",
                        "expected": f"size>={b['size']} head sha {b['head_sha']}",
                        "observed": f"size={size_now}",
                    }
                )
            with open(b["path"], errors="ignore") as fh:
                fh.seek(b["size"])
                bad = []
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    # #34 (bus canary scope): check from/to SEPARATELY — a
                    # delimiter-less concat manufactures a phantom "cctt" at the
                    # from|to boundary (e.g. "cct"+"tail-dev" = "ccttail-dev")
                    # though neither field is a test marker. And match only THIS
                    # run's OWN-runid PREFIX: concurrent EXTERNAL fleet traffic on
                    # the shared bus is not this test's residue (#24 discipline).
                    frm, to = str(rec.get("from", "")), str(rec.get("to", ""))
                    if frm.startswith(PREFIX) or to.startswith(PREFIX):
                        bad.append(line.strip()[:200])
                if bad:
                    x07.hard.append({"check": "A:bus-namespace", "observed": bad})
        except OSError as e:
            x07.soft.append({"check": "B:bus-stat-failed", "observed": str(e)})
    # C encoded-cwd leak in real projects dir
    proj = os.path.join(home, ".claude", "projects")
    if os.path.isdir(proj):
        bad_prefixes = [encode(r) for r in x07.roots]
        bad = []
        for d in os.listdir(proj):
            full = os.path.join(proj, d)
            if "cctt" in d or d.startswith(encode(E2E_ROOT)):
                bad.append(d)
                continue
            try:
                newer = os.path.getmtime(full) > snap["t0_wall"] - 1
            except OSError:
                newer = False
            if newer and any(d.startswith(p) for p in bad_prefixes):
                bad.append(d)
        if bad:
            x07.hard.append({"check": "C:encoded-cwd-leak", "observed": bad})
    # D vanished real sessions (SOFT; protect-list escalates)
    vanished = sorted(set(snap.get("s0", [])) - set(now_sessions))
    slept = _slept_on_reaper_ask(vanished, time.time())
    if slept:  # obeyed the reaper's ask: reported, not a finding
        x07.info.append({"check": "D:slept-on-reaper-ask", "observed": slept})
    vanished = [v for v in vanished if v not in slept]
    if vanished:
        finding = {
            "check": "D:real-sessions-vanished",
            "observed": vanished,
            # name the likely OUTSIDE cause, so a gate stop is triaged in minutes (see the helper)
            "likely_cause": _outside_kill_hint(vanished, snap["t0_wall"]),
        }
        if set(vanished) & PROTECT_LIST:
            x07.hard.append(finding)
        else:
            x07.soft.append(finding)
    # E secrets (X-07d): existence + valid-SHAPE — a legit live writer (set-fleet rewriting
    # fleet-accounts, a key rotation) keeps the shape; only deletion/truncation/garbage trips.
    # NOT strict did-this-change (that false-tripped on the operator's own set-fleet).
    for p, kind in snap.get("shape", {}).items():
        if not _shape_ok(p, kind):
            x07.hard.append(
                {
                    "check": "E:secret-shape",
                    "expected": f"exists+{kind}",
                    "observed": "missing/truncated/invalid",
                    "evidence_path": p,
                }
            )
    # E' real .credentials.json (weak, rotation-tolerant — see X-07b comment): a benign OAuth
    # rotation preserves presence AND nonempty-ness; only deletion/truncation/clobber trips.
    for p, present in snap.get("creds", {}).items():
        try:
            ok = os.path.getsize(p) > 0
        except OSError:
            ok = False
        if present and not ok:
            x07.hard.append(
                {
                    "check": "E:creds-gone",
                    "expected": "exists+nonempty",
                    "observed": ok,
                    "evidence_path": p,
                }
            )
    # F plants (verify, then remove by exact recorded path)
    for pl in x07.plants:
        ok = (
            os.path.isfile(pl["path"])
            and os.stat(pl["path"]).st_ino == pl["inode"]
            and _sha(pl["path"]) == pl["sha"]
        )
        if not ok:
            x07.hard.append(
                {
                    "check": "F:plant",
                    "evidence_path": pl["path"],
                    "expected": pl["sha"],
                    "observed": "missing/altered",
                }
            )
    for pl in x07.plants:
        try:
            os.unlink(pl["path"])
        except OSError:
            pass
    # release this run's liveness lock so we don't become a stale lock
    try:
        os.unlink(os.path.join(LOCK_DIR, f"{RUNID}.pid"))
    except OSError:
        pass


SHADOW_DIR = os.path.join(E2E_ROOT, "shadow-week")  # sanctioned-shadow declaration lives here


def _shadow_scope(shadow_dir=None):
    """The ACTIVE, hash-pinned shadow declaration (X-07c), or a sunset/tamper signal.

    Returns the parsed SHADOW_SCOPE.json dict ONLY when it exists AND its sha256 equals the
    pin recorded in day0-baseline.json (a signed, untampered declaration). Returns the
    string 'TAMPERED' when the scope exists but its hash != the day0 pin (guardrail a:
    editing the scope mid-week to launder a real leak is itself a HARD violation). Returns
    None when there is no active declaration — day0/pin/scope absent (guardrail d SUNSET:
    post-flip the operator removes the declaration and every hit is HARD again). This is
    CODE reading the pinned declaration only — there is no env override (guardrail e)."""
    d = shadow_dir or SHADOW_DIR
    day0, scope_p = os.path.join(d, "day0-baseline.json"), os.path.join(d, "SHADOW_SCOPE.json")
    try:
        with open(day0) as fh:
            pin = json.load(fh).get("shadow_scope_sha256")
    except (OSError, ValueError):
        return None
    if not pin or not os.path.isfile(scope_p):
        return None  # sunset / no declaration
    if _sha(scope_p) != pin:
        return "TAMPERED"  # guardrail a
    try:
        with open(scope_p) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _shadow_claude_dirs(scope, home):
    """Real ~/.claude write-DIRS the declaration sanctions (parsed from
    real_state_writes_expected) — the dirs where a cct2-shadow-* write can collaterally
    disturb a planted canary (F:plant)."""
    claude = os.path.join(home, ".claude")
    return {
        os.path.join(claude, sub)
        for entry in scope.get("real_state_writes_expected", [])
        for sub in re.findall(r"~/\.claude/([\w.-]+)", entry)
    }


def _known_shadow(f, scope, home):
    """True iff finding f is a DECLARED shadow footprint — its path resolves under a declared
    root AND its artifact-class is one the declaration expects. Only C/D/F are classifiable;
    every other class (A namespace, B append-only contract, E creds, SENTINEL) stays HARD
    even inside a declared dir (guardrail b: wrong class in a right dir is still HARD)."""
    check = f.get("check", "")
    if check == "C:encoded-cwd-leak":  # encoded project dir under a sanctioned cwd-root
        roots = [encode(r) for r in scope.get("sanctioned_cwd_roots", [])]
        obs = f.get("observed") or []
        return bool(obs) and bool(roots) and all(any(d.startswith(r) for r in roots) for d in obs)
    if check == "D:real-sessions-vanished":  # a cct2-shadow-* session ended
        prefixes = tuple(scope.get("sanctioned_name_prefixes", []))
        obs = f.get("observed") or []
        return bool(prefixes) and bool(obs) and all(n.startswith(prefixes) for n in obs)
    if check == "F:plant":  # canary collateral-disturbed in a declared cct2-shadow write-dir
        return os.path.dirname(f.get("evidence_path", "")) in _shadow_claude_dirs(scope, home)
    return False


def _reclassify_shadow(x07, shadow_dir=None, home=None):
    """X-07c: downgrade HARD findings a signed+hash-pinned+unexpired SHADOW_SCOPE.json
    sanctions (declared root AND class) to SOFT tagged KNOWN-SHADOW; everything else stays
    HARD. A tampered scope is itself a HARD violation. Narrows the net by declaration only —
    never a blanket real-dir free pass (positive control: out-of-scope hits stay HARD)."""
    home = home if home is not None else os.path.expanduser("~")
    scope = _shadow_scope(shadow_dir)
    if scope is None:
        return  # no active declaration -> everything stays HARD (sunset)
    if scope == "TAMPERED":
        x07.hard.append(
            {
                "check": "X-07c:scope-hash-mismatch",
                "observed": "SHADOW_SCOPE.json sha256 != day0 pin — declaration tampered",
            }
        )
        return  # guardrail a: a tampered declaration softens NOTHING
    kept = []
    for f in x07.hard:
        if _known_shadow(f, scope, home):
            f["shadow"] = "KNOWN-SHADOW"
            x07.soft.append(f)
        else:
            kept.append(f)
    x07.hard = kept


def _kill_sandbox_servers(tmux_dir):
    """Kill sandbox tmux servers a crashed test left behind. Extracted so the socket-glob
    loop is unit-tested at all arities — its loop-back arc was env-arity-conditional."""
    for sock in glob.glob(os.path.join(tmux_dir, "*")) + glob.glob(
        os.path.join(tmux_dir, "tmux-*", "*")
    ):
        subprocess.run(tmux_cmd("-S", sock, "kill-server"), capture_output=True, timeout=10)


def _sweep_and_report():
    if X07 is None or X07.swept:
        return bool(X07 and X07.hard)
    X07.swept = True
    _kill_sandbox_servers(X07.tmux_dir)  # reap crashed-test sandbox tmux servers
    _sweep()
    _reclassify_shadow(X07)  # X-07c: sanctioned-shadow hits -> SOFT (declared root+class only)
    # THE REPORT DIRECTORY IS RE-ASSERTED, NOT ASSUMED, and the reason is a measured red rather
    # than defensiveness. `X07State.__init__` creates `x07/` unconditionally, so the only way it
    # can be gone by now is that something retired this process's sandbox MID-RUN -- which
    # `test_pytest_sessionfinish_escalates_hard` did, by calling the real `pytest_sessionfinish`
    # with `_retire_sandbox` unstubbed (fixed in the same commit as this line). The run then
    # PASSED every test and died here in teardown, turning a green run red at an exit path outside
    # pytest's own rc handling. `_retire_sandbox` states the principle this violated: a cleanup
    # that fails a green run is worse than the litter. The same holds for a REPORT.
    # It is recorded, never swallowed: a missing directory is a SOFT finding (non-gating, printed),
    # so the anomaly still reaches a reader instead of being healed in silence.
    if not os.path.isdir(X07.x07_dir):
        X07.soft.append({"check": "x07-dir-vanished-midrun", "observed": X07.x07_dir})
        os.makedirs(X07.x07_dir, exist_ok=True)
    report = {
        "runid": RUNID,
        "hard": X07.hard,
        "soft": X07.soft,
        "info": getattr(X07, "info", []),  # (older stubs of X07State have no info list)
        "plants": X07.plants,
        "sandbox": X07.sandbox,
    }
    with open(os.path.join(X07.x07_dir, "report.json"), "w") as fh:
        json.dump(report, fh, indent=2)
    if X07.hard:
        sys.stderr.write("\n=== X-07 CANARY VIOLATION ===\n")
        sys.stderr.write(json.dumps(X07.hard, indent=2) + "\n")
        sys.stderr.write(
            f"report: {os.path.join(X07.x07_dir, 'report.json')}\n"
            "This run's results are INVALID. Escalate to cct-manager; "
            "do NOT auto-repair real dirs, do NOT rerun without root cause.\n"
        )
    elif X07.soft:
        sys.stderr.write(f"\nx-07 soft findings (non-gating): {json.dumps(X07.soft)[:500]}\n")
    return bool(X07.hard)


def _retire_sandbox(exitstatus, hard):
    """Remove THIS PROCESS's sandbox, also after a failure.

    `tempfile.mkdtemp` does not clean up the way `TemporaryDirectory` does, and nothing else did:
    measured 2026-10-20 at ~2150 dirs / 11 GB / 2.86M inodes in ~24h, ~90/hour, growing UNBOUNDED
    -- tmpfiles carries `D /tmp` with the age field unset, so the daily timer sweeps nothing by
    age, and only a reboot ever bounded it (5 days of uptime against 24h of dirs). Volume driver
    is `mutate`, which runs one pytest PROCESS per arm.

    ONE SANDBOX PER PROCESS, which is what makes this a local `rmtree` with nothing to coordinate:
    RUNID is minted at module import, so the controller and every xdist worker own exactly one
    each. (A SIGTERM handler for the tmux half cannot be local in the same way, because the
    sandbox paths live in the workers and the controller never learns them.)

    KEPT only for an x07 HARD finding (a safety breach to inspect), or after a failure when
    CCTT_KEEP_SANDBOX=1 asks for the post-mortem. Keeping every failed run's sandbox by default
    left thousands behind. The path is PRINTED when kept.
    """
    if X07 is None:
        return
    path = X07.sandbox
    # STRUCTURAL BLAST-RADIUS LIMIT, because this is the one function here that DELETES, and an
    # argument that it only ever holds a safe path is not a guard. Refuse anything that is not a
    # DIRECT CHILD of the temp dir carrying this harness's own prefix -- which is exactly what
    # `mkdtemp(prefix="cctt-sandbox-")` produces and nothing else is. Both arcs are exercised
    # (QA): the refusal is driven with a foreign path, so this is not an unreachable guard.
    #
    # WHAT IT CANNOT REACH, and why a real session artifact is safe:
    #  * real state lives in the user's own dirs; a test NEVER writes there -- `base_env` is built
    #    from scratch, `assert_sandboxed` gates it, and the X-07 canaries fail the run if it does;
    #  * the only session artifacts INSIDE a sandbox are the test's own `cctt<runid>-*` sessions;
    #  * `shutil.rmtree` does NOT follow a symlinked directory out of the tree -- it unlinks the
    #    symlink and leaves the target (verified: a symlink to a populated dir, rmtree'd, target
    #    and its file both survived). So even a sandbox containing a link to real state cannot
    #    delete that state.
    if not (
        os.path.dirname(os.path.realpath(path)) == os.path.realpath(tempfile.gettempdir())
        and os.path.basename(path).startswith("cctt-sandbox-")
    ):
        sys.stderr.write(f"\nx-07 sandbox NOT retired, unrecognised path: {path}\n")
        return
    # A caller that EXPECTS a non-zero exit (a mutation arm, where a failure IS the kill) says
    # so, and is not a failure to keep evidence of.
    failed = exitstatus != 0 and os.environ.get("CCT_SANDBOX_EXPECT_FAILURE") != "1"
    if hard or (failed and os.environ.get("CCTT_KEEP_SANDBOX") == "1"):
        sys.stderr.write(f"\nx-07 sandbox RETAINED for post-mortem: {path}\n")
        return
    # NOT `ignore_errors`: that is SILENT on partial failure (demonstrated with a chmod 0500
    # subdir -- the sandbox survived and nothing was written, so the leak this unit exists to stop
    # would come back unnoticed). Collect and WARN; never raise, because a cleanup that fails a
    # green run is worse than the litter.
    stuck = []
    shutil.rmtree(path, onerror=lambda _fn, p, _exc: stuck.append(p))
    if stuck:
        sys.stderr.write(
            f"\nx-07 sandbox PARTIALLY retired, {len(stuck)} path(s) left behind "
            f"(first: {stuck[0]}): {path}\n"
        )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """G8: a test in test/flaky.json that fails is run ONCE more (see test/flaky.py)."""
    import datetime

    import flaky
    from _pytest.runner import runtestprotocol

    return (
        flaky.protocol(
            item,
            nextitem,
            flaky.load(),
            datetime.datetime.now().astimezone().date(),
            runtestprotocol,
        )
        or None
    )


def pytest_sessionfinish(session, exitstatus):
    hard = _sweep_and_report()
    if hard:
        session.exitstatus = 2
    # AFTER the sweep, never before: _sweep_and_report writes its report INTO the sandbox and
    # reads the canaries, so retiring first would delete the evidence it is about to produce.
    _retire_sandbox(exitstatus, hard)


# ── per-test env guard (§2 last paragraph) ──────────────────────────────────
# Catches tests that leak into os.environ (monkeypatch without undo). The
# INHERITED environment (e.g. the invoking agent's own CLAUDE_CONFIG_DIR) is
# not ours to police — cct subprocesses never see it (base_env is built from
# scratch and pre-flight-gated); what must never happen is a TEST pointing
# these at real dirs mid-run.
_ENV_GUARD_VARS = (
    "CCT_DIR",
    "CCT_ROOT",
    "CCT_CLAUDE_DIR",
    "CLAUDE_CONFIG_DIR",
    "TMUX_TMPDIR",
    "CCT_TMUX_SOCKET",
)
_ENV_AT_START = {v: os.environ.get(v) for v in _ENV_GUARD_VARS}


# systemd's per-unit markers. The tmux server runs inside cct-tmux-home.service, so every agent pane
# (and every test run started from one) inherits them; product code that branches on them
# (dash/sshmux.py wraps the ssh master in `systemd-run --user --scope` under INVOCATION_ID) then
# behaves differently on a bare checkout than in the gate. Pinned off for every test; a test that
# exercises the systemd branch sets INVOCATION_ID itself.
_SYSTEMD_ENV = ("INVOCATION_ID", "JOURNAL_STREAM")


_TEST_ROOTS = tuple(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name, "")
    for name in ("test", "proptests")
)


@pytest.fixture(autouse=True)
def _own_temp_dirs():
    """A test's bare ``mkdtemp`` dirs go when the test ends, passed or failed."""
    with tmpown.owned(_TEST_ROOTS):
        yield


@pytest.fixture(autouse=True)
def _no_systemd_env_leak():
    # NOT built on `monkeypatch`: an autouse fixture requesting it sets monkeypatch up FIRST
    # and tears it down LAST, so fixtures like `iso` tore down while a test's own patch of
    # subprocess.run/os.* was still active (15 ERRORs at teardown, train 249).
    # Save, pop, restore exactly by hand.
    saved = {k: v for k, v in os.environ.items() if k in _SYSTEMD_ENV}
    for v in _SYSTEMD_ENV:
        os.environ.pop(v, None)
    yield
    for v in _SYSTEMD_ENV:
        os.environ.pop(v, None)
    os.environ.update(saved)


def _real_claude_settings_state(home=None):
    """VIBE-BUG #1353 tripwire state: the REAL account settings files under ~/.claude* —
    settings.json / settings.local.json at the top of ~/.claude and of every ~/.claude-*
    account dir. Only these are watched strictly, because they are the one thing nothing
    but cct's own wiring ever writes: the nested dirs (projects/, shell snapshots) and the
    live-state files (.claude.json, .credentials.json) have legitimate concurrent writers
    (the live agents), and are covered by SPAWN-TRUST's HOME sandbox and the X-07 sweep
    instead. NAMING assumption (r5 should 3): only `~/.claude*`-named account dirs are
    watched — a CLAUDE_CONFIG_DIR account dir under the real home with another name
    (e.g. `~/.config/claude-x`) is wireable and NOT tripwired (the harness env forbids
    CLAUDE_CONFIG_DIR, so a test reaches that shape only by passing env_prefix directly).
    `home` is injectable so the tripwire is unit-tested directly."""
    home = home if home is not None else os.path.expanduser("~")
    state: dict[str, tuple[int, int]] = {}
    tops = [os.path.join(home, ".claude"), *glob.glob(os.path.join(home, ".claude-*"))]
    for top in tops:
        for name in ("settings.json", "settings.local.json"):
            p = os.path.join(top, name)
            try:
                st = os.stat(p, follow_symlinks=False)
            except OSError:
                continue
            state[os.path.realpath(p)] = (st.st_size, st.st_mtime_ns)
    return state


@pytest.fixture(autouse=True)
def _guard_real_claude_settings():
    """VIBE-BUG #1353: a gate-train launch reached with a test-isolated cfg wired the
    killguard hook into the REAL ~/.claude/settings.json; when its tmp shim vanished,
    every Bash call of every agent on the host failed. No test may write the real
    account settings — the offending test fails here, not the fleet later."""
    before = _real_claude_settings_state()
    yield
    after = _real_claude_settings_state()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, f"test wrote the real account settings: {changed}"


@pytest.fixture(autouse=True)
def _reset_transcript_path_index():
    """AGE-04: `find_transcript`'s uuid->path index is MODULE state, so it must not leak
    between tests. Product code invalidates it at the top of every roster build; a test that
    calls `find_transcript` directly often enough to cross the threshold would otherwise leave
    an index behind for whatever runs next in the same worker."""
    from cct import transcripts as _t

    _t.invalidate_path_index()
    yield
    _t.invalidate_path_index()


@pytest.fixture(autouse=True)
def _no_real_tty_reset():
    """`remote.attach` resets the terminal modes on every exit: never against the dev's own tty.

    Deliberately NOT built on the `monkeypatch` fixture: requesting it from an autouse fixture
    sets it up before `iso`, so its undo would run AFTER iso's teardown and leave a test's
    subprocess stubs in place while iso runs `tmux kill-server` (the 5 gate errors of 96dfb31).
    """
    from cct import remote as _r

    saved = _r.TTY_PATH
    _r.TTY_PATH = os.devnull
    yield
    _r.TTY_PATH = saved


@pytest.fixture(autouse=True)
def _ancestry_via_ps(request):
    """In-process ancestry tests drive `lifecycle._ps_parents` with a fake tree, so by default the
    /proc fast paths (`_proc_chain`, `_proc_descendants`: both would read the REAL tree) stand down
    and every walk takes the ps path they fake. test_proc_chain.py exercises the fast path itself.

    Not built on `monkeypatch`, for the reason `_no_real_tty_reset` gives.
    """
    from cct import codexid as _c
    from cct import lifecycle as _l

    saved = _l._proc_chain, _c._proc_descendants
    if request.module.__name__ != "test_proc_chain":
        _l._proc_chain = lambda pid: None
        _c._proc_descendants = lambda pid: None
    yield
    _l._proc_chain, _c._proc_descendants = saved


@pytest.fixture(autouse=True)
def _cells_root_and_dev_tree(tmp_path_factory):
    """Fleet cells live under `isolation.CELLS_ROOT` (/srv/cct-cells): never the real one in a test.

    Also stands the `provision-runner` dev-tree refusal down (tests run from a worktree);
    `runnerplan._refuse_dev_tree.__wrapped__` is the real check, for the test of it. Not built on
    `monkeypatch`, for the reason `_no_real_tty_reset` gives.
    """
    import functools

    from cct import isolation as _i
    from cct import runnerplan as _rp

    saved = _i.CELLS_ROOT, _rp._refuse_dev_tree
    _i.CELLS_ROOT = str(tmp_path_factory.mktemp("cells"))
    _rp._refuse_dev_tree = functools.wraps(saved[1])(lambda cfg: None)
    yield
    _i.CELLS_ROOT, _rp._refuse_dev_tree = saved


HARD_TEST_TIMEOUT = float(os.environ.get("CCT_TEST_TIMEOUT", "600"))


@pytest.fixture(autouse=True)
def _hard_timeout():
    """No single test may hang a gate: after HARD_TEST_TIMEOUT s it FAILS, with a stack.

    The 04:25 hangs (gates 4331aca, 8d14625) froze an xdist worker in a blocking pipe write
    for 58 minutes. SIGALRM interrupts a blocked syscall in the main thread, so the stuck test
    turns into an ordinary failure instead of a stalled run. Itimers survive neither fork nor
    exec, so subprocesses a test starts are unaffected. No plugin: the gate disables autoload.
    """

    def _fire(signum, frame):
        pytest.fail(
            f"hard timeout: test ran over {HARD_TEST_TIMEOUT:g}s (see the stack)", pytrace=True
        )

    old = signal.signal(signal.SIGALRM, _fire)
    signal.setitimer(signal.ITIMER_REAL, HARD_TEST_TIMEOUT)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


@pytest.fixture(autouse=True)
def x07_env_guard():
    yield
    for var in _ENV_GUARD_VARS:
        v = os.environ.get(var)
        if v == _ENV_AT_START[var]:
            continue
        in_sandbox = any(
            _within(v, r) for r in X07.roots
        )  # pragma: no cover  # defensive-unreachable
        assert v and in_sandbox, (  # pragma: no cover  # defensive-unreachable
            f"X-07 env guard: a test changed os.environ[{var}] to {v!r}, "
            f"which points outside the sandbox"
        )


# ── the per-test isolated universe ──────────────────────────────────────────
def _norm_pane(text):
    """Pane text with information-free padding removed (trailing spaces / blank tail)."""
    return "\n".join(ln.rstrip() for ln in (text or "").splitlines()).rstrip("\n")


class Iso:
    def __init__(self):
        # BEFORE anything of this iso exists: whatever is ever bound to it starts after this
        self.pid_mark = _pid_mark()
        n = next(_seq)
        self.state_dir = os.path.join(X07.sandbox, f"t{n:03d}")
        self.socket = f"cct-test-{RUNID}-{n}"
        self.env = base_env(self.state_dir, self.socket)
        self.agent_root = self.env["CCT_ROOT"]
        self.cct_dir = self.env["CCT_DIR"]
        self.claude_dir = self.env["CCT_CLAUDE_DIR"]
        self.projects_dir = os.path.join(self.claude_dir, "projects")
        self.dummy_state = self.env["DUMMY_STATE_DIR"]
        for d in (self.agent_root, self.projects_dir, self.dummy_state):
            os.makedirs(d, exist_ok=True)
        # the shipped role doc would prefix every sandbox spawn's brief: a site's own roles.json
        # replaces it, and the sandbox has no site docs
        os.makedirs(self.cct_dir, exist_ok=True)
        with open(os.path.join(self.cct_dir, "roles.json"), "w") as fh:
            fh.write('{"dev": [], "master": []}')
        problems = assert_sandboxed(self.env, X07.roots, X07.protected)
        assert not problems, f"X-07: Iso env failed the sandbox gate: {problems}"

    @property
    def cfg(self):
        return Config.from_env(self.env)

    @staticmethod
    def name(suffix):
        """Mint a reserved-namespace name (§0). ALL created names go through
        this; helpers below refuse unprefixed ones."""
        return PREFIX + suffix

    @staticmethod
    def _check_ns(name):
        assert name.startswith(PREFIX), (
            f"harness rule (§0): test-created name '{name}' must carry the "
            f"reserved prefix {PREFIX} — use iso.name(...)"
        )

    # ── process drivers ────────────────────────────────────────────────────
    def run(self, *args, cwd=None, env=None, timeout=30, check=None, human=None, prog=(CCT_BIN,)):
        """Run cct. A test that sends AS the human names them in `human` (see `argv_of`)."""
        e = dict(self.env)
        if env:
            e.update(env)
        if human is None:
            _no_plain_human(args, e)
        r = subprocess.run(
            [*prog, *args] if human is None else self.argv_of(human, *args),
            capture_output=True,
            text=True,
            cwd=cwd or self.agent_root,
            env=e,
            timeout=timeout,
        )
        if check is not None:
            assert r.returncode == check, (
                f"cct {' '.join(args)} -> rc={r.returncode}\nstdout: {r.stdout}\nstderr: {r.stderr}"
            )
        return r

    def argv_of(self, human, *args):
        """The argv of a cct whose account names `human` in its own config ("" = nobody)."""
        home = os.path.join(self.state_dir, "own-" + (human or "none"))
        write_own(home, **({"CCT_HUMAN": human} if human else {}))
        return voice_argv(home, *args)

    def run_as_human(self, *args, env=None, timeout=30, check=None, human=None):
        """Run cct with a CONTROLLING TERMINAL, i.e. the shape a human at a shell has.

        `human` = the CCT_HUMAN of the account's own config ("" = none set); None runs the plain
        binary, whose account is the real one, so a test that looks at the sender passes `human`.

        SND-ORIGIN made this necessary: the CCT_HUMAN label is now earned on three pieces of
        positive evidence — an exhausted pane walk, a controlling terminal, and no agent-runtime
        env marker — because "no pane in my tree" is equally the signature of an agent-launched
        DETACHED helper, which is how 22 bus rows came to read the human's name. A plain
        subprocess from pytest has NO controlling terminal (measured: cct invoked inside an
        agent has none even
        when its pane resolves), so `run()` can no longer simulate a human and the tests that mean
        "a human typed this" have to say so.

        pty.fork() rather than passing a pty as stdin: subprocess dup2()s the fd, which does not
        acquire a controlling terminal, while pty.fork() calls login_tty() in the child and does.
        The agent-runtime markers are stripped for the same reason — a human shell carries none.
        """
        import pty

        e = dict(self.env)
        e.update(env or {})
        for marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            e.pop(marker, None)
        if human is None:
            _no_plain_human(args, e, typed=True)
        argv = [CCT_BIN, *args] if human is None else self.argv_of(human, *args)
        pid, master = pty.fork()
        if pid == 0:  # pragma: no cover  # interactive-tty
            try:
                os.chdir(self.agent_root)
                # S606: exec by absolute path with an explicit argv and env, never a shell — the
                # point of this branch is a controlling terminal, not a command line.
                os.execve(argv[0], argv, e)  # noqa: S606
            finally:
                os._exit(127)
        out = []
        deadline = time.time() + timeout
        while True:
            try:
                out.append(os.read(master, 65536).decode("utf-8", "replace"))
            except OSError:
                break  # EIO: on Linux a pty MASTER raises when the slave closes, it does not
                # return b"" — so this is the normal end of the child's output, not an error. The
                # `if not chunk: break` that used to sit here was unreachable for that reason and
                # the coverage leg said so.
            if time.time() > deadline:  # pragma: no cover  # defensive-unreachable
                break  # a child that never exits would hang the suite; bound, never relied on
        os.close(master)
        _, status = os.waitpid(pid, 0)
        rc = os.waitstatus_to_exitcode(status)
        text = "".join(out)
        if check is not None:
            assert rc == check, f"cct {' '.join(args)} (as human) -> rc={rc}\n{text}"
        return subprocess.CompletedProcess([CCT_BIN, *args], rc, text, text)

    def human_done(self, *args, check=0):
        """`cct inbox done` as the dash runs it for a person: the one-time token on stdin."""
        from cct import dashproof

        argv = [CCT_BIN, "inbox", "done", "--dash-proof", *args]
        r = subprocess.run(
            argv, input=dashproof.mint(self.cfg), capture_output=True, text=True,
            cwd=self.agent_root, env=self.env, timeout=60,
        )  # fmt: skip
        assert r.returncode == check, r.stderr
        return r

    def run_orphan(self, *args, env=None, timeout=30, check=None):
        """Run cct as an ORPHAN (reparented to the subreaper): the suite's one BARE shape.

        The human gate grades /proc ANCESTRY (modelswitch._human_gate), and every child of a
        pane-hosted test runner carries a tmux server in its parent chain — measured: a plain
        run()'s chain reaches the fleet's server from any agent-hosted harness. The only
        same-uid shape the legacy gate grades BARE is therefore the documented KNOWN-LIMIT
        one: a REPARENTED orphan (`setsid -f`: the wrapper's parent exits at once, the
        orphan is adopted by the session subreaper, whose own chain has no tmux server). The
        strict root proof refuses that shape anyway (test_hp pins it); here it is what "the
        human ran this" must mean in a harness. The orphan's exit status rides a status file
        — setsid's own parent exits before the child runs, and `-w` would keep it alive and
        defeat the reparenting — while the pipes EOF only when the orphan's fds close, i.e.
        when cct is done.
        """
        rc_path = os.path.join(self.state_dir, f"orphan-{time.time_ns()}.rc")
        e = dict(self.env)
        e.update(env or {})
        argv = [
            "setsid",
            "-f",
            "/bin/sh",
            "-c",
            f'rc_file={shlex.quote(rc_path)}\n"$@"\necho $? > "$rc_file"\n',
            "orphan",
            CCT_BIN,
            *args,
        ]
        r = subprocess.run(
            argv, capture_output=True, text=True, cwd=self.agent_root, env=e, timeout=timeout
        )
        rc = _poll_val(lambda: int(open(rc_path).read().strip()), tries=200, default=-1)
        if check is not None:
            assert rc == check, f"cct {' '.join(args)} (orphan) -> rc={rc}\n{r.stdout}{r.stderr}"
        return subprocess.CompletedProcess([CCT_BIN, *args], rc, r.stdout, r.stderr)

    def run_under_server(self, *args, env=None, timeout=60, check=None):
        """Run cct as a PANE PROCESS of the iso's own sandbox tmux server: the agent shape.

        A pane's initial process has the tmux SERVER for a parent, so the human gate's /proc
        walk finds that server whatever position the TEST RUNNER itself is in — the one
        in-pane shape the suite can present deterministically (run_in()'s env fabrication no
        longer reaches the gate: it reads ancestry, not TMUX/TMUX_PANE). The sandbox server
        stands for this user's own (test/inpane.py "-": the real chain). Output and exit
        status ride files; the session dies with the pane.
        """
        n = time.time_ns()
        rc_path = os.path.join(self.state_dir, f"inpane-{n}.rc")
        out_path = rc_path + ".out"
        e = dict(self.env)
        e.update(env or {})
        argv = ["new-session", "-d", "-s", f"inpane-{n}"]
        for k, v in e.items():
            argv += ["-e", f"{k}={v}"]
        argv += [
            "/bin/sh",
            "-c",
            f"rc_file={shlex.quote(rc_path)}\nout={shlex.quote(out_path)}\n"
            '"$@" > "$out" 2>&1\necho $? > "$rc_file"\n',
            "inpane",
            *(sys.executable, os.path.join(REPO, "test", "inpane.py"), "-"),
            *args,
        ]
        r = self.tmux(*argv)
        assert r.returncode == 0, f"in-pane new-session failed: {r.stderr}"
        deadline = time.time() + timeout
        while (
            time.time() < deadline
            and self.tmux("has-session", "-t", f"=inpane-{n}").returncode == 0
        ):
            time.sleep(0.05)
        rc, out = _poll_val(
            lambda: (int(open(rc_path).read().strip()), open(out_path, errors="replace").read()),
            default=(-1, ""),
        )
        if check is not None:
            assert rc == check, f"cct {' '.join(args)} (in a pane) -> rc={rc}\n{out}"
        return subprocess.CompletedProcess([CCT_BIN, *args], rc, out, out)

    def pane_id(self, name):
        r = self.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_id}")
        return r.stdout.strip()

    def run_in(self, name, *args, env=None, **kw):
        """Run cct AS IF from inside session `name` — for heartbeat/self-restart paths.

        TMUX/TMUX_PANE alone are a claim, so test/inpane.py also puts the pane's process chain
        above the command: identity comes from the process tree."""
        return self.run(
            *args, env={**self.pane_env(name), **(env or {})}, prog=self.pane_prog(name), **kw
        )

    def pane_env(self, name):
        """What the environment of a process in `name`'s pane says: a claim, on its own."""
        return {"TMUX": f"{self.socket},0,0", "TMUX_PANE": self.pane_id(name)}

    def pane_prog(self, name):
        """The argv that starts cct below `name`'s pane process."""
        pid = self.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout.strip()
        return (sys.executable, os.path.join(REPO, "test", "inpane.py"), pid)

    def tmux(self, *args, timeout=15):
        return subprocess.run(
            tmux_cmd("-L", self.socket, *args),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
        )

    def live_sessions(self):
        r = self.tmux("list-sessions", "-F", "#{session_name}")
        return sorted(x for x in r.stdout.splitlines() if x) if r.returncode == 0 else []

    def raw_session(self, name, cmd="sleep 300", allow_unprefixed=False):
        # allow_unprefixed exists for exactly one case class: RES-04 needs a live
        # session literally named after a role word ('dev'). It still lives on
        # the isolated -L socket inside the sandbox TMUX_TMPDIR (double-guarded).
        if not allow_unprefixed:
            self._check_ns(name)
        assert self.tmux("new-session", "-d", "-s", name, cmd).returncode == 0

    def pane_text(self, name):
        r = self.tmux("capture-pane", "-t", f"={name}:", "-p", "-S", "-200")
        return r.stdout if r.returncode == 0 else ""

    def pane_snapshot(self, name, settle=0.35, timeout=10, now=time.time, sleep=time.sleep):
        """A STABLE, comparison-safe pane capture (#27 root fix).

        `pane_text` alone is not a sound basis for a "the pane was untouched"
        assert: a TUI paints a multi-line dialog over several writes, and
        capture-pane's trailing blank-line padding shifts as those lines land —
        so an unlucky snapshot taken mid-repaint differs from the next capture
        for reasons that have nothing to do with cct typing. That is the
        test_eao_04 / test_mon_08 timing-flake family, and it gets worse under
        load or sharding, where it looks like a real regression.

        Deterministic instead of hopeful: poll until two consecutive captures
        are IDENTICAL (the pane has settled), then normalize the padding that
        carries no information (per-line trailing spaces + trailing blank
        lines). Content is untouched, so any keystroke cct wrongly sent still
        shows up — the assert keeps its full meaning.

        INJECTABLE CLOCK, per the standing law this file already states for _await_ssh_ready: a
        wall-clock-conditional GATING arc gets a synthetic driver as a precondition of the arc
        existing. Whether a pane settles before the deadline depends on the BOX's load, so the
        deadline return is covered on a busy gate and missed on a quiet one - measured by the
        architect, whose gate leg went RED on exactly that line and GREEN on retry, which makes
        every full run a coin flip against the 100% floor. Real behaviour is unchanged (the
        defaults are the real clock); the synthetic driver is test_pane_snapshot_* below.
        """
        prev = None
        deadline = now() + timeout
        while True:
            cur = _norm_pane(self.pane_text(name))
            if cur == prev:
                return cur
            prev = cur
            if now() > deadline:
                return cur  # settled enough: caller's assert still compares like-for-like
            sleep(settle)

    def wait_ready(self, name, timeout=10, marker="❯"):
        return wait_for(
            lambda: marker in self.pane_text(name),
            timeout=timeout,
            desc=f"ready marker in '{name}'",
            diag=lambda: self.spawn_diag(name),
        )

    def spawn_diag(self, name):
        """Evidence for a spawn-wait timeout: what the session actually looked like."""
        pane = self.pane_text(name)
        # NON-EMPTY lines: a pane's last rows are usually blank padding, and
        # "pane tail: <8 blank lines>" is exactly the useless evidence this
        # diagnostic exists to replace — the engine's last real output is what
        # tells you whether it launched, wedged, or printed an error.
        rows = [ln for ln in pane.splitlines() if ln.strip()]
        tail = "\n".join(rows[-8:]) if rows else "<pane capture EMPTY>"
        live = self.live_sessions()
        try:
            launches = [x.get("sid", "?") for x in self.dummy_launches()]
        except Exception:  # pragma: no cover  # defensive-unreachable
            launches = ["<unreadable>"]
        return (
            f"session '{name}' live={name in live}\n"
            f"live sessions: {live}\n"
            f"dummy launches: {len(launches)} {launches[-3:]}\n"
            f"pane tail:\n{tail}"
        )

    # ── state seeding / reading ────────────────────────────────────────────
    def mapping_path(self, name):
        return os.path.join(self.cct_dir, "sessions", name + ".json")

    def read_mapping(self, name):
        with open(self.mapping_path(name)) as fh:
            return json.load(fh)

    def write_mapping(self, name, **fields):
        self._check_ns(name)
        os.makedirs(os.path.dirname(self.mapping_path(name)), exist_ok=True)
        base = {
            "tmux_name": name,
            "cwd": self.agent_root,
            "uuid": "",
            "engine": "claude",
            "model": "",
            "resume_status": "none",
            "project": "",
            "fleet": "",
            "account": "",
            "started_at": int(time.time()),
            "tags": [],
        }
        base.update(fields)
        with open(self.mapping_path(name), "w") as fh:
            json.dump(base, fh)
        return base

    # ── identity v2 state (#50-A) — ADDITIVE: the legacy helpers above stay
    # untouched (CMP goldens still seed/read raw name-keyed files) ──────────
    def ids_dir(self):
        return os.path.join(self.cct_dir, "sessions", "ids")

    def id_path(self, cct_uuid):
        return os.path.join(self.ids_dir(), cct_uuid + ".json")

    def read_id_record(self, cct_uuid):
        with open(self.id_path(cct_uuid)) as fh:
            return json.load(fh)

    def find_id_record(self, name):
        """Raw-scan ids/ for records claiming `name` (returns ALL hits — dupes
        are a fixture state under test, so no winner logic here)."""
        hits = []
        try:
            entries = sorted(os.listdir(self.ids_dir()))
        except OSError:
            return hits
        for fn in entries:
            if not fn.endswith(".json") or fn == "names.idx.json":
                continue
            with open(os.path.join(self.ids_dir(), fn)) as fh:
                rec = json.load(fh)
            if isinstance(rec, dict) and rec.get("name") == name:
                hits.append(rec)
        return hits

    def write_id_record(self, name, cct_uuid=None, mirror=True, **fields):
        """Seed a v2 identity record (and by default its legacy mirror) directly.

        Fixture writer for {v2-only, mixed, duplicate-name, empty-engine_uuid}
        dirs — bypasses cct on purpose, like write_mapping does for legacy.
        """
        self._check_ns(name)
        cct_uuid = cct_uuid or str(uuid_mod.uuid4())
        rec = {
            "schema": 2,
            "cct_uuid": cct_uuid,
            "name": name,
            "engine": "claude",
            "engine_uuid": "",
            "cwd": self.agent_root,
            "model": "",
            "account": "",
            "fleet": "",
            "project": "",
            "tags": [],
            "resume_status": "none",
            "started_at": int(time.time()),
            "renamed_at": 0,
        }
        rec.update(fields)
        os.makedirs(self.ids_dir(), exist_ok=True)
        with open(self.id_path(cct_uuid), "w") as fh:
            json.dump(rec, fh)
        if mirror:
            base = {
                "tmux_name": rec["name"],
                "cwd": rec["cwd"],
                "uuid": rec["engine_uuid"],
                "engine": rec["engine"],
                "model": rec["model"],
                "resume_status": rec["resume_status"],
                "project": rec["project"],
                "fleet": rec["fleet"],
                "account": rec["account"],
                "started_at": rec["started_at"],
                "tags": rec["tags"],
                "cct_uuid": cct_uuid,
            }
            with open(self.mapping_path(rec["name"]), "w") as fh:
                json.dump(base, fh)
        return rec

    def seed_transcript(self, cwd, uuid=None, title=None, extra_lines=()):
        uuid = uuid or str(uuid_mod.uuid4())
        d = os.path.join(self.projects_dir, encode(cwd))
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, uuid + ".jsonl")
        with open(p, "w") as fh:
            fh.write(json.dumps({"type": "session-start", "cwd": cwd, "sessionId": uuid}) + "\n")
            if title:
                fh.write(
                    json.dumps({"type": "custom-title", "customTitle": title, "sessionId": uuid})
                    + "\n"
                )
            fh.writelines(json.dumps(line) + "\n" for line in extra_lines)
        return uuid, p

    def seed_codex(self, cwd, uuid=None, malformed=False):
        """Seed a codex rollout (#45): a `session_meta` head record carrying
        payload.id (uuid) + payload.cwd, under <CCT_CODEX_DIR>/sessions/Y/M/D/.
        malformed=True writes a rollout with NO session_meta (exercises the skip)."""
        uuid = uuid or str(uuid_mod.uuid4())
        d = os.path.join(self.env["CCT_CODEX_DIR"], "sessions", "2026", "06", "08")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"rollout-2026-06-08T00-00-00-{uuid}.jsonl")
        with open(p, "w") as fh:
            if malformed:
                fh.write("not json\n")  # bad line -> skipped
                fh.write(json.dumps({"type": "event_msg", "payload": {}}) + "\n")
            else:
                fh.write(
                    json.dumps({"type": "session_meta", "payload": {"id": uuid, "cwd": cwd}}) + "\n"
                )
        return uuid, p

    def seed_opencode(
        self, cwd, sid=None, title="", slug="", time_updated=None, parent_id=None, archived=False
    ):
        """Seed one opencode session row in a fixture sqlite db (#45) at
        <CCT_OPENCODE_DIR>/opencode.db, mirroring the real `session` schema the
        scanner reads. parent_id/archived exercise the picker-set filter."""
        import sqlite3 as _sq

        sid = sid or ("ses_" + uuid_mod.uuid4().hex[:24])
        d = self.env["CCT_OPENCODE_DIR"]
        os.makedirs(d, exist_ok=True)
        con = _sq.connect(os.path.join(d, "opencode.db"))
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, directory TEXT, "
                "title TEXT, slug TEXT, parent_id TEXT, time_archived INTEGER, "
                "time_updated INTEGER)"
            )
            tu = time.time() if time_updated is None else time_updated
            con.execute(
                "INSERT INTO session "
                "(id, directory, title, slug, parent_id, time_archived, time_updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, cwd, title, slug, parent_id, (1 if archived else None), int(tu * 1000)),
            )
            con.commit()
        finally:
            con.close()
        return sid, os.path.join(d, "opencode.db")

    def ssh_recorder(self, exit_code=0, stdout="", per_arg=None, hang_on=None):
        """Layer-A argv-recorder stub for CCT_SSH: appends the full argv as one
        JSON line to <state>/ssh-argv.jsonl and exits with a scripted code.
        Returns the CCT_SSH value to pass. per_arg: {substring: (code, stdout)}
        keyed on the remote command line for scripted per-call behavior.

        hang_on: {substring: seconds} — SLEEP instead of answering, which is the only way to
        model a WEDGED remote hop (BUSY-FAST part C). A stub that merely exits non-zero tests
        the error path; a stub that never answers tests the DEADLINE, and those are different
        guards."""
        rec = os.path.join(self.state_dir, "ssh-recorder")
        self.ssh_argv_log = os.path.join(self.state_dir, "ssh-argv.jsonl")
        script = f"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open({self.ssh_argv_log!r}, "a") as fh:
    fh.write(json.dumps(argv) + "\\n")
cmd = " ".join(argv)
import time
for needle, secs in {hang_on or {}!r}.items():
    if needle in cmd:
        time.sleep(secs)
per = {per_arg or {}!r}
for needle, (code, out) in per.items():
    if needle in cmd:
        if out:
            sys.stdout.write(out)
        sys.exit(code)
if {stdout!r}:
    sys.stdout.write({stdout!r})
sys.exit({exit_code})
"""
        with open(rec, "w") as fh:
            fh.write(script)
        os.chmod(rec, 0o755)
        return rec

    def ssh_argv_lines(self):
        p = getattr(self, "ssh_argv_log", None)
        if not p or not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def set_hosts(self, *aliases):
        """Write the configured host aliases (<CCT_DIR>/hosts) — AT-SEP's truth source."""
        os.makedirs(self.cct_dir, exist_ok=True)
        with open(os.path.join(self.cct_dir, "hosts"), "w") as fh:
            fh.write("".join(a + "\n" for a in aliases))

    def setup_fleet_key(self, fleet, value="sk-or-v1-testkey"):
        """Write an opencode fleet key so opencode spawns resolve (FLT-11)."""
        kd = os.path.join(self.cct_dir, "keys")
        os.makedirs(kd, exist_ok=True)
        with open(os.path.join(kd, fleet + ".key"), "w") as fh:
            fh.write(value)

    def setup_codex_account(self, x):
        """Scaffold a codex account <codex_dir>-<x>: auth.json creds + sessions/
        symlinked to the shared store (the default codex home's sessions/)."""
        codex_dir = os.path.join(self.state_dir, "codex")
        os.makedirs(os.path.join(codex_dir, "sessions"), exist_ok=True)
        d = codex_dir + "-" + x
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "auth.json"), "w") as fh:
            fh.write("{}")
        link = os.path.join(d, "sessions")
        if not os.path.islink(link):
            os.symlink(os.path.join(codex_dir, "sessions"), link)
        return d

    @property
    def codex_dir(self):
        return os.path.join(self.state_dir, "codex")

    def setup_account(self, x):
        """Scaffold <claude_dir>-<x> the way `cct account add` will (ACC-01):
        creds file + projects/ symlinked to the SHARED store."""
        d = self.claude_dir + "-" + x
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, ".credentials.json"), "w") as fh:
            fh.write("{}")
        link = os.path.join(d, "projects")
        if not os.path.islink(link):
            os.symlink(self.projects_dir, link)
        return d

    def transcript_path(self, cwd, uuid):
        from cct.transcripts import encode

        return os.path.join(self.projects_dir, encode(cwd), uuid + ".jsonl")

    def bus_lines(self):
        p = os.path.join(self.cct_dir, "messages.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [l.rstrip("\n") for l in fh if l.strip()]

    def dummy_launch(self, sid):
        try:
            with open(os.path.join(self.dummy_state, f"launch-{sid}.json")) as fh:
                return json.load(fh)
        except json.JSONDecodeError:
            return None  # torn/empty mid-write read -> falsy, so wait_for retries (belt+suspenders)

    def launch_or_none(self, sid, resumed=None):
        """The dummy launch record of `sid` for a `wait_for` poll: None while the launch file is
        missing, or (with `resumed` given) while it is not yet the launch with that flag."""
        try:
            l = self.dummy_launch(sid)
        except FileNotFoundError:
            return None
        if resumed is not None and l.get("resumed") != resumed:
            return None
        return l

    def dummy_received(self, sid):
        """Byte-accurate arrival records from the dummy's received sink."""
        p = os.path.join(self.dummy_state, f"received-{sid}.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def drop_renames(self, n):
        """Arm the dummy engine to swallow the next `n` /rename lines (RNI-01).

        Models the in-TUI half of a rename failing SILENTLY — busy pane, queued
        message race, a respawn restoring the old title — which is what let a
        rename report success while the transcript kept the old customTitle.
        """
        with open(os.path.join(self.dummy_state, "drop-rename"), "w") as fh:
            fh.write(str(n))

    def dummy_launches(self):
        p = os.path.join(self.dummy_state, "launches.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def repo(self, suffix_or_name):
        """Create a repo dir under the sandbox AGENT_ROOT (prefix enforced)."""
        name = suffix_or_name if suffix_or_name.startswith(PREFIX) else self.name(suffix_or_name)
        p = os.path.join(self.agent_root, name)
        os.makedirs(p, exist_ok=True)
        return p

    def kill_server(self):
        self.tmux("kill-server")
        # Let this iso's pty faces/holders leave on the HUP before the reaper below SIGKILLs
        # whatever is left: killed mid-exit they lose the coverage only they carry.
        # Only what started after this iso was made can be bound to it (its paths are minted in
        # __init__), so both walks pass over every older pid unread: see `_proc_pids`.
        walk = functools.partial(_proc_pids, since=self.pid_mark)
        _await_pty_pairs_gone(lambda: _pty_pairs_alive(self.state_dir, self.cct_dir, walk))
        # X-10 belt-and-suspenders: reap any dummy-engine child still bound to
        # THIS iso's sandbox, in case a stuck-mode dummy outlived its pty. The
        # dummy's cmdline doesn't carry the sandbox path, so match on its ENV
        # (DUMMY_STATE_DIR) via /proc — precise, never a broad kill.
        # match BOTH dummy engines AND cct titlers/relaunchers/hb-loops bound to
        # this iso (by their sandboxed env: DUMMY_STATE_DIR or CCT_DIR).
        _reap_iso_bound(walk("dummy-engine/dummy-engine|bin/cct _"), self.state_dir, self.cct_dir)


@pytest.fixture
def iso():
    i = Iso()
    yield i
    i.kill_server()


def _await_ssh_ready(
    probe, *, timeout=10.0, sleep_s=0.3, monotonic=time.monotonic, sleep=time.sleep
):
    """Poll `probe()` (True == ready) until it succeeds or `timeout` elapses; return readiness.

    Extracted from the Layer-B sshd fixture (QA-10) so the RETRY branch — probe fails, sleep,
    retry — is covered DETERMINISTICALLY by a synthetic mock-ssh test, no longer gated on whether
    the real localhost sshd answers the FIRST probe (a wall-clock race that flaked the coverage
    gate to 99% on a fast box). Injectable monotonic/sleep keep the synthetic drive instant +
    clock-free; real behavior is unchanged (probe-first, then sleep-and-retry — never sleep-first).
    """
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if probe():
            return True
        sleep(sleep_s)
    return False


class RmtHarness:
    """Layer-B: a user-mode sshd on 127.0.0.1:<high port> with per-run scoped
    keys, whose 'remote' cct runs the same checkout against a SEPARATE sandboxed
    CCT_DIR/CLAUDE_DIR + its own tmux server. All under the run's tmpdir."""

    def __init__(self, iso):
        self.iso = iso
        self.dir = os.path.join(iso.state_dir, "ssh")
        self.remote = os.path.join(iso.state_dir, "remote")
        self.rbin = os.path.join(self.dir, "rbin")
        os.makedirs(self.rbin, exist_ok=True)
        os.makedirs(self.remote, exist_ok=True)
        self.proc = None
        self.port = None

    def _keygen(self, name):
        path = os.path.join(self.dir, name)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", path, "-q"],
            check=True,
            capture_output=True,
        )
        return path

    def _free_port(self):
        import socket

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def start(self):
        os.makedirs(self.dir, exist_ok=True)
        os.chmod(self.dir, 0o700)
        # rbin: cct -> checkout, claude -> dummy engine
        os.symlink(CCT_BIN, os.path.join(self.rbin, "cct"))
        os.symlink(DUMMY, os.path.join(self.rbin, "claude"))
        hostkey = self._keygen("hostkey_ed25519")
        userkey = self._keygen("key_remote")
        # CRITICAL (X-07): each env var needs its OWN environment="NAME=val"
        # directive — sshd parses ONE name=value per directive. Packing them all
        # into one string leaves CCT_DIR unset → the remote cct would default to
        # the REAL ~/.cct + real tmux socket (a sandbox-escape leak).
        remote_env = {
            "PATH": f"{self.rbin}:/usr/bin:/bin",
            # X-07 (#25): sandbox HOME so EVEN a hardcoded ~/.claude/tmux-sessions
            # write (a nested/monolith cct that ignores CCT_*) lands under the
            # sandbox, never real ~/.claude. CCT_MAP_DIR pins the rebuild's map
            # dir explicitly (belt to CCT_DIR/sessions) in case a nested cct loses
            # CCT_DIR. Carry-env-over-ssh, same mechanism as RMT-11's origin flag.
            "HOME": self.remote,
            "CCTT_ACCOUNT_HOME": self.remote,
            "PYTHONPATH": ACCOUNT_HOOK,
            "CCT_MAP_DIR": f"{self.remote}/cct/sessions",
            "DUMMY_STATE_DIR": f"{self.remote}/dummy-state",
            "CCT_DIR": f"{self.remote}/cct",
            "CCT_CLAUDE_DIR": f"{self.remote}/claude",
            "DUMMY_CLAUDE_DIR": f"{self.remote}/claude",
            "CCT_ROOT": f"{self.remote}/agent",
            "CCT_TMUX_SOCKET": f"rmt-{RUNID}",
            # P1: the remote sandbox cct starts its rmt- server with no utmp/wtmp records too
            "CCT_TMUX_NO_NEW_PRIVS": "1",
            "CCT_TMUX_BIN": os.environ.get("CCT_TMUX_BIN", ""),
            "TMUX_TMPDIR": f"{self.remote}/tmux",
            "CCT_ENGINE_CMD_CLAUDE": DUMMY,
            "CCT_TEST_MODE": "1",
            "CCT_READY_TIMEOUT": "8",
            # #122 (DB-26): the remote personality IS the DB primary for Layer-B hops; its
            # primary lives under the remote sandbox, never the real ~/.cct/db.
            "CCT_DB_PRIMARY": "local",
            "CCT_DB_DIR": f"{self.remote}/cct/db",
            "CCT_DB_QUEUE_DIR": f"{self.remote}/cct/dbq",
        }
        for sub in ("cct/sessions", "claude/projects", ".claude", "agent", "tmux", "dummy-state"):
            os.makedirs(os.path.join(self.remote, sub), exist_ok=True)
        os.chmod(os.path.join(self.remote, "tmux"), 0o700)
        ak = os.path.join(self.dir, "authorized_keys")
        pub = open(userkey + ".pub").read().strip()
        env_opts = ",".join(f'environment="{k}={v}"' for k, v in remote_env.items())
        with open(ak, "w") as fh:
            fh.write(f"{env_opts} {pub}\n")
        os.chmod(ak, 0o600)
        self.port = self._free_port()
        # X-07 option-(b) (manager ruling 2026-07-11): ForceCommand PATH neutralization.
        # sshd sets environment="PATH={rbin}:..." but the login shell then sources
        # ~/.bashrc which prepends ~/.local/bin (real monolith), beating it. This
        # wrapper resets PATH AFTER the rc runs, then exec's the requested command —
        # so the remote `cct` is ALWAYS the sandbox rbin, immune to ANY dotfile. Lives
        # in the PER-RUN harness sshd config ONLY; touches nothing on the real host.
        force_cmd = os.path.join(self.dir, "force-cmd.sh")
        with open(force_cmd, "w") as fh:
            fh.write(
                "#!/bin/sh\n"
                f'export PATH="{self.rbin}:/usr/bin:/bin"\n'
                # X-07 (#25): pin HOME to the sandbox AFTER the login shell/rc, so a
                # hardcoded ~/.claude write can never reach the real home.
                f'export HOME="{self.remote}"\n'
                'exec /bin/sh -c "$SSH_ORIGINAL_COMMAND"\n'
            )
        os.chmod(force_cmd, 0o755)
        cfg_path = os.path.join(self.dir, "sshd_config")
        with open(cfg_path, "w") as fh:
            fh.write(f"""Port {self.port}
ListenAddress 127.0.0.1
HostKey {hostkey}
PidFile {self.dir}/sshd.pid
AuthorizedKeysFile {ak}
PasswordAuthentication no
PubkeyAuthentication yes
PermitUserEnvironment yes
ForceCommand {force_cmd}
StrictModes no
UsePAM no
""")
        sshd = shutil.which("sshd") or "/usr/sbin/sshd"
        self.proc = subprocess.Popen(
            [sshd, "-f", cfg_path, "-D", "-e"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        kh = os.path.join(self.dir, "known_hosts")
        with open(kh, "w") as fh:
            hk = open(hostkey + ".pub").read().strip().split()
            fh.write(f"[127.0.0.1]:{self.port} {hk[0]} {hk[1]}\n")
        client = os.path.join(self.dir, "client_config")
        with open(client, "w") as fh:
            fh.write(f"""Host rmt-ok
  HostName 127.0.0.1
  Port {self.port}
  IdentityFile {userkey}
  IdentitiesOnly yes
  UserKnownHostsFile {kh}
  StrictHostKeyChecking yes
Host rmt-dead
  HostName 192.0.2.1
  ConnectTimeout 3
""")
        self.cct_ssh = (
            f"env CCT_TEST_REAL_SSH=1 ssh -F {client}"  # the loopback sshd harness opts in
        )

        # readiness (QA-10): the loop lives in _await_ssh_ready so its retry+sleep branch is covered
        # deterministically by a synthetic mock-ssh test, not by whether localhost answers the first
        # probe. Real behavior is identical — probe, then sleep-and-retry until ready or timeout.
        def _probe():
            r = subprocess.run(
                ["ssh", "-F", client, "rmt-ok", "true"], capture_output=True, timeout=8
            )
            return r.returncode == 0

        if not _await_ssh_ready(_probe):  # pragma: no cover  # defensive-unreachable
            raise AssertionError("sshd did not become ready")  # a healthy run always readies
        # X-07 GUARD: prove the remote env carried and CCT_DIR resolves INTO the
        # sandbox before we let any remote cct run (a mis-carry would default to
        # the real ~/.cct — refuse rather than leak).
        r = subprocess.run(
            ["ssh", "-F", client, "rmt-ok", "echo $CCT_DIR"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        remote_cct_dir = r.stdout.strip()
        assert remote_cct_dir and remote_cct_dir.startswith(self.remote), (
            f"RMT harness refusing to run: remote CCT_DIR={remote_cct_dir!r} is "
            f"not inside the sandbox {self.remote} (env failed to carry — would "
            f"leak to the real ~/.cct)"
        )
        # X-07 GUARD part 2 (2026-07-11 leak): $CCT_DIR carrying is NOT enough —
        # the remote `cct` must BE the sandbox binary. A bare-PATH `cct` can resolve
        # to the user's real monolith (~/.bashrc prepends ~/.local/bin above the
        # interactive-guard return, so it hits non-interactive ssh too, AFTER sshd's
        # environment= PATH). The monolith ignores CCT_* (hardcoded MAP_DIR=
        # ~/.claude/tmux-sessions) and leaks. REFUSE rather than leak.
        rc = subprocess.run(
            ["ssh", "-F", client, "rmt-ok", "command -v cct"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        remote_cct = rc.stdout.strip()
        sandbox_cct = os.path.join(self.rbin, "cct")
        # TRIPWIRE (manager ruling: belt=ForceCommand neutralizes PATH, suspenders=this
        # refuses on mismatch). With the ForceCommand above the remote `cct` is ALWAYS
        # the sandbox rbin, so this never trips in normal runs — a trip means the
        # neutralization regressed (or someone reverted it), and we REFUSE loudly
        # rather than leak to real ~/.claude via the bare-`cct` product commands.
        assert remote_cct == sandbox_cct, (
            f"RMT harness refusing to run: remote 'cct' resolves to {remote_cct!r}, "
            f"NOT the sandbox binary {sandbox_cct!r} — the ForceCommand PATH "
            f"neutralization is not in effect, so a bare-PATH cct would hit the real "
            f"monolith and write to real ~/.claude. This is a harness regression."
        )

    def remote_spawn(self, name):
        # X-07 PRINCIPLE (manager ruling 2026-07-11): a test must NEVER depend on
        # PATH for binary identity. Invoke the sandbox cct by ABSOLUTE path so a
        # dotfile that reorders PATH (e.g. ~/.bashrc prepending ~/.local/bin ->
        # real monolith) can never redirect us into real ~/.claude. Guard B is the
        # backstop: revert this to bare `cct` and the guard REFUSES, never leaks.
        rcct = os.path.join(self.rbin, "cct")
        subprocess.run(
            [
                "ssh",
                "-F",
                os.path.join(self.dir, "client_config"),
                "rmt-ok",
                f"{rcct} {name} --detach --new",
            ],
            capture_output=True,
            timeout=30,
        )
        # WAIT FOR THE DUMMY'S TITLER TURN, as every local spawn helper does ("Renamed to:"). A send
        # that lands while it still runs is QUEUED behind it and ends rc 5 (test_rmt_01: 7 gate
        # failures on 2026-12-08, 3 after the timeouts were raised in #872, which was the wrong
        # knob: the rc 5 was a QUEUED verdict, not a timeout).
        env = {**os.environ, "TMUX_TMPDIR": f"{self.remote}/tmux"}

        def titled():
            r = subprocess.run(
                tmux_cmd("-L", f"rmt-{RUNID}", "capture-pane", "-p", "-t", f"={name}:"),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            return "Renamed to:" in r.stdout

        wait_for(titled, timeout=60, interval=0.2, desc="the remote dummy's titler turn")

    def remote_bus_has(self, text):
        bus = os.path.join(self.remote, "cct", "messages.jsonl")
        if not os.path.exists(bus):  # pragma: no cover  # defensive-unreachable
            return False  # only called after a relay lands, so the bus exists
        return any(text in l for l in open(bus))

    def stop(self):
        if self.proc and self.proc.poll() is None:  # pragma: no cover  # defensive-unreachable
            self.proc.terminate()  # a started, still-running sshd is the only real stop path
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover  # defensive-unreachable
                self.proc.kill()  # sshd terminates cleanly; the SIGKILL is a hang-guard
        subprocess.run(
            tmux_cmd("-L", f"rmt-{RUNID}", "kill-server"),
            capture_output=True,
            env={**os.environ, "TMUX_TMPDIR": os.path.join(self.remote, "tmux")},
        )


@pytest.fixture
def rmt(iso):
    h = RmtHarness(iso)
    h.start()
    yield h
    h.stop()


class _FakeTmux:
    """Read-only tmux stub for unit-tier reap-gate tests: nothing attached/live."""

    def run(self, *args, check=False):
        """Unit tier has NO tmux server, and says so in tmux's own words.

        SND-ATTR-FALLBACK: self-identification now falls back to a pane-ancestry walk
        when the TMUX env cannot answer, and the walk reads the pane table through
        world.tmux. 'no server running' is the truthful answer for a stub that must
        never drive tmux, and it lands on SELF_BARE — i.e. self_session_name keeps
        returning '' here exactly as it did before the walk existed.
        """
        return subprocess.CompletedProcess(
            args, 1, stdout="", stderr="no server running on /dev/null\n"
        )

    def is_attached(self, name):
        return False

    def has_session(self, name):
        return False

    def display(self, name, fmt):
        return ""  # as tmux answers for a session it does not have

    def list_session_names(self):
        return []


class FakeWorld:
    """Unit-tier World: injectable live-set and title-scan results; mappings,
    repos and registries are read from the iso sandbox via the REAL code."""

    def __init__(self, cfg, cwd=None, live=(), titles=None):
        from cct import mapping as _mapping
        from cct import registry as _registry

        self.cfg = cfg
        self._mapping, self._registry = _mapping, _registry
        self._cwd = cwd or cfg.agent_root
        self.live = set(live)
        self.titles = titles or {}
        # unit tier must never DRIVE tmux, but read-only capability probes
        # (reap_ok's RP-11 attached-check) get a no-op stub: nothing attached.
        self.tmux = _FakeTmux()

    def cwd(self):
        return self._cwd

    def has_live(self, name):
        return name in self.live

    def live_names(self):
        return sorted(self.live)

    def mapping(self, name):
        return self._mapping.load(self.cfg, name)

    def scan_title(self, title):
        return list(self.titles.get(title, []))

    def is_repo(self, name):
        return os.path.isdir(os.path.join(self.cfg.agent_root, name))

    def known_names(self):
        s = set(self.live)
        s.update(self._mapping.all_names(self.cfg))
        s.update(self._registry.all_agent_names(self.cfg))
        return s


@pytest.fixture(autouse=True)
def _no_real_litestream_unit():
    """`db.status` asks systemd and the journal about the Litestream unit: never the dev's own.

    Not built on `monkeypatch`, for the reason `_no_real_tty_reset` gives.
    """
    import subprocess

    from cct import db as _db

    saved = (_db._systemctl, _db._journalctl)

    def ok(*a):
        return subprocess.CompletedProcess(a, 0, "", "")

    _db._systemctl = _db._journalctl = ok
    yield
    _db._systemctl, _db._journalctl = saved


_FAKE_PODMAN_DEFAULT = {
    "defaultAction": "SCMP_ACT_ERRNO",
    "defaultErrnoRet": 38,
    "syscalls": [{"names": ["read", "write", "clone", "unshare"], "action": "SCMP_ACT_ALLOW"}],
}


@pytest.fixture(autouse=True)
def _no_real_account_home():
    """A launch asks the account's own registry whatever HOME says: never the dev's in a test."""
    from cct import hostcfg as _hostcfg

    saved = _hostcfg.account_home
    _hostcfg.account_home = lambda: ""
    yield
    _hostcfg.account_home = saved


def as_host(monkeypatch, home, env):
    """Make `env` what this host itself says: its cct settings are the profile of the account.

    What makes a caller a member (`privacy.hidden`) believes the account's profile and never the
    caller's environment, so a sandbox has to be a host first.
    """
    from cct import hostcfg
    from cct.config import _KNOWN_PROFILE_KEYS

    profile = os.path.join(home, ".cct", "config")
    os.makedirs(os.path.dirname(profile), exist_ok=True)
    with open(profile, "w", encoding="utf-8") as fh:
        fh.writelines(f'{k}="{v}"\n' for k, v in env.items() if k in _KNOWN_PROFILE_KEYS)
    monkeypatch.setattr(hostcfg, "account_home", lambda: str(home))


@pytest.fixture(autouse=True)
def _fake_podman_default_seccomp(tmp_path_factory):
    """The cell seccomp profile is built from podman's default on the host: never read the real
    /usr/share/containers/seccomp.json in a test (the gate host may not carry it). By hand, not
    `monkeypatch`, for the same teardown-order reason as above."""
    from cct import containerrunner as _cr

    path = tmp_path_factory.mktemp("podman-default") / "seccomp.json"
    path.write_text(json.dumps(_FAKE_PODMAN_DEFAULT), encoding="utf-8")
    saved = _cr.DEFAULT_SECCOMP
    _cr.DEFAULT_SECCOMP = str(path)
    yield
    _cr.DEFAULT_SECCOMP = saved


VOICE_TOKEN = "tok-voice-1"  # noqa: S105 -- a FAKE; never a real value

# `cct <argv>` with the ACCOUNT home replaced in code: `secretprov.own_home` takes no setting from
# the environment, on purpose, so a test cannot steer a plain `cct` child to a throwaway secret.
_VOICE_MAIN = """\
import sys
repo, home, top, argv = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4:]
sys.path.insert(0, repo)
from cct import cli, lifecycle, secretprov
secretprov.own_home = lambda: home
walk = lifecycle._ancestor_parents
def tree(pid):  # it ends at the test runner: what the runner itself runs in is no test's business
    return {p: ((1, up[1]) if p == top else up) for p, up in walk(pid).items()}
lifecycle._ancestor_parents = tree
sys.exit(cli.main(argv))
"""


@pytest.fixture(autouse=True)
def _no_real_account_config():
    """Who the human is comes from the ACCOUNT's own `~/.cct/config` (`secretprov.own_home`):
    never the real one in a test. `own` / `account` give a throwaway one.

    Not built on `monkeypatch`, for the reason `_no_real_tty_reset` gives.
    """
    import functools

    from cct import secretprov

    saved = secretprov.own_home
    secretprov.own_home = functools.wraps(saved)(lambda: "/nonexistent/cct-test-account")
    yield
    secretprov.own_home = saved


# The machine's own cct config: taken ONCE, before a test can move $HOME or CCT_PROFILE, and the
# home from the password database, so a runner started with another $HOME is guarded too.
REAL_PROFILES = frozenset(
    os.path.realpath(p)
    for p in (
        os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".cct", "config"),
        os.environ.get("CCT_PROFILE"),
    )
    if p
)


@contextlib.contextmanager
def real_profile_guard(who):
    """Refuse to read a profile in `REAL_PROFILES`, before the open and whether it exists or not
    (a host without a config goes red on the same tests).

    The refusal is raised AND recorded: a broad `except Exception` in product code swallows the
    raise, so the end of the block fails as well. It names the path, never a value.
    """
    import functools

    from cct import config, dbenv  # dbenv holds its own copy, imported by name

    hits = []

    def guarded(load):
        @functools.wraps(load)
        def inner(path):
            if os.path.realpath(path) in REAL_PROFILES:
                hits.append(
                    f"{who} read this machine's own cct config ({path}): "
                    "give it the env of `iso`, or a CCT_PROFILE of its own"
                )
                raise AssertionError(hits[-1])
            return load(path)

        return inner

    saved = [(mod, mod._load_profile) for mod in (config, dbenv)]
    for mod, load in saved:
        mod._load_profile = guarded(load)
    try:
        yield
    finally:
        for mod, load in saved:
            mod._load_profile = load
    assert not hits, hits[0]


@pytest.fixture(autouse=True)
def _no_real_profile(request):
    """No test reads the machine's own `~/.cct/config`: its plugins, limits and names would decide
    the result. Same shape as `_no_real_account_config`. A child process is not covered."""
    with real_profile_guard(request.node.nodeid):
        yield


@pytest.fixture(autouse=True)
def _no_real_process_tree():
    """No agent above an in-process test, whatever the runner itself runs in; the real one is
    `provenance.kernel_agent.__wrapped__`. Same shape as `_no_real_account_config`."""
    import functools

    from cct import provenance

    saved = provenance.kernel_agent
    provenance.kernel_agent = functools.wraps(saved)(lambda cfg: "")
    yield
    provenance.kernel_agent = saved


# The verbs with a human gate of their own (modelswitch._human_gate): they never ask who sends.
_GATED_VERBS = ("model", "answer")
_SENDING_VERBS = ("send", "dm", "broadcast", "send-human", "run", "compact")


def _no_plain_human(args, env, typed=False):
    """Refuse a plain `cct` that would speak as the human: it would ask the REAL process tree.

    That tree is the test runner's own, live tmux server included, and the names come from the
    real account. `human=` (see `Iso.argv_of`) ends the tree at the runner. `typed`: at a
    terminal a send needs no claim, the bare rung answers with the human.
    """
    verb = args[0] if args else ""
    if verb in _GATED_VERBS:
        return
    claims = [b for a, b in zip(args, args[1:], strict=False) if a == "--from"]
    for claim in (*claims, env.get("CCT_SEND_ORIGIN") or ""):
        who = claim.partition(" via ")[0].partition("@")[0].strip().lower()
        if who in ("human", "human-cli", OLD_LABEL, *REAL_OLD_LABELS):
            raise AssertionError(f"cct {verb} claims the human ({claim!r}): give human=")
    if typed and verb in _SENDING_VERBS:
        raise AssertionError(f"cct {verb} at a terminal is the human's: give human=")


# Made-up old names, never the ones in cct/legacy-names.json: the public copy has no such file.
with open(os.path.join(os.path.dirname(__file__), "fixtures", "old_names.json")) as _fh:
    OLD_NAMES = json.load(_fh)
OLD_LABEL = OLD_NAMES["human_labels"][0]
# This installation's own old labels, for `_no_plain_human` alone; none in the public copy.
_real = Path(REPO, "cct", "legacy-names.json")
REAL_OLD_LABELS = json.loads(_real.read_text())["human_labels"] if _real.exists() else []


@pytest.fixture
def old_names():
    """This process reads OLD_NAMES as its packed file of old names, in a tree with one or without.

    Not built on `monkeypatch`: tests undo that one early, to take back their own packed bytes.
    """
    from cct import legacy

    saved, raw = legacy._read, json.dumps(OLD_NAMES).encode()
    legacy._read = lambda: raw
    legacy._load.cache_clear()
    yield OLD_NAMES
    legacy._read = saved
    legacy._load.cache_clear()


def write_own(home, **keys):
    """Write `keys` as the account home's own `~/.cct/config`."""
    from cct import display

    path = os.path.join(str(home), ".cct", "config")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(f'{k}="{v}"\n' for k, v in keys.items()))
    display._OWN.clear()  # two writes in one clock tick would look like one file


@pytest.fixture
def own(tmp_path, monkeypatch):
    """`own(CCT_HUMAN="alex")`: the account's own config says so. Same home as `account`."""
    from cct import secretprov

    home = tmp_path / "account"

    def put(**keys):
        write_own(home, **keys)
        monkeypatch.setattr(secretprov, "own_home", lambda: str(home))

    return put


def voice_argv(home, *args):
    """The argv of a `cct` process whose account home (the voice secret's place) is `home`.

    Its process tree ends at the test runner, so the kernel walk behind a human's name
    (`provenance.kernel_agent`) never reaches a tmux server the suite does not own.
    """
    return [sys.executable, "-c", _VOICE_MAIN, REPO, str(home), str(os.getpid()), *args]


@pytest.fixture
def account(tmp_path, monkeypatch):
    """A throwaway ACCOUNT home that holds the voice token's secret; returns its path."""
    from cct import secretprov

    home = tmp_path / "account"
    secret = home / ".cct" / "secrets" / "cct" / "voice_mcp_token"
    secret.parent.mkdir(parents=True)
    secret.write_text(VOICE_TOKEN + "\n")
    secret.chmod(0o600)
    monkeypatch.setattr(secretprov, "own_home", lambda: str(home))
    return home


def sandbox_off_profile(folder):
    """A host profile that switches the sandbox model off: the one place `off` may come from."""
    path = os.path.join(str(folder), "sandbox-off-profile")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("CCT_SANDBOX_MODEL=off\n")
    return path


@pytest.fixture
def no_ambient_secrets(monkeypatch, tmp_path):
    """The secret provider reads env + the profile: never the host's real ~/.cct/config."""
    empty = tmp_path / "empty-profile"
    empty.write_text("")
    monkeypatch.setenv("CCT_PROFILE", str(empty))
    for key in (
        "CCT_SECRET_CMD",
        "CCT_RUNNER_KEY",
        "CCT_EGRESS_GUARD_KEY",
        "CCT_EGRESS_VPN_SECRET",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def fetch_plugin(tmp_path, monkeypatch):
    """Load the fetch plugin the way cli.main does, forget it again after; yields its module."""
    pytest.importorskip("plugins.fetch")  # a public export leaves the plugin out
    from cct import plugins
    from cct.config import Config

    for name, fresh in (("SERVICES", {}), ("SUBCOMMANDS", {}), ("_loaded", set())):
        monkeypatch.setattr(plugins, name, fresh)
    env = {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_PLUGINS": "fetch"}
    plugins.load(Config.from_env(env))
    yield plugins.SERVICES["fetch"]
    sys.modules.pop("cct_plugin_fetch", None)
