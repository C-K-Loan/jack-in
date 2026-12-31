"""etc/calls/migrate-to-user.sh on a fake root: every program that needs root is a stand-in."""

from __future__ import annotations

import os
import shutil
import subprocess
import types
from pathlib import Path

import pytest

ETC = Path(__file__).resolve().parent.parent / "etc" / "calls"
SCRIPT = "migrate-to-user.sh"
PROGRAMS = ("press", "recal", "host", "mcp", "smoke-ticket")
CONF = "[press]\ntitle = x\nUser: old\ndash_user = vox\nend = 1,2\n"


@pytest.fixture
def lab(tmp_path):
    root, src, tools = tmp_path / "root", tmp_path / "src", tmp_path / "tools"
    for d in (root / "etc", root / "run", src, tools):
        d.mkdir(parents=True)
    text = (ETC / SCRIPT).read_text()
    for line in ("ETC=/etc", "LIBEXEC=/usr/local/libexec", "STATE=/var/lib/", "RUN=/run/cct-call"):
        name, path = line.split("=")
        assert text.count(f"\n{line}") == 1
        text = text.replace(f"\n{line}", f"\n{name}={root}{path}")
    (src / SCRIPT).write_text(text)
    for name in [*(f"cct-call-{p}" for p in PROGRAMS), "cct-call-host.service"]:
        shutil.copy(ETC / name, src)
    shutil.copy(ETC / "cct-call.tmpfiles.conf", src)
    lab = types.SimpleNamespace(
        root=root, src=src, tools=tools, log=tmp_path / "log", rights="0 700"
    )
    lab.users = {"vox": 1000, "old": 900, "twin": 1000, "toor": 0}
    lab.me, lab.no_group, lab.spoil, lab.pgrep, lab.sudo = 0, "-", ":", 1, "vox"
    lab.cp = lab.mv = ":"
    lab.conf = root / "etc" / "cct-call-press.conf"
    lab.conf.write_text(CONF)

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/bash\n{body}\n")
        (tools / name).chmod(0o755)

    def run(*args):
        lab.log.write_text("")
        ids = "".join(f"{name}) echo {uid};;\n" for name, uid in lab.users.items())
        tool(
            "id", f'[ $# = 1 ] && {{ echo {lab.me}; exit; }}\ncase "$2" in\n{ids}*) exit 1;;\nesac'
        )
        tool("stat", f'echo "{lab.rights}"')
        tool("getent", f'[ "$2" != "{lab.no_group}" ]')
        tool("install", f'mkdir -p "$(dirname "${{@: -1}}")"; cat >"${{@: -1}}"; {lab.spoil}')
        tool("pgrep", f'[ "$1" = -c ] && echo 7; exit {lab.pgrep}')
        tool("chown", f'echo "chown $*" >>"{lab.log}"')
        # nobody here can make a file of another user: the names tell
        swap = 'a=("${@/#-user/-name}"); a=("${a[@]/#900/old*}"); a=("${a[@]/[%]U:%G/900:900}")'
        tool("find", f'{swap}\nexec {shutil.which("find")} "${{a[@]}}"')
        for name in ("cp", "mv"):
            tool(name, f'{getattr(lab, name)}\nexec {shutil.which(name)} "$@"')
        for name in ("loginctl", "systemd-tmpfiles", "runuser"):
            tool(name, f'echo "{name} $*" >>"{lab.log}"; [ "$1" != terminate-user ]')
        return subprocess.run(
            ["bash", "-c", 'umask 077; exec bash "$@"', "-", str(src / SCRIPT), *args],
            env={"PATH": f"{tools}:{os.environ['PATH']}", "SUDO_USER": lab.sudo},
            capture_output=True,
            text=True,
        )

    lab.run = run
    lab.files = lambda: {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    return lab


def test_it_installs_for_the_one_user(lab):
    r = lab.run("--user", "vox", "--from", "old", "--apply")
    assert (r.returncode, r.stderr) == (0, "")
    for name in PROGRAMS:
        got = (lab.root / "usr/local/libexec" / f"cct-call-{name}").read_bytes()
        assert got == (ETC / f"cct-call-{name}").read_bytes()
    for name, path in (
        ("cct-call-host.service", "etc/systemd/user/cct-call-host.service"),
        ("cct-call.tmpfiles.conf", "etc/tmpfiles.d/cct-call.conf"),
    ):
        want = (ETC / name).read_text().replace("@CALL_USER@", "vox")
        assert (lab.root / path).read_text() == want
    assert lab.conf.read_text() == "[press]\nuser = vox\ntitle = x\nend = 1,2\n"
    assert "ends the session of old (uid 900): 7 processes" in r.stdout
    (kept,) = lab.conf.parent.glob("cct-call-press.conf.*")
    assert kept.read_text() == CONF
    assert lab.log.read_text().splitlines() == [
        "loginctl disable-linger old",
        "loginctl terminate-user old",
        f"systemd-tmpfiles --create {lab.root}/etc/tmpfiles.d/cct-call.conf",
        f"runuser -u vox -- touch {lab.root}/var/lib/cct-call/ask/off",  # calls are off after it
    ]
    assert "loginctl enable-linger old" in r.stdout  # the way back


def test_without_apply_it_only_checks(lab):
    before = lab.files()
    r = lab.run("--user", "vox", "--from", "old")
    assert (r.returncode, r.stderr) == (0, "")
    assert "nothing was changed" in r.stdout
    assert "ends the session of old (uid 900): 7 processes" in r.stdout
    assert "Way back" not in r.stdout + r.stderr
    assert (lab.files(), lab.log.read_text()) == (before, "")


def test_a_new_host_has_no_old_user(lab):
    r = lab.run("--user", "vox", "--apply")
    assert r.returncode == 0
    assert "Way back" in r.stdout
    assert "loginctl" not in lab.log.read_text() + r.stdout


def nothing(lab, why, *args):
    before = lab.files()
    r = lab.run(*args, "--apply")
    assert (r.returncode, r.stderr.startswith("STOP: ")) == (1, True), r.stderr
    assert why in r.stderr
    assert (lab.files(), lab.log.read_text()) == (before, "")


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ([], "not a plain user name: ''"),
        (["--user", "Vox"], "not a plain user name"),
        (["--user", "vox/g;s/x"], "not a plain user name"),
        (["--user", "gone"], "there is no user gone"),
        (["--user", "toor"], "toor is root"),
        (["--user", "vox", "--from", "toor"], "toor is root"),
        (["--user", "vox", "--from", "twin"], "the same user"),
        (["--back", "yesterday"], "needs the date"),
        (["--back", "20260102T030405"], "no run of that date"),
        (["--back", "20260102T030405", "--user", "vox"], "names from the record"),
        (["--user", "vox", "--from", ""], "--from needs a name"),
        (["--user", "vox", "--now"], "unknown option --now"),
    ],
)
def test_a_wrong_user_changes_nothing(lab, args, why):
    nothing(lab, why, *args)


def test_only_the_user_of_the_calls_is_ended(lab):
    lab.sudo = ""
    lab.conf.write_text("[press]\nuser = vox\ndash_user = vox\n")  # the names swapped
    nothing(lab, "the calls run as vox", "--user", "vox", "--from", "old")
    lab.conf.write_text("[press]\ndash_user = vox\n")
    nothing(lab, "the calls run as cct-voice", "--user", "vox", "--from", "old")
    lab.users["cct-voice"] = 901
    assert lab.run("--user", "vox", "--from", "cct-voice").returncode == 0


def test_nobody_is_ended_on_a_host_that_was_moved(lab):
    lab.sudo = ""  # a root shell
    lab.conf.write_text("[press]\nuser = old\n")  # old is the human here
    nothing(lab, "has no dash_user line", "--user", "vox", "--from", "old")


def test_who_runs_this_is_not_ended(lab):
    lab.sudo = "old"
    nothing(lab, "old is who runs this", "--user", "vox", "--from", "old")


def test_the_dashs_user_is_not_ended(lab):
    lab.users["two"] = 902
    lab.conf.write_text("[press]\nuser = old\ndash_user = old\n")
    nothing(lab, "the dashboard runs as old, not as two", "--user", "two", "--from", "old")


def test_the_new_user_is_the_dashs(lab):
    lab.users["two"] = 902
    nothing(lab, "the dashboard runs as vox, not as two", "--user", "two", "--from", "old")
    nothing(lab, "the dashboard runs as vox, not as two", "--user", "two")


def test_only_reviewed_files_from_a_folder_of_root(lab):
    user = ("--user", "vox")
    for lab.rights in ("0 755", "1000 700"):
        nothing(lab, "must be a folder of root", *user)
    lab.rights, lab.me = "0 700", 1000
    nothing(lab, "root runs this", *user)
    lab.me = 0
    with (lab.src / "cct-call-mcp").open("a") as f:
        f.write("\n")  # the shell drops this one when it reads a file carelessly
    nothing(lab, "cct-call-mcp is not the reviewed file", *user)


def test_what_must_be_there_first(lab):
    user = ("--user", "vox")
    lab.no_group = "vox"
    nothing(lab, "there is no group vox", *user)
    lab.no_group = "-"
    (lab.root / "run/cct-call/host").mkdir(parents=True)
    (lab.root / "run/cct-call/host/live").touch()
    nothing(lab, "a call is up", *user)
    lab.conf.write_text("press\n")
    nothing(lab, "needs one line [press]", *user)
    lab.conf.unlink()
    nothing(lab, "it comes first", *user)


@pytest.mark.parametrize("rc", [0, 3])  # it runs on; pgrep itself does not work
def test_nothing_is_installed_while_the_old_user_runs(lab, rc):
    before, lab.pgrep = lab.files(), rc
    r = lab.run("--user", "vox", "--from", "old", "--apply")
    assert (r.returncode, "old still has processes" in r.stderr) == (1, True)
    assert "loginctl enable-linger old" in r.stderr
    (record,) = set(lab.files()) - set(before)
    assert record.stat().st_mode & 0o777 == 0o644  # whatever the umask of the caller
    assert record.read_text() == "user vox\nfrom old\n"
    assert before.items() <= lab.files().items()
    assert lab.run(*undo(lab, r.stderr)).returncode == 0
    assert "loginctl enable-linger old" in lab.log.read_text()


def test_what_was_installed_is_looked_at(lab):
    lab.spoil = 'echo >>"${@: -1}"'
    r = lab.run("--user", "vox", "--apply")
    assert (r.returncode, "is not what was to be installed" in r.stderr) == (1, True)
    assert "touch" not in lab.log.read_text()


def undo(lab, text):
    """The line of root that the script printed, without the program and the folder."""
    (line,) = [ln for ln in text.splitlines() if "--back" in ln]
    return line.split("migrate-to-user.sh ")[1].split()


def test_the_way_back(lab):
    old = lab.root / "usr/local/libexec/cct-call-press"
    old.parent.mkdir(parents=True)
    old.write_text("the old one\n")
    for name in ("host/old-sock", "host/new", "host/sub/old-deep", "smoke/old-ticket"):
        (lab.root / "run/cct-call" / name).parent.mkdir(parents=True, exist_ok=True)
        (lab.root / "run/cct-call" / name).touch()
    (lab.root / "var/lib/cct-call/ask").mkdir(parents=True)
    before = lab.files()
    r = lab.run("--user", "vox", "--from", "old", "--apply")
    assert (r.returncode, r.stderr) == (0, "")
    sock = lab.root / "run/cct-call/host/old-sock"
    # not what is the new user's already, and never smoke/ or deeper
    chowns = [ln for ln in lab.log.read_text().splitlines() if ln.startswith("chown")]
    assert chowns == [f"chown -h --from=900 vox:vox {sock}"]
    assert "loginctl enable-linger old" in r.stdout
    assert f"rm {lab.root}/var/lib/cct-call/held/off" in r.stdout
    back = undo(lab, r.stdout)
    after = lab.files()
    assert "nothing was changed" in lab.run(*back[:-1]).stdout
    assert (lab.files(), lab.log.read_text()) == (after, "")
    lab.log.write_text("")
    r = lab.run(*back)
    assert (r.returncode, r.stderr) == (0, "")
    now = lab.files()
    assert {p: now.get(p) for p in before} == before
    # what was new is moved aside, what the run left is kept
    assert not (old.parent / "cct-call-mcp").exists()
    assert set(after.values()) <= set(now.values())
    assert lab.log.read_text().splitlines() == [
        f"runuser -u vox -- touch {lab.root}/var/lib/cct-call/ask/off",
        f"chown -h --from=vox 900:900 {sock}",
        "loginctl enable-linger old",
    ]


def test_a_stop_in_the_middle_says_the_way_back(lab):
    libexec = lab.root / "usr/local/libexec"
    libexec.mkdir(parents=True)
    (libexec / "cct-call-press").write_text("old press\n")
    (libexec / "cct-call-mcp").write_text("old mcp\n")
    before = lab.files()
    # the disk is full at the second program
    lab.spoil = '[[ "${@: -1}" != *recal ]] || { echo half >"${@: -1}"; exit 1; }'
    r = lab.run("--user", "vox", "--from", "old", "--apply")
    assert r.returncode == 1
    assert "did not reach its end" in r.stderr
    assert "loginctl enable-linger old" in r.stderr
    assert "Done" not in r.stdout
    lab.spoil = ":"
    assert lab.run(*undo(lab, r.stderr)).returncode == 0
    now = lab.files()
    assert {p: now.get(p) for p in before} == before  # also the one it never came to
    assert "runuser" not in lab.log.read_text()  # there is no folder for the switch yet


@pytest.mark.parametrize(
    "stop",
    [
        {"cp": '[[ "${@: -1}" != *press.2* ]] || { echo half >"${@: -1}"; exit 1; }'},
        {"mv": f'[[ "${{@: -1}}" != *press.2* ]] || {{ {shutil.which("mv")} "$@"; exit 1; }}'},
    ],
    ids=["the-copy-fails", "after-the-copy"],
)
def test_a_stop_before_the_record_leaves_the_file(lab, stop):
    press = lab.root / "usr/local/libexec/cct-call-press"
    press.parent.mkdir(parents=True)
    press.write_text("old press\n")
    vars(lab).update(stop)
    r = lab.run("--user", "vox", "--apply")
    assert (r.returncode, press.read_text()) == (1, "old press\n")
    (record,) = lab.conf.parent.glob("cct-call-migrated.*")
    assert str(press) not in record.read_text()
    lab.cp = lab.mv = ":"
    assert lab.run(*undo(lab, r.stderr)).returncode == 0
    assert (press.read_text(), lab.conf.read_text()) == ("old press\n", CONF)


def test_a_record_it_does_not_know_stops_it(lab):
    (lab.root / "etc/cct-call-migrated.20260102T030405").write_text("rm x\n")
    nothing(lab, "a line this does not know", "--back", "20260102T030405")


def test_no_way_back_as_another_user_or_in_a_call(lab):
    (lab.root / "etc/cct-call-migrated.20260102T030405").write_text("user vox\n")
    lab.me = 1000
    nothing(lab, "root runs this", "--back", "20260102T030405")
    lab.me = 0
    (lab.root / "run/cct-call/host").mkdir(parents=True)
    (lab.root / "run/cct-call/host/live").touch()
    nothing(lab, "a call is up", "--back", "20260102T030405")
