"""etc/calls/host-setup.sh: the setup of the app's session, run only against stand-ins.

PATH holds nothing but the stand-ins and a few harmless text tools, and HOME is a temp folder: no
real sudo, systemctl, apt, sound server or app is reachable. Every stand-in logs its argv.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "etc" / "calls" / "host-setup.sh"
REAL = """awk bash cat chmod cp date grep mkdir mv od python3 rm sed seq sh tr""".split()  # noqa: SIM905
KEY = "31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE"
# what each stand-in does; $S is the folder of its state
STUBS = {
    "id": '[ "$1" = -un ] && echo vox || cat $S/uid',
    "dpkg-query": '[ -e $S/installed ] && printf "install ok installed"',
    "gpg": "cat $S/key",
    "loginctl": "echo yes",
    "mcookie": "echo 00ff",
    "pactl": """case "$1 $2" in
"get-default-sink ") cat $S/sink;; "get-default-source ") cat $S/source;;
"list short") [ -e $S/nodes ] && printf '1\\t%s\\tx\\n' cct-call-out cct-call-mic cct-call-voice;;
"set-default-sink "*) echo "$2" >$S/sink;;
"set-default-source "*) [ ! -e $S/stuck ] && echo "$2" >$S/source;;
esac""",
    "pgrep": "[ -e $S/open ]",
    "sleep": ":",
    "sudo": ":",
    "systemctl": """case "$2 $3" in
"restart pipewire") [ -e $S/broken ] || { echo >$S/nodes; echo cct-call-out >$S/sink; };;
"is-active "*) grep -qx "$4\\|$3" $S/active && echo active;;
"disable --now") exit 1;;
"start cct-call-vnc.service") cat $S/opens >$S/ports; echo cct-call-vnc.service >>$S/active;;
"show cct-call-vnc.service") echo 77;;
esac""",
    "ss": "cat $S/ports",
    "xauth": """[ "$3" = list ] && { cat "$2"; exit; }
read -r add screen dot key
[ "$4 $add $dot" = "source add ." ] && echo "host/unix$screen  MIT-MAGIC-COOKIE-1  $key" >"$3\"""",
}


OURS = 'LISTEN 0 32 127.0.0.1:5910 0.0.0.0:* users:(("x11vnc",pid=77,fd=9))\n'
THEIRS = OURS.replace("pid=77", "pid=78")


class Host:
    def __init__(self, tmp: pathlib.Path) -> None:
        self.bin, self.home, self.state = tmp / "bin", tmp / "home", tmp / "state"
        for d in (self.bin, self.home, self.state):
            d.mkdir()
        for name in REAL:
            (self.bin / name).symlink_to(str(shutil.which(name)))
        self.log = tmp / "log"
        for name, body in STUBS.items():
            f = self.bin / name
            f.write_text(f'#!/bin/sh\nS={self.state}\necho "{name} $*" >>{self.log}\n{body}\n')
            f.chmod(0o755)
        # the script, with a place of the test for the sign of a call
        text, self.live = SCRIPT.read_text(), tmp / "live"
        assert text.count('LIVE="/run/cct-call/host/live"') == 1
        self.script = tmp / "host-setup.sh"
        self.script.write_text(text.replace("/run/cct-call/host/live", str(self.live)))
        self.set(ports="", opens=OURS)
        self.set(uid="1000\n", installed="", sink="speakers\n", source="webcam\n", active="")
        self.set(key=f"pub:x\nfpr:::::::::{KEY}:\n")
        self.cookie = self.home / ".cct" / "calls" / "Xauthority"
        self.units = self.home / ".config" / "systemd" / "user"
        self.app_config = self.home / ".config" / "Claude" / "claude_desktop_config.json"

    def set(self, **files: str | None) -> None:
        for name, text in files.items():
            if text is None:
                (self.state / name).unlink()
            else:
                (self.state / name).write_text(text)

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.log.write_text("")
        return subprocess.run(
            [str(self.bin / "bash"), str(self.script), *args],
            env={"PATH": str(self.bin), "HOME": str(self.home)},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def ok(self, *args: str) -> str:
        got = self.run(*args)
        assert got.returncode == 0, got.stdout + got.stderr
        return got.stdout

    def ran(self, start: str) -> list[str]:
        return [ln for ln in self.log.read_text().splitlines() if ln.startswith(start)]

    def files(self) -> list[pathlib.Path]:
        return sorted(p for p in self.home.rglob("*") if p.is_file())


@pytest.fixture
def host(tmp_path: pathlib.Path) -> Host:
    return Host(tmp_path)


def test_a_dry_run_changes_nothing(host: Host) -> None:
    host.set(installed=None, open="")
    out = host.ok("--apply", "--dry-run")
    for step in ("DRY RUN", "PACKAGES", "SCREEN", "SOUND", "TOOLS", "START", "SIGN IN", "quit it"):
        assert step in out, step
    assert host.files() == []
    assert host.ran("sudo") + host.ran("systemctl --user restart") + host.ran("xauth") == []
    assert "    | ConditionUser" not in out
    assert "USAGE" in host.run("--help").stdout


def test_apply_and_again(host: Host) -> None:
    out = host.ok("--apply")
    assert host.ran("sudo") == ["sudo loginctl enable-linger vox"]
    assert host.ran("systemctl --user enable") == [
        "systemctl --user enable --now cct-call-screen.service cct-call-wm.service"
        " cct-call-app.service"
    ]
    assert (host.cookie.stat().st_mode & 0o777, host.cookie.parent.stat().st_mode & 0o777) == (
        0o600,
        0o700,
    )
    assert "--sign-in" in out
    # the human's own devices are as before
    assert (host.state / "sink").read_text() == "speakers\n"
    before = host.files()
    host.ok("--apply")
    assert host.files() == before  # nothing written, no copies
    assert host.ran("systemctl --user restart") == []
    # the stand-in for mcookie says 00ff: it is on no command line
    assert "00ff" in host.cookie.read_text()
    assert "00ff" not in host.log.read_text()


def test_the_apps_unit(host: Host) -> None:
    host.ok("--apply", "--agent", "caller")
    unit = (host.units / "cct-call-app.service").read_text().splitlines()
    for line in (
        "Environment=AI_AGENT=cct-call",
        "Environment=CCT_SEND_ORIGIN=caller",
        "Environment=PULSE_SINK=cct-call-out",
        "Environment=PULSE_SOURCE=cct-call-voice",
        "Environment=DISPLAY=:99",
        f"Environment=XAUTHORITY={host.cookie}",
        "UnsetEnvironment=WAYLAND_DISPLAY",
        "Restart=always",
    ):
        assert line in unit, line
    screen = (host.units / "cct-call-screen.service").read_text()
    assert f"-nolisten tcp -auth {host.cookie}\n" in screen


def test_the_view_ends_by_itself(host: Host) -> None:
    host.ok("--apply", "--vnc-port", "5999")
    unit = (host.units / "cct-call-vnc.service").read_text()
    assert f"-rfbport 5999 -localhost -passwdfile rm:{host.cookie.parent}/vnc-password\n" in unit
    assert "RuntimeMaxSec=30min" in unit
    for word in ("-forever", "-shared", "Restart", "[Install]"):
        assert word not in unit


def test_each_sign_in_has_its_own_password(host: Host) -> None:
    assert "--apply comes first" in host.run("--sign-in").stderr
    host.ok("--apply")
    host.set(active="cct-call-wm.service\n")
    seen = set()
    for _ in range(2):
        word = host.ok("--sign-in").split("Password: ")[1].strip()
        file = host.cookie.parent / "vnc-password"
        assert (file.read_text(), len(word)) == (word + "\n", 8)
        assert file.stat().st_mode & 0o777 == 0o600
        assert host.ran("systemctl --user start") == ["systemctl --user start cct-call-vnc.service"]
        assert word not in host.log.read_text()  # on no command line
        seen.add(word)
        file.unlink()  # as x11vnc does
        host.set(active="cct-call-wm.service\n", ports="")  # and its unit ends with the viewer
    assert len(seen) == 2
    host.set(active="cct-call-wm.service\ncct-call-vnc.service\n")
    assert "open already" in host.run("--sign-in").stderr


@pytest.mark.parametrize(
    "opens",
    [
        "",
        THEIRS,
        OURS.replace("127.0.0.1", "0.0.0.0"),  # noqa: S104 - not only this computer
        OURS + THEIRS.replace("127.0.0.1", "[::1]"),  # "localhost" may be that one
    ],
)
def test_no_password_for_a_port_that_is_not_ours(host: Host, opens: str) -> None:
    host.ok("--apply")
    host.set(active="cct-call-wm.service\n", opens=opens)
    got = host.run("--sign-in")
    assert (got.returncode, "it is stopped" in got.stderr) == (2, True)
    assert "Password" not in got.stdout + got.stderr
    assert host.ran("systemctl --user stop") == ["systemctl --user stop cct-call-vnc.service"]


def test_a_port_that_is_taken_opens_no_view(host: Host) -> None:
    host.ok("--apply")
    host.set(active="cct-call-wm.service\n", ports=THEIRS)
    got = host.run("--sign-in")
    assert (got.returncode, "--vnc-port" in got.stderr) == (2, True)
    assert "Password" not in got.stdout + got.stderr
    assert host.ran("systemctl --user start") == []


@pytest.mark.parametrize("args", [("--apply",), ("--remove", "--apply")])
def test_nothing_changes_during_a_call(host: Host, args: tuple[str, ...]) -> None:
    host.live.touch()
    got = host.run(*args)
    assert (got.returncode, "a call is up" in got.stderr) == (2, True)
    assert host.files() == host.ran("systemctl --user restart") == []


@pytest.mark.parametrize("text", ["", "host/unix:7  MIT-MAGIC-COOKIE-1  00\n"])
def test_a_cookie_file_without_a_cookie_stops_it(host: Host, text: str) -> None:
    host.cookie.parent.mkdir(parents=True)
    host.cookie.write_text(text)
    got = host.run("--apply")
    assert got.returncode == 2
    assert "lets every local user in" in got.stderr
    assert (host.files(), host.cookie.read_text()) == ([host.cookie], text)


def test_a_cookie_that_was_not_made_stops_it(host: Host) -> None:
    (host.bin / "xauth").write_text("#!/bin/sh\n")
    assert "no cookie was made" in host.run("--apply").stderr


def test_the_apps_config_keeps_what_it_has(host: Host) -> None:
    host.app_config.parent.mkdir(parents=True)
    old = {"theme": "dark", "mcpServers": {"other": {"command": "x"}}}
    host.app_config.write_text(json.dumps(old))
    host.ok("--apply")
    new = json.loads(host.app_config.read_text())
    assert new.pop("mcpServers") == {
        "other": {"command": "x"},
        "cct-call": {"command": "/usr/local/libexec/cct-call-mcp", "args": []},
    }
    assert new == {"theme": "dark"}
    (copy,) = host.app_config.parent.glob("*.json.*")
    assert json.loads(copy.read_text()) == old


def test_the_config_comes_back(host: Host) -> None:
    host.app_config.parent.mkdir(parents=True)
    first = '{"theme":"dark"}'  # not as json.dumps would write it
    host.app_config.write_text(first)
    host.ok("--apply")
    kept = {p: p.read_bytes() for p in host.app_config.parent.glob("*.before-cct-call.*")}
    host.ok("--apply")  # a second run leaves the first copy alone and makes no other
    assert {p: p.read_bytes() for p in host.app_config.parent.glob("*.before-*")} == kept
    host.ok("--remove", "--apply")
    assert host.app_config.read_text() == first
    # changed since then: only our entry goes
    host.ok("--apply")
    now = json.loads(host.app_config.read_text())
    now["theme"], now["mcpServers"]["other"] = "light", {"command": "x"}
    host.app_config.write_text(json.dumps(now))
    host.ok("--remove", "--apply")
    left = {"theme": "light", "mcpServers": {"other": {"command": "x"}}}
    assert json.loads(host.app_config.read_text()) == left
    assert "no entry of ours" in host.ok("--remove", "--apply")


def test_another_server_of_that_name_stays(host: Host) -> None:
    host.app_config.parent.mkdir(parents=True)
    text = '{"mcpServers": {"cct-call": {"command": "mine"}}}'
    host.app_config.write_text(text)
    assert "another server called cct-call" in host.run("--apply").stderr
    assert host.app_config.read_text() == text


@pytest.mark.parametrize("text", ["[]", "{", '{"mcpServers": []}'])
def test_a_config_it_cannot_read_is_left_alone(host: Host, text: str) -> None:
    host.app_config.parent.mkdir(parents=True)
    host.app_config.write_text(text)
    got = host.run("--apply")
    assert (got.returncode, host.app_config.read_text()) == (1, text)
    assert "nothing was written" in got.stderr
    assert host.ran("systemctl --user enable") == []


def test_a_file_that_differs_is_kept(host: Host) -> None:
    host.units.mkdir(parents=True)
    (host.units / "cct-call-wm.service").write_text("mine\n")
    host.ok("--apply")
    (copy,) = host.units.glob("cct-call-wm.service.*")
    assert copy.read_text() == "mine\n"


def test_the_sound_devices(host: Host) -> None:
    host.ok("--apply")
    text = (host.home / ".config/pipewire/pipewire.conf.d/99-cct-call.conf").read_text()
    objects, modules = text.split("context.modules")
    for name in ("cct-call-out", "cct-call-mic"):
        assert f'node.name        = "{name}"' in objects
    assert 'target.object       = "cct-call-mic"' in modules
    playback = modules.split("playback.props")[1]
    assert '"cct-call-voice"' in playback and '"Audio/Source"' in playback


def test_defaults_that_cannot_be_set_back_are_said(host: Host) -> None:
    host.set(stuck="")
    assert "They were: speakers, webcam" in host.ok("--apply")


def test_pipewire_without_the_devices_stops_it(host: Host) -> None:
    host.set(broken="")
    assert "did not make cct-call-voice" in host.run("--apply").stderr
    assert host.ran("systemctl --user enable") == []


def test_an_app_that_is_open_elsewhere_stops_it(host: Host) -> None:
    host.set(open="")
    assert "Quit it first" in host.run("--apply").stderr
    assert host.files() == []
    host.set(active="cct-call-app.service\n")  # it is ours: a second run
    host.ok("--apply")


def test_the_packages(host: Host) -> None:
    host.set(installed=None)
    host.ok("--apply")
    ran = host.ran("sudo")
    assert any("xvfb openbox x11vnc" in ln for ln in ran)
    assert any(ln.endswith("install -y claude-desktop") for ln in ran)
    host.set(key=f"pub:x\nfpr:::::::::{KEY}:\npub:y\nfpr:::::::::00:\n")
    assert "not the one expected key: 2" in host.run("--apply").stderr
    assert not any(ln.endswith("install -y claude-desktop") for ln in host.ran("sudo"))


def test_check(host: Host) -> None:
    got = host.run("--check")
    assert got.returncode == 1
    assert "FAIL: the screen has a real cookie" in got.stdout
    host.ok("--apply")
    units = ("cct-call-screen", "cct-call-wm", "cct-call-app", "cct-call-host")
    host.set(active="".join(f"{u}.service\n" for u in units))
    assert "RESULT: ALL PASS" in host.ok("--check")
    assert host.ran("sudo") == []


def test_remove_only_moves(host: Host) -> None:
    host.ok("--apply")
    before = {p: p.read_bytes() for p in host.files()}
    assert host.app_config in before
    host.ok("--remove")
    assert {p: p.read_bytes() for p in host.files()} == before
    out = host.ok("--remove", "--apply")
    assert "not every unit was there" in out
    assert sorted(p.read_bytes() for p in host.files()) == sorted(before.values())
    assert list(host.units.glob("*.service")) == []
    assert host.cookie.exists() and not host.app_config.exists()  # it had only our entry


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (("--vnc-port", "80"), "a port from 1024"),
        (("--vnc-port",), "needs a number"),
        (("--agent",), "needs a name"),
        (("--agent", "a\nb"), "not an agent's name"),
        (("--user", "x"), "Unknown option"),
    ],
)
def test_refused_arguments(host: Host, args: tuple[str, ...], why: str) -> None:
    got = host.run(*args)
    assert (got.returncode, why in got.stderr) == (2, True)


def test_never_as_root(host: Host) -> None:
    host.set(uid="0\n")
    got = host.run("--apply")
    assert (got.returncode, "not as root" in got.stderr) == (2, True)
    assert host.files() == []
