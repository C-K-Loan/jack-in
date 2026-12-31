"""MOVE: `cct move` plans, refusals and ordering, against a fake transport (no ssh, no rsync)."""

import io
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import legacy, privacy
from cct import move as M
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_USAGE, CctError

CP = subprocess.CompletedProcess
_REAL_RESUME = M.resume_source  # before any fixture replaces it


class T:
    """Fake tmux for the move plan."""

    def __init__(self, human=False, start=""):
        self.human, self.start = human, start

    def has_human_client(self, name):
        return self.human

    def display(self, name, fmt):
        return self.start

    def detach_humans(self, name):
        self.human = False  # the human's client is gone after --force detaches it
        return 1


class W:
    def __init__(self, live=False, human=False, start=""):
        self.live, self.tmux = live, T(human, start)

    def has_live(self, name):
        return self.live


@pytest.fixture
def env(iso, monkeypatch, tmp_path):
    """A mapped agent with a transcript, a recording transport, and happy-path defaults."""
    cfg = Config.from_env({**iso.env, "CCT_MOVE_BULK_HOSTS": "host-a,host-b,host-c"})
    cwd = tmp_path / "agent"
    cwd.mkdir()
    name = iso.name("mv")
    uuid, jf = iso.seed_transcript(str(cwd))
    iso.write_mapping(name, cwd=str(cwd), uuid=uuid, fleet="ff", model="haiku", account="b")
    log = SimpleNamespace(
        sh=[],
        rsync=[],
        rsync_kw=[],
        rsync_cl=[],
        remote=[],
        kills=[],
        arch=[],
        sleeps=[],
        progress=[],
        pre=[],
        resumed=[],
        refresh=[],
    )
    st = SimpleNamespace(
        sha=None, spawn=[0], send=0, peek=0, kill_rc=0, rkill_rc=0, arch_exc=[], host="other",
        probe="none",
        mv_rc=0, pre_rc=0, resume_rc=0,
    )  # fmt: skip

    def sh(cfg_, host, cmd, timeout=120):
        log.sh.append(cmd)
        if cmd.startswith("hostname"):
            return CP([], 0, st.host + "\n/home/r", "")
        if cmd.startswith("if [ ! -e"):  # the target-cwd probe
            return CP([], 0, st.probe, "")
        if cmd.startswith("[ ! -e"):  # the move-aside
            return CP([], st.mv_rc, "", "mv-err")
        if cmd.startswith("sha256sum"):
            return CP([], 0, (st.sha or M._sha256(jf)) + "  x", "")
        return CP([], st.mkdir if hasattr(st, "mkdir") else 0, "", "boom")

    def rsync(
        cfg_, host, src, dst, *, is_dir, progress=False, exclude=(), update=False,
        copy_links=False, extra=(), include=(),
    ):  # fmt: skip
        log.rsync.append((src, dst, is_dir))
        log.rsync_kw.append((exclude, update))
        log.rsync_cl.append((src, copy_links))
        log.progress.append(progress)
        return CP([], st.rsync_rc.pop(0) if getattr(st, "rsync_rc", None) else 0, "", "rs-err")

    def rrun(cfg_, host, args, **kw):  # noqa: PLR0911
        log.remote.append(args)
        if args == ["--version"]:
            return CP([], 0, "cct 1.2.3\n", "")
        if "--would-accept" in args:  # the preflight: asks, spawns nothing
            log.pre.append(args)
            return CP([], st.pre_rc, "", "target says no" if st.pre_rc else "")
        if args[0] == "kill":  # --dormant stops the just-created target session
            log.remote.append(args)
            return CP([], st.rkill_rc, "", "")
        if args[0] in ("db", "ls"):  # the post-move refresh hooks: never consume a spawn answer
            log.refresh.append(args)
            return CP([], 0, name + "\n" if args[0] == "ls" else "", "")
        if args[0] == "peek":
            return CP([], st.peek, "", "")
        if args[0] == "send":
            return CP([], st.send, "", "")
        rc = st.spawn.pop(0) if len(st.spawn) > 1 else st.spawn[0]
        return CP([], rc, "", "name is claimed by host-a" if rc == 9 else "spawn-err")

    def arch_run(cfg_, world, names, **kw):
        log.arch.append((names, kw.get("restore", False), kw.get("moved_to")))
        if st.arch_exc and not kw.get("restore"):
            raise st.arch_exc.pop(0)

    monkeypatch.setattr(M, "_sh", sh)
    monkeypatch.setattr(M, "_rsync", rsync)
    monkeypatch.setattr(M.remote, "run", rrun)
    monkeypatch.setattr(M.archive, "run", arch_run)
    monkeypatch.setattr("cct.remotels.refresh_names_cache", lambda c, pull=True: "stub")
    monkeypatch.setattr(M, "_git_dirty", lambda cwd: [])
    monkeypatch.setattr(M, "_local_preflight", lambda *a: [])
    monkeypatch.setattr(M, "_self_name", lambda c, w: "")
    monkeypatch.setattr("cct.messaging.resolved_sender", lambda cfg, w, o: "")  # no session
    monkeypatch.setattr(M.monitor, "classify", lambda *a: "idle")
    monkeypatch.setattr(M, "remote_kill", lambda c, w, n: (log.kills.append(n), st.kill_rc)[1])
    monkeypatch.setattr(M, "resume_source", lambda c, n: (log.resumed.append(n), st.resume_rc)[1])
    out = io.StringIO()
    sleep = log.sleeps.append
    return SimpleNamespace(
        cfg=cfg,
        name=name,
        cwd=str(cwd),
        jf=jf,
        uuid=uuid,
        log=log,
        st=st,
        out=out,
        sleep=sleep,
        run=lambda world, *names, host="host-a", **kw: M.run(
            cfg, world, list(names) or [name], host, sleep=sleep, out=out, **kw
        ),
    )


def test_move_01_dry_run_default_acts_on_nothing(env):
    assert env.run(W(live=True)) == 0
    text = env.out.getvalue()
    assert "dry-run" in text and "fleet=ff model=haiku account=b" in text
    assert env.log.kills == [] and env.log.rsync == [] and env.log.arch == []
    assert [c for c in env.log.remote if c != ["--version"]] == []


def test_move_02_apply_order_and_flags(env):
    assert env.run(W(live=True, start="claude --dangerously-skip-permissions"), apply=True) == 0
    assert env.log.kills == [env.name]
    # a live agent: cwd BEFORE the kill, the cwd delta after it, then the transcript
    # ... then the transcript to where it was AND into the account's config home (account b)
    assert [r[0] for r in env.log.rsync] == [env.cwd, env.cwd, env.jf, env.jf]
    assert env.log.rsync[0][2] is True and env.log.rsync[2][2] is False
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert spawn == [
        env.name, "--id", env.uuid, "--cwd", env.cwd, "--engine", "claude",
        "--fleet", "ff", "-m", "haiku", "-a", "b", "--yolo", "--detach",
    ]  # fmt: skip
    # archive happens LAST, once, with the target recorded
    assert env.log.arch == [([env.name], False, "host-a")]
    assert [c[0] for c in env.log.remote if c[0] in ("peek", "send")] == ["peek", "send"]
    assert all(c[-1] == "--full" for c in env.log.remote if c[0] == "peek")  # the screen


def test_move_03_refusals_unless_force(env, monkeypatch, capsys):
    assert env.run(W(live=True, human=True), apply=True) == EXIT_BLOCKED
    assert "attached human" in capsys.readouterr().err
    assert env.log.kills == [] and env.log.rsync == []
    monkeypatch.setattr(M.monitor, "classify", lambda *a: "cooking")
    assert env.run(W(live=True), apply=True) == EXIT_BLOCKED
    assert "mid-turn or busy (state: cooking)" in capsys.readouterr().err
    assert env.log.kills == []
    assert env.run(W(live=True, human=True), apply=True, force=True) == 0
    assert "WARNING:   mid-turn or busy" in env.out.getvalue()
    assert "attached human" in env.out.getvalue()


def test_move_04_not_running_agent_is_not_killed_and_yolo_flag(env):
    assert env.run(W(live=False), apply=True, yolo=True) == 0
    assert env.log.kills == []
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert "--yolo" in spawn


def test_move_05_unusable_inputs(env, tmp_path):
    with pytest.raises(CctError, match="bad host"):
        env.run(W(), host="-oProxyCommand=x")
    with pytest.raises(CctError, match="use <name>"):
        M.run(env.cfg, W(), [], "host-a")
    env.st.host = M.socket.gethostname()
    with pytest.raises(CctError, match="THIS machine"):
        env.run(W())
    env.st.host = "other"
    assert env.run(W(), "no-such-agent") == EXIT_USAGE  # usage rc, others unaffected


def test_move_06_cwd_and_engine_guards(env, iso):
    home = env.cfg.home
    for bad in (
        home,
        "/",
        home + "/.ssh",
        home + "/.claude-b",
        home + "/.claude-work/x",
        env.cwd + "-gone",
    ):
        iso.write_mapping(env.name, cwd=bad, uuid=env.uuid)
        assert env.run(W()) == EXIT_USAGE
    for engine in ("agy", "opencode"):  # no resume proven: still refused (codex moves, see 32+)
        iso.write_mapping(env.name, cwd=env.cwd, uuid=env.uuid, engine=engine)
        assert env.run(W()) == EXIT_USAGE
    iso.write_mapping(env.name, cwd=env.cwd, uuid="no-transcript-uuid")
    assert env.run(W()) == EXIT_FAILED  # failed(): nothing to resume
    iso.write_mapping(env.name, cwd=env.cwd, uuid="")
    assert env.run(W()) == EXIT_FAILED


def test_move_07_target_probe_failures(env, monkeypatch):
    real_sh = M._sh
    monkeypatch.setattr(M, "_sh", lambda *a, **k: CP([], 255, "", ""))
    with pytest.raises(CctError) as e:
        env.run(W())
    assert e.value.exit_code == EXIT_FAILED
    monkeypatch.setattr(M, "_sh", real_sh)
    monkeypatch.setattr(M.remote, "run", lambda *a, **k: CP([], 0, "cct: Rel. 8.2.1\n", ""))
    with pytest.raises(CctError, match="no cct on"):
        env.run(W())


def test_move_08_dirty_git_warns(env, monkeypatch):
    monkeypatch.setattr(M, "_git_dirty", lambda cwd: [" M a", "?? b"])
    assert env.run(W()) == 0
    assert "2 dirty file(s)" in env.out.getvalue() and "DRIFT" in env.out.getvalue()


def test_move_09_copy_failures_stop_before_spawn(env):
    env.st.mkdir = 1
    assert env.run(W(), apply=True) == EXIT_FAILED
    del env.st.mkdir
    for seq in ([1], [0, 1], [0, 0, 1]):
        env.st.rsync_rc = list(seq)
        sub = M.os.path.join(M.os.path.dirname(env.jf), env.uuid)
        M.os.makedirs(sub, exist_ok=True)
        assert env.run(W(), apply=True) == EXIT_FAILED
    assert not [c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c]
    env.st.rsync_rc = []
    env.st.sha = "0" * 64
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert not [c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c]
    assert env.log.arch == []


def test_move_10_sidecar_dir_copied(env):
    sub = M.os.path.join(M.os.path.dirname(env.jf), env.uuid)
    M.os.makedirs(sub)
    assert env.run(W(), apply=True) == 0
    assert any(r[2] and r[0] == sub for r in env.log.rsync)
    # the sidecar goes with copy_links: a subagent link into another session's dir arrives as a file
    assert (sub, True) in env.log.rsync_cl and (env.jf, False) in env.log.rsync_cl


def test_move_11_spawn_failure_puts_the_source_back(env):
    env.st.spawn = [1]
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    # the claim was handed over before the spawn and is handed back; the agent is resumed
    assert env.log.arch == [([env.name], False, "host-a"), ([env.name], True, None)]
    assert env.log.resumed == [env.name]


def test_move_12_the_claim_is_released_before_the_spawn_and_a_lag_is_retried(env, monkeypatch):
    """Bench M25b: B -> A was refused 5x 15 s apart "still claimed" while B's copy held the name."""
    env.st.spawn = [9, 9, 0]
    spawns = lambda: [  # noqa: E731
        c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c
    ]
    seen = []
    fake = M.archive.run

    def run(*a, **k):
        seen.append(len(spawns()))  # target spawn attempts made when the source was archived
        return fake(*a, **k)

    monkeypatch.setattr(M.archive, "run", run)
    assert env.run(W(), apply=True) == 0
    assert seen == [0]  # archived once, BEFORE the first spawn attempt, never again
    assert len(spawns()) == 3 and 15.0 in env.log.sleeps  # the replica lag is still retried
    assert env.log.arch == [([env.name], False, "host-a")]
    assert "claimed by this host" not in env.out.getvalue()


def test_move_13_claim_conflict_exhausted_restores_source(env):
    env.st.spawn = [9]
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert env.log.arch[-1] == ([env.name], True, None)


def test_move_14_claim_then_other_failure_restores_source(env):
    env.st.spawn = [9, 1]
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert env.log.arch[-1][1] is True


def test_move_15_verify_failures_leave_source_unarchived(env):
    handed = [([env.name], False, "host-a"), ([env.name], True, None)]  # released, then given back
    env.st.peek = 1
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert env.log.arch == handed and "did NOT verify" in env.out.getvalue()
    env.log.arch.clear()
    env.st.peek, env.st.send = 0, 5
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert env.log.arch == handed and env.log.resumed == []  # never resumed: a copy may be live
    # the target may be LIVE: never an unqualified "resume here" (a fork of the conversation)
    text = env.out.getvalue()
    assert "a copy MAY BE LIVE there" in text and "Do NOT resume it here" in text
    assert f"cct kill host-a:{env.name}" in text and "(resume here with" not in text


def test_move_16_archive_retries_a_stale_pty_held_then_gives_up(env):
    blocked = CctError("pty-held", EXIT_BLOCKED)
    env.st.arch_exc = [blocked, blocked]
    assert env.run(W(), apply=True) == 0
    assert env.log.sleeps.count(2.0) >= 2
    env.st.arch_exc = [blocked] * 6
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    env.st.arch_exc = [CctError("other", EXIT_FAILED)]
    assert env.run(W(), apply=True) == EXIT_FAILED


def test_move_17_kill_failure_stops(env):
    env.st.kill_rc = 1
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert [r[0] for r in env.log.rsync] == [env.cwd]  # only the pre-kill pass; no transcript
    assert not [c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c]


def test_move_18_many_continues_past_a_failure(env, iso):
    assert env.run(W(), "ghost-agent", env.name) == EXIT_USAGE
    assert env.name in env.out.getvalue()


def test_move_19_remote_path_rerooted_under_home():
    assert (
        M._remote_path("/home/a/.claude/p/x.jsonl", "/home/a", "/home/r")
        == "/home/r/.claude/p/x.jsonl"
    )
    assert M._remote_path("/srv/x", "/home/a", "/home/r") == "/srv/x"


def test_move_20_excludes_never_ship_secrets(old_names):
    assert "old-secrets/" in M._never_copied() and ".credentials.json" in M._never_copied()
    # codex's login is a rotating refresh token too
    assert (
        "auth.json" in M.EXCLUDES and "auth.json.*" in M.EXCLUDES and ".codex/auth*" in M.EXCLUDES
    )


def test_move_21_real_wrappers_build_the_right_argv(env, old_names, monkeypatch):
    seen = []
    monkeypatch.setattr(
        M.subprocess, "run", lambda argv, **kw: (seen.append(argv), CP(argv, 0, "", ""))[1]
    )
    monkeypatch.undo()  # drop the fixture's fakes (the real wrappers are under test)
    real = M
    monkeypatch.setattr(
        real.subprocess, "run", lambda argv, **kw: (seen.append(argv), CP(argv, 0, "", ""))[1]
    )
    real._sh(env.cfg, "host-a", "echo hi")
    assert seen[0][-2:] == ["host-a", "echo hi"]
    real._rsync(env.cfg, "host-a", "/a/b", "/a/b", is_dir=True)
    r = seen[1]
    assert r[0] == "rsync" and "--delete" not in " ".join(r) and r[-2:] == ["/a/b/", "host-a:/a/b/"]
    assert "--exclude=old-secrets/" in r and "--exclude=.credentials.json" in r
    real._rsync(env.cfg, "host-a", "/a/b", "/a/b", is_dir=True, progress=True)
    assert "--info=progress2" in seen[-1] and "--info=progress2" not in r
    real._rsync(env.cfg, "host-a", "/a/f.jsonl", "/a/f.jsonl", is_dir=False)
    assert seen[3][-2:] == ["/a/f.jsonl", "host-a:/a/f.jsonl"]
    assert "--copy-unsafe-links" not in r and "--copy-unsafe-links" not in seen[3]
    real._rsync(env.cfg, "host-a", "/a/s", "/a/s", is_dir=True, copy_links=True)
    assert "--copy-unsafe-links" in seen[4] and "--delete" not in " ".join(seen[4])


def test_move_21b_a_link_out_of_the_tree_arrives_as_a_real_file(tmp_path):
    """rsync itself (no ssh): the dangling-link case from host-a, 12-06 (5574658c -> c351cd43)."""
    other = tmp_path / "c351" / "subagents"
    other.mkdir(parents=True)
    (other / "agent-x.jsonl").write_text("payload\n")
    sub = tmp_path / "5574" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-x.jsonl").symlink_to(other / "agent-x.jsonl")  # absolute, leaves the tree
    for flags, real in (([], False), (["--copy-unsafe-links"], True)):
        dst = tmp_path / f"out{int(real)}"
        subprocess.run(["rsync", "-a", *flags, f"{tmp_path / '5574'}/", f"{dst}/"], check=True)
        f = dst / "subagents" / "agent-x.jsonl"
        assert f.is_symlink() is (not real) and f.read_text() == "payload\n"


def test_move_22_git_dirty_real(tmp_path):
    assert M._git_dirty(str(tmp_path)) == []  # not a repo
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    assert M._git_dirty(str(tmp_path)) == []
    (tmp_path / "f").write_text("x")
    assert M._git_dirty(str(tmp_path)) == ["?? f"]


def test_move_23_sha256_and_mcp_effort_flags(env, iso):
    assert len(M._sha256(env.jf)) == 64
    iso.write_mapping(env.name, cwd=env.cwd, uuid=env.uuid, effort="high", mcp=True)
    assert env.run(W(), apply=True) == 0
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert "--mcp" in spawn and spawn[spawn.index("--effort") + 1] == "high"
    assert "--yolo" not in spawn


def test_move_24_remote_kill_uses_lifecycle(env, monkeypatch):
    from cct import lifecycle

    monkeypatch.undo()  # the fixture fakes remote_kill; the real wrapper is under test
    seen = []
    monkeypatch.setattr(lifecycle, "kill", lambda cfg, world, name, **kw: seen.append(kw) or 7)
    assert M.remote_kill(env.cfg, W(), env.name) == 7
    assert seen == [{"plain": True}]  # the move's own stop is not an "UNVERIFIABLE self" alarm


def test_move_27_refuses_to_move_the_callers_own_session(env, monkeypatch, capsys):
    """A self-kill is detached and reported as done; the move would die with its own pane."""
    monkeypatch.setattr(M, "_self_name", lambda c, w: env.name)
    assert env.run(W(live=True), apply=True, force=True) == EXIT_BLOCKED  # --force does not help
    assert "is the session this command runs in" in capsys.readouterr().err
    assert env.log.kills == [] and env.log.rsync == [] and env.log.arch == []
    # not running = it cannot be the caller: the name alone refuses nothing
    assert env.run(W(live=False), apply=True) == 0
    assert env.log.kills == []


def test_move_28_linked_worktree_refused_unless_force(env, tmp_path, capsys):
    """A worktree's `.git` FILE points outside the cwd: the copy would have no git."""
    outside = tmp_path / "main" / ".git" / "worktrees" / "wt"
    outside.mkdir(parents=True)
    dotgit = tmp_path / "agent" / ".git"
    dotgit.write_text(f"gitdir: {outside}\n")
    assert env.run(W(live=False), apply=True) == EXIT_BLOCKED
    err = capsys.readouterr().err
    assert "linked git worktree" in err and str(outside) in err
    assert "pass --force to move it anyway" in err and "wait, or" not in err
    assert env.log.rsync == [] and env.log.kills == []
    assert env.run(W(live=True, human=True), apply=True) == EXIT_BLOCKED
    assert "wait, or pass --force" in capsys.readouterr().err  # a waitable problem is also there
    assert env.run(W(live=False), apply=True, force=True) == 0
    assert "WARNING:   in a linked git worktree" in env.out.getvalue()


def test_move_29_linked_worktree_detection(tmp_path):
    assert M._linked_worktree(str(tmp_path)) == ""  # no repo
    (tmp_path / "clone" / ".git").mkdir(parents=True)
    assert M._linked_worktree(str(tmp_path / "clone")) == ""  # a plain clone travels whole
    odd = tmp_path / "odd"
    odd.mkdir()
    (odd / ".git").write_text("not a pointer\n")
    assert M._linked_worktree(str(odd)) == ""
    inside = tmp_path / "inside"
    (inside / "gd").mkdir(parents=True)
    (inside / ".git").write_text("gitdir: gd\n")  # separate git dir INSIDE the cwd: copied
    assert M._linked_worktree(str(inside)) == ""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../clone/.git/modules/sub\n")  # relative, outside
    assert M._linked_worktree(str(sub)) == str(tmp_path / "clone" / ".git" / "modules" / "sub")


def test_move_30_self_name_uses_lifecycle(env, monkeypatch):
    from cct import lifecycle

    monkeypatch.undo()  # the fixture fakes _self_name; the real wrapper is under test
    monkeypatch.setattr(lifecycle, "self_session_id", lambda cfg, world: ("me", "resolved"))
    assert M._self_name(env.cfg, W()) == "me"


def test_move_31_a_live_agent_is_copied_before_it_is_killed(env, monkeypatch):
    """A bad target must refuse while the agent still runs: the kill came first before."""
    seq = []
    monkeypatch.setattr(M, "remote_kill", lambda c, w, n: seq.append("KILL") or 0)
    real = M._rsync

    def rsync(cfg_, host, src, dst, *, is_dir, progress=False, **kw):
        seq.append("cwd" if is_dir else "transcript")
        return real(cfg_, host, src, dst, is_dir=is_dir)

    monkeypatch.setattr(M, "_rsync", rsync)
    assert env.run(W(live=True), apply=True) == 0
    assert seq == ["cwd", "KILL", "cwd", "transcript", "transcript"]  # +the account home
    # the first pass fails (unwritable path, no rsync, full disk): refused, NOT killed
    for bad in ({"mkdir": 1}, {"rsync_rc": [1]}):
        seq.clear()
        vars(env.st).update(bad)
        assert env.run(W(live=True), apply=True) == EXIT_FAILED
        assert "KILL" not in seq and "STOPPED" not in env.out.getvalue()
        env.st.rsync_rc = []
        vars(env.st).pop("mkdir", None)
    # a failure AFTER the kill says the agent is down and how to bring it back
    seq.clear()
    env.st.rsync_rc = [0, 1]
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert seq == ["cwd", "KILL", "cwd"]
    assert "was STOPPED for the move and the copy then failed" in env.out.getvalue()
    # ... and the source is brought back, same RESTORED output as a refused spawn
    assert "RESTORED here" in env.out.getvalue() and env.log.resumed == [env.name]
    # an agent that was not running was never stopped: no such line
    env.out.seek(0)
    env.out.truncate(0)
    env.st.rsync_rc = [1]
    assert env.run(W(live=False), apply=True) == EXIT_FAILED
    assert "STOPPED" not in env.out.getvalue()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["a"],
        ["a", "b", "c"],
        ["--many", "a,b"],
        ["--many", ",", "h"],
        ["--many", "a,b", "h", "x"],
    ],
)
def test_move_25_cli_usage(iso, argv):
    r = iso.run("move", *argv)
    assert r.returncode == EXIT_USAGE and "usage: cct move" in r.stderr


def test_move_26_cli_dispatch_passes_flags(iso, monkeypatch):
    from cct import cli

    got = {}
    monkeypatch.setattr(M, "run", lambda cfg, w, t, h, **kw: got.update(t=t, h=h, **kw) or 0)
    cfg = Config.from_env(iso.env)
    assert cli.cmd_move(cfg, ["--many", "a,b", "host-a", "--apply", "--force", "--yolo"]) == 0
    assert got == {
        "t": ["a", "b"], "h": "host-a", "apply": True, "force": True, "yolo": True,
        "exclude": (), "merge": False, "no_copy": False, "to_cwd": "",
        "cwd_map": {}, "wait_idle": None, "mark": False, "big": False,
        "force_preflight": False, "dormant": False,
        "set_fleet": "",
    }  # fmt: skip
    assert cli.cmd_move(cfg, ["solo", "host-a"]) == 0
    assert got["t"] == ["solo"] and got["apply"] is False


def test_move_27_dummy_engine_moves_and_forwards_its_binary(env, iso, monkeypatch):
    """M16: a dummy-engine agent is movable, and the target is told where the dummy binary is."""
    iso.write_mapping(env.name, cwd=env.cwd, uuid=env.uuid, engine="dummy", fleet="ff")
    seen = []
    real = M.remote.run

    def spy(cfg, host, args, **kw):
        seen.append((args[0], kw.get("env")))
        return real(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", spy)
    cmd = {**env.cfg.env, "CCT_ENGINE_CMD_DUMMY": "/opt/dummy"}
    import dataclasses

    cfg = dataclasses.replace(env.cfg, env=cmd)
    assert M.run(cfg, W(), [env.name], "host-a", apply=True, sleep=env.sleep, out=env.out) == 0
    spawn = next(s for s in seen if s[0] == env.name)
    assert spawn[1] == {"CCT_ENGINE_CMD_DUMMY": "/opt/dummy"}
    assert next(s for s in seen if s[0] == "peek")[1] is None  # only the spawn carries it
    # a dummy with no binary configured on this side forwards nothing
    bare = dataclasses.replace(
        env.cfg, env={k: v for k, v in env.cfg.env.items() if k != "CCT_ENGINE_CMD_DUMMY"}
    )
    seen.clear()
    assert M.run(bare, W(), [env.name], "host-a", apply=True, sleep=env.sleep, out=env.out) == 0
    assert next(s for s in seen if s[0] == env.name)[1] is None
    # and a claude agent never forwards it, even where the binary is configured
    iso.write_mapping(env.name, cwd=env.cwd, uuid=env.uuid, engine="claude")
    seen.clear()
    assert M.run(cfg, W(), [env.name], "host-a", apply=True, sleep=env.sleep, out=env.out) == 0
    assert next(s for s in seen if s[0] == env.name)[1] is None


def test_move_28_transcript_goes_where_the_target_resume_looks(env, iso):
    """doc-bench-manager, host-d -> host-a: created in ~/Agent (project key -home-...-Agent) but the
    mapping cwd is deeper, and the agent runs account b (config home ~/.claude-b)."""
    from cct.transcripts import encode

    parent = M.os.path.dirname(env.cwd)
    uuid, jf = iso.seed_transcript(parent)  # the transcript lives under the PARENT's key
    iso.write_mapping(env.name, cwd=env.cwd, uuid=uuid, account="b")
    env.st.sha = M._sha256(jf)  # the fake target hashes what it was sent
    assert env.run(W(), apply=True) == 0
    fname = M.os.path.basename(jf)
    acct_projects = env.cfg.claude_dir + "-b/projects"

    def remote(path):
        return M._remote_path(path, env.cfg.home, "/home/r")

    want = {
        remote(jf),  # where it was, re-rooted
        remote(M.os.path.join(acct_projects, encode(parent), fname)),  # the ORIGINAL key
        remote(M.os.path.join(acct_projects, encode(env.cwd), fname)),  # the TARGET cwd's key
    }
    got = {r[1] for r in env.log.rsync if r[0] == jf}
    assert got == want and len(want) == 3
    # the target dirs were created before the copy, and every copy was sha-checked
    mk = next(c for c in env.log.sh if c.startswith("mkdir"))
    assert all(M.os.path.dirname(d) in mk for d in want)
    assert sum(c.startswith("sha256sum") for c in env.log.sh) == 3
    # the default account re-roots to the default config home instead
    iso.write_mapping(env.name, cwd=env.cwd, uuid=uuid, account="")
    env.log.rsync.clear()
    assert env.run(W(), apply=True) == 0
    dflt = M._remote_path(
        M.os.path.join(env.cfg.claude_dir, "projects", encode(env.cwd), fname),
        env.cfg.home,
        "/home/r",
    )
    assert dflt in {r[1] for r in env.log.rsync if r[0] == jf}


# ── target checkout probe, target home, tags, size, progress ────────────────
def _git_probe(env, head="abc", dirty=0):
    env.st.probe = f"git\n{head}\n{dirty}\n"


def test_move_40_a_different_or_dirty_target_checkout_is_refused(env, monkeypatch, capsys):
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aaaa1111")
    _git_probe(env, head="bbbb2222")
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    err = capsys.readouterr().err
    assert "different checkout" in err and "bbbb2222" in err and "--force" in err
    assert env.log.rsync == [] and not any(c.startswith("[ ! -e") for c in env.log.sh)
    _git_probe(env, head="aaaa1111", dirty=3)
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    assert "3 uncommitted" in capsys.readouterr().err
    _git_probe(env, head="-")  # a repo with no commits is not the same checkout either
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    assert "HEAD none" in capsys.readouterr().err
    _git_probe(env, head="aaaa1111")  # same HEAD, clean: a half-finished earlier move, merge
    assert env.run(W(), apply=True) == 0
    env.log.rsync.clear()
    env.st.probe = "plain"  # a plain folder, or a subfolder of some repo: files would be replaced
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    assert "not a checkout of this repo" in capsys.readouterr().err and env.log.rsync == []
    env.st.probe = "empty"  # an empty folder holds nothing to lose
    assert env.run(W(), apply=True) == 0


def test_move_41_force_moves_the_target_aside_and_says_so(env, monkeypatch):
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aaaa1111")
    _git_probe(env, head="bbbb2222")
    assert env.run(W(), force=True) == 0  # dry-run: the plan says it, nothing moves
    text = env.out.getvalue()
    assert ".cct-moved-" in text and "never deleted" in text
    assert not any(c.startswith("[ ! -e") for c in env.log.sh)
    assert env.run(W(), apply=True, force=True) == 0
    (mv,) = [c for c in env.log.sh if c.startswith("[ ! -e")]
    assert f"mv {env.cwd} {env.cwd}.cct-moved-" in mv and "&&" in mv  # never overwrite
    first_rsync = env.log.sh.index(next(c for c in env.log.sh if c.startswith("mkdir")))
    assert env.log.sh.index(mv) < first_rsync
    env.st.mv_rc = 1
    assert env.run(W(), apply=True, force=True) == EXIT_FAILED
    env.st.mv_rc, env.st.probe = 0, "plain"  # a plain folder is moved aside the same way
    env.log.sh.clear()
    assert env.run(W(), apply=True, force=True) == 0
    assert any(c.startswith("[ ! -e") for c in env.log.sh)


def test_move_42_probe_parsing_and_failure(env, tmp_path, monkeypatch):
    for out, want in (
        ("git\nabc\n0\n", (True, "abc", 0)),
        ("git\n-\n2\n", (True, "", 2)),
        ("git\nabc\nx\n", (True, "abc", 0)),
        ("plain\n", (False, "", 0)),
        ("empty\n", (False, "", 0)),
        ("", (False, "", 0)),
    ):
        env.st.probe = out
        got = M._probe_target_cwd(env.cfg, "h", "/x")
        assert (got["git"], got["head"], got["dirty"]) == want, out
    assert M._probe_target_cwd(env.cfg, "h", "/x")["exists"] is False
    env.st.probe = "plain"
    assert M._probe_target_cwd(env.cfg, "h", "/x")["exists"] is True
    env.st.probe = "empty"
    assert M._probe_target_cwd(env.cfg, "h", "/x")["exists"] is False
    # the probe script itself, run for real: none / empty / plain / subfolder of a repo / the repo
    import os
    import shutil

    monkeypatch.undo()
    real = lambda d: subprocess.run(  # noqa: E731
        ["sh", "-c", M._probe_script(d)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert real(str(tmp_path / "nope")) == ["none"]
    os.mkdir(tmp_path / "e")
    assert real(str(tmp_path / "e")) == ["empty"]
    (tmp_path / "e" / "f").write_text("x")
    assert real(str(tmp_path / "e")) == ["plain"]
    shutil.rmtree(tmp_path / "e")
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "sub").mkdir()
    (repo / "sub" / "f").write_text("x")
    assert real(str(repo / "sub")) == ["plain"]  # inside a repo, not its top level
    assert real(str(repo))[0] == "git" and real(str(repo))[1:] == ["-", "1"]


def test_move_43_probe_failure_refuses(env, monkeypatch):
    monkeypatch.setattr(M, "_sh", lambda *a, **k: CP([], 255, "", ""))
    with pytest.raises(CctError, match="cannot probe"):
        M._probe_target_cwd(env.cfg, "h", "/x")


def test_move_44_cwd_under_home_lands_under_the_target_home(env, iso, monkeypatch):
    """Source /home/user/proj must land at the TARGET home too, and spawn there with that cwd."""
    from pathlib import Path

    from cct.transcripts import encode

    cwd = Path(env.cfg.home, "proj")
    cwd.mkdir(parents=True, exist_ok=True)
    uuid, jf = iso.seed_transcript(str(cwd))
    iso.write_mapping(env.name, cwd=str(cwd), uuid=uuid, account="")
    env.st.sha = M._sha256(jf)
    assert env.run(W(), apply=True) == 0
    want = "/home/r/proj"
    assert (str(cwd), want, True) in env.log.rsync
    assert want in next(c for c in env.log.sh if c.startswith("mkdir"))
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert spawn[spawn.index("--cwd") + 1] == want
    assert any(encode(want) in r[1] for r in env.log.rsync if r[0] == jf)
    assert "-> other" not in env.out.getvalue() and f"host-a:{want}/" in env.out.getvalue()


def test_move_45_tags_are_carried(env, iso):
    iso.write_mapping(env.name, cwd=env.cwd, uuid=env.uuid, tags=["a", "b"])
    assert env.run(W(), apply=True) == 0
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert spawn[-5:] == ["--tag", "a", "--tag", "b", "--detach"]


def test_move_46_plan_shows_the_size_and_warns_when_huge(env, monkeypatch):
    monkeypatch.setattr(M, "_cwd_bytes", lambda cwd: 6 * 1024**3)
    monkeypatch.setattr(M, "_free_bytes", lambda c, h, p: 100 * 1024**3)
    assert env.run(W(), big=True) == 0  # without --big this is refused (test_move_32)
    text = env.out.getvalue()
    assert "size: 6.0 GB" in text and "WARNING" in text and "5.0 GB" in text
    env.out.truncate(0)
    monkeypatch.setattr(M, "_cwd_bytes", lambda cwd: 2048)
    env.run(W())
    assert "size: 2.0 KB" in env.out.getvalue() and "over" not in env.out.getvalue()
    env.out.truncate(0)
    monkeypatch.setattr(M, "_cwd_bytes", lambda cwd: None)
    env.run(W())
    assert "size: unknown" in env.out.getvalue()
    assert [M._human(n) for n in (5, 3 * 1024**2, 2 * 1024**4)] == ["5 B", "3.0 MB", "2.0 TB"]


def test_move_47_real_size_and_head_helpers(env, tmp_path):
    (tmp_path / "f").write_bytes(b"x" * 5000)
    assert M._cwd_bytes(str(tmp_path)) >= 4096
    assert M._cwd_bytes(str(tmp_path / "missing")) is None
    assert M._git_head(str(tmp_path)) == ""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert M._git_head(str(tmp_path)) == ""  # no commit yet


def test_move_48_progress_only_on_a_terminal(env):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    M.run(env.cfg, W(), [env.name], "host-a", apply=True, sleep=env.sleep, out=Tty())
    assert env.log.progress[0] is True
    env.log.progress.clear()
    assert env.run(W(), apply=True) == 0
    assert set(env.log.progress) == {False}


# ── F1 --exclude, F2 --merge, F3 --no-copy / --to-cwd (move-to-host-b plan) ─────────────────────
def test_move_50_exclude_reaches_every_cwd_rsync_but_not_the_transcript(env):
    assert env.run(W(), apply=True, exclude=("interviews", "node_modules")) == 0
    assert env.log.rsync_kw[0] == (
        (*M.COPY_EXCLUDES, "interviews", "node_modules"),
        False,
    )  # cwd copy
    assert all(kw == ((), False) for kw in env.log.rsync_kw[1:])  # transcript copies
    text = env.out.getvalue()
    assert "skips" in text and "interviews, node_modules" in text


def test_move_51_real_rsync_argv_carries_exclude_and_update(env, old_names, monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return CP(argv, 0, "a.txt\nd/\nb.txt\n", "")

    monkeypatch.undo()  # the real wrappers, not the env fakes
    monkeypatch.setattr(M.subprocess, "run", fake_run)
    monkeypatch.setattr(M.remote, "ssh_prefix", lambda cfg, host: ["ssh", "-o", "X=1"])
    M._rsync(env.cfg, "host-a", "/s", "/d", is_dir=True, exclude=("big",), update=True)
    argv = seen[-1]
    assert "-u" in argv and "--exclude=big" in argv and "--exclude=old-secrets/" in argv
    M._rsync(env.cfg, "host-a", "/s", "/d", is_dir=True)
    assert "-u" not in seen[-1]
    names = M._rsync_names(env.cfg, "host-a", "/s", "/d", ("big",), update=True)
    assert names == ["a.txt", "b.txt"]  # directories are not files to overwrite
    assert "-rn" in seen[-1] and "--existing" in seen[-1] and "-u" in seen[-1]
    assert "-u" not in (
        M._rsync_names(env.cfg, "host-a", "/s", "/d", (), update=False) and seen[-1]
    )
    monkeypatch.setattr(M.subprocess, "run", lambda argv, **kw: CP(argv, 23, "", "err"))
    with pytest.raises(CctError, match="could not compare"):
        M._rsync_names(env.cfg, "host-a", "/s", "/d", (), update=True)


def _merge_names(monkeypatch, differ, over):
    monkeypatch.setattr(
        M, "_rsync_names",
        lambda cfg, host, src, dst, ex, *, update: list(over if update else differ),
    )  # fmt: skip


def test_move_52_merge_into_an_existing_tree_updates_never_overwrites_newer(env, monkeypatch):
    _merge_names(monkeypatch, ["a", "b", "c"], ["a"])
    env.st.probe = "plain"  # refused today: a folder that already holds files
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    env.log.rsync.clear()
    env.log.rsync_kw.clear()
    assert env.run(W(), apply=True, merge=True) == 0
    assert env.log.rsync_kw[0] == (M.COPY_EXCLUDES, True)  # -u on the cwd copy
    assert not any(c.startswith("[ ! -e") for c in env.log.sh)  # nothing moved aside
    text = env.out.getvalue()
    assert (
        "1 file(s) there WOULD be overwritten" in text and "2 newer file(s) there are kept" in text
    )
    assert "overwrite a" in text and "never overwrites a newer file" in text


def test_move_53_merge_lists_at_most_a_few_and_handles_a_different_head(env, monkeypatch):
    over = [f"f{i}" for i in range(M.MERGE_LIST + 5)]
    _merge_names(monkeypatch, over, over)
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aaaa1111")
    _git_probe(env, head="bbbb2222")  # a different checkout: merge accepts it
    assert env.run(W(), merge=True) == 0
    text = env.out.getvalue()
    assert f"{M.MERGE_LIST + 5} file(s)" in text and "... and 5 more" in text
    assert f"overwrite f{M.MERGE_LIST - 1}" in text and f"overwrite f{M.MERGE_LIST}" not in text


def test_move_54_merge_refuses_a_dirty_git_target_and_a_missing_one_is_just_a_copy(
    env, monkeypatch, capsys
):
    _merge_names(monkeypatch, [], [])
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aaaa1111")
    _git_probe(env, head="aaaa1111", dirty=4)
    assert env.run(W(), apply=True, merge=True) == EXIT_BLOCKED
    assert "4 uncommitted" in capsys.readouterr().err and env.log.rsync == []
    env.st.probe = "none"  # nothing there: no comparison to make
    monkeypatch.setattr(M, "_merge_preview", lambda *a: pytest.fail("compared nothing"))
    assert env.run(W(), merge=True) == 0


def test_move_55_no_copy_adopts_the_target_cwd_and_moves_only_the_transcript(env):
    env.st.probe = "plain"
    assert env.run(W(live=True), apply=True, no_copy=True) == 0
    assert [r[0] for r in env.log.rsync] == [env.jf, env.jf]  # no cwd rsync at all
    assert env.log.kills == [env.name]
    assert "adopts:" in env.out.getvalue() and "nothing of" in env.out.getvalue()
    # the transcript copy stays sha256-checked
    env.st.sha = "0" * 64
    assert env.run(W(), apply=True, no_copy=True) == EXIT_FAILED


def test_move_56_to_cwd_names_the_target_cwd_and_the_transcript_key_follows(env, tmp_path):
    env.st.probe = "git\nabc\n9\n"  # a dirty checkout is fine: nothing is written into it
    assert env.run(W(), apply=True, to_cwd="/srv/live/demoproj") == 0
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert spawn[spawn.index("--cwd") + 1] == "/srv/live/demoproj"
    dsts = [r[1] for r in env.log.rsync if not r[2]]
    assert any(d.endswith("-srv-live-demoproj/" + os.path.basename(env.jf)) for d in dsts)
    env.st.probe = "none"  # nothing to adopt
    assert env.run(W(), apply=True, to_cwd="/srv/nope") == EXIT_BLOCKED
    env.st.probe = "empty"  # an EMPTY existing folder is a valid target (M32 finding c)
    assert env.run(W(), apply=True, to_cwd="/srv/empty") == 0
    assert M._probe_target_cwd(env.cfg, "h", "/x")["dir"] is True


def test_move_57_adopting_a_worktree_is_not_refused_for_its_git_pointer(env, tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_linked_worktree", lambda cwd: pytest.fail("not copied, not checked"))
    env.st.probe = "plain"
    assert env.run(W(), no_copy=True) == 0


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"merge": True, "force": True}, "--merge cannot combine"),
        ({"merge": True, "no_copy": True}, "--merge cannot combine"),
        ({"merge": True, "to_cwd": "/x"}, "--merge cannot combine"),
        ({"no_copy": True, "exclude": ("a",)}, "--exclude does not apply"),
        ({"to_cwd": "relative"}, "--to-cwd takes ONE absolute path"),
        ({"exclude": ("",)}, "--exclude needs a pattern"),
        ({"exclude": ("a b",)}, "--exclude needs a pattern"),
    ],
)
def test_move_58_contradicting_flags_are_refused_before_anything_runs(env, kw, why):
    with pytest.raises(CctError, match=why):
        env.run(W(), **kw)
    assert env.log.sh == []


def test_move_59_to_cwd_with_two_agents_is_refused(env):
    with pytest.raises(CctError, match="ONE agent"):
        env.run(W(), env.name, "other", to_cwd="/x")


def test_move_60_cli_passes_the_new_flags(iso, monkeypatch):
    from cct import cli

    got = {}
    monkeypatch.setattr(M, "run", lambda cfg, w, t, h, **kw: got.update(kw) or 0)
    cfg = Config.from_env(iso.env)
    argv = ["solo", "host-a", "--exclude", "a", "--exclude", "b", "--merge"]
    assert cli.cmd_move(cfg, argv) == 0
    assert got["exclude"] == ("a", "b") and got["merge"] is True and got["no_copy"] is False
    assert cli.cmd_move(cfg, ["solo", "host-a", "--to-cwd", "/x"]) == 0
    assert got["to_cwd"] == "/x" and got["exclude"] == ()
    assert cli.cmd_move(cfg, ["solo", "host-a", "--no-copy"]) == 0 and got["no_copy"] is True


# ── field report: a slow first reply is not a failed move; the probe says who it is from ──────
def _probe_msg(env):
    return next(c for c in env.log.remote if c[0] == "send")[-1]


def test_move_61_an_unconfirmed_probe_waits_for_the_reply_in_the_pane(env, monkeypatch):
    """web-app-manager answered 'moved' after a long resume, but send's window had closed."""
    env.st.send = 5
    seen = []
    real = M.remote.run

    def rrun(cfg, host, args, **kw):
        r = real(cfg, host, args, **kw)
        if args[0] == "peek" and args[-2:] == ["60", "--full"]:
            seen.append(1)
            nonce = _probe_msg(env).rsplit("moved-", 1)[1]
            # the question is in the pane; the reply joins it on the 3rd look (wrapped mid-token)
            body = f"you: moved-{nonce}\n" + (
                f"agent: moved-{nonce[:2]}\n  {nonce[2:]}" if len(seen) > 2 else ""
            )
            return CP([], 0, body, "")
        return r

    monkeypatch.setattr(M.remote, "run", rrun)
    assert env.run(W(), apply=True) == 0
    assert len(seen) == 3 and env.log.arch == [([env.name], False, "host-a")]
    # looks at once, then after 1 s, then 2 s
    assert env.log.sleeps.count(M.REPLY_FIRST_S) == 1 and 2.0 in env.log.sleeps
    assert M.REPLY_POLL_S not in env.log.sleeps


def test_move_64_a_codex_cwd_prompt_is_named_when_the_probe_fails(env, monkeypatch):
    """A codex resume stuck at 'Use session directory' says so, not just 'did not answer'."""
    real = M.remote.run

    def rrun(cfg, host, args, **kw):
        if args[0] == "peek" and args[-2:] == ["40", "--full"]:
            return CP([], 0, "1. Continue\n2. Use session directory (/x)\n", "")
        return real(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", rrun)
    monkeypatch.setattr(M, "REPLY_BUDGET_S", 1.0)
    for rc in (1, 5):  # refused outright / unconfirmed then no reply
        env.st.send = rc
        with pytest.raises(CctError, match="waits at its working-directory choice"):
            M._verify(env.cfg, "host-a", env.name, lambda s: None)


def test_move_65_a_plain_failure_without_the_prompt_keeps_the_old_message(env):
    env.st.send = 1
    with pytest.raises(CctError, match="did not answer"):
        M._verify(env.cfg, "host-a", env.name, lambda s: None)


def test_move_62_no_reply_in_the_window_still_fails_without_archiving(env, capsys):
    env.st.send = 9  # queued by the target
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert sum(env.log.sleeps) >= M.REPLY_BUDGET_S and M.REPLY_POLL_S in env.log.sleeps
    assert env.log.arch == [([env.name], False, "host-a"), ([env.name], True, None)]
    assert "no reply to the move probe" in capsys.readouterr().err
    env.st.send, env.log.sleeps[:] = 1, []  # a refusal is final at once, no waiting
    assert env.run(W(), apply=True) == EXIT_FAILED
    assert M.REPLY_POLL_S not in env.log.sleeps


def test_move_63_the_probe_is_attributed(env, monkeypatch):
    from cct import messaging

    env.run(W(), apply=True)
    send = next(c for c in env.log.remote if c[0] == "send")
    assert send[1] == "--from" and send[2].startswith("cct-move@")  # no session: not unknown-agent
    monkeypatch.setattr(messaging, "resolved_sender", lambda cfg, w, o: "cct-master")
    env.log.remote.clear()
    env.run(W(), apply=True)
    assert next(c for c in env.log.remote if c[0] == "send")[2].startswith("cct-master@")
    monkeypatch.setattr(messaging, "resolved_sender", lambda cfg, w, o: "cct-x@mac")
    env.log.remote.clear()
    env.run(W(), apply=True)
    assert next(c for c in env.log.remote if c[0] == "send")[2] == "cct-x@mac"  # never re-tagged
    monkeypatch.setattr(
        messaging, "resolved_sender", lambda cfg, w, o: (_ for _ in ()).throw(CctError("x"))
    )
    assert M._origin(env.cfg, W()).startswith("cct-move@")
    assert M._origin(env.cfg, None).startswith("cct-move@")


def test_move_70_the_target_is_asked_before_the_source_is_killed(env):
    """Bench M25 (1a8f09c6): the kill came first, the target then refused, the agent ran nowhere."""
    env.st.pre_rc = 2  # the target's own guards say no (archive / claim / typo / impostor)
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    text = env.out.getvalue()
    assert env.log.kills == [] and env.log.arch == [] and env.log.resumed == []
    assert not [c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c]
    assert all(r[0] != env.jf for r in env.log.rsync)  # the transcript was never copied
    assert os.path.exists(env.jf) and "STOPPED" not in text
    plan = {"name": env.name, "uuid": env.uuid, "tcwd": env.cwd, "m": {}, "yolo": False}
    with pytest.raises(CctError, match=r"would refuse .*target says no.*Nothing was stopped"):
        M._preflight_target(env.cfg, "host-a", plan, yolo=False)
    # the question is the real spawn argv + --would-accept, nothing else
    ask = env.log.pre[0]
    assert ask[-1] == "--would-accept" and ask[:3] == [env.name, "--id", env.uuid]


def test_move_70c_a_cannot_tell_refusal_names_the_host_not_a_flag(env, monkeypatch):
    said = "cct: 'x': cannot tell whether claude still runs it. If they say so, add --i-quit-it."
    monkeypatch.setattr(
        M.remote, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1 + 2, "", said)
    )
    plan = {"name": env.name, "uuid": env.uuid, "tcwd": env.cwd, "m": {}, "yolo": False}
    with pytest.raises(CctError, match="quit it on host-a") as e:
        M._preflight_target(env.cfg, "host-a", plan, yolo=False)
    assert "--i-quit-it" not in str(e.value)


def test_move_70b_a_stopped_private_agent_is_asked_about_before_it_is_archived(env, monkeypatch):
    """The target judges who joins a private fleet: a no must leave the source as it was."""
    monkeypatch.setattr(privacy, "is_private_fleet", lambda c, f: f == "ff")
    env.st.pre_rc = 2
    assert env.run(W(), apply=True, dormant=True) == EXIT_FAILED
    assert len(env.log.pre) == 1 and env.log.arch == []
    monkeypatch.setattr(privacy, "is_private_fleet", lambda c, f: False)
    assert env.run(W(), apply=True, dormant=True) == 0
    assert len(env.log.pre) == 1  # any other stopped agent moves as before


def test_move_71_a_target_too_old_to_be_asked_is_moved_as_before(env):
    env.st.pre_rc = EXIT_USAGE  # unknown flag: the preflight cannot be answered
    assert env.run(W(live=True), apply=True) == 0
    assert env.log.kills == [env.name]


def test_move_72_a_spawn_refused_after_the_kill_restores_the_source(env):
    env.st.spawn = [1]
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    text = env.out.getvalue()
    assert env.log.kills == [env.name] and env.log.resumed == [env.name]
    assert "RESTORED here" in text and "restoring it here FAILED" not in text
    assert os.path.exists(env.jf)  # the transcript is never touched by the restore
    env.out.seek(0)
    env.out.truncate(0)
    env.log.resumed.clear()
    env.st.resume_rc = 3  # the restore itself fails: said plainly, with the way out
    env.st.spawn = [1]
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert "restoring it here FAILED (rc 3)" in env.out.getvalue()
    assert f"cct {env.name}" in env.out.getvalue()


def test_move_73_a_source_that_was_not_running_is_not_resumed(env):
    env.st.spawn = [1]
    assert env.run(W(live=False), apply=True) == EXIT_FAILED
    assert env.log.resumed == [] and env.log.pre == []  # nothing was stopped, nothing to ask first


def test_move_74_resume_source_is_the_plain_spawn_seam(env, monkeypatch):
    from cct import cli

    seen = []
    monkeypatch.setattr(M, "resume_source", _REAL_RESUME)  # the real seam, cmd_spawn faked
    monkeypatch.setattr(cli, "cmd_spawn", lambda cfg, argv: seen.append(argv) or 0)
    assert M.resume_source(env.cfg, env.name) == 0 and seen == [[env.name, "--detach"]]

    def boom(cfg, argv):
        raise CctError("nope", EXIT_BLOCKED)

    monkeypatch.setattr(cli, "cmd_spawn", boom)
    assert M.resume_source(env.cfg, env.name) == EXIT_BLOCKED


def test_move_75_releasing_the_name_fails_for_a_live_agent_it_is_put_back(env):
    blocked = CctError("pty-held", EXIT_BLOCKED)
    env.st.arch_exc = [blocked] * 6
    assert env.run(W(live=True), apply=True) == EXIT_BLOCKED
    assert env.log.kills == [env.name] and env.log.resumed == [env.name]
    assert "releasing" in env.out.getvalue() and "RESTORED here" in env.out.getvalue()
    assert not [c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c]


def test_move_76_the_moves_own_stop_is_plain_but_a_real_unverifiable_kill_still_warns(
    env, monkeypatch, capsys
):
    from cct import lifecycle

    class Live(W):
        def __init__(self):
            super().__init__(live=True)

        def mapping(self, name):
            return {"uuid": "u1"}

    monkeypatch.setattr(lifecycle.codexid, "backstop", lambda *a: None)
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: ("", lifecycle.SELF_UNKNOWN))
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, e: None)
    assert lifecycle.kill(env.cfg, Live(), env.name, plain=True) == 0
    err = capsys.readouterr().err
    assert f"stopping '{env.name}' here" in err and "UNVERIFIABLE" not in err
    assert lifecycle.kill(env.cfg, Live(), env.name) == 0  # a plain `cct kill` keeps the warning
    assert "an UNVERIFIABLE self" in capsys.readouterr().err
    # being the named session itself is never softened, plain or not
    monkeypatch.setattr(lifecycle, "self_session_id", lambda c, w: (env.name, "ok"))
    assert lifecycle.kill(env.cfg, Live(), env.name, plain=True) == 0
    assert "killing SELF" in capsys.readouterr().err


def _codex_agent(env, iso, *, account=""):
    """A codex agent whose rollout sits under the codex home, flat by date (no cwd encoding)."""
    uuid = "019e0000-aaaa-7bbb-8ccc-0123456789ab"
    day = os.path.join(env.cfg.codex_dir, "sessions", "2026", "12", "06")
    os.makedirs(day, exist_ok=True)
    rollout = os.path.join(day, f"rollout-2026-12-06T10-00-00-{uuid}.jsonl")
    with open(rollout, "w") as fh:
        fh.write('{"type":"session_meta"}\n')
    extra = {"account": account} if account else {}
    iso.write_mapping(
        env.name, cwd=env.cwd, uuid=uuid, engine="codex", model="gpt-6", effort="high", **extra
    )
    return uuid, rollout


def test_move_32_a_codex_agent_moves_with_its_rollout_found_by_uuid(env, iso):
    uuid, rollout = _codex_agent(env, iso)
    env.st.sha = M._sha256(rollout)
    assert env.run(W(live=False, start=""), apply=True) == 0
    dst = M._remote_path(rollout, env.cfg.home, "/home/r")
    # exactly one transcript copy: the same relative place under the target's codex home
    assert [(s, d) for s, d, _ in env.log.rsync if s == rollout] == [(rollout, dst)]
    spawn = next(c for c in env.log.remote if c[0] == env.name and "--would-accept" not in c)
    assert spawn == [
        env.name, "--id", uuid, "--cwd", env.cwd, "--engine", "codex",
        "-m", "gpt-6", "--effort", "high", "--detach",
    ]  # fmt: skip
    assert env.log.arch == [([env.name], False, "host-a")]


def test_move_33_codex_login_never_crosses_and_a_missing_target_login_refuses(env, iso):
    _, rollout = _codex_agent(env, iso)
    auth = os.path.join(env.cfg.codex_dir, "auth.json")  # a login that COULD cross
    with open(auth, "w") as fh:
        fh.write("{}\n")
    env.st.sha = M._sha256(rollout)
    assert env.run(W(live=True), apply=True) == 0
    assert rollout in [s for s, _, _ in env.log.rsync]  # the move did copy codex state
    assert all("auth.json" not in s and "auth.json" not in d for s, d, _ in env.log.rsync)
    # nor a directory that holds it
    assert not [s for s, _, _ in env.log.rsync if auth.startswith(s.rstrip("/") + "/")]
    # the target has no codex login: refused at PLAN time, nothing stopped or copied
    env.log.sh.clear(), env.log.kills.clear(), env.log.rsync.clear()
    real, asked = M._sh, []

    def no_login(cfg, host, cmd, timeout=120):
        if cmd.startswith("test -s"):
            asked.append(cmd)
            return CP([], 1, "", "")
        return real(cfg, host, cmd, timeout)

    M._sh = no_login
    try:
        assert env.run(W(live=True), apply=True) == EXIT_BLOCKED
    finally:
        M._sh = real
    assert env.log.kills == [] and env.log.rsync == []
    assert len(asked) == 1 and asked[0].endswith("auth.json")


def test_move_34_codex_yolo_is_read_from_its_own_flag(env, iso):
    _codex_agent(env, iso)
    flag = "--dangerously-bypass-approvals-and-sandbox"
    assert M._yolo(W(start=f"codex {flag}"), env.name, "codex") is True
    assert M._yolo(W(start="codex"), env.name, "codex") is False
    assert M._yolo(W(start="claude --dangerously-skip-permissions"), env.name) is True
    assert M._yolo(W(start="claude"), env.name) is False


def test_move_35_a_codex_agent_without_a_rollout_is_refused(env, iso):
    iso.write_mapping(env.name, cwd=env.cwd, uuid="019e0000-dead-7bbb-8ccc-0123456789ab",
                      engine="codex")  # fmt: skip
    assert env.run(W()) == EXIT_FAILED


def test_move_36_a_codex_agent_on_a_named_account_checks_that_accounts_login(env, iso):
    _, rollout = _codex_agent(env, iso, account="b")
    env.st.sha = M._sha256(rollout)
    assert env.run(W(live=False), apply=True) == 0
    want = M._remote_path(env.cfg.codex_dir + "-b/auth.json", env.cfg.home, "/home/r")
    assert any(c == f"test -s {want}" for c in env.log.sh)


def test_move_80_default_target_on_a_bulk_host_is_the_bulk_ssd():
    """A host named in CCT_MOVE_BULK_HOSTS gets <bulk root>/<org>/<project>/<sub>, not ~/Agent."""
    d = M._default_target
    h, r = "/home/user", "/home/user"
    hosts = {"CCT_MOVE_BULK_HOSTS": "host-a, host-b ,host-c"}  # comma list, spaces tolerated
    bulk = {**hosts, "CCT_MOVE_BULK_ROOT": "/data/A"}
    empty: dict[str, str] = {}  # the shipped default: no bulk hosts at all
    for host in ("host-a", "host-b", "host-c"):
        assert d(f"{h}/Agent/acme/proj", h, r, host, bulk) == "/data/A/acme/proj"
        assert d(f"{h}/Agent/ghost/p/sub/x", h, r, host, bulk) == "/data/A/ghost/p/sub/x"
        assert d(f"{h}/Agent/acme", h, r, host, bulk) == "/data/A/acme"  # an org-root cwd
    # with NO bulk hosts configured (the shipped default) even host-a keeps the same location
    assert d(f"{h}/Agent/acme/proj", h, r, "host-a", empty) == "/home/user/Agent/acme/proj"
    # cct itself is the one thing that lives in the bulk host's ~/Agent
    assert (
        d(f"{h}/Agent/cct/cct-wt-x", h, "/home/lab", "host-a", bulk)
        == "/home/lab/Agent/cct/cct-wt-x"
    )
    # not a bulk host, or not under ~/Agent: the same-location rule of old
    assert d(f"{h}/Agent/acme/proj", h, "/home/r", "other", bulk) == "/home/r/Agent/acme/proj"
    assert d("/srv/work/x", h, "/home/r", "host-a", bulk) == "/srv/work/x"
    assert d(f"{h}/elsewhere/x", h, "/home/r", "host-a", bulk) == "/home/r/elsewhere/x"
    assert d(f"{h}/Agent", h, "/home/r", "host-a", bulk) == "/home/r/Agent"
    # a bulk host without a root: refused, never a silent copy onto its root disk
    with pytest.raises(CctError, match="CCT_MOVE_BULK_ROOT"):
        d(f"{h}/Agent/acme/proj", h, r, "host-a", hosts)
    assert d("/srv/work/x", h, r, "host-a", hosts) == "/srv/work/x"  # no root needed here
    e = {**bulk, "CCT_MOVE_BULK_ROOT": ""}  # off
    assert d(f"{h}/Agent/acme/proj", h, "/home/r", "host-a", e) == "/home/r/Agent/acme/proj"


def test_move_81_plan_uses_the_default_target_and_to_cwd_overrides_it(env, iso, tmp_path):
    home = str(tmp_path / "h")
    cwd = tmp_path / "h" / "Agent" / "acme" / "proj"
    cwd.mkdir(parents=True)
    uuid, _ = iso.seed_transcript(str(cwd))
    name = iso.name("bk")
    iso.write_mapping(name, cwd=str(cwd), uuid=uuid, fleet="ff", model="haiku", account="b")
    world = SimpleNamespace(has_live=lambda n: False)
    kw = {"force": False, "host": "host-a"}
    env.cfg.env["CCT_MOVE_BULK_ROOT"] = "/srv/data/Agent"
    p = M._plan(env.cfg, world, name, home, "/home/r", **kw)
    assert p["tcwd"] == "/srv/data/Agent/acme/proj" and not p["no_copy"]
    # claude on the target derives its project key from the TARGET cwd: the copy lands there too
    assert any("/-srv-data-Agent-acme-proj/" in d for d in p["jf_dsts"])
    q = M._plan(env.cfg, world, name, home, "/home/r", to_cwd="/srv/data/Agent/acme/other", **kw)
    assert q["tcwd"] == "/srv/data/Agent/acme/other" and q["no_copy"]
    z = M._plan(env.cfg, world, name, home, "/home/r", force=False, host="other")
    assert z["tcwd"] == "/home/r/Agent/acme/proj"


def test_move_81b_plan_takes_the_bulk_root_from_the_profile_file(iso, tmp_path, capsys):
    home = str(tmp_path / "h")
    cwd = tmp_path / "h" / "Agent" / "acme" / "proj"
    cwd.mkdir(parents=True)
    uuid, _ = iso.seed_transcript(str(cwd))
    name = iso.name("bk")
    iso.write_mapping(name, cwd=str(cwd), uuid=uuid, fleet="ff", model="haiku", account="b")
    world = SimpleNamespace(has_live=lambda n: False)
    profile = tmp_path / "profile"
    profile.write_text("CCT_MOVE_BULK_HOSTS=host-a\nCCT_MOVE_BULK_ROOT=/srv/data/Agent\n")
    env = {k: v for k, v in iso.env.items() if not k.startswith("CCT_MOVE_BULK_")}
    cfg = Config.from_env({**env, "CCT_PROFILE": str(profile)})
    p = M._plan(cfg, world, name, home, "/home/r", force=False, host="host-a")
    assert p["tcwd"] == "/srv/data/Agent/acme/proj"
    assert "unknown key" not in capsys.readouterr().err


def test_move_82_dormant_moves_by_files_with_no_probe_and_stops_the_target_session(env):
    assert env.run(W(), apply=True, dormant=True) == 0
    verbs = [c[0] for c in env.log.remote if c and c[0] in ("send", "peek", "kill")]
    assert "send" not in verbs  # NO model call, NO message
    assert verbs[-1] == "kill"  # the spawned session is stopped again at once
    assert env.log.arch  # the source still gives up the name
    assert "is on host-a; source archived" in env.out.getvalue()


def test_move_83_dormant_refuses_a_running_agent_and_fails_when_the_target_lacks_the_mapping(env):
    with pytest.raises(CctError) as e:
        env.run(W(live=True), apply=True, dormant=True)
    assert "--dormant is for stopped agents" in str(e.value) and env.log.kills == []
    env.st.sha = None
    orig = M.remote.run

    def no_names(cfg_, host, args, **kw):
        r = orig(cfg_, host, args, **kw)
        return CP([], 0, "", "") if args[:1] == ["ls"] else r

    M.remote.run = no_names
    try:
        assert env.run(W(), apply=True, dormant=True) != 0  # mapping not on the target: not "moved"
    finally:
        M.remote.run = orig


def test_move_84_dormant_with_to_cwd_moves_an_agent_whose_folder_is_gone_here(
    env, tmp_path, capsys
):
    import shutil

    shutil.rmtree(env.cwd)  # the source folder no longer exists
    assert env.run(W(), apply=True, to_cwd=str(tmp_path / "t")) != 0
    assert "no usable cwd" in capsys.readouterr().err  # a normal move still needs it
    env.st.probe = "plain"
    assert env.run(W(), apply=True, to_cwd=str(tmp_path / "t"), dormant=True) == 0


def test_move_89_set_fleet_puts_an_unfleeted_agent_into_that_fleet_on_the_target(env, tmp_path):
    env.st.probe = "plain"
    assert env.run(W(), apply=True, to_cwd=str(tmp_path / "t"), set_fleet="career-dormant") == 0
    assert any(
        "--fleet" in a and "career-dormant" in a for a in env.log.remote if isinstance(a, list)
    )


def test_move_85_dormant_fails_loudly_when_the_target_never_comes_up_or_will_not_stop(env):
    env.st.peek = 1  # the target session never answers a peek: every poll sleeps, then it gives up
    assert env.run(W(), apply=True, dormant=True) != 0
    assert env.log.sleeps.count(2.0) >= M.VERIFY_POLLS
    assert not [c for c in env.log.remote if c and c[0] == "kill"]  # never got as far as the stop
    env.st.peek, env.st.rkill_rc = 0, 1  # it came up but `kill` on the target fails
    assert env.run(W(), apply=True, dormant=True) != 0
    assert [c for c in env.log.remote if c and c[0] == "kill"]  # the stop was attempted and failed


def test_move_90_a_copy_the_target_cannot_hold_or_a_huge_one_is_refused(env, monkeypatch, capsys):
    """Size check: no space (+10% headroom) is always refused; over BIG_CWD_BYTES needs --big."""
    monkeypatch.setattr(M, "_cwd_bytes", lambda cwd: 100)
    monkeypatch.setattr(M, "_free_bytes", lambda c, h, p: 109)  # 100 + 10% headroom = 110 > 109
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    assert "only 109 B is free" in capsys.readouterr().err
    assert env.log.kills == [] and env.log.arch == [] and env.log.rsync == []
    monkeypatch.setattr(M, "_free_bytes", lambda c, h, p: 110)
    assert env.run(W(), apply=True) == 0
    assert "110 B free" in env.out.getvalue()
    big = M.BIG_CWD_BYTES + 1
    monkeypatch.setattr(M, "_cwd_bytes", lambda cwd: big)
    monkeypatch.setattr(M, "_free_bytes", lambda c, h, p: big * 2)
    assert env.run(W()) == EXIT_BLOCKED  # a dry run shows the refusal too
    assert "--big" in capsys.readouterr().err
    assert env.run(W(), big=True) == 0
    monkeypatch.setattr(M, "_free_bytes", lambda c, h, p: None)  # df unreadable: not a refusal
    assert env.run(W(), big=True) == 0


def _spawn_hop_dies(env, monkeypatch, *, target_lists_it):
    orig = M.remote.run

    def run(cfg, host, args, **kw):
        if args and args[0] == env.name and "--would-accept" not in args:
            raise M.CctError("deadline: remote hop exceeded 20 s")
        if args[:1] == ["ls"]:
            return CP([], 0, (env.name + "\n") if target_lists_it else "other\n", "")
        return orig(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", run)


def test_move_86_a_spawn_hop_that_times_out_but_landed_finishes_the_move(env, monkeypatch):
    _spawn_hop_dies(env, monkeypatch, target_lists_it=True)
    assert env.run(W(live=True), apply=True) == 0
    assert env.log.resumed == []  # the source is NOT resumed: the target is live
    assert env.log.arch[-1][1] is False  # still archived (moved), not restored
    assert "is on host-a; source archived" in env.out.getvalue()


def test_move_87_a_spawn_hop_that_timed_out_with_no_target_restores_for_real(env, monkeypatch):
    _spawn_hop_dies(env, monkeypatch, target_lists_it=False)
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert env.log.arch[-1][1] is True  # the source was UNARCHIVED (claim handed back)
    assert env.log.resumed == [env.name] and "RESTORED here" in env.out.getvalue()


def test_move_88_a_spawn_hop_that_timed_out_with_an_unreadable_target_never_resumes(
    env, monkeypatch, capsys
):
    orig = M.remote.run

    def run(cfg, host, args, **kw):
        if args and args[0] == env.name and "--would-accept" not in args:
            raise M.CctError("deadline")
        if args[:1] == ["ls"]:
            raise M.CctError("host down")
        return orig(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", run)
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert "MAY BE LIVE" in capsys.readouterr().err
    assert env.log.arch[-1][1] is True and env.log.resumed == []


def test_move_88b_a_target_whose_ls_answers_nonzero_is_unreadable_too(env, monkeypatch, capsys):
    """`cct ls` on the target exits non-zero (answered, but no usable list): the same "may be
    live" verdict as a hop that raised; the source is never resumed on a guess."""
    orig = M.remote.run

    def run(cfg, host, args, **kw):
        if args and args[0] == env.name and "--would-accept" not in args:
            raise M.CctError("deadline")
        if args[:1] == ["ls"]:
            return CP([], 1, "", "boom")
        return orig(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", run)
    assert env.run(W(live=True), apply=True) == EXIT_FAILED
    assert "MAY BE LIVE" in capsys.readouterr().err
    assert env.log.arch[-1][1] is True and env.log.resumed == []


GIT = {"url": "https://example.test/o/r.git", "branch": "main", "head": "a" * 40}


def test_move_91_clean_pushed_repo_travels_by_git_with_env_files_mode_600(env, monkeypatch):
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT))
    assert env.run(W()) == 0
    assert f"git:       clone {GIT['url']} @ main {'a' * 12}" in env.out.getvalue()
    assert env.run(W(), apply=True) == 0
    clone = next(c for c in env.log.sh if " clone -q" in c)
    assert (
        GIT["url"] in clone
        and "b=main;" in clone
        and "rev-parse HEAD" in clone
        and "a" * 40 in clone
    )
    # after the clone ONE update-mode rsync of the tree carries what git does not (ignored and
    # untracked files such as data/x.bin and .env*), never .git; then chmod 600 on the .env files
    cwd_rsyncs = [(r, kw) for r, kw in zip(env.log.rsync, env.log.rsync_kw) if r[0] == env.cwd]
    assert [kw[0] for _, kw in cwd_rsyncs] == [(".git", *M.COPY_EXCLUDES)]
    assert [kw[1] for _, kw in cwd_rsyncs] == [True]  # update mode: never replaces a newer file
    assert any("chmod 600" in c and ".env*" in c for c in env.log.sh)


def test_move_91b_a_live_agent_whose_tree_turns_dirty_is_rsynced_not_cloned(env, monkeypatch):
    """The plan said clean + pushed; by the second `_copy_cwd` call (after the kill) the agent has
    edited a file. The clone would drop that edit: the second call rsyncs the whole tree."""
    states = iter([dict(GIT), None])  # planned clean, dirty by the second pass
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: next(states, None))
    p = {
        "cwd": env.cwd, "tcwd": "/t/x", "jf_dsts": [], "no_copy": False, "merge": False,
        "git": dict(GIT), "exclude": (),
    }  # fmt: skip
    cloned = []
    monkeypatch.setattr(M, "_git_clone", lambda cfg, host, pp: cloned.append(1) or True)
    M._copy_cwd(env.cfg, "host-a", p, env.out)
    assert cloned == [1] and p["git"] is not None  # pass 1: still clean, cloned
    M._copy_cwd(env.cfg, "host-a", p, env.out)
    assert cloned == [1] and p["git"] is None  # pass 2: dirty, no clone
    assert "the tree changed since the plan; copying it with rsync" in env.out.getvalue()
    assert env.log.rsync_kw[-1][0] == M.COPY_EXCLUDES  # the full rsync (no .git exclude)


def test_move_91e_a_failed_update_rsync_after_the_clone_is_an_error(env, monkeypatch):
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT))
    monkeypatch.setattr(M, "_git_clone", lambda cfg, host, pp: True)
    monkeypatch.setattr(
        M,
        "_rsync",
        lambda *a, **k: subprocess.CompletedProcess([], 23, "", " partial transfer\n"),
    )
    p = {
        "cwd": env.cwd, "tcwd": "/t/x", "jf_dsts": [], "no_copy": False, "merge": False,
        "git": dict(GIT), "exclude": (),
    }  # fmt: skip
    with pytest.raises(CctError, match=r"rsync of the cwd failed \(rc 23\): partial transfer"):
        M._copy_cwd(env.cfg, "host-a", p, env.out)


def test_move_91c_a_moved_head_also_falls_back_to_rsync(env, monkeypatch):
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT, head="b" * 40))
    p = {
        "cwd": env.cwd, "tcwd": "/t/x", "jf_dsts": [], "no_copy": False, "merge": False,
        "git": dict(GIT), "exclude": (),
    }  # fmt: skip
    M._copy_cwd(env.cfg, "host-a", p, env.out)
    assert p["git"] is None and "changed since the plan" in env.out.getvalue()


def test_move_91d_the_plan_warns_about_stashes_and_unpushed_branches(tmp_path, monkeypatch):
    def sh(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    ident = ("-c", "user.name=t", "-c", "user.email=t@t")
    sh("init", "-q", "-b", "main")
    sh(*ident, "commit", "-q", "--allow-empty", "-m", "x")
    bare = tmp_path.parent / (tmp_path.name + "-b.git")
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    sh("remote", "add", "origin", str(bare))
    sh("push", "-q", "-u", "origin", "main")
    assert M._git_stays_warnings(str(tmp_path)) == []  # everything pushed, no stash
    sh("branch", "wip")  # a local branch with no upstream
    (tmp_path / "f").write_text("x")
    sh("add", "f")
    sh(*ident, "stash", "push", "-q", "-m", "s")
    got = M._git_stays_warnings(str(tmp_path))
    assert any("1 git stash entry" in w for w in got)
    assert any("wip" in w and "upstream" in w for w in got)
    p = {"no_copy": False, "git": dict(GIT), "merge": False, "cwd": str(tmp_path)}
    assert M._copy_warnings(p) == got
    (tmp_path / "node_modules").mkdir()  # the rsync case names the skipped dirs that exist
    assert M._copy_warnings(dict(p, git=None)) == ["not copied (rebuild there): node_modules"]
    assert M._copy_warnings(dict(p, no_copy=True)) == []


def test_move_92_a_failed_clone_falls_back_to_rsync_with_the_doc_excludes(env, monkeypatch):
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT))
    monkeypatch.setattr(M, "_git_clone", lambda cfg, host, p: False)
    assert env.run(W(), apply=True) == 0
    assert "git clone on host-a failed; copying the tree with rsync" in env.out.getvalue()
    assert env.log.rsync_kw[0] == (M.COPY_EXCLUDES, False)


def test_move_93_git_transfer_needs_a_clean_pushed_repo_root(tmp_path):
    def sh(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    assert M._git_transfer(str(tmp_path)) is None  # not a repo
    sh("init", "-q", "-b", "main")
    sh("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    assert M._git_transfer(str(tmp_path)) is None  # no origin
    bare = tmp_path.parent / (tmp_path.name + "-bare.git")
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    sh("remote", "add", "origin", str(bare))
    assert M._git_transfer(str(tmp_path)) is None  # not pushed (no upstream)
    sh("push", "-q", "-u", "origin", "main")
    got = M._git_transfer(str(tmp_path))
    assert got and got["url"] == str(bare) and got["branch"] == "main"
    (tmp_path / "new.txt").write_text("x")
    assert M._git_transfer(str(tmp_path)) is None  # untracked file: dirty
    (tmp_path / "new.txt").unlink()
    sh("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "y")
    assert M._git_transfer(str(tmp_path)) is None  # ahead of upstream


def test_move_94_preflight_detectors(tmp_path):
    cwd = "/home/u/Agent/acme/proj"
    cron = f"# {cwd} commented\n*/5 * * * * cd {cwd} && ./tick.sh\n0 1 * * * other\n"
    assert M._cron_hits(cwd, cron, "/home/u") == [
        f"cron entry mentions {cwd}: */5 * * * * cd {cwd} && ./tick.sh"
    ]
    units = tmp_path / "units"
    units.mkdir()
    (units / "a.service").write_text(f"[Service]\nWorkingDirectory={cwd}\n")
    (units / "b.timer").write_text("[Timer]\n")
    (units / "c.service").write_text("[Service]\nExecStart=/bin/true\n")
    assert M._unit_hits(cwd, str(units), "/home/u") == [
        f"systemd --user unit a.service mentions {cwd}"
    ]
    assert M._unit_hits(cwd, str(tmp_path / "nope"), "/home/u") == []
    assert M._read_text(str(tmp_path / "nope")) == ""
    ss = 'LISTEN 0 128 0.0.0.0:8080 0.0.0.0:* users:(("node",pid=11,fd=3))\nLISTEN 0 1 x y z\n'
    ss += 'LISTEN 0 128 127.0.0.1:9 0.0.0.0:* users:(("py",pid=12,fd=3))\n'
    ss += 'LISTEN 0 128 127.0.0.1:7 0.0.0.0:* users:(("gone",pid=13,fd=3))\n'

    def readlink(path):
        if path.endswith("/13/cwd"):
            raise OSError
        return {"11": cwd + "/web", "12": "/home/u/Agent/other"}[path.split("/")[2]]

    hits = M._port_hits(cwd, ss, readlink)
    assert len(hits) == 1 and "0.0.0.0:8080" in hits[0] and cwd + "/web" in hits[0]
    (tmp_path / "chrome-profile").mkdir()
    assert M._hw_hits(str(tmp_path)) == [
        f"needs the human's hardware/session: chrome-profile in {tmp_path}"
    ]
    assert M._hw_hits(str(tmp_path / "chrome-profile")) == []
    (tmp_path / "chrome-profile" / ".needs-human").touch()
    assert len(M._hw_hits(str(tmp_path / "chrome-profile"))) == 1
    assert M._local_preflight(cwd, "other", "/h", {}) == []  # not a bulk host: nothing to check


def test_move_an_old_marker_counts_and_each_marker_counts_once(tmp_path, monkeypatch):
    def hits(marker):
        d = tmp_path / f"{len(list(tmp_path.iterdir()))}"
        d.mkdir()
        (d / marker).touch()
        return len(M._hw_hits(str(d)))

    assert [hits(m) for m in legacy.names("marker_files")] == [1] * len(
        legacy.names("marker_files")
    )
    monkeypatch.setattr(legacy, "names", lambda kind: ())  # a tree without the file of old names
    assert [hits(m) for m in M._HW_MARKERS] == [1] * len(M._HW_MARKERS)


def test_move_1121_preflight_degrades_to_a_warning_when_ss_or_crontab_is_missing(
    monkeypatch, tmp_path
):
    def boom(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(M.subprocess, "run", boom)
    pre = M._local_preflight(
        str(tmp_path), "host-a", str(tmp_path), {"CCT_MOVE_BULK_HOSTS": "host-a"}
    )
    assert len(pre) == 2 and "crontab" in pre[0] and "ss" in pre[1]
    assert all(p.startswith("could not check") for p in pre)

    def hang(cmd, **kw):
        assert kw["timeout"] == 10
        raise M.subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(M.subprocess, "run", hang)
    assert (
        len(
            M._local_preflight(
                str(tmp_path), "host-a", str(tmp_path), {"CCT_MOVE_BULK_HOSTS": "host-a"}
            )
        )
        == 2
    )

    class R:  # `crontab -l` exits 1 with no crontab: that is "no data", not a warning
        returncode, stdout = 1, ""

    monkeypatch.setattr(M.subprocess, "run", lambda cmd, **kw: R())
    assert (
        M._local_preflight(
            str(tmp_path), "host-a", str(tmp_path), {"CCT_MOVE_BULK_HOSTS": "host-a"}
        )
        == []
    )


def test_move_95_preflight_refuses_apply_unless_forced_and_the_dry_run_lists_it(
    env, monkeypatch, capsys
):
    monkeypatch.setattr(M, "_local_preflight", lambda *a: ["cron entry mentions x"])
    assert env.run(W()) == 0
    assert "PREFLIGHT: cron entry mentions x" in env.out.getvalue()
    assert env.run(W(), apply=True) == EXIT_BLOCKED
    err = capsys.readouterr().err
    assert "still in use on this host" in err and "--force-preflight" in err
    assert env.log.kills == [] and env.log.rsync == [] and env.log.arch == []
    assert env.run(W(), apply=True, force_preflight=True) == 0


def test_move_96_a_lab_host_move_leaves_the_marker_and_prints_the_human_todo(env):
    assert env.run(W(), apply=True) == 0
    marker = Path(env.cwd) / "MOVED-TO-HOST-A.md"
    assert marker.exists() and f"- cwd there: {env.cwd}" in marker.read_text()
    out = env.out.getvalue()
    assert "register-app.sh --host host-a" in out and "nothing was deleted" in out
    marker.unlink()
    assert env.run(W(), apply=True, host="other") == 0  # not a lab host, no --mark: no marker
    assert not marker.exists() and not (Path(env.cwd) / "MOVED-TO-OTHER.md").exists()
    assert env.run(W(), apply=True, host="other", mark=True) == 0
    assert (Path(env.cwd) / "MOVED-TO-OTHER.md").exists()


def test_move_97_no_copy_on_a_lab_host_leaves_no_marker(env):
    env.st.probe = "plain"  # the cwd exists on the target
    assert env.run(W(), apply=True, no_copy=True) == 0
    assert not (Path(env.cwd) / "MOVED-TO-HOST-A.md").exists()


# ── #1116 tracked build/dist/target files survive the rsync copy; #1117 behind-upstream HEAD ──
_REAL_RSYNC = M._rsync  # the `env` fixture swaps M._rsync for a fake


def _g(cwd, *a):
    ident = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(
        ["git", *ident, "-C", str(cwd), *a], check=True, capture_output=True, text=True
    ).stdout.strip()


def _local_ssh(monkeypatch, tmp_path):
    """Point `_rsync`/`_sh` at the local machine: a fake ssh that drops the host and runs on."""
    fake = tmp_path / "fakessh"
    fake.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(M.remote, "ssh_prefix", lambda cfg, host: [str(fake)])

    def sh(cfg, host, script, **kw):
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    monkeypatch.setattr(M, "_sh", sh)


# --- linked git worktrees (#1158, #1161): real `git worktree add` fixtures, no fakes for git ---


def _wt_git(*a, cwd):
    ident = ("-c", "user.name=t", "-c", "user.email=t@t")
    return subprocess.run(["git", *ident, *a], cwd=cwd, capture_output=True, text=True, check=True)


def _wt_repo(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt-feat"
    _wt_git("init", "-q", "-b", "main", str(repo), cwd=tmp_path)
    _wt_git("commit", "-q", "--allow-empty", "-m", "a", cwd=repo)
    _wt_git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=repo)
    return repo, wt


def _local_sh(monkeypatch):
    def sh(cfg, host, cmd, timeout=120):
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False)

    monkeypatch.setattr(M, "_sh", sh)


def test_move_1116_tracked_files_under_a_skipped_name_are_copied(env, tmp_path, monkeypatch):
    _local_ssh(monkeypatch, tmp_path)
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "tools/build").mkdir(parents=True)
    (src / "tools/build/gen.py").write_text("x")
    (src / "tools/build/gen2.py").write_text("y")  # a 2nd tracked file: shared parents are deduped
    (src / "tools/build/out.o").write_text("junk")  # untracked build output: stays behind
    (src / "dist").mkdir()
    (src / "dist/pkg.txt").write_text("t")
    (src / "target").write_text("a tracked FILE named target")
    (src / "web/node_modules").mkdir(parents=True)
    (src / "web/node_modules/m.js").write_text("m")
    (src / "web/app.js").write_text("a")
    _g(src, "init", "-q", "-b", "main")
    _g(
        src,
        "add",
        "tools/build/gen.py",
        "tools/build/gen2.py",
        "dist/pkg.txt",
        "target",
        "web/app.js",
    )
    _g(src, "commit", "-q", "-m", "x")
    dst.mkdir()
    r = _REAL_RSYNC(
        env.cfg, "h", str(src), str(dst), is_dir=True,
        exclude=(".git", *M.COPY_EXCLUDES), include=M._tracked_kept(str(src)),
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    got = sorted(str(f.relative_to(dst)) for f in dst.rglob("*") if f.is_file())
    assert got == [
        "dist/pkg.txt",
        "target",
        "tools/build/gen.py",
        "tools/build/gen2.py",
        "web/app.js",
    ]
    skipped = M._skipped_dirs(str(src))
    assert skipped == ["dist (untracked part)", "tools/build (untracked part)", "web/node_modules"]
    assert M._tracked_kept(str(tmp_path / "nope")) == ()  # not a repo: nothing to keep


def test_move_1116_copy_cwd_passes_the_tracked_filter_on_both_rsyncs(env, monkeypatch):
    monkeypatch.setattr(M, "_tracked_kept", lambda cwd: ("--include=/k",))
    seen = []
    monkeypatch.setattr(
        M,
        "_rsync",
        lambda *a, **kw: (
            (seen.append(kw["include"]) if "include" in kw else None)
            or SimpleNamespace(returncode=0, stderr="")
        ),
    )
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT))
    monkeypatch.setattr(M, "_git_clone", lambda cfg, host, p: True)
    assert env.run(W(), apply=True) == 0
    monkeypatch.setattr(M, "_git_clone", lambda cfg, host, p: False)
    assert env.run(W(), apply=True) == 0
    assert seen and set(seen) == {("--include=/k",)}


def _repo_with_origin(tmp_path):
    bare, src = tmp_path / "o.git", tmp_path / "src"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    src.mkdir()
    _g(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("a")
    _g(src, "add", "a.txt")
    _g(src, "commit", "-q", "-m", "one")
    _g(src, "remote", "add", "origin", str(bare))
    _g(src, "push", "-q", "-u", "origin", "main")
    return bare, src


def _advance_origin(tmp_path, bare):
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    (other / "later.txt").write_text("l")
    _g(other, "add", "later.txt")
    _g(other, "commit", "-q", "-m", "two")
    _g(other, "push", "-q", "origin", "main")


def test_move_1117_transfer_refuses_head_behind_or_off_origin(tmp_path):
    bare, src = _repo_with_origin(tmp_path)
    assert M._git_transfer(str(src)) is not None  # equal: fine
    _advance_origin(tmp_path, bare)
    _g(src, "fetch", "-q")
    assert M._git_transfer(str(src)) is None  # HEAD behind its upstream
    _g(src, "merge", "-q", "--ff-only", "@{u}")
    assert M._git_transfer(str(src)) is not None
    _g(src, "branch", "-q", "-m", "work")  # tracks origin/main under another name
    assert M._git_transfer(str(src)) is None


def test_move_1117_clone_pins_the_commit_and_a_failed_clone_leaves_an_empty_dir(
    env, tmp_path, monkeypatch
):
    _local_ssh(monkeypatch, tmp_path)
    bare, src = _repo_with_origin(tmp_path)
    head = _g(src, "rev-parse", "HEAD")
    _advance_origin(tmp_path, bare)  # origin is now ahead of the commit being moved
    t = tmp_path / "t"
    t.mkdir()
    g = {"url": str(bare), "branch": "main", "head": head}
    assert M._git_clone(env.cfg, "h", {"git": g, "tcwd": str(t)}) is True
    assert _g(t, "rev-parse", "HEAD") == head and not (t / "later.txt").exists()
    assert M._git_clone(env.cfg, "h", {"git": g, "tcwd": str(t)}) is True  # existing .git: pinned
    t2 = tmp_path / "t2"
    t2.mkdir()
    bad = dict(g, head="f" * 40)  # a commit the remote does not have: the check fails
    assert M._git_clone(env.cfg, "h", {"git": bad, "tcwd": str(t2)}) is False
    assert t2.is_dir() and list(t2.iterdir()) == []  # the half-clone was moved aside
    assert any(x.name.startswith("t2.cct-clone-failed.") for x in tmp_path.iterdir())


def test_move_94_the_rsync_path_also_chmods_env_files_600(env):
    """#1119: `rsync -a` keeps the source mode; every copied cwd gets `.env*` chmod 600."""
    p = {
        "cwd": env.cwd, "tcwd": "/t/x", "jf_dsts": [], "no_copy": False, "merge": False,
        "git": None, "exclude": (),
    }  # fmt: skip
    M._copy_cwd(env.cfg, "host-a", p, env.out)
    assert any("chmod 600" in c and ".env*" in c for c in env.log.sh)


def test_move_95_urls_with_credentials_are_redacted_and_never_cloned(tmp_path, env, monkeypatch):
    """#1122: no token in the plan or on a command line; such a repo travels by rsync."""
    assert M._redact_url("https://x-access-token:SECRET@github.com/o/r.git") == (
        "https://***@github.com/o/r.git"
    )
    assert M._redact_url("git@github.com:o/r.git") == "git@github.com:o/r.git"
    for bad in ("https://tok@h/o/r", "https://u:pw@h/o/r", "ssh://u:pw@h/o/r"):
        assert M._url_has_credential(bad)
    for ok in ("ssh://git@h/o/r", "git@h:o/r.git", "/srv/r.git", "https://h/o/r"):
        assert not M._url_has_credential(ok)

    def sh(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    sh("init", "-q", "-b", "main")
    sh("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    bare = tmp_path.parent / (tmp_path.name + "-b.git")
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    sh("remote", "add", "origin", str(bare))
    sh("push", "-q", "-u", "origin", "main")
    assert M._git_transfer(str(tmp_path)) is not None
    sh("remote", "set-url", "origin", "https://u:SECRET@example.test/o/r.git")
    assert M._git_transfer(str(tmp_path)) is None

    monkeypatch.setattr(M, "_git_transfer", lambda cwd: dict(GIT, url="https://u:SECRET@h/o/r"))
    assert env.run(W()) == 0
    assert "SECRET" not in env.out.getvalue() and "https://***@h/o/r" in env.out.getvalue()


def _status_rc(path):
    return subprocess.run(["git", "-C", str(path), "status"], capture_output=True).returncode


def test_move_1117_r1_a_failed_clone_goes_aside_through_the_worktree_aware_script(
    env, tmp_path, monkeypatch
):
    """#1117 x #1158: the clone-failed rename is `_aside_sh` (worktree move/repair), not `mv`."""
    _local_ssh(monkeypatch, tmp_path)
    bare, src = _repo_with_origin(tmp_path)
    seen = []
    real = M._aside_sh
    monkeypatch.setattr(M, "_aside_sh", lambda d, a: seen.append((d, a)) or real(d, a))
    t = tmp_path / "t"
    t.mkdir()
    g = {"url": str(bare), "branch": "main", "head": "f" * 40}  # a commit the remote lacks
    assert M._git_clone(env.cfg, "h", {"git": g, "tcwd": str(t)}) is False
    assert seen == [('"$t"', '"$t.cct-clone-failed.$$"')]
    assert t.is_dir() and list(t.iterdir()) == []
    assert any(x.name.startswith("t.cct-clone-failed.") for x in tmp_path.iterdir())


def test_move_r1_move_aside_keeps_the_linked_worktrees_of_a_repo_working(tmp_path, monkeypatch):
    repo, wt = _wt_repo(tmp_path)
    _local_sh(monkeypatch)
    aside = tmp_path / "repo.cct-moved-X"
    M._move_aside(None, "host-a", {"tcwd": str(repo), "aside": str(aside)})
    assert not repo.exists() and _status_rc(wt) == 0 and _status_rc(aside) == 0
    assert "feat" in _wt_git("-C", str(wt), "branch", "--show-current", cwd=tmp_path).stdout


def test_move_r1b_move_aside_of_a_linked_worktree_keeps_the_main_repo_link(tmp_path, monkeypatch):
    repo, wt = _wt_repo(tmp_path)
    _local_sh(monkeypatch)
    aside = tmp_path / "wt-feat.cct-moved-X"
    M._move_aside(None, "host-a", {"tcwd": str(wt), "aside": str(aside)})
    assert not wt.exists() and _status_rc(aside) == 0
    assert "prunable" not in _wt_git("worktree", "list", "--porcelain", cwd=repo).stdout


def test_move_r1c_move_aside_falls_back_to_mv_and_repair_for_a_locked_worktree(
    tmp_path, monkeypatch
):
    repo, wt = _wt_repo(tmp_path)
    _wt_git("worktree", "lock", str(wt), cwd=repo)  # `git worktree move` refuses a locked one
    _local_sh(monkeypatch)
    aside = tmp_path / "wt-feat.cct-moved-X"
    M._move_aside(None, "host-a", {"tcwd": str(wt), "aside": str(aside)})
    assert not wt.exists() and _status_rc(aside) == 0


def test_move_r1d_move_aside_plain_folder_and_existing_aside(tmp_path, monkeypatch):
    _local_sh(monkeypatch)
    (tmp_path / "d").mkdir()
    (tmp_path / "a").mkdir()
    with pytest.raises(
        CctError, match=r"could not move host-a:.* aside"
    ):  # never overwrite an existing aside
        M._move_aside(None, "host-a", {"tcwd": str(tmp_path / "d"), "aside": str(tmp_path / "a")})
    M._move_aside(None, "host-a", {"tcwd": str(tmp_path / "d"), "aside": str(tmp_path / "b")})
    assert (tmp_path / "b").is_dir() and not (tmp_path / "d").exists()


def test_move_r2_rsync_copy_leaves_worktree_admin_behind(tmp_path):
    repo, wt = _wt_repo(tmp_path)
    dst = tmp_path / "dst"
    (repo / "dirty.txt").write_text("x")
    assert M._git_transfer(str(repo)) is None  # the rsync path
    excl = [f"--exclude={e}" for e in (*M._never_copied(), *M.COPY_EXCLUDES)]
    subprocess.run(["rsync", "-a", *excl, f"{repo}/", f"{dst}/"], check=True)
    wt.rename(tmp_path / "wt.not-on-target")
    assert not (dst / ".git" / "worktrees").exists()
    _wt_git("checkout", "-q", "feat", cwd=dst)


def test_move_r2b_the_plan_names_linked_worktrees_and_the_copy_prunes_the_target(
    tmp_path, env, monkeypatch
):
    repo, wt = _wt_repo(tmp_path)
    assert M._linked_worktrees(str(wt)) == []  # a linked worktree has a .git file, not a root
    assert M._linked_worktrees(str(tmp_path)) == []  # not a repo at all
    assert M._linked_worktrees(str(repo)) == [str(wt)]
    p = {"no_copy": False, "git": dict(GIT), "merge": False, "cwd": str(repo)}
    (warn,) = [w for w in M._copy_warnings(dict(p, git=None)) if "linked git worktree" in w]
    assert str(wt) in warn and "uncommitted" in warn
    assert any(str(wt) in w for w in M._copy_warnings(p))  # the git-first path warns too
    monkeypatch.setattr(M, "_git_transfer", lambda cwd: None)
    q = {
        "cwd": str(repo), "tcwd": "/t/x", "jf_dsts": [], "no_copy": False, "merge": False,
        "git": None, "exclude": (),
    }  # fmt: skip
    M._copy_cwd(env.cfg, "host-a", q, env.out)
    assert any(c.endswith(f"{M._GIT} -C /t/x worktree prune") for c in env.log.sh)


# --- review-1216: #1159 shared folders in one fleet run, #1160 failed move after the aside, #1162
def _second_member(iso, env, cwd=None):
    cwd = cwd or env.cwd
    other = iso.name("mv2")
    uuid, _jf = iso.seed_transcript(cwd)
    iso.write_mapping(other, cwd=cwd, uuid=uuid, fleet="ff", model="haiku", account="b")
    return other


def _same_sha(env, monkeypatch):
    monkeypatch.setattr(M, "_sha256", lambda path: "ab")  # both members' transcripts "match"
    env.st.sha = "ab"


def _probes(monkeypatch, *answers):
    seq = list(answers)
    monkeypatch.setattr(
        M, "_probe_target_cwd", lambda cfg, host, tcwd: seq.pop(0) if len(seq) > 1 else seq[0]
    )


_ABSENT = {"exists": False, "dir": False, "git": False, "head": "", "dirty": 0}
_DIRTY = {"exists": True, "dir": True, "git": True, "head": "aa", "dirty": 3}
_PLAIN = {"exists": True, "dir": True, "git": False, "head": "", "dirty": 0}


@pytest.mark.parametrize("probe", [_DIRTY, _PLAIN])
def test_move_r3_fleet_members_sharing_a_folder_second_one_tops_up_the_first_copy(
    env, iso, monkeypatch, probe
):
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aa")
    other = _second_member(iso, env)
    _same_sha(env, monkeypatch)
    _probes(monkeypatch, _ABSENT, probe)  # B sees A's just-copied files
    assert env.run(W(), env.name, other, apply=True, force=True) == 0
    assert not any(c.startswith("[ ! -e") for c in env.log.sh)  # A's tree is never moved aside
    trees = [(r, kw) for r, kw in zip(env.log.rsync, env.log.rsync_kw) if r[2]]
    assert len(trees) == 2 and trees[1][1][1] is True  # B: an update-mode delta, no delete
    assert env.log.arch == [([env.name], False, "host-a"), ([other], False, "host-a")]


def test_move_r3_a_nested_cwd_is_topped_up_on_the_parents_copy(env, iso, monkeypatch, tmp_path):
    monkeypatch.setattr(M, "_git_head", lambda cwd: "aa")
    sub = tmp_path / "agent" / "sub"
    sub.mkdir()
    nested = _second_member(iso, env, str(sub))
    _same_sha(env, monkeypatch)
    _probes(monkeypatch, _ABSENT, _PLAIN)
    assert env.run(W(), env.name, nested, apply=True) == 0
    assert nested in env.out.getvalue() and not any(c.startswith("[ ! -e") for c in env.log.sh)


def test_move_r4_a_refused_name_costs_nothing_even_with_force(env, capsys):
    env.st.probe, env.st.pre_rc = "plain", 3  # target holds a folder; target refuses the name
    rc = env.run(W(live=True), apply=True, force=True)
    err = capsys.readouterr().err
    assert rc != 0 and env.log.kills == []
    assert not any(c.startswith("[ ! -e") for c in env.log.sh)  # NOT moved aside
    assert env.log.rsync == [] and "Nothing was stopped or moved" in err


@pytest.mark.parametrize("fail", ["rsync", "sha", "archive", "spawn", "kill"])
def test_move_r4_a_failure_after_the_aside_puts_the_folder_back(env, fail, capsys):
    env.st.probe = "plain"
    if fail == "rsync":
        env.st.rsync_rc = [0, 5]
    elif fail == "sha":
        env.st.sha = "0" * 64
    elif fail == "archive":
        env.st.arch_exc = [CctError("held", EXIT_FAILED)]
    elif fail == "spawn":
        env.st.spawn = [1]
    else:
        env.st.kill_rc = 1
    rc = env.run(W(live=True), apply=True, force=True)
    sh = env.log.sh
    aside = [i for i, c in enumerate(sh) if c.startswith("[ ! -e")]
    assert rc != 0 and len(aside) == 2  # the aside, then the put-back
    back = sh[aside[1]]
    assert f"mv {env.cwd} {env.cwd}.cct-move-failed-" in back and ".cct-moved-" in back
    assert "PUT BACK as it was" in env.out.getvalue()
    assert "Nothing was stopped or moved" not in capsys.readouterr().err


def test_move_r4_late_preflight_refusal_does_not_claim_nothing_was_copied(env, capsys):
    env.st.pre_rc = 3  # new target folder: nothing to aside, so the ask happens after the copy
    assert env.run(W(live=True), apply=True) != 0
    err = capsys.readouterr().err
    assert "Nothing was stopped (the folder copy already made" in err
    assert "Nothing was stopped or moved" not in err


def test_move_r4_put_back_that_fails_names_where_everything_is(env):
    env.st.probe, env.st.spawn, env.st.mv_rc = "plain", [1], 0
    real = M._sh

    def sh(cfg, host, cmd, timeout=120):
        r = real(cfg, host, cmd, timeout)
        if cmd.count("mv ") == 2:  # the put-back chain
            return CP([], 1, "", "no")
        return r

    M._sh = sh  # the fixture's monkeypatch restores M._sh at teardown
    assert env.run(W(live=True), apply=True, force=True) != 0
    text = env.out.getvalue()
    assert "putting" in text and "back FAILED" in text and ".cct-moved-" in text


def test_move_r4_a_target_of_unknown_state_keeps_the_aside(env):
    env.st.probe = "plain"
    env.st.arch_exc = []
    env.st.spawn = [9]  # claimed elsewhere ... the target may still be answering
    real_spawn = M._spawn_on_target

    def boom(cfg, world, host, p, args, sleep):
        raise M._TargetUnknownError("maybe live", EXIT_FAILED)

    M._spawn_on_target = boom
    try:
        assert env.run(W(live=True), apply=True, force=True) != 0
    finally:
        M._spawn_on_target = real_spawn
    assert len([c for c in env.log.sh if c.startswith("[ ! -e")]) == 1  # no put-back


def test_move_r5_preflight_catches_h_home_and_tilde_spellings(tmp_path):
    home = "/home/user"
    cwd = f"{home}/Agent/projects/demo-skills"
    units = tmp_path / "user"
    units.mkdir()
    (units / "marketing-aeo.service").write_text(
        "[Service]\nWorkingDirectory=%h/Agent/projects/demo-skills\n"
    )
    cron = (
        "REPO=$HOME/Agent/projects/demo-skills\n"
        "0 * * * * cd ~/Agent/projects/demo-skills && ./run.sh\n"
        "1 * * * * cd ${HOME}/Agent/projects/demo-skills/x\n"
        "# ~/Agent/projects/demo-skills commented out\n"
    )
    assert len(M._unit_hits(cwd, str(units), home)) == 1
    assert len(M._cron_hits(cwd, cron, home)) == 3


def test_move_r5_preflight_bounds_the_match_and_reads_dropins_and_other_unit_kinds(tmp_path):
    home = "/home/user"
    cwd = f"{home}/Agent/org/proj"
    units = tmp_path / "user"
    (units / "a.service.d").mkdir(parents=True)
    (units / "a.service.d" / "override.conf").write_text(
        "[Service]\nWorkingDirectory=%h/Agent/org/proj\n"
    )
    (units / "b.path").write_text(f"[Path]\nPathExists={cwd}/go\n")
    (units / "c.socket").write_text("[Socket]\nListenStream=$HOME/Agent/org/proj/s\n")
    (units / "d.service").write_text(
        f"WorkingDirectory={cwd}2\nExecStart=%h/Agent/org/proj-old/x\n"
    )
    (units / "e.service").write_text("ExecStart=/opt/home/user/Agent/org/proj/x\n")
    hits = M._unit_hits(cwd, str(units), home)
    assert [h.split()[3] for h in hits] == ["b.path", "c.socket", "a.service.d/override.conf"]
    assert M._cron_hits(cwd, "x ~/Agent/org/proj2\ny ~/Agent/org/proj.bak\n", home) == []


def test_move_r5_a_symlinked_cwd_is_matched_by_its_realpath_and_ports_compare_resolved(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert M._cron_hits(str(link), f"* * * * * cd {real}\n", str(tmp_path))
    ss = 'LISTEN 0 1 0.0.0.0:80 0.0.0.0:* users:(("n",pid=5,fd=3))\n'
    hits = M._port_hits(str(link), ss, lambda path: str(real) + "/web")
    assert len(hits) == 1


def test_move_r5_a_cwd_outside_home_only_matches_its_absolute_spelling():
    assert M._cwd_spellings("/srv/proj", "/home/user") == ["/srv/proj"]
    assert M._cron_hits("/srv/proj", "* * * * * cd /srv/proj\n", "/home/user")
    assert not M._cron_hits("/srv/proj", "* * * * * cd ~/proj\n", "/home/user")


def test_move_66_the_reply_waits_look_at_once_then_grow_to_the_old_budget():
    """P1 move: no fixed 42 s wait. A reply already in the pane is seen with no sleep at all, the
    waits then double up to REPLY_POLL_S, and they add up to the old 600 s budget exactly."""
    waits = list(M._reply_waits())
    assert waits[:7] == [0.0, 1.0, 2.0, 4.0, 8.0, 15.0, 15.0]
    assert sum(waits) == M.REPLY_BUDGET_S == 600.0 and max(waits) == M.REPLY_POLL_S
    assert 0 < waits[-1] <= M.REPLY_POLL_S  # the last step is cut to fit the budget


def test_move_67_an_unconfirmed_probe_with_the_reply_already_there_sleeps_not_at_all(
    env, monkeypatch
):
    """The slow moves: send rc 5 after its 8 s window. The fast path must cost no fake-clock time
    beyond the peek-until-up poll (the old code slept 15 s before its first look, twice)."""
    env.st.send = 5
    real = M.remote.run

    def rrun(cfg, host, args, **kw):
        if args[0] == "peek" and args[-2:] == ["60", "--full"]:
            nonce = _probe_msg(env).rsplit("moved-", 1)[1]
            return CP([], 0, f"you: moved-{nonce}\nagent: moved-{nonce}\n", "")
        return real(cfg, host, args, **kw)

    monkeypatch.setattr(M.remote, "run", rrun)
    clock = []
    M._verify(env.cfg, "host-a", env.name, clock.append)
    assert sum(clock) == 0 and M.REPLY_POLL_S not in clock


@pytest.mark.parametrize("still_up", [False, True])
def test_move_a_kill_that_stops_but_reports_an_error_says_the_source_is_down(
    env, monkeypatch, still_up
):
    world = W(live=True)

    def kill(_c, w, _n):
        w.live = still_up
        raise CctError("engine still running", EXIT_FAILED)

    monkeypatch.setattr(M, "remote_kill", kill)
    assert env.run(world, apply=True) == EXIT_FAILED
    assert ("was STOPPED here" in env.out.getvalue()) is not still_up
