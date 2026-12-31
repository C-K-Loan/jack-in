"""`cct uninstall`: a temp HOME, fake processes, no real unit manager. Nothing is ever deleted."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import time

import pytest

from cct import adopt, cli, isolation, outboxtimer, secretprov, uninstall
from cct.config import Config
from cct.errors import CctError

GUARD = "/usr/bin/python3 /home/x/.cct/hooks/killguard-0123abcd.py"
THEIRS = {"matcher": "Bash", "hooks": [{"type": "command", "command": "their-check"}]}
OURS = {"matcher": "Bash", "hooks": [{"type": "command", "command": GUARD}]}


class _World:
    def __init__(self):
        self.live = set()

    def has_live(self, name):
        return name in self.live


_PROGRAM_ROOT = uninstall.program_root  # the real ones; Box replaces them
_PASSWD_HOME = uninstall._passwd_home


class Box:
    def __init__(self, iso, tmp_path, monkeypatch):
        self.home, self.proc = tmp_path / "home", tmp_path / "proc"
        self.proc.mkdir()
        self.process(os.getpid(), ["python3", "cct", "uninstall"])
        self.checkout = tmp_path / "checkout"
        (self.checkout / "libexec").mkdir(parents=True)
        (self.checkout / "libexec" / "xclip").write_text("shim")
        monkeypatch.setattr(uninstall, "program_root", lambda: str(self.checkout))
        monkeypatch.setattr(adopt, "_PROC", str(self.proc))
        monkeypatch.setattr(adopt, "_ps_table", dict)
        monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
        monkeypatch.setattr(isolation, "_audit", lambda cfg, row: None)
        self.units, self.off, self.disable_rc = [], set(), 0
        monkeypatch.setattr(outboxtimer, "_systemctl", self.systemctl)
        monkeypatch.setattr(uninstall, "_passwd_home", lambda: str(self.home))
        monkeypatch.setattr(secretprov, "own_home", lambda: str(self.home))
        monkeypatch.setattr(uninstall, "World", lambda cfg: self.world)
        env = {**iso.env, "HOME": str(self.home), "CCT_DIR": str(tmp_path / "callers-own")}
        env.pop("CCT_PROFILE", None)
        self.cfg = Config.from_env(env)
        self.world = _World()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "systemctl").chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def systemctl(self, cfg, *args):
        self.units.append(args)
        if args[0] == "is-enabled":
            return int(args[-1] in self.off)
        return self.disable_rc if args[0] == "disable" else 0

    def process(self, pid, argv, ppid=1):
        d = self.proc / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} (p) S {ppid} 0\n")
        (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
        os.symlink("/", d / "cwd")

    def write(self, rel, data, mode=0o644):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2))
        path.chmod(mode)
        return path

    def fill(self):
        """An account with every trace of cct, and things of the user's beside each."""
        self.write(".cct/config", "CCT_HUMAN=me\n", 0o600)
        self.write(".cct/sessions/a.json", "{}")
        self.write(
            ".claude/settings.json", {"a": 1, "hooks": {"PreToolUse": [THEIRS, OURS]}}, 0o640
        )
        self.write("dotfiles/b.json", {"hooks": {"PreToolUse": [OURS, THEIRS]}})
        (self.home / ".claude-b").mkdir()
        os.symlink(self.home / "dotfiles/b.json", self.home / ".claude-b/settings.json")
        cct = {"command": "cct", "args": ["mcp"]}
        self.write(".claude.json", {"k": "secret", "mcpServers": {"x": {}, "cct": cct}}, 0o600)
        self.write(
            ".config/systemd/user/cct-outbox.timer",
            "[Timer]\n# cct\n[Install]\nWantedBy=timers.target\n",
        )
        self.write(".config/systemd/user/cct-outbox.service", "[Service]\nExecStart=cct x\n")
        self.write(".config/systemd/user/cct-mine.service", "[Service]\nExecStart=other\n")
        keys = f"source-file -q {self.home}/.cct/tmux-keys.conf"
        self.write(".tmux.conf", f"set -g mouse on\n{keys}\nbind x kill-pane\n")
        (self.home / ".local/bin").mkdir(parents=True)
        os.symlink(self.checkout / "libexec/xclip", self.home / ".local/bin/xclip")
        os.symlink("/bin/true", self.home / ".local/bin/other")

    def run(self, *argv):
        out = io.StringIO()
        assert uninstall.command(self.cfg, list(argv), out) == 0
        return out.getvalue()

    def tree(self):
        seen = {}
        for root, dirs, files in os.walk(self.home):
            dirs[:] = [d for d in dirs if not d.startswith(".cct-removed-")]
            for name in (*dirs, *files):
                path = os.path.join(root, name)
                rel = os.path.relpath(path, self.home)
                st = os.lstat(path)
                if stat.S_ISLNK(st.st_mode):
                    seen[rel] = os.readlink(path)
                elif stat.S_ISREG(st.st_mode):
                    with open(path, "rb") as fh:
                        seen[rel] = (fh.read(), stat.S_IMODE(st.st_mode))
        return seen

    def aside(self):
        (found,) = self.home.glob(".cct-removed-*")
        return found

    def restore(self, rc=0):
        script = self.aside() / "RESTORE.txt"
        r = subprocess.run(
            ["sh", str(script)], capture_output=True, text=True, env={"PATH": self.path}
        )
        assert r.returncode == rc, r.stderr
        return r.stdout + r.stderr


@pytest.fixture
def box(iso, tmp_path, monkeypatch):
    return Box(iso, tmp_path, monkeypatch)


def test_without_apply_it_lists_and_changes_nothing(box):
    box.fill()
    before = box.tree()
    out = box.run()
    for words in ("kill-guard hook", "MCP server 'cct'", "cct-outbox.timer", "xclip", "kept "):
        assert words in out
    assert "cct-mine" not in out and box.tree() == before
    assert not list(box.home.glob(".cct-removed-*"))


def test_apply_moves_or_copies_everything_and_restore_gives_it_back(box):
    box.fill()
    before = box.tree()
    assert "To undo: sh" in box.run("--apply")
    aside = box.aside()
    assert stat.S_IMODE(aside.stat().st_mode) == 0o700
    now = box.tree()
    held = {
        data
        for p in aside.rglob("*")
        if p.is_file() and not p.is_symlink()
        for data in [p.read_bytes()]
    }
    for rel, was in before.items():
        if isinstance(was, tuple):  # same place, moved aside, or edited with its copy kept
            assert now.get(rel) == was or was[0] in held, rel
    left = json.loads(now[".claude/settings.json"][0])
    assert left == {"a": 1, "hooks": {"PreToolUse": [THEIRS]}}
    assert now[".claude/settings.json"][1] == 0o640
    assert json.loads(now["dotfiles/b.json"][0])["hooks"]["PreToolUse"] == [THEIRS]
    assert now[".claude-b/settings.json"] == before[".claude-b/settings.json"]  # still a link
    assert json.loads(now[".claude.json"][0]) == {"k": "secret", "mcpServers": {"x": {}}}
    assert b"tmux-keys" not in now[".tmux.conf"][0] and b"mouse on" in now[".tmux.conf"][0]
    assert ".local/bin/xclip" not in now and ".local/bin/other" in now
    assert not (box.home / ".cct").exists()
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (aside / "edited").iterdir())
    assert ("disable", "--now") in [u[:2] for u in box.units]
    box.restore()
    assert box.tree() == before


def test_a_run_cut_off_at_any_step_is_undone_by_restore(box, monkeypatch):
    real = uninstall.Aside.note

    class Cut(Exception):
        pass

    box.fill()
    before = box.tree()
    at, after = 1, False
    while True:
        calls = []

        def note(self, command, calls=calls, at=at, after=after):
            calls.append(command)
            if len(calls) == at and not after:
                raise Cut  # before the undo of step `at` is written: the step did not run
            real(self, command)
            if len(calls) == at:
                raise Cut  # its undo is written, the step has not run yet

        monkeypatch.setattr(uninstall.Aside, "note", note)
        try:
            box.run("--apply")
            break
        except Cut:
            box.restore()
            assert box.tree() == before, (at, after)
            os.rename(box.aside(), box.home.parent / f"cut-{at}-{after}")
        at, after = (at, True) if not after else (at + 1, False)
    assert at > 8


def test_an_idle_agent_and_a_harmless_process_do_not_block(box, monkeypatch):
    box.fill()
    monkeypatch.setattr(uninstall, "cfg_names", lambda cfg: ["a"])
    box.process(4_000_002, ["vim", "notes"])
    box.run("--apply")


def test_a_unit_manager_that_says_no_does_not_stop_the_restore(box):
    box.fill()
    before = box.tree()
    box.run("--apply")
    (box.home.parent / "bin" / "systemctl").write_text("#!/bin/sh\nexit 1\n")
    box.restore()
    assert box.tree() == before


def test_units_that_were_off_are_not_enabled_again(box):
    box.write(".config/systemd/user/cct-x.service", "[Service]\nExecStart=cct x\n[Install]\n")
    box.off = {"cct-x.service"}
    box.run("--apply")
    assert "enable" not in (box.aside() / "RESTORE.txt").read_text()


def test_a_second_run_finds_nothing(box):
    box.fill()
    box.run("--apply")
    assert "nothing of cct's to remove" in box.run("--apply")


def _refused(box, words):
    before = box.tree()
    with pytest.raises(CctError, match=words):
        box.run("--apply")
    assert box.tree() == before and not list(box.home.glob(".cct-removed-*"))


def test_only_the_human_applies(box, monkeypatch):
    box.fill()
    rows = []
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "an agent")
    monkeypatch.setattr(isolation, "_audit", lambda cfg, row: rows.append(row["verdict"]))
    _refused(box, "only the human")
    assert rows == ["refused"]


def test_a_live_agent_refuses(box, monkeypatch):
    box.fill()
    monkeypatch.setattr(uninstall, "cfg_names", lambda cfg: ["a"])
    box.world.live = {"a"}
    _refused(box, "agent 'a' is running")


@pytest.mark.parametrize(
    "argv",
    [
        ["claude"],
        ["cct-daemon"],
        ["python3", "-m", "cct.outbox"],
        ["python3", "/srv/dash/app.py"],
        ["/opt/cct", "relay"],
        ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"],
    ],
)
def test_a_running_reader_or_writer_refuses(box, argv):
    box.fill()
    box.process(4_000_002, argv)
    _refused(box, "is running; (stop|quit) it first")


def test_processes_that_cannot_be_listed_refuse(box, monkeypatch):
    box.fill()
    monkeypatch.setattr(adopt, "_processes", lambda root: {})
    _refused(box, "cannot be listed")


def test_something_that_starts_during_the_run_stops_before_the_state(box, monkeypatch):
    box.fill()
    answers = iter(["", "process 9 (cct-dash) is running; stop it first"])
    monkeypatch.setattr(uninstall, "busy", lambda cfg, states: next(answers))
    with pytest.raises(CctError, match=r"(?s)stopped before the state folder.*RESTORE\.txt"):
        box.run("--apply")
    assert (box.home / ".cct").is_dir()


@pytest.mark.parametrize(
    ("settings", "words"),
    [
        ("{not json", "cannot be read as JSON"),
        (
            {"hooks": {"PreToolUse": [{"hooks": OURS["hooks"] + THEIRS["hooks"]}]}},
            "remove it by hand",
        ),
    ],
)
def test_a_hook_that_cannot_come_out_stops_everything(box, settings, words):
    box.fill()
    box.write(".claude/settings.json", settings)
    _refused(box, words)


def test_a_file_without_the_expected_shape_is_refused():
    with pytest.raises(CctError, match="does not hold an object"):
        uninstall.strip_hook(b"[]")
    with pytest.raises(CctError, match="hook out"):
        uninstall.strip_hook(b"{}")
    with pytest.raises(CctError, match="MCP entry"):
        uninstall.strip_mcp(b'{"a": 1}')


def test_the_only_member_and_the_last_member_come_out():
    one = json.dumps({"mcpServers": {"cct": {}}}).encode()
    assert json.loads(uninstall.strip_mcp(one)) == {"mcpServers": {}}
    last = json.dumps({"mcpServers": {"cct": {}, "y": 1}}).encode()
    assert json.loads(uninstall.strip_mcp(last)) == {"mcpServers": {"y": 1}}


def test_a_file_that_changes_while_it_is_edited_is_left(box, tmp_path, monkeypatch):
    stamp = time.gmtime(0)  # the folder is named by the second: both must fall in the same one
    monkeypatch.setattr(uninstall.time, "gmtime", lambda *_a: stamp)
    path = box.write("f.json", "one")
    aside = uninstall.Aside(box.home)

    def change(data):
        path.write_text("two")  # another writer, between the read and the replace
        return data + b"!"

    with pytest.raises(CctError, match="changed while"):
        aside.edit(path, change)
    assert path.read_text() == "two"
    with pytest.raises(CctError, match="exists"):
        uninstall.Aside(box.home)


def test_a_foreign_mcp_server_is_listed_and_left(box):
    box.write(".claude.json", {"mcpServers": {"cct": {"command": "/opt/else"}}})
    out = box.run()
    assert "runs something else" in out and "nothing of cct's" in out


def test_the_state_folder_the_accounts_config_names_moves_too(box):
    other = box.home / "data" / "cct"
    box.write(".cct/config", f"# x\nCCT_DIR={other}\n")
    box.write("data/cct/bus.log", "line\n")
    assert str(other) in box.run()


@pytest.mark.parametrize(
    ("make", "words"),
    [
        ("link", "is a link"),
        ("home", "is your home or above"),
        ("strange", "does not look like"),
        ("mount", "mount point"),
    ],
)
def test_a_state_folder_that_is_not_safe_is_not_moved(box, monkeypatch, make, words):
    box.home.mkdir(exist_ok=True)
    if make == "link":
        (box.home / "real").mkdir()
        os.symlink(box.home / "real", box.home / ".cct")
    elif make == "home":
        box.write(".cct/config", f"CCT_DIR={box.home}\n")
    else:
        box.write(".cct/notes" if make == "strange" else ".cct/config", "x\n")
    monkeypatch.setattr(os.path, "ismount", lambda p: make == "mount")
    with pytest.raises(CctError, match=words):
        box.run()


def test_the_program_file_of_this_cct_is_moved_last(box, monkeypatch):
    program = box.write(".local/bin/cct", "zipapp", 0o755)
    monkeypatch.setattr(uninstall, "program_root", lambda: os.path.realpath(program))
    before = box.tree()
    box.run("--apply")
    assert not program.exists()
    box.restore()
    assert box.tree() == before


def test_the_command_line(box, monkeypatch):
    got = []
    monkeypatch.setattr(uninstall, "command", lambda cfg, argv: got.append(argv) or 0)
    assert cli.cmd_uninstall(box.cfg, []) == 0 and got == [[]]


def test_the_program_root_holds_the_package():
    assert os.path.isfile(os.path.join(_PROGRAM_ROOT(), "cct", "uninstall.py"))


def test_the_home_is_the_passwd_entrys():
    assert os.path.isabs(_PASSWD_HOME())


def test_an_unknown_argument_is_refused(box):
    with pytest.raises(CctError, match="usage"):
        uninstall.command(box.cfg, ["--force"])


def test_restore_keeps_a_file_that_was_changed_after_the_uninstall(box):
    box.fill()
    before = box.tree()
    box.run("--apply")
    newer = '{"k": "written after"}'
    (box.home / ".claude.json").write_text(newer)
    said = box.restore()
    assert "was changed after the uninstall" in said
    (kept,) = (box.aside() / "replaced").iterdir()
    assert kept.read_text() == newer and box.tree() == before


def test_restore_stops_when_the_moved_folder_exists_again(box):
    box.fill()
    box.run("--apply")
    box.write(".cct/config", "new\n")
    assert "exists again" in box.restore(rc=1)
    assert [p.name for p in (box.home / ".cct").iterdir()] == ["config"]
    assert list((box.aside() / "state").iterdir())


def test_restore_does_not_make_a_link_over_a_new_file(box):
    box.fill()
    box.run("--apply")
    box.write(".local/bin/xclip", "theirs")
    assert "the link is not made" in box.restore(rc=1)


@pytest.mark.parametrize("ascii_", [True, False])
def test_a_key_written_any_way_stays_once(ascii_):
    data = {"mcpServers": {"cct": {}, "caf\u00e9": {"a": 1}}}
    for doc in (data, {"mcpServers": dict(reversed(list(data["mcpServers"].items())))}):
        out = uninstall.strip_mcp(json.dumps(doc, ensure_ascii=ascii_).encode())
        assert json.loads(out) == {"mcpServers": {"caf\u00e9": {"a": 1}}}
        assert out.count(b"caf") == 1


def test_duplicate_keys_and_an_edit_that_changes_more_are_refused(monkeypatch):
    with pytest.raises(CctError, match="duplicate key"):
        uninstall.strip_mcp(b'{"mcpServers": {"cct": 1, "cct": 2}}')
    monkeypatch.setattr(uninstall, "_without", lambda text, spans, drop: text)
    with pytest.raises(CctError, match="change more than"):
        uninstall.strip_mcp(b'{"mcpServers": {"cct": 1}}')


def test_a_running_codex_refuses(box):
    box.fill()
    box.process(4_000_002, ["codex", "resume"])
    _refused(box, r"\(codex\) is running")


def test_running_it_from_inside_an_engine_refuses(box):
    box.fill()
    (box.proc / str(os.getpid()) / "stat").write_text(f"{os.getpid()} (p) S 4000002 0\n")
    box.process(4_000_002, ["claude"])
    _refused(box, "from inside claude")


def test_the_callers_cct_dir_is_not_asked_and_a_live_agent_in_the_state_refuses(box):
    box.fill()
    box.write(".cct/sessions/a.json", json.dumps({"engine": "claude", "cwd": "/"}))
    assert box.cfg.cct_dir.endswith("callers-own")
    seen = []
    box.world.has_live = lambda name: seen.append(name) or True
    with pytest.raises(CctError, match="is running"):
        box.run("--apply")
    assert seen


def test_another_home_refuses(box, monkeypatch):
    monkeypatch.setattr(uninstall, "_passwd_home", lambda: "/nowhere")
    with pytest.raises(CctError, match="this account's home"):
        box.run()


def test_another_disk_refuses_before_the_first_step(box, monkeypatch):
    box.fill()
    real = os.lstat

    def lstat(path, **kw):
        st = real(path, **kw)
        if str(path).endswith("/.cct"):
            return os.stat_result((*st[:2], st.st_dev + 1, *st[3:10]))
        return st

    monkeypatch.setattr(uninstall.os.path, "ismount", lambda p: False)
    monkeypatch.setattr(uninstall.os, "lstat", lstat)
    _refused(box, "on another disk")


def test_one_state_folder_inside_the_other_refuses(box):
    box.write(".cct/config", f"CCT_DIR={box.home}/.cct/inner\n")
    box.write(".cct/inner/bus.log", "x\n")
    with pytest.raises(CctError, match="inside the other"):
        box.run()


def test_an_engine_config_that_cannot_be_read_refuses(box):
    box.fill()
    box.write(".claude.json", "{half")
    _refused(box, "cannot be read as JSON")


def test_an_error_on_the_way_names_the_restore_script(box, monkeypatch):
    box.fill()
    before = box.tree()

    def no(self, path):
        raise PermissionError("read-only")

    monkeypatch.setattr(uninstall.Aside, "unlink_link", no)
    with pytest.raises(CctError, match=r"(?s)read-only.*sh .*RESTORE\.txt"):
        box.run("--apply")
    box.restore()
    assert box.tree() == before


def test_only_units_that_were_enabled_are_enabled_again_and_dropins_move(box):
    box.fill()
    box.write(".config/systemd/user/cct-outbox.service.d/x.conf", "[Service]\n")
    box.off = {"cct-outbox.service"}
    before = box.tree()
    box.run("--apply")
    script = (box.aside() / "RESTORE.txt").read_text()
    assert "enable --now cct-outbox.timer |" in script
    assert not (box.home / ".config/systemd/user/cct-outbox.service.d").exists()
    box.restore()
    assert box.tree() == before


def test_a_disable_that_fails_stops_before_a_unit_moves(box):
    box.fill()
    box.disable_rc = 1
    with pytest.raises(CctError, match=r"(?s)could not disable.*RESTORE\.txt"):
        box.run("--apply")
    assert (box.home / ".config/systemd/user/cct-outbox.timer").is_file()


def test_the_users_own_keys_line_stays(box):
    box.fill()
    box.write(".tmux.conf", "source-file -q ~/mine/tmux-keys.conf\n")
    assert "tmux.conf" not in box.run()


def test_the_codex_snippet_and_the_checkout_are_listed(box):
    box.write(".codex/config.toml", "[mcp_servers.cct]\n")
    out = box.run()
    assert "[mcp_servers.cct]" in out and "the cct this runs from, which stays" in out


def test_a_busy_refusal_names_the_units_to_stop(box):
    box.fill()
    box.process(4_000_002, ["cct-daemon"])
    _refused(box, "systemctl --user stop cct-outbox.service cct-outbox.timer")


def test_two_restores_keep_both_later_versions(box):
    box.fill()
    box.run("--apply")
    for text in ('"first later"', '"second later"'):
        (box.home / ".claude.json").write_text(text)
        box.restore()
    kept = {p.read_text() for p in (box.aside() / "replaced").iterdir()}
    assert kept == {'"first later"', '"second later"'}


def test_a_static_unit_is_not_started_by_the_restore(box):
    box.fill()
    box.run("--apply")
    script = (box.aside() / "RESTORE.txt").read_text()
    assert "enable --now cct-outbox.timer |" in script
    assert ("is-enabled", "-q", "cct-outbox.service") not in box.units


@pytest.mark.parametrize("spelled", ["$HOME/data", "${HOME}/data", "~/data"])
def test_the_state_folder_is_found_as_cct_spells_it(box, spelled):
    box.write(".cct/config", f"CCT_DIR={spelled}\n")
    box.write("data/bus.log", "x\n")
    assert f"move    {box.home}/data " in box.run()


def test_a_relative_state_folder_is_refused_and_a_missing_one_is_said(box):
    box.write(".cct/config", "CCT_DIR=data\n")
    with pytest.raises(CctError, match="not an absolute path"):
        box.run()
    box.write(".cct/config", f"CCT_DIR={box.home}/gone\n")
    assert "does not exist" in box.run()


def test_install_is_not_a_command_even_beside_uninstall(box):
    from cct import cli

    with pytest.raises(CctError, match="'install' is not a cct command"):
        cli._maybe_subcommand_typo(box.cfg, "install")
    with pytest.raises(CctError, match="did you mean 'cct uninstall'"):
        cli._maybe_subcommand_typo(box.cfg, "uninstal")
