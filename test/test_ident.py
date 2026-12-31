"""IDENT (cct-ident): every unknown-sender path says WHY; test agents get a TTL and are reaped."""

import fcntl
import io
import json
import os

import pytest
from test_caller_env import _cfg

from cct import alerts, archive, cli, errlog, lifecycle, monitor, ttl
from cct import provenance as prov_mod
from cct.errors import CctError
from cct.resolve import SpawnArgs


# ── unknown_why: one test per unattributable path ───────────────────────────
def _shape(monkeypatch, *, sshd=0, addrs=(), cands=(), runtime=False, tty=False):
    monkeypatch.setattr(lifecycle, "_ps_parents", dict)
    monkeypatch.setattr(prov_mod, "hop_sshd", lambda parents, pid: sshd)
    monkeypatch.setattr(prov_mod, "_peer_addrs", lambda pid: set(addrs))
    monkeypatch.setattr(prov_mod, "peer", lambda cfg: prov_mod.Peer(tuple(cands)))
    monkeypatch.setattr(lifecycle, "agent_runtime_env", lambda env: runtime)
    monkeypatch.setattr(lifecycle, "has_controlling_tty", lambda: tty)


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"sshd": 7, "cands": ("user", "host-b")}, "ambiguous peer (user, host-b)"),
        ({"sshd": 7, "cands": ("host-b",)}, "ssh from host-b with no origin claim"),
        ({"sshd": 7, "addrs": ("192.0.2.9",)}, "ssh from 192.0.2.9, which matches no registered"),
        ({"sshd": 7}, "ssh from an unreadable peer"),
        ({"runtime": True}, "agent-runtime process with no tmux pane"),
        ({}, "detached process (no tty, no pane"),
        ({"tty": True}, "identity could not be derived"),
    ],
)
def test_ident_unknown_why_names_every_path(tmp_path, monkeypatch, kw, needle):
    _shape(monkeypatch, **kw)
    why = prov_mod.unknown_why(_cfg(tmp_path))
    assert needle in why
    assert "--from <session>" in why


def test_ident_alert_row_dm_and_sender_stderr_carry_why(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    monkeypatch.setattr(prov_mod, "unknown_why", lambda c: "because reasons")
    monkeypatch.setattr(prov_mod, "peer", lambda c: prov_mod.Peer())
    alerts.note_unknown_sender(
        cfg,
        object(),
        target="t",
        text="hi",
        sender="unknown-agent",
        provenance=prov_mod.UNKNOWN,
        kind="send",
    )
    row = json.loads(open(alerts.alerts_path(cfg)).read().splitlines()[-1])
    assert row["why"] == "because reasons"
    assert "sent as 'unknown-agent': because reasons" in capsys.readouterr().err
    assert "why: because reasons" in alerts._body({**row, "_record": "x"})


# ── TTL ─────────────────────────────────────────────────────────────────────
def test_ident_parse_duration():
    assert ttl.parse_duration("2h") == 7200
    assert ttl.parse_duration("90") == 90
    assert ttl.parse_duration(" 1.5m ") == 90
    for bad in ("", "x", "0", "-5m", "2w"):
        with pytest.raises(CctError, match="is not a duration"):
            ttl.parse_duration(bad)


def test_ident_effective_only_test_agents_get_a_ttl(tmp_path):
    cfg = _cfg(tmp_path)
    assert ttl.effective(cfg, "cct-master") is None  # real agents: never
    assert ttl.effective(cfg, "cct-contest-dev") is None  # 'test' inside a word is not a match
    assert ttl.effective(cfg, "x", test=True) == 7200
    for n in ("test", "foo-test", "sandbox-1", "a_tmp_b", "scratch.x", "cct-test-cl"):
        assert ttl.effective(cfg, n) == 7200, n
    assert ttl.effective(cfg, "cct-master", "30m") == 1800  # explicit wins
    assert ttl.effective(cfg, "test-x", "none") is None  # explicit opt-out
    assert ttl.effective(_cfg(tmp_path, CCT_TEST_TTL="10m"), "test-x") == 600
    assert ttl.effective(_cfg(tmp_path, CCT_TTL="off"), "test-x", "5m") is None  # brake
    # a name with history is never time-boxed BY ITS NAME; the explicit flags still are
    assert ttl.effective(cfg, "gpu4-test-dev", fresh=False) is None
    assert ttl.effective(cfg, "gpu4-test-dev", fresh=True) == 7200
    assert ttl.effective(cfg, "gpu4-test-dev", test=True, fresh=False) == 7200
    assert ttl.effective(cfg, "gpu4-test-dev", "30m", fresh=False) == 1800


class _Tmux:
    def __init__(self):
        self.killed = []

    def kill_session(self, name):
        self.killed.append(name)


class _World:
    def __init__(self, live=(), maps=None):
        self.live, self.maps, self.tmux = set(live), maps or {}, _Tmux()

    def has_live(self, name):
        return name in self.live

    def mapping(self, name):
        return self.maps.get(name)


def _log(cfg):
    p = os.path.join(cfg.cct_dir, "ttl-reaped.jsonl")
    return [json.loads(x) for x in open(p).read().splitlines()]


@pytest.fixture
def warnings(monkeypatch):
    """Record the expiry warnings; the pane reads idle unless a test says otherwise."""
    sent = []

    def send(cfg, world, name, text, from_override=""):
        sent.append((name, from_override, text))
        return 0

    monkeypatch.setattr("cct.messaging.send", send)
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: "idle")
    return sent


def test_ident_sweep_kills_archives_logs_and_clears(tmp_path, monkeypatch, warnings):
    cfg, out = _cfg(tmp_path), io.StringIO()
    calls = []
    monkeypatch.setattr(archive, "run", lambda *a, **k: calls.append((a[2], k["why"])))
    path = ttl.record(cfg, "test-a", "u1", 60, "test-name", now=1000)
    w = _World(live={"test-a"}, maps={"test-a": {"uuid": "u1"}})
    assert ttl.sweep(cfg, w, out, now=1030) == []  # not yet
    # expired: the agent is WARNED first, nothing is killed, nothing is logged as reaped
    assert ttl.sweep(cfg, w, out, now=1061) == []
    assert [(n, frm) for n, frm, _ in warnings] == [("test-a", ttl.WARN_SENDER)]
    assert "KILLED AND ARCHIVED" in warnings[0][2] and path in warnings[0][2]
    assert w.tmux.killed == [] and not os.path.exists(os.path.join(cfg.cct_dir, "ttl-reaped.jsonl"))
    assert json.load(open(path))["warned"] == 1061
    assert "warned (send rc 0)" in out.getvalue()
    # inside the grace: left alone, and NOT warned a second time
    assert ttl.sweep(cfg, w, out, now=1061 + ttl.WARN_GRACE - 1) == []
    assert len(warnings) == 1 and w.tmux.killed == []
    assert ttl.sweep(cfg, w, out, now=1061 + ttl.WARN_GRACE) == ["test-a"]
    assert w.tmux.killed == ["test-a"] and calls == [(["test-a"], "ttl expired")]
    assert _log(cfg)[0]["outcome"] == "killed+archived"
    assert not os.path.exists(os.path.join(cfg.cct_dir, "ttl", "test-a.json"))
    assert "ttl reap 'test-a'" in out.getvalue()


def test_ident_sweep_waits_for_a_busy_agent_but_only_so_long(tmp_path, monkeypatch, warnings):
    """Busy delays the kill, never cancels it: the agent this exists for was busy for 18 h."""
    cfg, out = _cfg(tmp_path), io.StringIO()
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: "cooking")
    ttl.record(cfg, "test-busy", "u", 1, "x", now=0)
    w = _World(live={"test-busy"}, maps={"test-busy": {"uuid": "u"}})
    assert ttl.sweep(cfg, w, out, now=10) == []  # warned at 10
    after_grace = 10 + ttl.WARN_GRACE
    assert ttl.sweep(cfg, w, out, now=after_grace) == []  # mid-turn: waited for
    assert ttl.sweep(cfg, w, out, now=after_grace + ttl.BUSY_DEFER_MAX - 1) == []
    assert w.tmux.killed == [] and len(warnings) == 1
    assert ttl.sweep(cfg, w, out, now=after_grace + ttl.BUSY_DEFER_MAX) == ["test-busy"]
    assert w.tmux.killed == ["test-busy"]


def test_ident_sweep_an_unreachable_pane_is_still_killed_on_time(tmp_path, monkeypatch, warnings):
    cfg, out = _cfg(tmp_path), io.StringIO()
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)

    def refused(*a, **k):
        raise CctError("pane wedged", 3)

    monkeypatch.setattr("cct.messaging.send", refused)
    ttl.record(cfg, "test-deaf", "u", 1, "x", now=0)
    w = _World(live={"test-deaf"}, maps={"test-deaf": {"uuid": "u"}})
    assert ttl.sweep(cfg, w, out, now=10) == []
    assert "ttl warning to 'test-deaf' FAILED: pane wedged" in out.getvalue()
    (row,) = errlog.read(cfg.cct_dir)  # and the operator can find it later (#849)
    assert row["signature"] == "ttl expiry warning not delivered" and "pane wedged" in row["detail"]
    assert ttl.sweep(cfg, w, out, now=10 + ttl.WARN_GRACE) == ["test-deaf"]


def test_ident_sweep_an_unexpected_error_delays_the_kill_but_never_ends_it(
    tmp_path, monkeypatch, warnings
):
    """Not only a CctError: a broken pipe in the warning, or a pane that cannot be classified."""
    cfg, out = _cfg(tmp_path), io.StringIO()
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)

    def broken(*a, **k):
        raise OSError("tmux pipe broke")

    monkeypatch.setattr("cct.messaging.send", broken)
    monkeypatch.setattr(monitor, "classify", broken)
    ttl.record(cfg, "test-odd", "u", 1, "x", now=0)
    w = _World(live={"test-odd"}, maps={"test-odd": {"uuid": "u"}})
    assert ttl.sweep(cfg, w, out, now=10) == []
    assert "ttl warning to 'test-odd' FAILED: tmux pipe broke" in out.getvalue()
    after_grace = 10 + ttl.WARN_GRACE
    assert ttl.sweep(cfg, w, out, now=after_grace) == [] and w.tmux.killed == []
    assert ttl.sweep(cfg, w, out, now=after_grace + ttl.BUSY_DEFER_MAX) == ["test-odd"]
    assert w.tmux.killed == ["test-odd"]


def test_ident_sweep_never_kills_a_reused_name(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: pytest.fail("warned a real agent"))
    monkeypatch.setattr(archive, "run", lambda *a, **k: pytest.fail("archived a real agent"))
    ttl.record(cfg, "test-b", "old-uuid", 1, "x", now=0)
    w = _World(live={"test-b"}, maps={"test-b": {"uuid": "REAL"}})
    ttl.sweep(cfg, w, io.StringIO(), now=10)
    assert w.tmux.killed == []
    assert _log(cfg)[0]["outcome"].startswith("stale-record")
    assert not [f for f in os.listdir(os.path.join(cfg.cct_dir, "ttl")) if f.endswith(".json")]


def test_ident_w1_a_dormant_agent_on_a_reused_name_is_never_archived(tmp_path, monkeypatch):
    """W1: the test agent was renamed, a real agent took the name and is dormant at expiry."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(archive, "run", lambda *a, **k: pytest.fail("archived a real agent"))
    ttl.record(cfg, "test-w", "old-uuid", 1, "x", now=0)
    w = _World(maps={"test-w": {"uuid": "REAL"}})  # not live
    ttl.sweep(cfg, w, io.StringIO(), now=10)
    assert w.tmux.killed == [] and _log(cfg)[0]["outcome"].startswith("stale-record")


def test_ident_w1_an_idless_record_never_adopts_a_later_mapping(tmp_path, monkeypatch):
    """W1: a codex spawn has no id yet; the name is then reused by a real agent made LATER."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: pytest.fail("warned a real agent"))
    monkeypatch.setattr(archive, "run", lambda *a, **k: pytest.fail("archived a real agent"))
    ttl.record(cfg, "test-x", "", 100, "x", now=0)
    w = _World(live={"test-x"}, maps={"test-x": {"uuid": "REAL", "started_at": 5000}})
    ttl.sweep(cfg, w, io.StringIO(), now=50)  # before expiry: nothing is adopted
    assert ttl.read_json(os.path.join(cfg.cct_dir, "ttl", "test-x.json"))["uuid"] == ""
    ttl.sweep(cfg, w, io.StringIO(), now=6000)
    assert w.tmux.killed == [] and _log(cfg)[0]["outcome"].startswith("stale-record")
    # the agent the record IS for (started with it) still gets adopted
    ttl.record(cfg, "test-y", "", 100, "x", now=0)
    w2 = _World(live={"test-y"}, maps={"test-y": {"uuid": "OWN", "started_at": 3}})
    ttl.sweep(cfg, w2, io.StringIO(), now=50)
    assert ttl.read_json(os.path.join(cfg.cct_dir, "ttl", "test-y.json"))["uuid"] == "OWN"


def test_ident_w1_rename_moves_the_ttl_record_with_the_agent(tmp_path):
    from cct import rename

    cfg = _cfg(tmp_path)
    ttl.record(cfg, "test-old", "u1", 100, "x", now=0)
    rename._sweep_satellites(cfg, "test-old", "test-new")
    d = os.path.join(cfg.cct_dir, "ttl")
    assert [f for f in os.listdir(d) if f.endswith(".json")] == ["test-new.json"]
    assert ttl.read_json(os.path.join(d, "test-new.json"))["name"] == "test-new"
    rename._sweep_satellites(cfg, "nothing", "else")  # no record: nothing to do


def _ttl_files(cfg):
    d = os.path.join(cfg.cct_dir, "ttl")
    return {f: ttl.read_json(os.path.join(d, f)) for f in os.listdir(d) if f.endswith(".json")}


def test_ident_w1_the_cct_uuid_decides_even_inside_the_clock_slack(tmp_path, monkeypatch, warnings):
    """A real codex agent takes the name seconds later: neither has an engine id yet."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    ttl.record(cfg, "test-n", "", 1, "x", now=0, ident="T")
    real = _World(live={"test-n"}, maps={"test-n": {"uuid": "", "cct_uuid": "R", "started_at": 1}})
    assert ttl.sweep(cfg, real, io.StringIO(), now=10) == ["test-n"]
    assert warnings == [] and real.tmux.killed == [] and _ttl_files(cfg) == {}
    # its own agent, restarted much later, is still recognised, and its new engine id is learned
    ttl.record(cfg, "test-n", "", 9000, "x", now=0, ident="T")
    own = {"uuid": "e1", "cct_uuid": "T", "started_at": 5000}
    ttl.sweep(cfg, _World(live={"test-n"}, maps={"test-n": own}), io.StringIO(), now=6000)
    assert _ttl_files(cfg)["test-n.json"]["uuid"] == "e1"


def test_ident_w1_a_rolled_conversation_keeps_its_ttl_and_a_foreign_one_does_not():
    rec = {"uuid": "e1", "ident": "T"}
    rolled = {"uuid": "e2", "cct_uuid": "T", "history": ["junk", {"uuid": "e1"}]}
    assert not ttl._foreign(rec, rolled)
    assert ttl._foreign(rec, {"uuid": "e2", "cct_uuid": "T"})  # another conversation put there
    assert ttl._foreign(rec, {**rolled, "cct_uuid": "R"})


def test_ident_w1_an_old_record_learns_the_cct_uuid(tmp_path):
    cfg = _cfg(tmp_path)
    ttl.record(cfg, "test-o", "e1", 1000, "x", now=0)
    w = _World(maps={"test-o": {"uuid": "e1", "cct_uuid": "T"}})
    ttl.sweep(cfg, w, io.StringIO(), now=10)
    assert _ttl_files(cfg)["test-o.json"]["ident"] == "T"


def test_ident_w1_a_live_session_without_a_mapping_is_not_killed(tmp_path, warnings):
    cfg = _cfg(tmp_path)
    ttl.record(cfg, "test-u", "e1", 1, "x", now=0, ident="T")
    w = _World(live={"test-u"})
    assert ttl.sweep(cfg, w, io.StringIO(), now=10) == ["test-u"]
    assert w.tmux.killed == [] and warnings == []
    ((name, what),) = ttl.stuck(cfg)  # kept, retried, and shown by `cct who`
    assert name == "test-u" and what.startswith("not killed")


def test_ident_w1_no_kill_while_the_name_is_being_spawned(tmp_path, monkeypatch):
    from cct import spawnlock

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    ttl.record(cfg, "test-l", "e1", 1, "x", now=0, ident="T")
    w = _World(maps={"test-l": {"uuid": "e1", "cct_uuid": "T"}})
    lock = spawnlock.lock_path(cfg, "test-l")
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a") as holder:  # another process is spawning the name
        fcntl.flock(holder, fcntl.LOCK_EX)
        ttl.sweep(cfg, w, io.StringIO(), now=10)
    assert "being spawned" in _log(cfg)[0]["outcome"] and "test-l.json" in _ttl_files(cfg)
    ttl.sweep(cfg, w, io.StringIO(), now=40)
    assert _log(cfg)[-1]["outcome"] == "killed+archived"


def test_ident_w1_the_sweep_finds_an_agent_whose_record_was_left_behind(
    tmp_path, monkeypatch, warnings
):
    """The rename died between the mapping and the record (or an older cct did it)."""
    from cct import mapping

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    maps = {
        "real": {"uuid": "r", "cct_uuid": "R"},
        "moved": {"uuid": "e1", "cct_uuid": "T"},
    }
    monkeypatch.setattr(mapping, "load_all_listing", lambda c: maps)
    monkeypatch.setattr(mapping, "load", lambda c, n: maps.get(n))
    w = _World(live={"real", "moved"}, maps=maps)
    ttl.record(cfg, "real", "e1", 1, "x", now=0, ident="T")
    assert ttl.sweep(cfg, w, io.StringIO(), now=10) == []
    assert [n for n, _, _ in warnings] == ["moved"] and list(_ttl_files(cfg)) == ["moved.json"]
    assert ttl.sweep(cfg, w, io.StringIO(), now=10 + ttl.WARN_GRACE) == ["moved"]
    assert w.tmux.killed == ["moved"]
    # an agent that has a record of its own keeps that one; the stray is dropped
    ttl.record(cfg, "moved", "e1", 9000, "own", now=0, ident="T")
    ttl.record(cfg, "real", "e1", 1, "stray", now=0, ident="T")
    assert ttl.sweep(cfg, w, io.StringIO(), now=10) == ["real"]
    assert _ttl_files(cfg)["moved.json"]["why"] == "own" and w.tmux.killed == ["moved"]


def test_ident_w1_rename_replaces_a_leftover_and_never_takes_a_strangers_record(
    tmp_path, monkeypatch
):
    from cct import mapping, rename

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(mapping, "load", lambda c, n: {"uuid": "e1", "cct_uuid": "T"})
    ttl.record(cfg, "new", "gone", 5, "leftover", now=0, ident="OLD")
    ttl.record(cfg, "old", "e1", 100, "mine", now=0, ident="T")
    rename._sweep_satellites(cfg, "old", "new")
    assert {f: r["why"] for f, r in _ttl_files(cfg).items()} == {"new.json": "mine"}
    assert _log(cfg)[0]["uuid"] == "gone"
    # a record under the old name that is for somebody else does not follow
    ttl.record(cfg, "old", "x", 100, "stranger", now=0, ident="X")
    rename._sweep_satellites(cfg, "old", "new")
    assert {f: r["why"] for f, r in _ttl_files(cfg).items()} == {
        "new.json": "mine",
        "old.json": "stranger",
    }


def test_ident_w1_a_record_that_cannot_move_is_said_and_does_not_fail_the_rename(
    tmp_path, monkeypatch, capsys
):
    from cct import rename

    def full(*a):
        raise OSError("disk full")

    monkeypatch.setattr(ttl, "renamed", full)
    rename._sweep_satellites(_cfg(tmp_path), "old", "new")
    err = capsys.readouterr().err
    assert "NOT moved" in err and "disk full" in err


def test_ident_w1_a_rename_during_the_sweep_is_not_undone(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    path = ttl.record(cfg, "test-m", "e1", 1, "x", now=0, ident="T")
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: os.unlink(path))  # moved meanwhile
    w = _World(live={"test-m"}, maps={"test-m": {"uuid": "e1", "cct_uuid": "T"}})
    assert ttl.sweep(cfg, w, io.StringIO(), now=10) == []
    assert _ttl_files(cfg) == {}  # not written back under the old name


def test_ident_w1_a_new_agent_ends_the_old_record_and_a_resume_keeps_it(tmp_path, monkeypatch):
    from cct.resolve import Resolution

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a, **k: None)
    for res, kept in (
        (Resolution(name="w", mode="resume", uuid="e1"), True),
        (Resolution(name="w", mode="fresh", uuid="e1"), True),  # same conversation, never booted
        (Resolution(name="w", mode="fresh"), False),
        (Resolution(name="w", mode="fresh"), False),  # no record: nothing to forget
    ):
        if kept:
            ttl.record(cfg, "w", "e1", 100, "x", now=0, ident="T")
        assert cli._spawn_one(cfg, _World(), SpawnArgs(), res) is False
        assert ("w.json" in _ttl_files(cfg)) is kept
    assert len(_log(cfg)) == 1


def test_ident_w1_a_record_with_a_bad_expiry_is_parked_and_does_not_end_the_sweep(tmp_path):
    cfg = _cfg(tmp_path)
    d = os.path.join(cfg.cct_dir, "ttl")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "a-bad.json"), "w") as fh:
        json.dump({"name": "a-bad", "uuid": "u", "expires": "tomorrow"}, fh)
    ttl.record(cfg, "test-z", "u", 1, "x", now=0)
    assert ttl.expired(cfg, now=10)[0]["name"] == "test-z"  # read-only listing survives it too
    w = _World(maps={"test-z": {"uuid": "u"}})
    out = io.StringIO()
    assert ttl.sweep(cfg, w, out, now=10) == ["test-z"]
    assert (
        os.path.exists(os.path.join(d, "a-bad.json.bad")) and "no name or expiry" in out.getvalue()
    )


def test_ident_sweep_dormant_and_unmapped(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    ttl.record(cfg, "test-c", "", 1, "x", now=0)  # dormant, mapped
    ttl.record(cfg, "test-d", "", 1, "x", now=0)  # nothing left at all
    ttl.sweep(cfg, _World(maps={"test-c": {"uuid": "u"}}), io.StringIO(), now=10)
    assert {r["name"]: r["outcome"] for r in _log(cfg)} == {
        "test-c": "killed+archived",
        "test-d": "nothing was live; no mapping to archive",
    }


def test_ident_sweep_archive_refusal_keeps_record_for_retry(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)

    def boom(*a, **k):
        raise CctError("pty-held", 3)

    monkeypatch.setattr(archive, "run", boom)
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: 0)
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: "idle")
    ttl.record(cfg, "test-e", "u", 1, "x", now=0)
    w = _World(live={"test-e"}, maps={"test-e": {"uuid": "u"}})
    assert ttl.sweep(cfg, w, io.StringIO(), now=9) == []  # the warning
    ttl.sweep(cfg, w, io.StringIO(), now=9 + ttl.WARN_GRACE)
    assert "archive deferred" in _log(cfg)[0]["outcome"]
    assert os.path.exists(os.path.join(cfg.cct_dir, "ttl", "test-e.json"))


def test_ident_sweep_one_bad_record_does_not_stop_the_rest(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    d = os.path.join(cfg.cct_dir, "ttl")
    ttl.record(cfg, "test-f", "", 1, "x", now=0)
    open(os.path.join(d, "junk.txt"), "w").write("x")
    open(os.path.join(d, "bad.json"), "w").write("[1]")

    class Boom(_World):
        def has_live(self, name):
            raise RuntimeError("tmux gone")

    ttl.sweep(cfg, Boom(), io.StringIO(), now=9)
    assert _log(cfg)[0]["outcome"] == "error: tmux gone"
    assert os.path.exists(os.path.join(d, "test-f.json"))  # kept: retried next sweep


def test_ident_sweep_off_and_empty(tmp_path):
    assert ttl.sweep(_cfg(tmp_path), _World(), io.StringIO()) == []  # no dir
    cfg = _cfg(tmp_path, CCT_TTL="off")
    ttl.record(cfg, "test-g", "", 1, "x", now=0)
    assert ttl.sweep(cfg, _World(), io.StringIO(), now=9) == []


def test_ident_monitor_pass_runs_the_ttl_sweep(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ttl, "sweep", lambda cfg, world, out: seen.append(out))
    monitor._ttl_sweep(_cfg(tmp_path), _World(), io.StringIO())
    assert len(seen) == 1


# ── CLI ─────────────────────────────────────────────────────────────────────
def test_ident_spawn_flags_parse():
    sa = lifecycle_parse(["foo", "--ttl", "30m", "--test"])
    assert (sa.ttl, sa.test) == ("30m", True)
    assert lifecycle_parse(["foo"]).ttl == ""


def lifecycle_parse(argv):
    return cli.parse_spawn_args(argv)


def test_ident_record_ttl_stamps_test_agents_only(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    w = _World(maps={"test-h": {"uuid": "uh"}})
    cli._record_ttl(cfg, w, "real", SpawnArgs(), None)
    assert not os.path.exists(os.path.join(cfg.cct_dir, "ttl"))
    for sa, why in (
        (SpawnArgs(ttl="5m"), "--ttl"),
        (SpawnArgs(test=True), "--test"),
        (SpawnArgs(), "test-name"),
    ):
        cli._record_ttl(cfg, w, "test-h", sa, ttl.effective(cfg, "test-h", sa.ttl, sa.test))
        rec = json.load(open(os.path.join(cfg.cct_dir, "ttl", "test-h.json")))
        assert rec["why"] == why and rec["uuid"] == "uh"
    assert "has a TTL of" in capsys.readouterr().err


def test_ident_spawn_records_ttl_and_bad_ttl_refuses_before_spawning(tmp_path, monkeypatch):
    from cct.resolve import Resolution

    cfg = _cfg(tmp_path)
    created = []
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a, **k: created.append(1))
    monkeypatch.setattr(cli, "resolve", lambda c, w, sa: Resolution(name="real-one", mode="fresh"))
    monkeypatch.setattr(cli, "_bare_name_invocation", lambda sa: False)
    monkeypatch.setattr(cli, "World", lambda c: _World())
    assert cli.cmd_spawn(cfg, ["real-one", "--detach", "--ttl", "5m"]) == 0
    assert created == [1]
    assert json.load(open(os.path.join(cfg.cct_dir, "ttl", "real-one.json")))["ttl"] == 300
    with pytest.raises(CctError, match="--ttl 'bogus' is not a duration"):
        cli.cmd_spawn(cfg, ["real-one", "--detach", "--ttl", "bogus"])
    assert created == [1]  # nothing spawned for the bad one


@pytest.mark.parametrize(
    ("mode", "mapped", "flags", "stamped"),
    [
        ("fresh", False, [], True),  # a brand-new test-looking name: the throwaway case
        ("resume", True, [], False),  # a real agent that happens to be called *-test-*
        ("fresh", True, [], False),  # --new over an existing mapping: the name has history
        ("resume", True, ["--test"], True),  # explicit intent still time-boxes a resume
    ],
)
def test_ident_name_rule_applies_to_a_fresh_spawn_only(
    tmp_path, monkeypatch, mode, mapped, flags, stamped
):
    """3 of 531 mapped names on user matched the rule and were real agents (2026-11-18)."""
    from cct.resolve import Resolution

    cfg, name = _cfg(tmp_path), "gpu4-test-dev"
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a, **k: None)
    monkeypatch.setattr(cli, "resolve", lambda c, w, sa: Resolution(name=name, mode=mode))
    monkeypatch.setattr(cli, "_bare_name_invocation", lambda sa: False)
    world = _World(maps={name: {"uuid": "u"}} if mapped else {})
    monkeypatch.setattr(cli, "World", lambda c: world)
    assert cli.cmd_spawn(cfg, [name, "--detach", *flags]) == 0
    assert os.path.exists(os.path.join(cfg.cct_dir, "ttl", name + ".json")) is stamped


# ── cross-host: sshd's post-auth child is non-dumpable (no readable fds) ─────
def _h4(ip):
    import socket

    return socket.inet_aton(ip)[::-1].hex().upper()


def _row(local_ip, lport, rem_ip, rport, state="01"):
    return (
        f"hdr\n 0: {_h4(local_ip)}:{lport:04X} {_h4(rem_ip)}:{rport:04X} {state} 0:0 00:0 0 0 1\n"
    ) + _LISTEN22


_LISTEN22 = " 1: 00000000:0016 00000000:0000 0A 0:0 00:0 0 0 0 2\n"  # root's sshd


def test_ident_hinted_peer_needs_the_kernel_to_confirm():
    tcp = _row("100.64.0.14", 22, "100.64.0.84", 50000)
    ok = "100.64.0.84 50000 100.64.0.14 22"
    assert prov_mod._hinted_peer(ok, tcp, "") == {"100.64.0.84"}
    assert prov_mod._hinted_peer("100.64.0.84 50001 100.64.0.14 22", tcp, "") == set()
    assert prov_mod._hinted_peer("100.64.0.84 50000 100.64.0.14 2222", tcp, "") == set()
    assert prov_mod._hinted_peer("6.6.6.6 50000 100.64.0.14 22", tcp, "") == set()
    # a connection the sender OPENED to a registered host, quoted as if it had come from there
    out = _row("100.64.0.14", 54321, "100.64.0.84", 22)
    assert prov_mod._hinted_peer("100.64.0.84 22 100.64.0.14 54321", out, "") == set()
    closed = _row("100.64.0.14", 22, "100.64.0.84", 50000, "06")
    assert prov_mod._hinted_peer(ok, closed, "") == set()
    for junk in ("", "a b c", "1.1.1.1 x 2.2.2.2 22"):
        assert prov_mod._hinted_peer(junk, tcp, "") == set()
    assert prov_mod._hinted_peer(ok, "hdr\nshort row\nxx yy zz 01 q\n" + _LISTEN22, "") == set()


def test_ident_hinted_peer_v6_mapped():
    import socket

    def w(ip6):
        raw = socket.inet_pton(socket.AF_INET6, ip6)
        return b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4)).hex().upper()

    row = f"hdr\n 0: {w('::ffff:192.0.2.1')}:0016 {w('::ffff:192.0.2.9')}:00C8 01 x\n"
    got = prov_mod._hinted_peer("192.0.2.9 200 192.0.2.1 22", "", row + _LISTEN22)
    assert got == {"192.0.2.9"}


def test_ident_peer_addrs_falls_back_to_ssh_connection(monkeypatch):
    tcp = _row("1.1.1.1", 22, "2.2.2.2", 4000)
    monkeypatch.setattr(prov_mod, "_read_text", lambda p: tcp if p.endswith("/tcp") else "")
    monkeypatch.setenv("SSH_CONNECTION", "2.2.2.2 4000 1.1.1.1 22")
    assert prov_mod._peer_addrs(999999999) == {"2.2.2.2"}


@pytest.mark.parametrize("cands", [(), ("host-b",), ("user", "host-b")])
def test_ident_ssh_unknown_sender_names_the_fix_in_one_line(tmp_path, monkeypatch, cands):
    """M18 wave 2.4: an ssh sender with no origin is told the command that carries one."""
    _shape(monkeypatch, sshd=7, cands=cands, addrs=("192.0.2.9",))
    why = prov_mod.unknown_why(_cfg(tmp_path))
    assert "ssh <host> 'CCT_SEND_ORIGIN=<your-session> cct send <name> ...'" in why
    assert "\n" not in why
    # a non-ssh shape keeps the generic hint: the ssh command would mislead there
    _shape(monkeypatch, runtime=True)
    assert "ssh <host>" not in prov_mod.unknown_why(_cfg(tmp_path))


def test_ident_stuck_record_logs_once_then_hourly_and_who_shows_it(tmp_path, monkeypatch):
    """Finding 9: an archive that never finishes was logged on every 30 s sweep (2880 lines/day)."""
    cfg = _cfg(tmp_path)

    def boom(*a, **k):
        raise CctError("pty-held", 3)

    monkeypatch.setattr(archive, "run", boom)
    ttl.record(cfg, "test-s", "", 1, "x", now=0)
    w = _World(maps={"test-s": {"uuid": "u"}})
    out = io.StringIO()
    for i in range(10):  # ten sweeps inside the hour
        assert ttl.sweep(cfg, w, out, now=10 + 30 * i) == ["test-s"]
    assert len(_log(cfg)) == 1 and out.getvalue().count("ttl reap") == 1
    ttl.sweep(cfg, w, out, now=10 + ttl.STUCK_LOG_EVERY)  # the hourly line
    assert len(_log(cfg)) == 2
    monkeypatch.setattr(archive, "run", lambda *a, **k: None)
    ttl.sweep(cfg, w, out, now=20 + ttl.STUCK_LOG_EVERY)  # recovers: logged, record removed
    assert _log(cfg)[-1]["outcome"] == "killed+archived"
    assert not os.path.exists(os.path.join(cfg.cct_dir, "ttl", "test-s.json"))


def test_ident_who_lists_stuck_ttl_records_and_is_silent_without(tmp_path, monkeypatch):
    from cct import fleet

    cfg = _cfg(tmp_path)
    quiet = io.StringIO()
    fleet._ttl_stuck_prompt(cfg, quiet)
    assert quiet.getvalue() == ""
    monkeypatch.setattr(archive, "run", lambda *a, **k: (_ for _ in ()).throw(CctError("held", 3)))
    ttl.record(cfg, "test-s", "", 1, "x", now=0)
    ttl.sweep(cfg, _World(maps={"test-s": {"uuid": "u"}}), io.StringIO(), now=10)
    ttl.record(cfg, "test-ok", "", 100, "x", now=0)  # not stuck: not listed
    loud = io.StringIO()
    fleet._ttl_stuck_prompt(cfg, loud)
    assert "1 TTL record(s) the sweep cannot finish" in loud.getvalue()
    assert "test-s: killed; archive deferred" in loud.getvalue()
    assert "test-ok" not in loud.getvalue()


def test_ident_stuck_record_is_parked_after_a_day_not_retried_forever(tmp_path, monkeypatch):
    """Error hunt 2026-12-08, group D: qa-bench-m19-d1 / m20-d1 could never be archived (their
    names already had an archived identity), and the sweep on two hosts retried both every pass
    with an hourly log line each, with no end."""
    from cct import fleet

    cfg = _cfg(tmp_path)
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise CctError("cct archive: 'test-s' has both active and archived identities", 3)

    monkeypatch.setattr(archive, "run", boom)
    ttl.record(cfg, "test-s", "", 1, "x", now=0)
    w = _World(maps={"test-s": {"uuid": "u"}})
    out = io.StringIO()
    path = os.path.join(cfg.cct_dir, "ttl", "test-s.json")
    ttl.sweep(cfg, w, out, now=10)
    ttl.sweep(cfg, w, out, now=10 + ttl.STUCK_GIVE_UP - 60)  # still inside the day: retried
    assert os.path.exists(path) and len(calls) == 2
    ttl.sweep(cfg, w, out, now=10 + ttl.STUCK_GIVE_UP)  # the last try, then parked
    assert not os.path.exists(path) and os.path.exists(path + ".stuck")  # moved, not deleted
    assert _log(cfg)[-1]["outcome"].startswith("gave up after 24 h")
    tries = len(calls)
    for i in range(5):  # later sweeps: no retry, no new log line
        ttl.sweep(cfg, w, out, now=10 + ttl.STUCK_GIVE_UP + 3600 * (i + 1))
    assert len(calls) == tries and _log(cfg)[-1]["outcome"].startswith("gave up")
    assert sum("gave up" in r["outcome"] for r in _log(cfg)) == 1
    loud = io.StringIO()
    fleet._ttl_stuck_prompt(cfg, loud)  # still visible to a human on `cct who`
    assert "test-s: PARKED, not retried" in loud.getvalue()


def test_ident_record_without_a_name_is_parked_not_retried_forever(tmp_path):
    cfg = _cfg(tmp_path)
    d = os.path.join(cfg.cct_dir, "ttl")
    os.makedirs(d)
    with open(os.path.join(d, "x.json"), "w") as fh:
        json.dump({"expires": 1}, fh)
    ttl.sweep(cfg, _World(), io.StringIO(), now=10)
    assert os.path.exists(os.path.join(d, "x.json.bad"))  # moved, not deleted
    assert not os.path.exists(os.path.join(d, "x.json"))
    assert "parked" in _log(cfg)[0]["outcome"]
    ttl.sweep(cfg, _World(), io.StringIO(), now=40)
    assert len(_log(cfg)) == 1


def test_ident_codex_record_adopts_the_uuid_once_the_mapping_has_one(tmp_path):
    """Finding 13: a codex spawn records uuid "", which switched the ownership check off."""
    cfg = _cfg(tmp_path)
    path = ttl.record(cfg, "test-cx", "", 1000, "x", now=0)
    ttl.sweep(cfg, _World(maps={"test-cx": {}}), io.StringIO(), now=10)  # no id yet: unchanged
    assert json.load(open(path))["uuid"] == ""
    ttl.sweep(cfg, _World(maps={"test-cx": {"uuid": "codex-1"}}), io.StringIO(), now=20)
    assert json.load(open(path))["uuid"] == "codex-1"
    # the name is reused by a different session after expiry: the adopted uuid now protects it
    w = _World(live={"test-cx"}, maps={"test-cx": {"uuid": "other"}})
    ttl.sweep(cfg, w, io.StringIO(), now=2000)
    assert w.tmux.killed == []
