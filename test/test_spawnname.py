"""W9: one spawn of a NAME at a time (cct/spawnlock.py).

Two spawns / wakes of one dormant name must never both create a session (the loser died on
"duplicate session" with its text never typed), and `archive` must never slip in between a
spawn's mapping write and its `new-session` (a live engine under an archived name: send and
attach refused "archived", unarchive refused "live"). Lock order: this name lock outside, the
host-wide tmux new-session lock (#948) inside."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import CCT_BIN, wait_for

from cct import mapping, spawnlock
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError


def _cfg(tmp_path):
    return Config.from_env(
        {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_HOST": "boxa"}
    )


def test_sn_01_two_holders_of_one_name_never_overlap_and_other_names_do(tmp_path):
    cfg = _cfg(tmp_path)
    spans = []

    def hold(name):
        with spawnlock.spawn_lock(cfg, name):
            t0 = time.monotonic()
            time.sleep(0.15)
            spans.append((name, t0, time.monotonic()))

    with ThreadPoolExecutor(max_workers=3) as pool:
        for f in [pool.submit(hold, n) for n in ("a", "a", "b")]:
            f.result()
    a = sorted(s for s in spans if s[0] == "a")
    assert a[1][1] >= a[0][2] - 0.005  # the second 'a' started after the first ended
    b = next(s for s in spans if s[0] == "b")
    assert b[1] < a[0][2]  # a different name never waits for it


def test_sn_02_the_lock_is_reentrant_in_a_thread_and_releases_at_the_end(tmp_path):
    cfg = _cfg(tmp_path)
    with spawnlock.spawn_lock(cfg, "a"), spawnlock.spawn_lock(cfg, "a", wait=0):  # a revive
        assert len(spawnlock._HELD) == 1
    assert not spawnlock._HELD
    with spawnlock.spawn_lock(cfg, "a", wait=0):  # free again, from another fd
        pass


def test_sn_03_a_busy_name_refuses_after_its_wait_and_says_so(tmp_path):
    cfg = _cfg(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder():
        with spawnlock.spawn_lock(cfg, "a"):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(CctError, match=r"'a' is being spawned right now \(waited 0.2s\)") as e:
            spawnlock.spawn_lock(cfg, "a", wait=0.2).__enter__()
        assert e.value.exit_code == EXIT_BLOCKED
        with pytest.raises(CctError, match=r"cct archive: 'a' is being spawned right now: try"):
            spawnlock.spawn_lock(cfg, "a", wait=0, verb="archive").__enter__()
    finally:
        release.set()
        t.join()


def test_sn_04_no_place_for_the_lock_goes_on_unlocked_and_bad_names_refuse(tmp_path):
    (tmp_path / "cct").write_text("a file where CCT_DIR should be a directory")
    cfg = _cfg(tmp_path)
    with spawnlock.spawn_lock(cfg, "a"):  # starting an agent beats refusing it
        pass
    for bad in ("", "../x", ".hidden", "a/b"):
        with pytest.raises(CctError, match="is not a session name"):
            spawnlock.lock_path(cfg, bad)


def test_sn_05_archive_refuses_while_the_name_is_being_spawned_and_works_after(iso):
    name = iso.name("w9arch")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111", engine="claude")
    held, release = threading.Event(), threading.Event()

    def spawning():
        with spawnlock.spawn_lock(iso.cfg, name):
            held.set()
            release.wait(10)

    t = threading.Thread(target=spawning)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(CctError, match="is being spawned right now"):
            mapping.archive_mapping(iso.cfg, name, check=lambda _m: None)
        assert mapping.load(iso.cfg, name)  # nothing moved
    finally:
        release.set()
        t.join()
    mapping.archive_mapping(iso.cfg, name, check=lambda _m: None)
    assert name in mapping.archived_names(iso.cfg)


@pytest.mark.integration
def test_sn_06_two_concurrent_wakes_of_one_dormant_name_make_one_session_and_both_succeed(iso):
    name = iso.name("w9wake")
    assert iso.run(name, "--detach", check=0)
    assert name in iso.live_sessions()
    iso.tmux("kill-session", "-t", "=" + name)  # now DORMANT: its mapping is on disk
    assert name not in iso.live_sessions()
    with ThreadPoolExecutor(max_workers=2) as pool:
        rs = [f.result() for f in [pool.submit(iso.run, name, "--detach") for _ in range(2)]]
    assert [r.returncode for r in rs] == [0, 0], [(r.returncode, r.stderr) for r in rs]
    assert iso.live_sessions().count(name) == 1
    said = " ".join(r.stderr for r in rs)
    assert "up (detached)" in said and "is live (attach" in said  # one woke it, one joined it
    assert os.path.isfile(os.path.join(iso.cfg.cct_dir, "spawn-locks", f"{name}.lock"))


def test_sn_07_the_wrappers_hold_the_name_lock_around_restart_and_revive(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cct import cli, lifecycle, messaging

    cfg = _cfg(tmp_path)
    held = []
    monkeypatch.setattr(
        lifecycle,
        "_restart_locked",
        lambda *a, **k: held.append(sorted(spawnlock._HELD)) or 0,
    )
    assert lifecycle.restart(cfg, SimpleNamespace(), "rs-a") == 0
    assert held == [[("rs-a", threading.get_ident())]]
    held.clear()
    world = SimpleNamespace(
        has_live=lambda n: bool(held.append(sorted(spawnlock._HELD))) or True,
        mapping=lambda n: {"uuid": "u"},
    )
    assert messaging._revive_serialised(cfg, world, "rv-a", None) == {"uuid": "u"}
    assert held == [[("rv-a", threading.get_ident())]]
    assert not spawnlock._HELD
    tmux = SimpleNamespace(attach=lambda n: held.append(("attach", n)))
    sa = SimpleNamespace(detach=False)
    assert cli._attach_live(SimpleNamespace(tmux=tmux), sa, "x") == 0
    assert held[-1] == ("attach", "x")
    sa.detach = True
    assert cli._attach_live(SimpleNamespace(tmux=tmux), sa, "x") == 0
    assert held[-1] == ("attach", "x")  # detached: said, not attached


def _fake_world(live=()):
    from types import SimpleNamespace

    return SimpleNamespace(has_live=lambda n: n in live, mapping=lambda n: None, tmux=None)


def test_sn_08_create_session_refuses_a_name_that_came_up_while_it_waited(iso):
    from types import SimpleNamespace

    from cct import lifecycle
    from cct.errors import AlreadyUpError

    name = iso.name("w9up")
    iso.write_mapping(name, uuid="22222222-2222-4222-8222-222222222222")
    before = open(iso.mapping_path(name), "rb").read()
    res = SimpleNamespace(name=name)
    with pytest.raises(AlreadyUpError, match="came up while this spawn waited") as e:
        lifecycle.create_session(iso.cfg, _fake_world((name,)), res, None)  # type: ignore[arg-type]
    assert e.value.exit_code == EXIT_BLOCKED
    assert open(iso.mapping_path(name), "rb").read() == before  # not touched


def test_sn_09_batch_callers_read_the_refusal_as_already_up_and_go_on(iso, monkeypatch):
    import io
    from types import SimpleNamespace

    from cct import fleet, lifecycle, recover
    from cct.errors import AlreadyUpError

    def create(cfg, world, res, sa, **kw):
        if res.name.endswith("-a"):
            raise AlreadyUpError("rival won", EXIT_BLOCKED)
        return {"engine": "claude"}

    monkeypatch.setattr(fleet, "create_session", create)
    monkeypatch.setattr(lifecycle, "create_session", create)
    out = io.StringIO()
    assert fleet.up(iso.cfg, _fake_world(), "w9proj", ["a", "b"], out=out) == 0
    assert "'w9proj-a' came up meanwhile" in out.getvalue()
    assert "1 started, 1 skipped" in out.getvalue()

    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: SimpleNamespace(name=n))

    def create_steps(*a, **kw):
        yield from ()
        return create(*a, **kw)

    monkeypatch.setattr(lifecycle, "create_session_steps", create_steps)
    out = io.StringIO()
    assert recover._revive(iso.cfg, _fake_world(), "w9-a", out) is True
    assert "came up meanwhile" in out.getvalue()

    for n in ("w9r-a", "w9r-b"):
        iso.write_mapping(iso.name(n), uuid="33333333-3333-4333-8333-333333333333", fleet="w9fl")
    monkeypatch.setattr(lifecycle, "_resume_res", lambda cfg, m, n: SimpleNamespace(name=n))
    monkeypatch.setattr(
        lifecycle, "create_session", lambda cfg, w, res, sa, **k: _raise_for(res.name)
    )
    rc = lifecycle.restore(iso.cfg, _fake_world(), "w9fl")
    assert rc == 0  # the raced member is skipped, not FAILED


def _raise_for(name):
    from cct.errors import AlreadyUpError

    if name.endswith("-a"):
        raise AlreadyUpError("rival won", EXIT_BLOCKED)
    return {}


def test_sn_10_a_joined_spawn_says_its_brief_was_not_typed(capsys):
    from types import SimpleNamespace

    from cct import cli
    from cct.errors import EXIT_UNCONFIRMED

    tmux = SimpleNamespace(attach=lambda n: None)
    world = SimpleNamespace(tmux=tmux)
    sa = SimpleNamespace(detach=True, brief="do the thing")
    assert cli._attach_live(world, sa, "x", joined=True) == EXIT_UNCONFIRMED
    assert "your --brief was NOT typed" in capsys.readouterr().err
    assert cli._attach_live(world, sa, "x") == 0


@pytest.mark.integration
def test_sn_11_two_concurrent_wakes_with_a_brief_type_it_once_and_the_loser_says_so(iso):
    name = iso.name("w9brief")
    assert iso.run(name, "--detach", check=0)
    iso.tmux("kill-session", "-t", "=" + name)
    # both wakes must decide "dormant" before either creates the session: one that starts after
    # the other finished just attaches to a live session, which is a different path. So hold the
    # name's lock until both have printed the note of that decision.
    argv = [CCT_BIN, name, "--detach", "--brief", "go"]
    outs = [(iso.cfg.cct_dir + f"/wake{i}.out", iso.cfg.cct_dir + f"/wake{i}.err") for i in (0, 1)]

    def read(path):
        with open(path) as fh:
            return fh.read()

    def dormant(path):
        return any(n in read(path) for n in (f"resuming '{name}'", f"recovering '{name}'"))

    procs = []
    with spawnlock.spawn_lock(iso.cfg, name):
        for out, err in outs:
            with open(out, "w") as o, open(err, "w") as e:
                procs.append(
                    subprocess.Popen(argv, stdout=o, stderr=e, cwd=iso.agent_root, env=iso.env)
                )
        wait_for(lambda: all(dormant(err) for _, err in outs), timeout=60, desc="both resolved")
    rs = [
        subprocess.CompletedProcess(argv, p.wait(timeout=60), read(out), read(err))
        for p, (out, err) in zip(procs, outs)
    ]
    assert iso.live_sessions().count(name) == 1
    lost = [r for r in rs if "your --brief was NOT typed" in r.stderr]
    assert len(lost) == 1 and lost[0].returncode == 5, [(r.returncode, r.stderr) for r in rs]


@pytest.mark.integration
def test_sn_12_archive_between_resolve_and_the_lock_is_refused_and_no_session_starts(
    iso, monkeypatch
):
    from cct import cli

    name = iso.name("w9race")
    assert iso.run(name, "--detach", check=0)
    iso.tmux("kill-session", "-t", "=" + name)
    real = cli.resolve

    def resolve_then_archive(*a, **k):
        res = real(*a, **k)
        mapping.archive_mapping(iso.cfg, name, check=lambda _m: None)  # the race window
        return res

    monkeypatch.setattr(cli, "resolve", resolve_then_archive)
    with pytest.raises(CctError, match="archived"):
        cli.cmd_spawn(iso.cfg, [name, "--detach"])
    assert name not in iso.live_sessions()


@pytest.mark.integration
def test_sn_13_a_send_to_a_dormant_name_whose_spawn_holds_the_lock_refuses_and_types_nothing(iso):
    name = iso.name("w9send")
    assert iso.run(name, "--detach", check=0)
    iso.tmux("kill-session", "-t", "=" + name)
    held, release = threading.Event(), threading.Event()

    def spawning():
        with spawnlock.spawn_lock(iso.cfg, name):
            held.set()
            release.wait(30)

    t = threading.Thread(target=spawning)
    t.start()
    held.wait(5)
    try:
        r = iso.run("send", name, "hello", env={"CCT_SPAWN_LOCK_WAIT": "0.3"})
    finally:
        release.set()
        t.join()
    assert r.returncode == 2 and "is being spawned right now" in r.stderr, (r.returncode, r.stderr)
    assert name not in iso.live_sessions()  # nothing woke it, nothing typed


def test_sn_14_a_restart_and_a_send_revive_of_one_name_never_overlap(tmp_path, monkeypatch):
    """The two wake paths share ONE name lock: the second starts only after the first has ended."""
    from types import SimpleNamespace

    from cct import lifecycle, messaging

    cfg = _cfg(tmp_path)
    spans = {}

    started = threading.Event()

    def restart_body(*a, **k):
        t0 = time.monotonic()
        started.set()
        time.sleep(0.2)
        spans["restart"] = (t0, time.monotonic())
        return 0

    def revive_body(*a, **k):
        t0 = time.monotonic()
        spans["revive"] = (t0, t0)
        return {"uuid": "u"}

    monkeypatch.setattr(lifecycle, "_restart_locked", restart_body)
    monkeypatch.setattr(messaging, "_revive_dormant", revive_body)
    world = SimpleNamespace(has_live=lambda n: False, mapping=lambda n: None)
    t = threading.Thread(target=lifecycle.restart, args=(cfg, world, "both"))
    t.start()
    assert started.wait(5)  # the restart is inside its body, holding the name lock
    assert messaging._revive_serialised(cfg, world, "both", None) == {"uuid": "u"}
    t.join()
    assert spans["revive"][0] >= spans["restart"][1] - 0.005  # waited for the restart to end
