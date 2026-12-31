"""`cct adopt --self`: the claimed id is checked against the engine above (fake /proc only)."""

from __future__ import annotations

import os
import socket
import subprocess
import time
import types

import pytest

from cct import adopt, adoptself, cli, lifecycle, mapping, membership, privacy, transcripts
from cct.config import Config
from cct.errors import CctError

UUID = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
ENGINE, CALLER = 4_000_001, os.getpid()


class _Tmux:
    def __init__(self):
        self.calls, self.panes, self.rc = [], f"{ENGINE}\n", 0
        self.roots, self.rename_rc = "", 0

    def run(self, *args):
        self.calls.append(args)
        if args[:2] == ("list-panes", "-a"):
            return subprocess.CompletedProcess(args, 0, self.roots, "")
        rc = self.rename_rc if args[0] == "rename-session" else self.rc
        return subprocess.CompletedProcess(args, rc, self.panes, "")


class _World:
    def __init__(self, cfg):
        self.cfg, self.tmux, self.live = cfg, _Tmux(), set()

    def mapping(self, name):
        return mapping.load(self.cfg, name)

    def has_live(self, name):
        return name in self.live


class Box:
    def __init__(self, iso, tmp_path, monkeypatch):
        self.proc, self.work = tmp_path / "proc", tmp_path / "work"
        self.work.mkdir()
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        self.boot("boot-1")
        monkeypatch.setattr(adopt, "_proc_root", lambda cfg, jf, cwd="": str(self.proc))
        self.cfg = Config.from_env({**iso.env, "CLAUDE_CODE_SESSION_ID": UUID})
        self.world = _World(self.cfg)
        self.verdict = ("", lifecycle.SELF_BARE)
        monkeypatch.setattr(lifecycle, "self_session_id", lambda cfg, world: self.verdict)
        self.spawn(ENGINE, ["claude"])
        self.spawn(CALLER, ["python3", "cct"], ppid=ENGINE)
        self.transcript = self.write_transcript(str(self.work))

    def boot(self, ident):
        (self.proc / "sys/kernel/random/boot_id").write_text(ident + "\n")

    def spawn(self, pid, argv, ppid=1, start="77"):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / "stat").write_text(f"{pid} (a b) S {ppid} " + "0 " * 17 + f"{start} 0\n")
        (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
        if not (d / "cwd").is_symlink():
            os.symlink(self.work, d / "cwd")

    def write_transcript(self, cwd):
        d = os.path.join(self.cfg.claude_dir, "projects", transcripts.encode(cwd))
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{UUID}.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        return path

    def run(self, name="me", fleet=""):
        return adoptself.adopt_self(self.cfg, self.world, name, fleet)


@pytest.fixture
def box(iso, tmp_path, monkeypatch):
    return Box(iso, tmp_path, monkeypatch)


def test_outside_tmux_the_conversation_is_saved_with_its_claim(box, capsys, monkeypatch):
    monkeypatch.chdir(box.cfg.claude_dir)  # the caller moved: the ENGINE's folder counts
    assert box.run() == 0
    assert "saved: 'me'" in capsys.readouterr().out
    m = mapping.load(box.cfg, "me")
    assert (m["uuid"], m["engine"], m["cwd"]) == (UUID, "claude", str(box.work))
    assert m["claim"] == {
        "by": "self",
        "pid": ENGINE,
        "start": "77",
        "boot": "boot-1",
        "host": box.cfg.host_label,
    }
    assert box.world.tmux.calls == []


def test_inside_tmux_the_session_joins_and_the_rename_is_said(box, capsys):
    box.verdict = ("old", lifecycle.SELF_RESOLVED)
    assert box.run() == 0
    out = capsys.readouterr().out
    assert "'old' is now 'me'" in out and "joined" in out
    assert box.world.tmux.calls[-1] == ("rename-session", "-t", "=old", "me")
    assert box.world.tmux.calls[0][:2] == ("list-panes", "-s")


def test_a_session_that_already_has_the_name_is_not_renamed(box):
    box.verdict = ("me", lifecycle.SELF_RESOLVED)
    box.world.live = {"me"}
    assert box.run() == 0
    assert [c[0] for c in box.world.tmux.calls] == ["list-panes"]


def _refused(box, words, **kv):
    with pytest.raises(CctError, match=words):
        box.run(**kv)
    assert mapping.load(box.cfg, kv.get("name", "me")) is None


@pytest.mark.parametrize(
    ("argv", "words"),
    [
        (["codex", "app-server"], "app-server"),
        (["opencode"], "opencode gives no session id"),
        (["bash"], "no claude or codex process"),
        (["claude", "--resume", OTHER], "another conversation"),
        (["claude", "--resume", "some title"], "another conversation"),
    ],
)
def test_the_nearest_engine_above_decides(box, argv, words):
    box.spawn(ENGINE, argv)
    _refused(box, words)


def test_an_engine_started_on_this_conversation_passes(box):
    box.spawn(ENGINE, ["claude", "--resume", UUID, ""])
    assert box.run() == 0


def test_codex_reads_its_own_variable_and_rollout(box, monkeypatch):
    box.spawn(ENGINE, ["codex"])
    _refused(box, "no CODEX_THREAD_ID")  # claude's variable is not read under codex
    box.cfg.env["CODEX_THREAD_ID"] = UUID
    seen = {"own": "/elsewhere"}
    monkeypatch.setattr(
        adopt, "_codex_rollout_by_uuid", lambda cfg, u: (box.transcript, seen["own"])
    )
    _refused(box, "no transcript")
    seen["own"] = str(box.work)
    assert box.run() == 0
    assert mapping.load(box.cfg, "me")["engine"] == "codex"


def test_the_transcript_must_be_this_folders_and_fresh(box):
    old = time.time() - 3600
    os.utime(box.transcript, (old, old))
    _refused(box, "not written in the last")
    os.unlink(box.transcript)
    box.write_transcript("/elsewhere")
    _refused(box, "no transcript")


def test_an_unsure_identity_refuses(box):
    box.verdict = ("", lifecycle.SELF_UNKNOWN)
    _refused(box, "cannot tell which session")


@pytest.mark.parametrize(("panes", "rc"), [("123\n", 0), ("", 1)])
def test_in_tmux_the_engine_must_be_in_the_callers_pane(box, panes, rc):
    box.verdict = ("old", lifecycle.SELF_RESOLVED)
    box.world.tmux.panes, box.world.tmux.rc = panes, rc
    _refused(box, "does not run in this pane")


def test_a_session_that_has_a_record_is_not_recorded_twice(box):
    mapping.upsert(box.cfg, "old", cwd=str(box.work))
    box.verdict = ("old", lifecycle.SELF_RESOLVED)
    _refused(box, "already 'old'")


def test_owned_conversations_and_taken_names_refuse(box):
    box.world.live = {"me"}
    _refused(box, "is taken")
    box.world.live = set()
    mapping.upsert(box.cfg, "first", cwd=str(box.work), uuid=UUID)
    _refused(box, "already 'first'")


def test_a_fleet_passes_the_spawn_rule(box, monkeypatch):
    asked = []

    def judge(cfg, cmd, name, old, new):
        asked.append((name, old, new))
        if new == "closed":
            raise CctError("only the human", 2)

    monkeypatch.setattr(membership, "check_agent", judge)
    monkeypatch.setattr(lifecycle, "_proven_fleet", lambda cfg: "")
    _refused(box, "only the human", fleet="closed")
    assert box.run(fleet="open") == 0
    assert asked == [("me", "", "closed"), ("me", "", "open")]
    assert mapping.load(box.cfg, "me")["fleet"] == "open"


def _claimed(box, **over):
    claim = {"by": "self", "pid": ENGINE, "start": "77", "boot": "boot-1", **over}
    claim.setdefault("host", socket.gethostname())
    return {"claim": claim, "cwd": str(box.work), "engine": "claude", "uuid": UUID}


def _claimant(box, prev, quit_it=False):
    adoptself.refuse_claimant_running(box.cfg, box.world, prev, quit_it=quit_it, verb="cct: 'me'")


def test_a_launch_waits_for_the_claiming_process_to_quit(box):
    with pytest.raises(CctError, match="still running"):
        _claimant(box, _claimed(box), quit_it=True)
    _claimant(box, _claimed(box, start="1"))  # the pid was reused
    _claimant(box, _claimed(box, pid=5))  # gone
    box.boot("boot-2")
    _claimant(box, _claimed(box))  # rebooted


@pytest.mark.parametrize("lost", ["boot", "start"])
def test_what_cannot_be_told_needs_the_users_word(box, lost):
    if lost == "boot":
        os.unlink(box.proc / "sys/kernel/random/boot_id")
    else:
        (box.proc / str(ENGINE) / "stat").write_text(f"{ENGINE} (a) S 1\n")
    prev = _claimed(box, pid=5 if lost == "boot" else ENGINE)  # without it: gone, or unreadable
    with pytest.raises(CctError, match="cannot tell"):
        _claimant(box, prev)
    _claimant(box, prev, quit_it=True)


def test_a_claimed_record_is_a_first_bind_until_proven(box, monkeypatch):
    seen = []
    monkeypatch.setattr(adoptself, "refuse_claimant_running", lambda *a, **k: seen.append("pid"))
    monkeypatch.setattr(adopt, "guard_bind", lambda *a, **k: seen.append("bind"))
    res = types.SimpleNamespace(mode="resume", uuid=UUID, name="me")
    sa = types.SimpleNamespace(id_uuid="", quit_it=False)

    def launch(prev):
        lifecycle._refuse_bound_running(box.cfg, box.world, res, sa, prev, "claude", "/w")

    launch({"uuid": UUID})
    assert seen == []
    launch(_claimed(box))
    assert seen == ["pid", "bind"]
    seen.clear()
    launch({})  # a name that holds no conversation: adopt's guard alone, no claimant to judge
    assert seen == ["bind"]


@pytest.mark.parametrize(("status", "kept"), [("resumed", False), ("none", True)])
def test_the_first_good_resume_ends_the_claim(box, monkeypatch, status, kept):
    from cct import rename

    box.run()
    mapping.set_fields(box.cfg, "me", resume_status=status)
    box.world.tmux.has_session = lambda name: True
    box.world.tmux.capture_pane = lambda name: ""
    monkeypatch.setattr(rename, "_pane_takes_keys", lambda *a: True)
    dialog = types.SimpleNamespace(failed=lambda: False, blocker="")
    monkeypatch.setattr(lifecycle, "_StartDialog", lambda *a, **k: dialog)
    lifecycle.rename_when_ready(box.cfg, box.world, "me", dialog_only=True)
    assert bool(mapping.load(box.cfg, "me").get("claim")) is kept


def test_a_claimant_inside_a_cct_session_does_not_block_its_own_restart(box):
    box.run()
    pane = 4_000_003
    box.spawn(pane, ["bash"])
    box.spawn(ENGINE, ["claude"], ppid=pane)
    box.world.tmux.roots = f"{pane} me\n"
    _claimant(box, _claimed(box))
    box.world.tmux.roots = f"{pane} not-a-record\n"
    with pytest.raises(CctError, match="still running"):
        _claimant(box, _claimed(box))


def test_a_claim_from_another_host_needs_the_users_word(box):
    with pytest.raises(CctError, match="cannot tell"):
        _claimant(box, _claimed(box, host="elsewhere"))
    _claimant(box, _claimed(box, host="elsewhere"), quit_it=True)


def test_a_second_pane_refuses(box):
    box.verdict = ("old", lifecycle.SELF_RESOLVED)
    box.world.tmux.panes = f"{ENGINE}\n5\n"
    _refused(box, f"more panes.*cct adopt {UUID} --as me")


def test_a_failed_rename_records_nothing(box, capsys):
    box.verdict = ("old", lifecycle.SELF_RESOLVED)
    box.world.tmux.rename_rc = 1
    _refused(box, "could not rename")
    assert "joined" not in capsys.readouterr().out


def test_an_engine_started_by_another_engine_refuses(box):
    box.spawn(4_000_004, ["claude"])
    box.spawn(4_000_005, ["bash"], ppid=4_000_004)
    box.spawn(ENGINE, ["claude"], ppid=4_000_005)
    _refused(box, "started by another engine")


def test_a_node_shim_over_the_engines_binary_is_one_engine(box):
    box.spawn(4_000_004, ["node", "/opt/bin/claude", "-c"])
    box.spawn(ENGINE, ["claude", "-c"], ppid=4_000_004)
    assert box.run() == 0


def test_resume_by_title_with_equals_is_another_conversation(box):
    box.spawn(ENGINE, ["claude", "--resume=old-talk"])
    _refused(box, f"another conversation.*cct adopt {UUID} --as me")


def test_private_fleets_make_the_fleet_required(box, monkeypatch):
    monkeypatch.setattr(privacy, "private_fleets", lambda cfg: frozenset({"p"}))
    _refused(box, "add --fleet")
    monkeypatch.setattr(membership, "check_agent", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_proven_fleet", lambda cfg: "")
    assert box.run(fleet="p") == 0


def test_a_lost_private_list_makes_the_fleet_required(box, monkeypatch):
    monkeypatch.setattr(privacy, "private_fleets", lambda cfg: frozenset())
    monkeypatch.setattr(privacy, "undecided", lambda cfg: True)
    _refused(box, "add --fleet")


def test_a_claimed_record_gets_a_titler_on_a_plain_resume(box, monkeypatch):
    spawned = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append(argv))
    eng = types.SimpleNamespace(name="claude", set_title_line="/rename {name}", trust_prompt="")
    sa = types.SimpleNamespace(brief="")

    def resume():
        lifecycle._spawn_titler(box.cfg, "me", False, "resumed", eng, sa)

    resume()
    assert spawned == []
    box.run()
    resume()
    assert len(spawned) == 1


def test_the_plain_adopt_command_line_still_takes_i_quit_it(box, monkeypatch):
    got = []

    def fake(cfg, world, target, name, quit_it):
        got.append((target, name, quit_it))
        return 0

    monkeypatch.setattr(adopt, "adopt", fake)
    assert cli.cmd_adopt(box.cfg, [UUID, "--as", "me", "--i-quit-it"]) == 0
    assert cli.cmd_adopt(box.cfg, [UUID, "--as", "me"]) == 0
    assert got == [(UUID, "me", True), (UUID, "me", False)]


def test_the_command_line(box, monkeypatch):
    got = []
    monkeypatch.setattr(adoptself, "adopt_self", lambda cfg, world, *a: got.append(a) or 0)
    assert cli.cmd_adopt(box.cfg, ["--self", "--as", "me", "--fleet", "f"]) == 0
    assert got == [("me", "f")]
    for bad in (["--self", "--as", "me", "--i-quit-it"], [UUID, "--as", "me", "--fleet", "f"]):
        with pytest.raises(CctError, match="unknown argument"):
            cli.cmd_adopt(box.cfg, bad)
