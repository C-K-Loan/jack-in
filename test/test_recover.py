"""cct recover (cct-6): what was live, stale pty debris, revive; dry-run by default."""

from __future__ import annotations

import dataclasses
import io
import os
import threading
import time
from types import SimpleNamespace

import pytest

from cct import cli, lifecycle, mapping, recover, spawnlock
from cct.errors import CctError


class _World:
    def __init__(self, live=()):
        self.live = set(live)
        self.tmux = SimpleNamespace(unreadable=lambda: "")

    def live_names(self):
        return list(self.live)


def _steps(ok=True, note="", seen=None):
    """A stand-in for `recover._revive_steps` that settles on its first step."""

    def fake(cfg, world, name):
        if seen is not None:
            seen.append(name)
        yield from ()
        return ok, note

    return fake


def _launch(result=None, exc=None, seen=None):
    """A stand-in for `lifecycle.create_session_steps`."""

    def fake(cfg, world, res, sa):
        if seen is not None:
            seen.append((res, sa.detach))
        yield from ()
        if exc is not None:
            raise exc
        return result

    return fake


def _stamp(ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


@pytest.fixture
def crashed(iso, monkeypatch):
    """Three mappings: a was-live one, a long-idle one, one that is live now."""
    recs = {}
    maps = {
        iso.name("a"): {"uuid": "u-a", "cwd": "/w/a"},
        iso.name("old"): {"uuid": "u-old", "cwd": "/w/o"},
        iso.name("up"): {"uuid": "u-up", "cwd": "/w/u"},
        iso.name("nouuid"): {"cwd": "/w/n"},
    }
    recs[maps[iso.name("a")]["uuid"]] = {"state": "working", "updated_at": _stamp(600)}
    recs["u-old"] = {"state": "working", "updated_at": _stamp(3 * 86400)}
    recs["u-up"] = {"state": "idle", "updated_at": _stamp(60)}
    recs[iso.name("nouuid")] = {"state": "idle", "updated_at": _stamp(60)}
    monkeypatch.setattr(recover.fleet, "scan_mappings", lambda cfg: maps)
    monkeypatch.setattr(
        recover.status, "record", lambda cfg, name, uuid="": recs.get(uuid or name, {})
    )
    return maps


def _plan(iso, live=()):
    return recover.plan(iso.cfg, _World(live))


def test_rc_01_lists_only_recently_live_unhosted_agents(iso, crashed):
    got = _plan(iso, live={iso.name("up")})
    assert [e["name"] for e in got["was_live"]] == [iso.name("a")]
    assert got["was_live"][0]["state"] == "working"


def test_rc_02_a_pty_holder_alive_now_is_never_listed(iso, crashed, monkeypatch):
    monkeypatch.setattr(
        recover.ptyhost, "holder_pid", lambda cfg, ident: 123 if ident == "u-a" else None
    )
    monkeypatch.setattr(recover.ptyhost, "engine_pid", lambda cfg, ident: None)
    assert iso.name("a") not in [e["name"] for e in _plan(iso)["was_live"]]
    assert _plan(iso)["held"] == [iso.name("a")]  # eligible, but hosted: reported, never listed
    # every holder up: the long-idle one is hosted but not eligible, so it is not "held"
    monkeypatch.setattr(recover.ptyhost, "holder_pid", lambda cfg, ident: 123)
    assert _plan(iso)["held"] == sorted([iso.name("a"), iso.name("up")])


def test_rc_03_debris_is_dead_records_only(iso, monkeypatch):
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    d = iso.cfg.pty_dir
    for ident in ("dead", "alive"):
        for suffix in (".json", ".sock", ".holder.log"):
            open(os.path.join(d, ident + suffix), "w").close()
    open(os.path.join(d, "x.modes.json"), "w").close()
    open(os.path.join(d, "bad ident.json"), "w").close()

    def holder(cfg, ident):
        if ident == "bad ident":
            raise CctError("bad ident", 2)
        return 9 if ident == "alive" else None

    monkeypatch.setattr(recover.ptyhost, "holder_pid", holder)
    monkeypatch.setattr(recover.ptyhost, "engine_pid", lambda cfg, ident: None)
    got = recover._debris(iso.cfg, set())
    assert sorted(os.path.basename(p) for p in got) == ["dead.json", "dead.sock"]
    assert recover._debris(iso.cfg, {"dead"}) == []


def test_rc_03b_an_agent_being_spawned_keeps_its_socket(iso, monkeypatch):
    """A new holder binds its socket before it rewrites the dead holder's record."""
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    for ident in ("u-a", "u-b"):
        for suffix in (".json", ".sock"):
            open(os.path.join(iso.cfg.pty_dir, ident + suffix), "w").close()
    a, b = iso.name("a"), iso.name("b")
    monkeypatch.setattr(
        recover.fleet, "scan_mappings", lambda cfg: {a: {"uuid": "u-a"}, b: {"uuid": "u-b"}}
    )
    monkeypatch.setattr(recover.ptyhost, "holder_pid", lambda cfg, ident: None)
    monkeypatch.setattr(recover.ptyhost, "engine_pid", lambda cfg, ident: None)

    def debris():
        return [os.path.basename(p) for p in _plan(iso)["debris"]]

    with spawnlock.spawn_lock(iso.cfg, a):
        assert debris() == ["u-b.json", "u-b.sock"]
    assert debris() == ["u-a.json", "u-a.sock", "u-b.json", "u-b.sock"]


def test_rc_04_no_pty_dir_means_no_debris(iso):
    assert recover._debris(iso.cfg, set()) == []


def test_rc_05_dry_run_changes_nothing(iso, crashed, monkeypatch):
    revived = []
    monkeypatch.setattr(recover, "_revive_steps", _steps(seen=revived))
    out = io.StringIO()
    assert recover.cmd_recover(iso.cfg, _World(), [], out=out) == 0
    assert revived == [] and "dry run" in out.getvalue() and iso.name("a") in out.getvalue()


def test_rc_06_apply_clears_debris_and_revives_the_was_live(iso, crashed, monkeypatch):
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    dead = os.path.join(iso.cfg.pty_dir, "dead.json")
    open(dead, "w").close()
    revived = []
    monkeypatch.setattr(recover, "_revive_steps", _steps(seen=revived))
    out = io.StringIO()
    assert recover.cmd_recover(iso.cfg, _World({iso.name("up")}), ["--apply"], out=out) == 0
    assert revived == [iso.name("a")] and not os.path.exists(dead)
    assert "1 revived, 0 refused" in out.getvalue()


def test_rc_07_chosen_names_and_refusals(iso, crashed, monkeypatch):
    monkeypatch.setattr(recover, "_revive_steps", _steps(ok=False, note="NOT revived — no"))
    out = io.StringIO()
    assert recover.cmd_recover(iso.cfg, _World(), [iso.name("a"), "--apply"], out=out) == 3
    with pytest.raises(CctError, match="was not live"):
        recover.cmd_recover(iso.cfg, _World(), [iso.name("old")], out=out)


def test_rc_08_flags_are_validated(iso, crashed):
    out = io.StringIO()
    with pytest.raises(CctError, match="hours"):
        recover.cmd_recover(iso.cfg, _World(), ["--since", "x"], out=out)
    with pytest.raises(CctError, match="usage"):
        recover.cmd_recover(iso.cfg, _World(), ["--bogus"], out=out)
    recover.cmd_recover(iso.cfg, _World(), ["--since", "100"], out=out)
    assert iso.name("old") in out.getvalue()  # a wider window finds the 3-day-old one


def test_rc_09_revive_resumes_via_create_session_and_reports_refusal(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"uuid": "u"})
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: "RES")
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(seen=seen))
    out = io.StringIO()
    assert recover._revive(iso.cfg, None, "n", out) is True and seen == [("RES", True)]

    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(exc=CctError("no token", 3)))
    assert recover._revive(iso.cfg, None, "n", out) is False and "NOT revived" in out.getvalue()


def test_rc_09b_a_revive_whose_pane_died_is_not_revived(iso, monkeypatch):
    """P0 (12-21, host-A): create_session now REFUSES a launch whose tmux session is not live
    after a short bounded wait, so an engine that rejects its argv (the vibe `--resume
    --model` refusal) is counted refused here — never 'revived'."""
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"uuid": "u"})
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: "RES")

    died = CctError("did NOT come up — its pane died at launch", 3)
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(exc=died))
    out = io.StringIO()
    assert recover._revive(iso.cfg, None, "n", out) is False
    assert "NOT revived" in out.getvalue() and "pane died" in out.getvalue()


def test_rc_09c_a_fresh_fallback_is_said_in_the_result(iso, monkeypatch):
    """An engine that cannot resume is started FRESH in the same cwd; the recover line must
    say so and name the uuid that was dropped, or 'revived' hides a lost conversation."""
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"uuid": "old-u"})
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: "RES")

    fresh = {"resume_status": "fresh-fallback", "cwd": "/w/x", "uuid": "new-u"}
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(fresh))
    out = io.StringIO()
    assert recover._revive(iso.cfg, None, "n", out) is True
    text = out.getvalue()
    assert "revived FRESH in /w/x" in text and "uuid old-u" in text
    assert "new-u" not in text  # the NEW id is not the one the operator must know about

    resumed = {"resume_status": "resumed", "cwd": "/w/x", "uuid": "old-u"}
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(resumed))
    out = io.StringIO()
    assert recover._revive(iso.cfg, None, "n", out) is True
    assert "FRESH" not in out.getvalue()  # a real resume stays a plain revive


def test_rc_09d_a_rival_wake_does_not_crash_the_batch(iso, monkeypatch):
    """Review r1 MUST 2: `create_session` raising AlreadyUpError (a rival wake won the race —
    exactly the concurrent-revive case of an incident recovery) left `launched` unbound and
    the fresh-fallback line below raised UnboundLocalError, killing the whole --apply run
    mid-batch: no per-agent line, no summary, no exit code. The arm must fall through to the
    pre-PR semantics: it is up, which is what was asked."""
    from cct.errors import AlreadyUpError

    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"uuid": "u", "pty": True})
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: "RES")

    rival = AlreadyUpError("came up while this spawn waited", 2)
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch(exc=rival))
    out = io.StringIO()
    assert recover._revive(iso.cfg, None, "n", out) is True
    assert "came up meanwhile" in out.getvalue() and "FRESH" not in out.getvalue()


def test_rc_10_epoch_and_cli_dispatch(iso, monkeypatch, capsys):
    assert recover._epoch("garbage") == 0.0 and recover._epoch("2026-01-01T00:00:00Z") > 0
    monkeypatch.setattr(
        recover, "plan", lambda cfg, world, since_hours=24: {"was_live": [], "debris": []}
    )
    assert cli.cmd_recover(iso.cfg, []) == 0
    assert "dry run" in capsys.readouterr().out


def _pty_pair(iso, crashed_maps, monkeypatch):
    """Two pty agents that both look live-before-the-crash: `bye` left the clean-exit marker its
    holder writes after /exit, `gone` left nothing (an orderly SIGTERM / a crash write none)."""
    for n in ("gone", "bye"):
        crashed_maps[iso.name(n)] = {"uuid": "u-" + n, "cwd": "/w/" + n, "pty": True}
    recs = {"u-gone": {"state": "idle", "updated_at": _stamp(60)}}
    recs["u-bye"] = {"state": "idle", "updated_at": _stamp(60)}
    recs["u-a"] = {"state": "working", "updated_at": _stamp(600)}
    monkeypatch.setattr(
        recover.status, "record", lambda cfg, name, uuid="": recs.get(uuid or name, {})
    )
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    open(os.path.join(iso.cfg.pty_dir, "u-bye.exited"), "w").close()


def test_rc_11_exited_on_its_own_is_told_apart_from_crashed(iso, crashed, monkeypatch):
    """Finding 18: an agent that ended with /exit keeps an idle record and used to be listed as
    'was live before the crash'. The pty holder deletes its record on a clean engine exit."""
    _pty_pair(iso, crashed, monkeypatch)
    kinds = {e["name"]: e["kind"] for e in _plan(iso)["was_live"]}
    assert kinds[iso.name("gone")] == "crashed" and kinds[iso.name("bye")] == "exited"
    assert kinds[iso.name("a")] == "crashed"  # a non-pty agent leaves no evidence: as before
    out = io.StringIO()
    recover.cmd_recover(iso.cfg, _World(), [], out=out)
    text = out.getvalue()
    assert text.count("[exited on its own]") == 1 and "1 exited on their own" in text


def test_rc_12_apply_revives_only_the_crashed_unless_asked(iso, crashed, monkeypatch):
    _pty_pair(iso, crashed, monkeypatch)
    revived = []
    monkeypatch.setattr(recover, "_revive_steps", _steps(seen=revived))
    out = io.StringIO()
    assert recover.cmd_recover(iso.cfg, _World(), ["--apply"], out=out) == 0
    assert sorted(revived) == sorted([iso.name("a"), iso.name("gone")])
    assert "left 1 that exited on their own" in out.getvalue()
    revived.clear()
    recover.cmd_recover(iso.cfg, _World(), ["--apply", "--include-exited"], out=io.StringIO())
    assert iso.name("bye") in revived and len(revived) == 3
    revived.clear()  # naming an agent is explicit intent
    recover.cmd_recover(iso.cfg, _World(), [iso.name("bye"), "--apply"], out=io.StringIO())
    assert revived == [iso.name("bye")]


def test_rc_13_a_refused_revive_stays_crashed_on_the_next_run(iso, crashed, monkeypatch):
    """Review 3 #2: --apply clears debris (the process record with it) before reviving; the
    verdict must not depend on that record, or a refused agent is demoted to 'exited'."""
    _pty_pair(iso, crashed, monkeypatch)
    open(os.path.join(iso.cfg.pty_dir, "u-gone.json"), "w").close()  # debris --apply removes
    tried = []
    monkeypatch.setattr(recover, "_revive_steps", _steps(ok=False, seen=tried))
    for _ in range(2):
        tried.clear()
        recover.cmd_recover(iso.cfg, _World(), ["--apply"], out=io.StringIO())
        assert iso.name("gone") in tried and iso.name("bye") not in tried


def test_rc_14_a_revived_agent_drops_its_exited_marker(iso, monkeypatch):
    marker = ptyhost_exited(iso, "u-bye")
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {"uuid": "u-bye", "pty": True})
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: "RES")
    monkeypatch.setattr(lifecycle, "create_session_steps", _launch())
    assert recover._revive(iso.cfg, None, "n", io.StringIO()) is True
    assert not os.path.exists(marker)
    monkeypatch.setattr(mapping, "session_ident", lambda m, n: (_ for _ in ()).throw(CctError("x")))
    assert recover._revive(iso.cfg, None, "n", io.StringIO()) is True  # nothing to drop: fine


def ptyhost_exited(iso, ident):
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    path = recover.ptyhost.exited_path(iso.cfg, ident)
    open(path, "w").close()
    return path


def test_rc_15_a_real_holder_marks_only_a_clean_engine_exit(iso):
    """Review 3 #1, in the world not on fabricated files: /exit (status 0) leaves the marker;
    SIGTERM to the holder (reboot, logout) and an engine killed by a signal leave none."""
    import signal

    from conftest import wait_for
    from test_pty import alive, launch

    def end(suffix, how, env=None):
        p = launch(iso, suffix, env=env)
        e, h = p.engine_pid(), p.holder_pid()
        if how == "term":
            os.kill(h, signal.SIGTERM)
        elif how == "kill":
            os.kill(e, signal.SIGKILL)
        ex = recover.ptyhost.exited_path(iso.cfg, p.ident)
        t0 = time.monotonic()

        def state():
            d = os.path.dirname(ex)
            return (
                f"{suffix}/{how}: engine {e} alive={alive(e)}, holder {h} alive={alive(h)}, "
                f"after {time.monotonic() - t0:.1f}s; marker {ex} exists={os.path.lexists(ex)}; "
                f"dir {sorted(os.listdir(d)) if os.path.isdir(d) else 'missing'}"
            )

        wait_for(lambda: not alive(e) and not alive(h), timeout=20, desc="down", diag=state)
        got = os.path.lexists(ex)
        end.last = state()  # read by the asserts below on a wrong answer
        return got

    assert end("clean", "wait", env={"EXIT_AFTER": "4"}) is True, end.last
    assert end("term", "term") is False, end.last
    assert end("ekill", "kill") is False, end.last


class _Clock:
    """Virtual time: sleeping is the only thing that moves it."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture
def mass(iso, monkeypatch):
    """Real stepped launch + confirm over a fake world, tmux pane state on a virtual clock.

    `dies` maps a name to the virtual seconds after its launch at which its pane is gone.
    """
    clock = _Clock()
    world = _World()
    world.dies, world.born, world.peak, world.launched = {}, {}, 0, []

    def has_live(name):
        if name not in world.born:
            return False
        return clock.now - world.born[name] < world.dies.get(name, 1e9)

    def prepare(cfg, w, res, sa, force_title=False):
        def launch():
            world.born[res.name] = clock.now
            world.launched.append(res.name)
            unconfirmed = sum(1 for t in world.born.values() if clock.now - t < 2.5)
            world.peak = max(world.peak, unconfirmed)
            return {}

        return launch

    world.has_live = has_live
    cfg = dataclasses.replace(
        iso.cfg,
        env={k: v for k, v in iso.cfg.env.items() if not k.startswith("CCT_TEST_REVIVE_")},
    )
    monkeypatch.setattr(lifecycle, "time", clock)
    monkeypatch.setattr(recover, "time", clock)
    monkeypatch.setattr(lifecycle, "prepare_session", prepare)
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: SimpleNamespace(name=n))
    monkeypatch.setattr(mapping, "load_listing", lambda cfg, n: {})
    return SimpleNamespace(cfg=cfg, world=world, clock=clock)


def test_rc_16_confirms_overlap_within_a_bound(mass):
    names = [f"m{i}" for i in range(10)]
    out = io.StringIO()
    assert recover._revive_all(mass.cfg, mass.world, names, out) == []
    assert mass.world.launched == names and mass.world.peak == recover._IN_FLIGHT
    assert mass.clock.now == pytest.approx(7.5)  # three windows of 2.5 s, not ten
    lines = out.getvalue().splitlines()
    assert lines == [f"  [{i + 1}/10] m{i}: revived" for i in range(10)]


def test_rc_17_progress_in_settle_order_summary_in_chosen_order(mass, iso, monkeypatch):
    names = ["z", "y", "x"]
    mass.world.dies = {"z": 1.0, "x": 0.0}
    monkeypatch.setattr(
        recover,
        "plan",
        lambda cfg, w, since_hours=24: {
            "was_live": [
                {"name": n, "state": "idle", "age_s": 0, "cwd": "/w", "kind": "crashed"}
                for n in names
            ],
            "debris": [],
        },
    )
    out = io.StringIO()
    assert recover.cmd_recover(mass.cfg, mass.world, [*names, "z", "--apply"], out=out) == 3
    text = out.getvalue()
    assert mass.world.launched == names  # a name given twice is revived once
    settled = [ln.split(":")[0] for ln in text.splitlines() if ln.startswith("  [")]
    assert settled == ["  [1/3] x", "  [2/3] z", "  [3/3] y"]
    assert text.splitlines()[-2:] == [
        "cct recover: NOT revived: z, x",
        "cct recover: 1 revived, 2 refused",
    ]


def test_rc_18_an_agents_spawn_lock_is_held_until_it_settles(mass, iso):
    steps = recover._revive_steps(mass.cfg, mass.world, "held")
    assert next(steps) > 0
    held = []

    def rival():
        try:
            with spawnlock.spawn_lock(mass.cfg, "held", wait=0):
                pass
        except CctError as e:
            held.append(str(e))

    def from_another_thread():
        t = threading.Thread(target=rival)
        t.start()
        t.join()

    from_another_thread()
    assert held and "being spawned" in held[0]
    assert lifecycle.run_steps(steps) == (True, "")
    held.clear()
    from_another_thread()
    assert held == []


def test_rc_19_the_blocking_revive_says_what_happened(mass):
    mass.world.dies = {"gone": 0.0}
    out = io.StringIO()
    assert recover._revive(mass.cfg, mass.world, "gone", out) is False
    assert recover._revive(mass.cfg, mass.world, "fine", out) is True
    assert out.getvalue().startswith("  gone: NOT revived — ") and "fine" not in out.getvalue()


def test_rc_20_a_named_recover_leaves_the_files_of_other_agents_alone(iso, crashed, monkeypatch):
    os.makedirs(iso.cfg.pty_dir, exist_ok=True)
    name = iso.name("a")
    ident = recover.mapping.session_ident(recover.mapping.load_listing(iso.cfg, name) or {}, name)
    mine, other = (os.path.join(iso.cfg.pty_dir, i + ".json") for i in (ident, "other"))
    for p in (mine, other):
        open(p, "w").close()
    monkeypatch.setattr(recover, "_revive_steps", _steps())
    out = io.StringIO()
    assert recover.cmd_recover(iso.cfg, _World(), [name, "--apply"], out=out) == 0
    assert not os.path.exists(mine) and os.path.exists(other) and other not in out.getvalue()
