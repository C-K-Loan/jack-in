"""A heartbeat survives a deploy, shows when it is dead or stuck, and loses no row.

Fakes only: throwaway HOME and CCT_DIR, a private TMUX_TMPDIR, `cct send` recorded by a stand-in
launcher or a patched call.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from conftest import wait_for

from cct import alerts, cli, errlog, lifecycle, mapping, provenance
from cct import heartbeat as H
from cct.config import Config
from cct.errors import CctError

ROOT = os.path.join(os.path.dirname(__file__), "..")
TOK = "a:1:abcd"


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    cfg = Config.from_env(
        {"HOME": str(home), "CCT_DIR": str(tmp_path / "cct"), "PATH": os.environ["PATH"], **env}
    )
    os.makedirs(cfg.hb_dir, exist_ok=True)
    return cfg


def _world(live=(), mapped=()):
    return SimpleNamespace(
        tmux=SimpleNamespace(has_session=lambda n: n in live),
        mapping=lambda n: {"uuid": "u"} if n in mapped else None,
    )


def _row(cfg, name="a", **over):
    st = {
        "pid": 2_000_000_000,
        "hb_token": TOK,
        "message": "secret text",
        "interval_s": 30,
        "duration_s": 3600,
        "started_at": int(time.time()) - 1000,
        "beats": 1,
        "cct_uuid": "",
        **over,
    }
    H.write_json_atomic(H._state(cfg, name), st)
    return st


def _archive(cfg):
    folder = os.path.join(cfg.hb_dir, "archive")
    out = {}
    for f in sorted(os.listdir(folder)):
        with open(os.path.join(folder, f), "rb") as fh:
            out[f] = fh.read()
    return out


@pytest.fixture
def delivered(monkeypatch):
    seen = []
    monkeypatch.setattr(mapping, "load_listing", lambda *_: None)
    monkeypatch.setattr(alerts, "_deliver", lambda _c, _w, *a: seen.append(a) or 0)
    return seen


# ── a deploy between beats ──────────────────────────────────────────────────────────────────
@pytest.mark.integration
def test_a_beat_after_the_code_changed_under_the_loop_still_goes_out(tmp_path):
    tree = tmp_path / "tree"
    for part in ("cct", "bin"):
        shutil.copytree(
            os.path.join(ROOT, part), tree / part, ignore=shutil.ignore_patterns("__pycache__")
        )
    home, sock, log = tmp_path / "home", tmp_path / "sock", tmp_path / "sent"
    (home / ".local" / "bin").mkdir(parents=True)
    sock.mkdir()
    link = home / ".local" / "bin" / "cct"
    link.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if sys.argv[1] == 'send':\n"
        f"    open({str(log)!r}, 'a').write(sys.argv[-1] + '\\n')\n"
        "    sys.exit(0)\n"
        f"real = {str(tree / 'bin' / 'cct')!r}\n"
        "os.execv(sys.executable, [sys.executable, real, *sys.argv[1:]])\n"
    )
    link.chmod(0o755)
    env = {
        "HOME": str(home),
        "CCT_DIR": str(tmp_path / "cct"),
        "TMUX_TMPDIR": str(sock),
        "PATH": os.environ["PATH"],
        "CCT_HB_TOKEN": TOK,
        "CCT_HB_IDENT": "11111111-1111-1111-1111-111111111111",  # makes the beat resolve a name
    }
    # detached like a real beater (no ancestor left to name a session); it ends by itself
    end = str(int(time.time()) + 90)
    argv = [str(link), "_hb-loop", "--cct-dir", env["CCT_DIR"], "a", "1", end]
    pid = subprocess.run(
        ["sh", "-c", 'setsid "$@" >/dev/null 2>&1 & echo $!', "sh", *argv, "daily"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    try:
        sent = lambda: log.read_text().count("daily") if log.exists() else 0  # noqa: E731
        wait_for(lambda: sent() >= 1, timeout=30, desc="the first beat")
        # the deploy: a module the beat imports late now needs a name only the new tree has
        with open(tree / "cct" / "jsonio.py", "a") as fh:
            fh.write("\nadded_by_the_deploy = 1\n")
        with open(tree / "cct" / "ids.py", "a") as fh:
            fh.write("\nfrom .jsonio import added_by_the_deploy\n")
        before = sent()
        wait_for(lambda: sent() >= before + 2, timeout=30, desc="beats after the deploy")
    finally:
        os.kill(int(pid), 15)  # the pid sh just printed for our own loop


def test_the_loop_stamps_only_good_beats_and_outlives_a_launcher_that_is_moving(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("CCT_HB_TOKEN", TOK)
    tok = H._tok_path(cfg, os.getpid())
    stamps, rcs = [], iter([OSError, 3, 0, 0, 0])
    ticks = iter([0, 0, 0, 0, 10])
    monkeypatch.setattr(H.time, "sleep", lambda _s: None)
    monkeypatch.setattr(H.time, "time", lambda: next(ticks))

    def run(argv, **_kw):
        rc = next(rcs)
        stamps.append(os.stat(tok).st_mtime)
        os.utime(tok, (1, 1))
        if rc is OSError:
            raise OSError
        return SimpleNamespace(returncode=rc)

    monkeypatch.setattr(H.subprocess, "run", run)
    assert H.hb_loop(cfg, None, "a", 0, 5, "m") == 0
    # stamped after the good beat (the third run), so the fourth sees a fresh mtime
    assert stamps[1] == 1 and stamps[2] == 1 and stamps[3] > 1000


# ── the two hidden verbs ────────────────────────────────────────────────────────────────────
def test_a_beat_for_another_session_is_refused_before_anything_happens(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    ran = []
    monkeypatch.setattr(provenance, "tree_name", lambda *_: "agent-a")
    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(CctError, match="_hb-beat: refused"):
        H.beat(cfg, _world(), "agent-b", "m")
    assert not ran and H.read_ticks(cfg, "agent-b") == 0


def test_a_beat_sends_with_no_attribution_and_logs_a_failure(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, CCT_HB_NUDGE_TICKS="1")
    monkeypatch.setattr(provenance, "tree_name", lambda *_: "")
    monkeypatch.setattr(mapping, "load_listing", lambda *_: None)
    argvs, notes = [], []
    rcs = iter([0, 3])
    monkeypatch.setattr(
        H.subprocess,
        "run",
        lambda argv, **_k: argvs.append(argv) or SimpleNamespace(returncode=next(rcs)),
    )
    monkeypatch.setattr(errlog, "note", lambda *a, **_k: notes.append(a))
    assert H.beat(cfg, _world(), "a", "m") == 0 and not notes
    assert H.beat(cfg, _world(), "a", "m") == 3 and "rc 3 to a" in notes[0]
    assert argvs[0][-4:-1] == ["send", "--_no-attribution", "a"]
    assert argvs[0][-1].startswith("[heartbeat] m You've had 1 heartbeat ticks")


def test_only_the_beater_itself_may_expire_its_row(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    mine = os.getppid()
    before = _row(cfg, pid=mine)
    for token, pid in (("", mine), ("other", mine), (TOK, mine + 1)):
        monkeypatch.setenv("CCT_HB_TOKEN", token)
        with pytest.raises(CctError, match="_hb-expire: refused"):
            H.expire(cfg, "a", pid)
    with pytest.raises(CctError, match="refused"):
        H.expire(cfg, "no-such-row", mine)
    with open(H._state(cfg, "a")) as fh:
        assert json.load(fh) == before
    monkeypatch.setenv("CCT_HB_TOKEN", TOK)
    assert H.expire(cfg, "a", mine) == 0
    assert H._classify(cfg, "a")[0] == "expired"
    (kept,) = _archive(cfg).values()
    assert json.loads(kept) == before  # the tombstone drops pid and token; the archive has them


def test_the_verbs_are_pinned_reserved_and_refuse_without_spawning(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    for verb in ("_hb-beat", "_hb-expire"):
        assert verb in cli._PINNED and verb in cli.names.RESERVED
    calls = []
    monkeypatch.setattr(H, "beat", lambda *a: calls.append(a[2:]) or 0)
    monkeypatch.setattr(H, "expire", lambda *a: calls.append(a[1:]) or 0)
    assert cli._hb_beat(cfg, ["a", "m"]) == 0 and cli._hb_expire(cfg, ["a", "7"]) == 0
    assert calls == [("a", "m"), ("a", 7)]
    for handler in (cli._hb_beat, cli._hb_expire):
        with pytest.raises(CctError, match="cct: _hb-"):
            handler(cfg, ["a"])
    # a roll-back: the running loop calls a cct that has no such verb
    spawned = []
    monkeypatch.setattr(lifecycle, "create_session", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: spawned.append(a))
    monkeypatch.delitem(cli._DISPATCH, "_hb-beat")
    monkeypatch.setattr(cli, "_PINNED", tuple(v for v in cli._PINNED if v != "_hb-beat"))
    for table in ("RESERVED", "RETIRED"):
        left = [n for n in getattr(cli.names, table) if n != "_hb-beat"]
        monkeypatch.setattr(cli.names, table, frozenset(left))
    with pytest.raises(CctError, match="unknown flag"):
        cli._dispatch(cfg, ["_hb-beat", "--cct-dir", cfg.cct_dir, "gone", "m"])
    assert not spawned
    capsys.readouterr()


# ── dead or stuck ───────────────────────────────────────────────────────────────────────────
def _live_beater(cfg, age):
    """A .tok held by this process, last stamped `age` seconds ago."""
    fh = open(H._tok_path(cfg, os.getpid()), "w")
    H.fcntl.flock(fh, H.fcntl.LOCK_EX)
    fh.write(TOK)
    fh.flush()
    then = time.time() - age
    os.utime(fh.fileno(), (then, then))
    return fh


def test_list_and_status_tell_gone_from_late_from_healthy(tmp_path):
    cfg = _cfg(tmp_path)

    def look():
        out, st = io.StringIO(), io.StringIO()
        H.list_all(cfg, _world(), out=out)
        rc = H.status_report(cfg, _world(), "a", out=st)
        return rc, out.getvalue(), st.getvalue()

    _row(cfg)  # a dead pid
    rc, listed, said = look()
    assert rc == 1 and "○stale" in listed and "beater gone" in said
    _row(cfg, pid=os.getpid())
    fh = _live_beater(cfg, age=cfg.send_settle_timeout + 120)
    rc, listed, said = look()
    assert rc == 1 and "●late" in listed and "do not get through" in said
    then = time.time() - cfg.send_settle_timeout  # one beat may wait the whole settle timeout
    os.utime(fh.fileno(), (then, then))
    rc, listed, said = look()
    assert rc == 0 and "●live" in listed and "next beat" in said
    _row(cfg, pid=os.getpid(), beats=0)  # an older beater stamps nothing
    os.utime(fh.fileno(), (1, 1))
    assert look()[0] == 0
    fh.close()  # the lock is gone, the pid lives on: recycled
    rc, listed, _said = look()
    assert rc == 1 and "○stale" in listed


def test_a_dead_beater_notifies_its_owner_once(tmp_path, delivered):
    cfg = _cfg(tmp_path)
    before = _row(cfg)
    world = _world(live={"a"})
    H.notice_dead(cfg, world)
    H.notice_dead(cfg, world)  # monitor pass and parked tick
    ((name, route, text),) = delivered
    assert (name, route) == ("a", "live")
    assert "beater is gone" in text and "secret text" not in text
    with open(H._state(cfg, "a")) as fh:
        assert json.load(fh) == before  # never a row rewrite


def test_a_late_beater_must_be_seen_twice_before_it_is_told(tmp_path, delivered, monkeypatch):
    cfg = _cfg(tmp_path)
    _row(cfg, pid=os.getpid())
    fh = _live_beater(cfg, age=900)
    world = _world(mapped={"a"})
    H.notice_dead(cfg, world)
    H.notice_dead(cfg, world)  # seconds later: a laptop that just woke
    assert not delivered
    mark = os.path.join(cfg.hb_dir, "notices", "abcd.late")
    os.utime(mark, (1, 1))
    os.utime(fh.fileno(), (time.time() - 800,) * 2)  # it did beat in between: a new stall
    H.notice_dead(cfg, world)
    assert not delivered
    os.utime(mark, (1, 1))
    H.notice_dead(cfg, world)
    ((name, route, text),) = delivered
    assert (name, route) == ("a", "park") and "do not get through" in text
    fh.close()


@pytest.mark.parametrize(
    "over",
    [
        {"beats": 0},  # armed before this change: no flood after the deploy
        {"duration_s": 10},  # over
        {"expired_at": 5},
        {"cct_uuid": "someone-else"},  # a new agent under an old name
        {"hb_token": "a:1:../../x"},
    ],
)
def test_these_rows_get_no_notice(tmp_path, delivered, over):
    cfg = _cfg(tmp_path)
    _row(cfg, **over)
    H.notice_dead(cfg, _world(live={"a"}))
    assert not delivered


@pytest.mark.parametrize("name", ["a@elsewhere", "nobody"])
def test_a_remote_or_unknown_owner_is_never_reached(tmp_path, delivered, name):
    cfg = _cfg(tmp_path)
    _row(cfg, name=name)
    H.notice_dead(cfg, _world(live={"a@elsewhere"}))
    assert not delivered


def test_a_dormant_owner_is_parked_never_started(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(mapping, "load_listing", lambda *_: None)
    started = []
    monkeypatch.setattr(lifecycle, "create_session", lambda *a, **k: started.append(a))
    _row(cfg)
    H.notice_dead(cfg, _world(mapped={"a"}))
    with open(os.path.join(cfg.inbox_dir, "a.jsonl")) as fh:
        assert "not running" in fh.read()
    assert not started


def test_a_failed_notice_is_logged_and_not_retried(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(mapping, "load_listing", lambda *_: None)
    calls, notes = [], []
    monkeypatch.setattr(alerts, "_deliver", lambda *a: calls.append(a) or 3)
    monkeypatch.setattr(errlog, "note", lambda *a, **_k: notes.append(a))
    _row(cfg)
    H.notice_dead(cfg, _world(live={"a"}))
    H.notice_dead(cfg, _world(live={"a"}))
    assert len(calls) == 1 and "stale notice not delivered" in notes[0]


def test_the_parked_tick_checks_heartbeats_even_with_no_parked_mail(tmp_path, monkeypatch):
    from cct import monitor

    cfg = _cfg(tmp_path)
    seen = []
    monkeypatch.setattr(H, "notice_dead", lambda *a: seen.append(a))
    assert monitor.parked_tick(cfg, _world()) == 0 and len(seen) == 1
    notes = []
    monkeypatch.setattr(H, "notice_dead", lambda *_: 1 / 0)
    monkeypatch.setattr(errlog, "note", lambda *a, **_k: notes.append(a))
    assert monitor.parked_tick(cfg, _world()) == 0 and notes  # never stops the parked mail


# ── nothing is lost ─────────────────────────────────────────────────────────────────────────
def test_stop_touches_only_the_callers_row_and_keeps_its_text(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _row(cfg, name="a")
    other = _row(cfg, name="b", message="b's daily run")
    with open(H._state(cfg, "a"), "rb") as fh:
        mine = fh.read()
    monkeypatch.setattr(H, "self_session_name", lambda *_: "a")
    assert H.stop(cfg, _world()) == 0
    assert not os.path.exists(H._state(cfg, "a")) and list(_archive(cfg).values()) == [mine]
    with open(H._state(cfg, "b")) as fh:
        assert json.load(fh) == other
    monkeypatch.setattr(H, "self_session_name", lambda *_: "")
    with pytest.raises(CctError, match="not inside tmux"):
        H.stop(cfg, _world())
    monkeypatch.setattr(H, "self_session_name", lambda *_: "a")
    assert H.stop(cfg, _world()) == 0  # nothing armed any more
    assert os.path.exists(H._state(cfg, "b"))


def test_a_damaged_row_and_an_old_orphan_record_are_archived_too(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    with open(H._state(cfg, "a"), "w") as fh:
        fh.write("{not json")
    H._kill_existing(cfg, "a")
    assert list(_archive(cfg).values()) == [b"{not json"]
    _row(cfg, pid=os.getpid(), hb_token="")  # a live pid nobody can attribute
    os.makedirs(os.path.dirname(H._orphan_path(cfg, "a")))
    with open(H._orphan_path(cfg, "a"), "w") as fh:
        fh.write('{"pid": 7}')
    assert H._kill_existing(cfg, "a")[0] == H.UNMANAGED
    assert b'{"pid": 7}' in _archive(cfg).values()
    assert any(b"secret text" in v for v in _archive(cfg).values())  # start() overwrites next


def test_when_the_copy_fails_nothing_is_stopped_or_replaced(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    before = _row(cfg, pid=os.getpid())
    fh = _live_beater(cfg, age=0)
    with open(os.path.join(cfg.hb_dir, "archive"), "w") as block:  # not a folder
        block.write("")
    killed = []
    monkeypatch.setattr(H.os, "kill", lambda *a: killed.append(a) if a[1] else None)
    with pytest.raises(CctError, match="could not archive"):
        H._kill_existing(cfg, "a")
    notes = []
    monkeypatch.setattr(errlog, "note", lambda *a, **_k: notes.append(a))
    H._write_tombstone(cfg, "a", pid=os.getpid(), token=TOK)
    with open(H._state(cfg, "a")) as row:
        assert json.load(row) == before
    assert not killed and notes
    fh.close()


def test_a_destination_that_vanished_is_a_failed_copy_not_nothing_to_keep(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    before = _row(cfg, pid=os.getpid())
    fh = _live_beater(cfg, age=0)
    killed = []

    def gone(path, *_a, **_k):
        raise FileNotFoundError(path)

    monkeypatch.setattr(H.os, "open", gone)
    monkeypatch.setattr(H.os, "kill", lambda *a: killed.append(a) if a[1] else None)
    with pytest.raises(CctError, match="could not archive"):
        H._kill_existing(cfg, "a")
    with open(H._state(cfg, "a")) as row:
        assert json.load(row) == before
    assert not killed
    fh.close()


def test_a_late_notice_does_not_use_up_the_gone_one(tmp_path, delivered):
    cfg = _cfg(tmp_path)
    _row(cfg, pid=os.getpid())
    fh = _live_beater(cfg, age=900)
    world = _world(live={"a"})
    H.notice_dead(cfg, world)
    os.utime(os.path.join(cfg.hb_dir, "notices", "abcd.late"), (1, 1))
    H.notice_dead(cfg, world)
    assert len(delivered) == 1 and "do not get through" in delivered[0][2]
    fh.close()  # the same beater dies later
    H.notice_dead(cfg, world)
    H.notice_dead(cfg, world)
    assert len(delivered) == 2 and "beater is gone" in delivered[1][2]
