"""`cct move` fleet/atomic extensions (pure: fakes only, no tmux, no ssh, no real ~/.cct).

A  after a successful move both ends are refreshed (replica pull + remote-names cache)
B  --force combines with --to-cwd/--no-copy and DETACHES an attached human (the turn is untouched)
C  --wait-idle[=SECONDS] waits for idle, never interrupts, refuses past the cap
D  --fleet <fleet> <host> [--cwd-map name=path ...]: dry run lists every member; one failure
   does not undo the others; a per-agent result + summary
E  a missing target cwd is a WARNING in a dry run (refused only with --apply)
F  --mark leaves MOVED-TO-<HOST>.md in the source cwd, appending, never deleting
"""

import io
from types import SimpleNamespace

import pytest

from cct import cli, move, remotels
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError
from cct.tmuxctl import Tmux


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


class FakeWorld:
    def __init__(self, live=True, attached=False):
        self.live, self.tmux = live, SimpleNamespace(detached=[], attached=attached)
        self.tmux.detach_humans = lambda name: (self.tmux.detached.append(name), 2)[1]

    def has_live(self, name):
        return self.live


# ── B: flags + detach ────────────────────────────────────────────────────────────────────────
def test_mvf_01_force_now_combines_with_to_cwd_but_exclude_and_merge_still_conflict():
    move._check_copy_flags(["a"], True, (), False, False, "/srv/a")  # no raise (was refused)
    move._check_copy_flags(["a"], True, (), False, True, "")
    with pytest.raises(CctError, match="--exclude does not apply"):
        move._check_copy_flags(["a"], False, ("x",), False, False, "/srv/a")
    with pytest.raises(CctError, match="--merge cannot combine"):
        move._check_copy_flags(["a"], True, (), True, False, "")


def test_mvf_02_detach_humans_detaches_only_non_control_clients(tmp_path):
    calls = []

    def run(*args):
        calls.append(args)
        if args[0] == "list-clients":
            return SimpleNamespace(returncode=0, stdout="0 /dev/pts/3\n1 ctl-1\n0 /dev/pts/9\n")
        return SimpleNamespace(returncode=0, stdout="")

    t = Tmux.__new__(Tmux)
    t.run = run
    assert t.detach_humans("a") == 2
    assert [c for c in calls if c[0] == "detach-client"] == [
        ("detach-client", "-t", "/dev/pts/3"),
        ("detach-client", "-t", "/dev/pts/9"),
    ]
    t.run = lambda *a: SimpleNamespace(returncode=1, stdout="")
    assert t.detach_humans("a") == 0


def test_mvf_03_attached_is_detached_only_with_force_and_says_so():
    out = io.StringIO()
    w = FakeWorld()
    move._detach_attached(w, {"name": "a", "attached": True}, False, out)
    move._detach_attached(w, {"name": "a", "attached": False}, True, out)
    assert w.tmux.detached == [] and out.getvalue() == ""
    move._detach_attached(w, {"name": "a", "attached": True}, True, out)
    assert w.tmux.detached == ["a"] and "detached 2 attached client(s)" in out.getvalue()


# ── C: wait idle ─────────────────────────────────────────────────────────────────────────────
def test_mvf_04_wait_idle_polls_until_idle_and_never_acts(cfg, monkeypatch):
    states = iter(["working", "working", "idle"])
    monkeypatch.setattr(move.monitor, "classify", lambda *_: next(states))
    slept, out = [], io.StringIO()
    move._wait_idle(cfg, FakeWorld(), "a", 60.0, slept.append, out)
    assert slept == [move.IDLE_POLL_S] * 2 and "waiting for 'a' to go idle" in out.getvalue()


def test_mvf_05_wait_idle_refuses_past_the_cap_blocked_and_nothing_stopped(cfg, monkeypatch):
    monkeypatch.setattr(move.monitor, "classify", lambda *_: "working")
    slept = []
    with pytest.raises(CctError, match="still working after waiting 10s") as ei:
        move._wait_idle(cfg, FakeWorld(), "a", 10.0, slept.append, io.StringIO())
    assert ei.value.exit_code == EXIT_BLOCKED and len(slept) == 2


def test_mvf_06_wait_idle_is_a_noop_without_the_flag_or_when_not_running(cfg, monkeypatch):
    monkeypatch.setattr(move.monitor, "classify", lambda *_: pytest.fail("must not classify"))
    move._wait_idle(cfg, FakeWorld(), "a", None, lambda _s: None, io.StringIO())
    move._wait_idle(cfg, FakeWorld(live=False), "a", 5.0, lambda _s: None, io.StringIO())


# ── A: refresh both ends ─────────────────────────────────────────────────────────────────────
def test_mvf_07_the_names_cache_is_rewritten_atomically_from_the_replica(cfg, monkeypatch):
    monkeypatch.setattr(remotels, "remote_names", lambda _c: ["ghost-a", "ghost-b"])
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: False)
    note = remotels.refresh_names_cache(cfg)
    base = f"{cfg.cct_dir}/cache/remote-names"
    assert open(base).read() == "ghost-a\nghost-b\n" and open(base + ".stamp").read() == ""
    assert "rewritten" in note


def test_mvf_08_a_failed_pull_invalidates_the_cache_instead_of_leaving_a_stale_one(
    cfg, monkeypatch
):
    monkeypatch.setattr(remotels, "remote_names", lambda _c: ["x"])
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: False)
    remotels.refresh_names_cache(cfg)  # a cache exists
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: True)

    def boom(*_a, **_k):
        raise CctError("primary unreachable")

    monkeypatch.setattr(remotels.db, "pull", boom)
    note = remotels.refresh_names_cache(cfg)
    base = f"{cfg.cct_dir}/cache/remote-names"
    import os

    assert not os.path.exists(base) and not os.path.exists(base + ".stamp")  # next TAB refills cold
    assert "replica pull failed" in note and "invalidated" in note


def test_mvf_09_a_pulled_replica_is_pulled_before_the_cache_is_written(cfg, monkeypatch):
    order = []
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: True)
    monkeypatch.setattr(remotels.db, "pull", lambda *_a, **_k: order.append("pull"))
    monkeypatch.setattr(remotels, "remote_names", lambda _c: order.append("names") or ["n"])
    remotels.refresh_names_cache(cfg)
    assert order == ["pull", "names"]
    order.clear()
    remotels.refresh_names_cache(cfg, pull=False)  # the target-side hook never pulls twice
    assert order == ["names"]


def test_mvf_10_the_target_is_asked_to_pull_and_rewrite_and_a_failure_is_only_a_note(
    cfg, monkeypatch
):
    seen = []

    def fake_run(_cfg, host, args, **kw):
        seen.append((host, args, kw))
        if args[0] == "ls":
            raise CctError("cct: cannot reach host\nmore")
        return SimpleNamespace(returncode=1, stderr="")

    monkeypatch.setattr(move.remote, "run", fake_run)
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: False)
    monkeypatch.setattr(remotels, "remote_names", lambda _c: [])
    out = io.StringIO()
    move._refresh_after(cfg, "host-b", out)  # never raises
    assert [a for _h, a, _k in seen] == [
        ["db", "pull"],
        ["ls", "--names", "--remote", "--write-cache"],
    ]
    text = out.getvalue()
    assert "this host:" in text and "db pull rc 1" in text and "names cache failed" in text


def test_mvf_11_ls_write_cache_is_the_hook_and_refuses_other_combinations(cfg, monkeypatch):
    got = []
    monkeypatch.setattr(remotels, "refresh_names_cache", lambda c, pull=True: got.append(pull))
    assert cli._ls_write_cache(cfg, ["ls", "--names", "--remote", "--write-cache"]) == 0
    assert got == [False]
    with pytest.raises(CctError, match="only `cct ls --names --remote --write-cache`"):
        cli._ls_write_cache(cfg, ["ls", "--write-cache"])


# ── F: mark ──────────────────────────────────────────────────────────────────────────────────
def test_mvf_12_mark_appends_and_never_deletes_and_a_write_failure_is_a_note(tmp_path):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    (cwd / "MOVED-TO-HOST-B.md").write_text("earlier note\n")
    p = {"name": "ghost-a", "cwd": str(cwd), "tcwd": "/data/p"}
    out = io.StringIO()
    move._mark_source(p, "host-b", out)
    text = (cwd / "MOVED-TO-HOST-B.md").read_text()
    assert text.startswith("earlier note\n") and "ghost-a moved to host-b" in text
    assert "cwd there: /data/p" in text
    move._mark_source({**p, "cwd": str(tmp_path / "gone")}, "host-b", out)
    assert "could not write" in out.getvalue()


# ── D: fleet + cwd-map ───────────────────────────────────────────────────────────────────────
def test_mvf_13_fleet_members_and_cwd_map_validation(cfg, monkeypatch):
    maps = {"a": {"fleet": "ghost"}, "b": {"fleet": "other"}, "c": {"fleet": "ghost"}, "d": None}
    monkeypatch.setattr(move.mapping, "all_names", lambda _c: ["c", "a", "b", "d"])
    monkeypatch.setattr(move.mapping, "load", lambda _c, n: maps[n])
    assert move.fleet_members(cfg, "ghost") == ["a", "c"]
    with pytest.raises(CctError, match="no saved agent is in fleet 'nope'"):
        move.fleet_members(cfg, "nope")
    assert move.parse_cwd_map(["a=/mnt/x", "c=/mnt/y"], ["a", "c"]) == {
        "a": "/mnt/x",
        "c": "/mnt/y",
    }
    for bad, why in (
        ("a", "got 'a'"),
        ("a=rel/path", "got 'a=rel/path'"),
        ("=/x", "got '=/x'"),
        ("zz=/x", "names 'zz', which is not among"),
    ):
        with pytest.raises(CctError, match=why):
            move.parse_cwd_map([bad], ["a", "c"])


def test_mvf_14_a_fleet_run_isolates_failures_and_summarises(cfg, monkeypatch):
    monkeypatch.setattr(move, "_check_host", lambda _h: None)
    monkeypatch.setattr(move, "_probe_target", lambda *_a: "/home/u")
    seen = {}

    def one(_cfg, _world, name, _host, *_a, to_cwd="", wait_idle=None, mark=False, **_k):
        seen[name] = (to_cwd, wait_idle, mark)
        if name == "b":
            raise CctError("cct: 'b' is busy", EXIT_BLOCKED)

    monkeypatch.setattr(move, "_move_one", one)
    out = io.StringIO()
    rc = move.run(
        cfg, None, ["a", "b", "c"], "host-b", apply=True, out=out, wait_idle=30.0, mark=True,
        cwd_map={"a": "/mnt/a", "c": "/mnt/c"},
    )  # fmt: skip
    assert rc == EXIT_BLOCKED  # the worst result, and every member was still attempted
    assert seen == {"a": ("/mnt/a", 30.0, True), "b": ("", 30.0, True), "c": ("/mnt/c", 30.0, True)}
    text = out.getvalue()
    assert "a: moved" in text and "b: NOT moved (rc 4)".replace("4", str(EXIT_BLOCKED)) in text
    assert "2 moved, 1 not" in text


def test_mvf_15_cwd_map_does_not_combine_with_to_cwd_merge_or_exclude(cfg, monkeypatch):
    monkeypatch.setattr(move, "_check_host", lambda _h: None)
    with pytest.raises(CctError, match="--cwd-map replaces --to-cwd"):
        move.run(cfg, None, ["a"], "host-b", cwd_map={"a": "/x"}, to_cwd="/y")


def test_mvf_16_the_cli_parses_fleet_cwd_map_wait_idle_and_mark(cfg, monkeypatch):
    got = {}
    monkeypatch.setattr(cli, "World", lambda _c: "W")
    monkeypatch.setattr(move, "fleet_members", lambda _c, f: ["a", "c"])
    monkeypatch.setattr(move, "run", lambda *a, **k: got.update(args=a, kw=k) or 0)
    rc = cli.cmd_move(
        cfg,
        ["--fleet", "Ghost", "host-b", "--apply", "--wait-idle=90", "--mark", "--cwd-map", "a=/m/a",
         "--cwd-map", "c=/m/c", "--force"],
    )  # fmt: skip
    assert rc == 0 and got["args"][2:] == (["a", "c"], "host-b")
    kw = got["kw"]
    assert kw["wait_idle"] == 90.0 and kw["mark"] and kw["force"] and kw["apply"]
    assert kw["cwd_map"] == {"a": "/m/a", "c": "/m/c"}
    cli.cmd_move(cfg, ["--fleet", "ghost", "host-b", "--wait-idle"])
    assert got["kw"]["wait_idle"] == move.IDLE_WAIT_DEFAULT
    usage = "usage: cct move <name> <host>"
    for bad, why in (
        (["--fleet", "g", "--many", "a", "host-a"], usage),
        (["a"], usage),
        (["a", "h", "--wait-idle=0"], "--wait-idle=0 wants"),
        (["a", "h", "--wait-idle=abc"], "--wait-idle=abc wants"),
    ):
        with pytest.raises(CctError, match=why):
            cli.cmd_move(cfg, bad)


# ── the order of one move ────────────────────────────────────────────────────────────────────
def _stub_one(monkeypatch, *, attached=False, probe_exists=True, fail=""):
    calls = []

    def rec(name, ret=None):
        def f(*_a, **_k):
            calls.append(name)
            if fail == name:
                raise CctError(f"{name} failed")
            return ret

        return f

    p = {
        "name": "a", "m": {}, "cwd": "/src/a", "tcwd": "/dst/a", "size": None, "no_copy": True,
        "exclude": (), "merge": False, "overwrite": [], "kept": 0, "aside": "", "uuid": "u",
        "live": True, "state": "idle", "problems": [], "attached": attached, "jf": "/j",
        "jf_dsts": [], "sub": "/s", "yolo": False, "dirty": [], "conflict": "", "git": None,
        "pre": [],
    }  # fmt: skip
    monkeypatch.setattr(move, "_wait_idle", rec("wait"))
    monkeypatch.setattr(move, "_plan", rec("plan", p))
    monkeypatch.setattr(
        move,
        "_probe_target_cwd",
        rec("probe", {"exists": probe_exists, "git": False, "head": "", "dirty": 0}),
    )
    monkeypatch.setattr(move, "_git_head", lambda _c: "")
    monkeypatch.setattr(move, "_settle_target", rec("settle"))
    monkeypatch.setattr(move, "_print_plan", rec("print"))
    monkeypatch.setattr(move, "_copy_cwd", rec("copy_cwd"))
    monkeypatch.setattr(move, "_preflight_target", rec("preflight"))
    monkeypatch.setattr(move, "remote_kill", rec("kill", 0))
    monkeypatch.setattr(move, "_copy_transcript", rec("copy_tx"))
    monkeypatch.setattr(move, "_archive", rec("archive"))
    monkeypatch.setattr(move, "_spawn_on_target", rec("spawn"))
    monkeypatch.setattr(move, "_verify", rec("verify"))
    monkeypatch.setattr(move, "_unarchive", rec("unarchive"))
    monkeypatch.setattr(move, "_restore_source", rec("restore"))
    monkeypatch.setattr(move, "_mark_source", rec("mark"))
    monkeypatch.setattr(move, "_refresh_after", rec("refresh"))
    return calls


def _one(cfg, world, **kw):
    args = {
        "apply": True,
        "force": False,
        "yolo": False,
        "sleep": lambda _s: None,
        "out": io.StringIO(),
    }
    move._move_one(cfg, world, "a", "host-b", "/h", "/rh", **{**args, **kw})


def test_mvf_17_an_apply_waits_first_detaches_before_the_kill_and_refreshes_last(cfg, monkeypatch):
    calls = _stub_one(monkeypatch, attached=True)
    w = FakeWorld()
    monkeypatch.setattr(w.tmux, "detach_humans", lambda n: calls.append("detach") or 1)
    _one(cfg, w, force=True, wait_idle=30.0, mark=True, to_cwd="/dst/a")
    assert calls[0] == "wait" and calls.index("detach") < calls.index("kill")
    assert calls[-2:] == ["mark", "refresh"] and calls.index("verify") < calls.index("mark")


def test_mvf_18_a_failed_move_neither_marks_nor_refreshes(cfg, monkeypatch):
    calls = _stub_one(monkeypatch, fail="spawn")
    with pytest.raises(CctError, match=r"^spawn failed$"):
        _one(cfg, FakeWorld(), mark=True)
    assert "restore" in calls and "mark" not in calls and "refresh" not in calls
    calls = _stub_one(monkeypatch, fail="verify")
    with pytest.raises(CctError, match=r"^verify failed$"):
        _one(cfg, FakeWorld(), mark=True)
    assert "unarchive" in calls and "mark" not in calls and "refresh" not in calls


def test_mvf_19_a_dry_run_does_not_wait_and_warns_about_a_missing_target_cwd(cfg, monkeypatch):
    calls = _stub_one(monkeypatch, probe_exists=False)
    waits = []
    monkeypatch.setattr(move, "_wait_idle", lambda *a: waits.append(a[4 - 1]))
    out = io.StringIO()
    _one(cfg, FakeWorld(), apply=False, wait_idle=30.0, out=out)
    assert waits == [None]  # the cap was dropped: a plan never waits
    assert "settle" not in calls and "copy_cwd" not in calls  # the refusal is --apply's
    # the real printer is stubbed above, so the warning text is what _dry_missing_cwd adds
    assert "does not exist there; --apply would refuse" in out.getvalue()
    assert "dry-run" in out.getvalue()


def test_mvf_10b_a_pull_refused_because_the_target_is_the_primary_is_ok(cfg, monkeypatch):
    def fake_run(_cfg, _host, args, **_kw):
        if args[0] == "db":
            return SimpleNamespace(
                returncode=1, stderr="cct db pull: this host IS the primary; it has no replica"
            )
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(move.remote, "run", fake_run)
    monkeypatch.setattr(remotels, "_replica_host", lambda _c: False)
    monkeypatch.setattr(remotels, "remote_names", lambda _c: [])
    out = io.StringIO()
    move._refresh_after(cfg, "a", out)
    assert "db pull ok (this is the primary" in out.getvalue() and "rc 1" not in out.getvalue()
    assert move._ask_target(cfg, "a", ["db", "pull"]).startswith("ok")
