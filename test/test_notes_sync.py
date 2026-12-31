"""etc/notes-sync: a stub `ssh` runs the receiver on this host with a fake remote HOME."""

import base64
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

DIR = Path(__file__).resolve().parent.parent / "etc" / "notes-sync"
# assembled here, so no file of this repo holds a credential shape
FAKE_KEY = "s" + "k-" + "x" * 24
STUB = f"""#!{sys.executable}
import json, os, subprocess, sys
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if mode := os.environ.get("STUB_FAIL"):
    print("copied NOTES.md\\x1b[2J junk")
    print("secret noise", file=sys.stderr)
    sys.exit(255)
env = {{**os.environ, "HOME": os.environ["STUB_HOME"]}}
sys.exit(subprocess.run([sys.executable, "-I", "-"], env=env).returncode)
"""


def _load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


sync = _load(DIR / "notes-sync", "notes_sync")
receive = _load(DIR / "receive.py", "notes_sync_receive")


class Hosts:
    def __init__(self, root):
        self.src, self.home, self.log = root / "src", root / "remote", root / "ssh.log"
        self.dest = self.home / "work/agent/from-main"
        self.config = root / "config.json"
        self.settings = {
            "host": "twinhost",
            "source": str(self.src),
            "dest": "work/agent/from-main",
            "tag": "main",
        }

    def run(self, **changed):
        self.config.write_text(json.dumps({**self.settings, **changed}))
        return sync.main(["--config", str(self.config)])

    def last(self):
        return (self.dest / "LAST-SYNC").read_text()

    def history(self):
        return sorted(p.read_text() for p in (self.dest / ".history").iterdir())


@pytest.fixture
def hosts(tmp_path, monkeypatch):
    h = Hosts(tmp_path)
    stubs = tmp_path / "bin"
    for d in (h.src, stubs, h.dest.parent):
        d.mkdir(parents=True)
    (stubs / "ssh").write_text(STUB)
    (stubs / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STUB_HOME", str(h.home))
    monkeypatch.setenv("STUB_LOG", str(h.log))
    return h


def test_copies_the_three_files_and_nothing_else(hosts, capfd):
    for name in (*sync.NAMES, "AGENTS.md", "other.md"):
        (hosts.src / name).write_text(f"# {name} ü\n")
    assert hosts.run() == 0
    assert sorted(p.name for p in hosts.dest.iterdir()) == [
        "CLAUDE.from-main.md",
        "HANDOFF.md",
        "LAST-SYNC",
        "NOTES.md",
    ]
    assert (hosts.dest / "NOTES.md").read_text() == "# NOTES.md ü\n"
    assert (hosts.dest / "NOTES.md").stat().st_mode & 0o777 == 0o600
    assert capfd.readouterr().out.count("copied ") == 3
    digest = hashlib.sha256("# NOTES.md ü\n".encode()).hexdigest()
    assert f"NOTES.md: here sha256 {digest}, source sent" in hosts.last()
    assert ".history: 0 bytes" in hosts.last()
    argv = json.loads(hosts.log.read_text().splitlines()[0])
    for opt in sync.SSH_OPTS:
        assert opt in argv
    for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "PermitLocalCommand=no"):
        assert opt in argv
    assert argv[0] == "-T"
    assert argv[-3:] == ["--", "twinhost", "python3 -I -"]


def test_unchanged_is_quiet_and_only_last_sync_moves(hosts, capfd):
    (hosts.src / "NOTES.md").write_text("one\n")
    assert hosts.run() == 0
    before = (hosts.dest / "NOTES.md").stat().st_ino
    (hosts.dest / "LAST-SYNC").write_text("stale\n")
    capfd.readouterr()
    assert hosts.run() == 0
    assert capfd.readouterr() == ("", "")
    assert (hosts.dest / "NOTES.md").stat().st_ino == before
    assert not (hosts.dest / ".history").exists()
    assert hosts.last().startswith("last good run ")


def test_a_change_keeps_every_previous_copy_also_within_one_second(hosts, monkeypatch):
    for text in ("one\n", "two\n", "three\n"):
        (hosts.src / "CLAUDE.md").write_text(text)
        assert hosts.run() == 0
    assert (hosts.dest / "CLAUDE.from-main.md").read_text() == "three\n"
    assert hosts.history() == ["one\n", "two\n"]
    kept = [p.name for p in (hosts.dest / ".history").iterdir()]
    assert all(n.startswith("CLAUDE.from-main.md.") for n in kept)
    assert len(set(kept)) == 2
    assert ".history: 8 bytes" in hosts.last()


def test_a_vanished_file_stays_on_the_other_side(hosts):
    (hosts.src / "HANDOFF.md").write_text("keep me\n")
    assert hosts.run() == 0
    (hosts.src / "HANDOFF.md").unlink()
    assert hosts.run() == 0
    assert (hosts.dest / "HANDOFF.md").read_text() == "keep me\n"
    assert "source missing" in hosts.last()


def _link(src, path):
    (src.parent / "elsewhere").write_text("private\n")
    path.symlink_to(src.parent / "elsewhere")


def _hardlink(src, path):
    (src.parent / "elsewhere").write_text("private\n")
    os.link(src.parent / "elsewhere", path)


@pytest.mark.parametrize(
    ("make", "kind"),
    [
        (_link, "link or unreadable"),
        (_hardlink, "second hard link"),
        (lambda _, p: os.mkfifo(p), "not a regular file"),
        (lambda _, p: p.write_bytes(b"a" * (sync.CAP + 1)), "too large"),
        (lambda _, p: p.write_bytes(b"\xff\xfe\x00"), "not UTF-8"),
        (lambda _, p: p.write_text(f"hi\nkey {FAKE_KEY}\n"), "credential api-key"),
    ],
)
def test_a_refused_file_is_named_and_the_others_go(hosts, capfd, make, kind):
    make(hosts.src, hosts.src / "NOTES.md")
    (hosts.src / "HANDOFF.md").write_text("fine\n")
    (hosts.src / "CLAUDE.md").write_text("also fine\n")
    assert hosts.run() == 1
    out, err = capfd.readouterr()
    assert f"not sent NOTES.md: {kind}" in err
    assert f"NOTES.md: here sha256 none, source refused: {kind}" in hosts.last()
    assert FAKE_KEY not in out + err + hosts.last()
    assert (hosts.dest / "HANDOFF.md").exists()
    assert (hosts.dest / "CLAUDE.from-main.md").exists()
    assert not (hosts.dest / "NOTES.md").exists()


def test_a_credential_is_located_only_in_the_local_log(hosts, capfd):
    (hosts.src / "NOTES.md").write_text(f"hi\n{FAKE_KEY}\n")
    assert hosts.run() == 1
    assert "at line 2" in capfd.readouterr().err
    assert "line 2" not in hosts.last()


def test_the_cap_itself_is_allowed(tmp_path):
    (tmp_path / "f").write_bytes(b"a" * sync.CAP)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        assert len(sync.read("f", fd)) == sync.CAP
    finally:
        os.close(fd)


def test_a_file_changed_during_the_read_waits_for_the_next_run(hosts, capfd, monkeypatch):
    (hosts.src / "NOTES.md").write_text("one\n")
    real = sync.contents

    def torn(f):
        data = real(f)
        with (hosts.src / "NOTES.md").open("a") as more:
            more.write("two\n")
        return data

    monkeypatch.setattr(sync, "contents", torn)
    assert hosts.run() == 0
    assert "changed while read" in capfd.readouterr().err
    assert not (hosts.dest / "NOTES.md").exists()
    assert "source changed while read" in hosts.last()


@pytest.mark.parametrize("who", ["folder", "file"])
def test_another_owner_is_refused(hosts, capfd, monkeypatch, who):
    (hosts.src / "NOTES.md").write_text("one\n")
    mine = os.getuid()
    calls = []

    def uid():
        calls.append(None)
        return mine + 1 if who == "folder" or len(calls) > 1 else mine

    monkeypatch.setattr(sync.os, "getuid", uid)
    assert hosts.run() == 1
    assert "another" in capfd.readouterr().err


@pytest.mark.parametrize("kind", ["link", "link/", "link/.", "missing"])
def test_the_source_folder_must_be_real(hosts, capfd, kind):
    other = hosts.src.parent / "alias"
    if kind != "missing":
        other.symlink_to(hosts.src)
    assert hosts.run(source=str(other) + kind.removeprefix("link").removeprefix("missing")) == 1
    why = "bad source folder" if kind == "link/." else "not a real folder"
    assert why in capfd.readouterr().err
    assert not hosts.log.exists()


@pytest.mark.parametrize(
    "text",
    [
        None,
        "not json",
        "[]",
        '{"host": "-oProxyCommand=x", "source": "s", "dest": "a/b", "tag": "t"}',
        '{"host": "h", "source": "s", "dest": "a/b"}',
    ],
)
def test_a_bad_config_is_one_line_and_no_ssh(hosts, capfd, text):
    if text is not None:
        hosts.config.write_text(text)
    assert sync.main(["--config", str(hosts.config)]) == 1
    assert len(capfd.readouterr().err.splitlines()) == 1
    assert not hosts.log.exists()


def test_a_failed_ssh_is_one_line_without_its_output(hosts, capfd, monkeypatch):
    (hosts.src / "NOTES.md").write_text("one\n")
    monkeypatch.setenv("STUB_FAIL", "1")
    assert hosts.run() == 1
    out, err = capfd.readouterr()
    assert out == ""
    assert err == "notes-sync: twinhost failed with rc 255\n"
    assert len(hosts.log.read_text().splitlines()) == 1


def test_a_missing_ssh_is_one_line(hosts, capfd, monkeypatch):
    monkeypatch.setenv("PATH", str(hosts.src))
    assert hosts.run() == 1
    assert "not reached: FileNotFoundError" in capfd.readouterr().err


def test_a_hanging_ssh_ends(hosts, capfd, monkeypatch):
    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(sync.subprocess, "run", hang)
    assert hosts.run() == 1
    assert "not reached: TimeoutExpired" in capfd.readouterr().err


@pytest.mark.parametrize("what", ["folder", "parent", "history", "target", "temp", "hard", "fifo"])
def test_the_other_side_never_follows_a_link(hosts, capfd, what):
    outside = hosts.src.parent / "outside"
    outside.mkdir()
    (outside / "f").write_text("untouched\n")
    (hosts.src / "NOTES.md").write_text("one\n")
    if what == "folder":
        hosts.dest.symlink_to(outside)
    elif what == "parent":
        hosts.dest.parent.rmdir()
        hosts.dest.parent.symlink_to(outside)
    else:
        assert hosts.run() == 0
        (hosts.src / "NOTES.md").write_text("two\n")
        if what == "history":
            (hosts.dest / ".history").symlink_to(outside)
        elif what == "target":
            (hosts.dest / "NOTES.md").rename(hosts.dest / "aside")
            (hosts.dest / "NOTES.md").symlink_to(outside / "f")
        elif what == "temp":
            (hosts.dest / ".NOTES.md.tmp").symlink_to(outside / "f")
        elif what == "fifo":
            os.mkfifo(hosts.dest / ".NOTES.md.tmp")
        else:
            os.link(outside / "f", hosts.dest / ".NOTES.md.tmp")
    capfd.readouterr()
    assert hosts.run() == 1
    assert "failed " in capfd.readouterr().out
    assert [p.name for p in outside.iterdir()] == ["f"]
    assert (outside / "f").read_text() == "untouched\n"
    if what in ("history", "temp", "hard", "fifo"):
        assert (hosts.dest / "NOTES.md").read_text() == "one\n"


def test_the_other_side_refuses_another_owner(hosts, monkeypatch, capfd):
    monkeypatch.setenv("HOME", str(hosts.home))
    mine = os.getuid()
    monkeypatch.setattr(receive.os, "getuid", lambda: mine + 1)
    assert receive.main(_payload()) == 1
    assert capfd.readouterr().out == "failed folder\n"
    assert not hosts.dest.exists()


def _entry(data, digest=None):
    return {
        "data": base64.b64encode(data).decode(),
        "sha256": digest or hashlib.sha256(data).hexdigest(),
    }


def _payload(files=None, states=None, **changed):
    got = {"dest": "work/agent/from-main", "tag": "main", "files": files or {}}
    return json.dumps({**got, "state": states or {}, **changed})


@pytest.mark.parametrize(
    "entry",
    [
        _entry(b"a" * (sync.CAP + 1)),
        _entry(b"one", "0" * 64),
        _entry(b"\xff"),
        {"data": "!!", "sha256": ""},
        {},
    ],
)
def test_the_other_side_judges_again(hosts, monkeypatch, capfd, entry):
    monkeypatch.setenv("HOME", str(hosts.home))
    assert receive.main(_payload({"NOTES.md": entry})) == 1
    assert capfd.readouterr().out == "failed NOTES.md\n"
    assert not (hosts.dest / "NOTES.md").exists()
    assert not (hosts.dest / "LAST-SYNC").exists()  # not a good run


def test_the_other_side_takes_no_name_path_or_state_from_the_data(hosts, monkeypatch):
    monkeypatch.setenv("HOME", str(hosts.home))
    files = {"../evil": _entry(b"x"), "AGENTS.md": _entry(b"x")}
    assert receive.main(_payload(files, {"NOTES.md": "x\ninjected"})) == 0
    assert [p.name for p in hosts.dest.iterdir()] == ["LAST-SYNC"]
    assert "injected" not in hosts.last()
    assert "source unknown" in hosts.last()
    for changed in ({"dest": "work/../x"}, {"dest": "work"}, {"tag": "a/b"}):
        assert receive.main(_payload(**changed)) == 1


def test_an_unreadable_copy_is_said_in_last_sync(hosts, monkeypatch):
    monkeypatch.setenv("HOME", str(hosts.home))
    hosts.dest.mkdir()
    (hosts.dest / "NOTES.md").mkdir()
    assert receive.main(_payload()) == 0
    assert "NOTES.md: here sha256 unreadable" in hosts.last()


def test_a_crash_between_history_and_rename_leaves_the_old_file(hosts, monkeypatch, capfd):
    monkeypatch.setenv("HOME", str(hosts.home))
    assert receive.main(_payload({"NOTES.md": _entry(b"one")})) == 0

    def crash(*_, **__):
        raise OSError("crash")

    monkeypatch.setattr(receive.os, "replace", crash)
    assert receive.main(_payload({"NOTES.md": _entry(b"two")})) == 1
    assert (hosts.dest / "NOTES.md").read_bytes() == b"one"
    assert hosts.history() == ["one"]


def test_two_runs_at_once_take_turns(hosts, monkeypatch):
    monkeypatch.setenv("HOME", str(hosts.home))
    hosts.dest.mkdir()
    got = []
    other = threading.Thread(
        target=lambda: got.append(receive.main(_payload({"NOTES.md": _entry(b"two")})))
    )
    fd = os.open(hosts.dest, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        other.start()
        other.join(0.3)
        assert other.is_alive()
        assert not (hosts.dest / "NOTES.md").exists()
    finally:
        os.close(fd)
    other.join(30)
    assert got == [0]


def test_the_other_side_has_its_own_time_limit(hosts, monkeypatch):
    monkeypatch.setenv("HOME", str(hosts.home))
    alarms = []
    monkeypatch.setattr(receive.signal, "alarm", alarms.append)
    assert receive.main(_payload()) == 0
    assert alarms == [receive.LIMIT, 0]
    assert receive.LIMIT < sync.TIMEOUT


def test_both_ends_agree_and_the_unit_is_a_user_unit():
    assert sync.NAMES == receive.NAMES
    assert sync.CAP == receive.CAP
    assert not {"AGENTS.md", ".claude"} & set(sync.NAMES)
    service = (DIR / "notes-sync.service").read_text()
    assert "Type=oneshot" in service
    assert "TimeoutStartSec=60" in service
    assert "\nRestart=" not in service
    assert "\nUser=" not in service
    assert "OnUnitActiveSec=10min" in (DIR / "notes-sync.timer").read_text()
