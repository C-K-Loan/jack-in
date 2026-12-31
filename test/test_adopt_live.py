"""`cct adopt` refuses while the engine of that conversation still runs (fake /proc only)."""

import os
import pathlib
import re
import subprocess
import types

import conftest
import pytest

from cct import adopt, cli, lifecycle
from cct.errors import CctError
from cct.resolve import Resolution, SpawnArgs, World

UUID = "11111111-2222-3333-4444-555555555555"


class _Tmux:
    def __init__(self, out="", rc=0):
        self.out, self.rc = out, rc

    def run(self, *args):
        return subprocess.CompletedProcess(args, self.rc, self.out, "")


class _World:
    def __init__(self, out="", rc=0):
        self.tmux = _Tmux(out, rc)


def _proc(root, pid, argv, cwd, ppid=1):
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "stat").write_text(f"{pid} (a b) S {ppid} 0 0\n")
    (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
    os.symlink(cwd, d / "cwd")


@pytest.fixture
def box(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "self").mkdir()  # not a pid
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(adopt, "_PROC", str(proc))
    monkeypatch.setattr(adopt.mapping_mod, "load_all_listing", lambda cfg: {"mine": {}})
    return proc, str(work)


class _Cfg:
    def __init__(self, hook=None):
        self.hook = hook

    def test_hook(self, name):
        return self.hook


def _check(work, world=None, engine="claude", quit_it=False, hook=None, jf=""):
    adopt._refuse_running_engine(
        _Cfg(hook), world or _World(rc=1), engine, UUID, (work, ""), quit_it=quit_it, jf=jf
    )


def _find(work, world=None, engine="claude"):
    """The pid the refusal names, None when adopt may go on."""
    try:
        _check(work, world, engine)
    except CctError as e:
        return int(re.search(r"\(pid (\d+)\)", str(e))[1])
    return None


@pytest.mark.parametrize(
    "argv",
    [
        ["claude"],
        ["/opt/x/claude", "--continue"],
        ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"],
        ["/home/u/.local/share/claude/versions/2.1.0"],
    ],
)
def test_an_engine_in_the_folder_counts(box, argv):
    proc, work = box
    _proc(proc, 50, argv, work)
    assert _find(work) == 50


def test_an_engine_naming_the_uuid_counts_from_another_folder(box, tmp_path):
    proc, work = box
    _proc(proc, 60, ["codex", "resume", UUID], str(tmp_path))
    assert _find(work, engine="codex") == 60


def test_processes_that_cannot_be_this_conversation_do_not_count(box, tmp_path):
    proc, work = box
    _proc(proc, 70, ["claude"], str(tmp_path))  # another folder
    _proc(proc, 71, ["vim", "claude"], work, ppid=70)  # a file name, not the engine
    _proc(proc, 72, ["codex", "app-server"], work)
    (proc / "73").mkdir()  # vanished
    assert _find(work) is None
    assert _find(work, engine="codex") is None
    assert _find(work, engine="vibe") is None


def test_an_engine_under_a_cct_pane_is_left_to_the_ownership_check(box):
    proc, work = box
    _proc(proc, 80, ["bash"], work)
    _proc(proc, 81, ["claude"], work, ppid=80)
    _proc(proc, 90, ["bash"], work)
    _proc(proc, 91, ["claude"], work, ppid=90)
    assert _find(work, _World("80 mine\n")) == 91
    assert _find(work, _World("80 mine\n90 mine\njunk\n")) is None
    assert _find(work, _World("80 someone-elses\n")) == 81


def test_a_reparented_pty_engine_of_a_cct_session_is_left_out(box, monkeypatch):
    proc, work = box
    _proc(proc, 95, ["claude"], work)  # not under the pane any more
    monkeypatch.setattr(adopt.ptyhost, "extra_roots", lambda cfg, m, name: [95])
    assert _find(work, _World("80 mine\n")) is None


def _ps(monkeypatch, out="", rc=0, error=None):
    def run(argv, **kw):
        if error:
            raise error
        return subprocess.CompletedProcess(argv, rc, out, "")

    monkeypatch.setattr(adopt.subprocess, "run", run)
    monkeypatch.setattr(adopt, "_PROC", "/nonexistent-proc")


@pytest.mark.parametrize(
    "how", [{"rc": 1}, {"error": FileNotFoundError("ps")}, {"out": "PID PPID COMMAND\n"}]
)
def test_when_nothing_can_list_processes_it_refuses_until_the_user_says_so(box, monkeypatch, how):
    _ps(monkeypatch, **how)
    with pytest.raises(CctError, match="--i-quit-it"):
        _check(box[1])
    _check(box[1], quit_it=True)


def test_ps_stands_in_for_proc(box, monkeypatch):
    work = box[1]
    _ps(monkeypatch, out="  1 0 /sbin/init\n 40 1 claude\n")  # no folders: cannot tell
    with pytest.raises(CctError, match="cannot tell whether claude"):
        _check(work)
    _check(work, quit_it=True)
    _ps(monkeypatch, out=f" 40 1 claude --resume {UUID}\n")  # named: no override
    with pytest.raises(CctError, match="Quit it first"):
        _check(work, quit_it=True)
    _ps(monkeypatch, out=" 1 0 /sbin/init\n")
    _check(work)
    _ps(monkeypatch, out=" 80 1 bash\n 81 80 claude\n")  # a cct session's own engine
    _check(work, _World("80 mine\n"))


def test_an_unreadable_folder_is_unsure_for_our_own_process_only(box, monkeypatch):
    proc, work = box
    _proc(proc, 50, ["claude"], work)
    (proc / "50" / "cwd").unlink()
    with pytest.raises(CctError, match="--i-quit-it"):
        _check(work)
    monkeypatch.setattr(os, "getuid", lambda: -1)  # someone else's
    monkeypatch.setattr(adopt, "_ps_table", dict)
    _proc(proc, 1, ["init"], work)
    _check(work)


def test_an_unreadable_folder_of_a_vanished_process_is_skipped(box, monkeypatch):
    proc, work = box
    _proc(proc, 50, ["claude"], work)

    def gone(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(os, "readlink", gone)
    monkeypatch.setattr(os, "stat", gone)
    assert adopt._proc_entry(str(proc), "50") is None


def test_adopt_refuses_and_starts_nothing(iso, monkeypatch):
    uuid, _jf = iso.seed_transcript(iso.agent_root)
    started = []
    monkeypatch.setattr(adopt, "create_session", lambda *a, **k: started.append(a))
    _proc(pathlib.Path(iso.env["CCT_TEST_PROC"]), 50, ["claude"], iso.agent_root)
    with pytest.raises(CctError, match="Quit it first"):
        adopt.adopt(iso.cfg, World(iso.cfg), uuid, iso.name("late"))
    assert started == []


def test_the_flag_reaches_adopt(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(adopt, "adopt", lambda *a, **k: seen.append((a[2:], k)) or 0)
    assert cli.cmd_adopt(iso.cfg, ["u", "--as", "n", "--i-quit-it"]) == 0
    assert seen == [(("u", "n"), {"quit_it": True})]
    with pytest.raises(CctError, match="unknown argument '--quit'"):
        cli.cmd_adopt(iso.cfg, ["u", "--as", "n", "--quit"])


def test_the_suites_fake_process_tree_can_be_made_twice(tmp_path):
    assert conftest.fake_proc(str(tmp_path)) == conftest.fake_proc(str(tmp_path))


@pytest.mark.parametrize(
    ("argv", "engine", "seen"),
    [
        (
            ["node", "--no-warnings", "--enable-source-maps", "/x/claude-code/cli.js"],
            "claude",
            True,
        ),
        (["nodejs", "/x/claude-code/cli.js"], "claude", True),
        (["node", "-r", "x.js", "/x/claude-code/cli.js"], "claude", True),
        (["node", "build.js", "claude"], "claude", False),
        (["node", "/usr/bin/claude"], "claude", True),
        (["node", "--version"], "claude", False),
        (["claude", "app-server"], "claude", True),
        (["/x/codex", "-c", "a=b"], "codex", True),
        (["codex", "resume", "app-server"], "codex", True),
        (["codex", "-c", "a=b", "--json", "app-server"], "codex", False),
        (["node", "/x/codex", "app-server"], "codex", False),
    ],
)
def test_which_command_lines_are_the_engine(argv, engine, seen):
    assert adopt._is_engine(argv, engine) is seen


def test_ps_is_asked_for_whole_lines(monkeypatch):
    asked = []

    def run(argv, **kw):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(adopt.subprocess, "run", run)
    assert adopt._ps_table() == {}
    assert asked == [["ps", "-axww", "-o", "pid=,ppid=,command="]]


def test_a_fake_tree_never_judges_a_transcript_under_the_real_home(tmp_path, monkeypatch):
    home, out = tmp_path / "home", tmp_path / "out"
    home.mkdir()
    out.mkdir()
    monkeypatch.setattr(adopt.pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(home)))
    (out / "into-home").symlink_to(home / "t.jsonl")
    (home / "out-of-home").symlink_to(out / "t.jsonl")
    cfg = _Cfg("/fake")
    for jf in (home / "t.jsonl", out / "into-home", home / "out-of-home"):
        assert adopt._proc_root(cfg, str(jf)) == adopt._PROC
    assert adopt._proc_root(cfg, str(out / "t.jsonl")) == "/fake"
    assert adopt._proc_root(cfg, "") == adopt._PROC
    assert adopt._proc_root(_Cfg(), str(out / "t.jsonl")) == adopt._PROC

    def nobody(uid):
        raise KeyError(uid)

    monkeypatch.setattr(adopt.pwd, "getpwuid", nobody)
    assert adopt._proc_root(cfg, str(out / "t.jsonl")) == adopt._PROC


def test_the_refusal_sends_an_agent_to_the_user(box, monkeypatch):
    _ps(monkeypatch, rc=1)
    with pytest.raises(CctError, match="Only the user can know: ask them to quit it"):
        _check(box[1])


def test_guard_bind_looks_for_the_engine_and_the_open_file(iso, monkeypatch):
    uuid, jf = iso.seed_transcript(iso.agent_root)
    proc = pathlib.Path(iso.env["CCT_TEST_PROC"])
    world = World(iso.cfg)

    def bind(engine="claude", ident=uuid):
        adopt.guard_bind(
            iso.cfg, world, engine, ident, iso.agent_root, quit_it=False, verb="cct: 'x'"
        )

    bind()
    bind("dummy")
    bind("codex")  # no rollout of that id: only the process tree can say
    bind(ident=UUID)  # no transcript of that id either: the same
    os.symlink(jf, proc / "1" / "fd" / "3")
    with pytest.raises(CctError, match=r"cct: 'x': conversation .* is OPEN"):
        bind()
    (proc / "1" / "fd" / "3").unlink()
    _proc(proc, 50, ["claude"], iso.agent_root)
    with pytest.raises(CctError, match=r"cct: 'x': a claude process .pid 50."):
        bind()
    seen = []
    monkeypatch.setattr(adopt, "_codex_rollout_by_uuid", lambda cfg, u: (jf, iso.agent_root))
    monkeypatch.setattr(adopt, "_refuse_running_engine", lambda *a, **k: seen.append(k["jf"]))
    bind("codex")
    assert seen == [jf]


@pytest.mark.parametrize(
    ("mode", "uuid", "prev", "ident", "guarded"),
    [
        ("resume", UUID, {}, UUID, True),  # --id on a new name
        ("resume", UUID, {}, "", True),  # recovered from a title
        ("resume", UUID, {"uuid": "other"}, UUID, True),  # --id over another record
        ("resume", UUID, {"uuid": UUID}, UUID, False),
        ("resume", UUID, {"uuid": "now", "history": [{"uuid": UUID}]}, UUID, False),
        ("resume", UUID, {"uuid": "rolled-from"}, "", False),  # the name's own revive
        ("resume", "", {}, "", False),
        ("fresh", UUID, {}, UUID, False),
    ],
)
def test_only_a_new_binding_is_guarded(monkeypatch, mode, uuid, prev, ident, guarded):
    seen = []
    monkeypatch.setattr(adopt, "guard_bind", lambda *a, **k: seen.append(k))
    res = Resolution(name="n", mode=mode, uuid=uuid, cwd="/w")
    sa = SpawnArgs(id_uuid=ident, quit_it=True)
    lifecycle._refuse_bound_running(None, None, res, sa, prev, "claude", "/w")
    assert seen == ([{"quit_it": True, "verb": "cct: 'n'"}] if guarded else [])


def test_id_launch_and_preflight_are_refused_and_nothing_starts(iso):
    uuid, _jf = iso.seed_transcript(iso.agent_root)
    _proc(pathlib.Path(iso.env["CCT_TEST_PROC"]), 50, ["claude"], iso.agent_root)
    name = iso.name("bound")
    for extra in (["--detach"], ["--would-accept"]):
        r = iso.run(name, "--id", uuid, "--cwd", iso.agent_root, *extra)
        assert r.returncode != 0
        assert "Quit it first" in r.stderr
    assert not os.path.isfile(iso.mapping_path(name))


def test_i_quit_it_is_a_spawn_flag():
    assert cli.parse_spawn_args(["n", "--id", UUID, "--i-quit-it"]).quit_it is True


def test_guard_bind_also_looks_in_the_conversations_own_folder(iso, tmp_path):
    repo = iso.repo("ownfolder")
    uuid, _jf = iso.seed_transcript(repo)
    _proc(pathlib.Path(iso.env["CCT_TEST_PROC"]), 50, ["claude"], repo)
    with pytest.raises(CctError, match="pid 50"):
        adopt.guard_bind(
            iso.cfg, World(iso.cfg), "claude", uuid, str(tmp_path), quit_it=True, verb="x"
        )


def test_guard_bind_looks_in_the_codex_rollouts_folder(monkeypatch):
    seen = []
    monkeypatch.setattr(adopt, "_codex_rollout_by_uuid", lambda cfg, u: ("", "/own"))
    monkeypatch.setattr(adopt, "_refuse_running_engine", lambda *a, **k: seen.append(a[4]))
    adopt.guard_bind(None, None, "codex", UUID, "/new", quit_it=False, verb="x")
    assert seen == [("/new", "/own")]


def test_without_a_transcript_a_fake_tree_needs_a_state_dir_outside_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(adopt.pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(home)))
    cfg = _Cfg("/fake")
    outside = str(tmp_path / "elsewhere")
    cfg.cct_dir = str(home / ".cct")  # a real cct lives in the home
    assert adopt._proc_root(cfg, "", outside) == adopt._PROC
    cfg.cct_dir = str(tmp_path / "state")
    assert adopt._proc_root(cfg, "", outside) == "/fake"
    assert adopt._proc_root(cfg, "", str(home / "proj")) == adopt._PROC
