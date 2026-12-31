"""etc/calls/cct-call-into: what is behind the Claude app's two sound devices.

A stand-in sound server (test/calls_leg/pactl on a JSON file), a made-up /proc, and stand-ins for
pw-loopback, parec, pacat and the press helper. No sound server, no app, no display, no real /proc.
"""

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest
from conftest import wait_for

from plugins.calls import into

ETC = Path(__file__).resolve().parent.parent / "etc" / "calls"
SCRIPT = ETC / "cct-call-into"
PACTL = Path(__file__).resolve().parent / "calls_leg" / "pactl"
APP = 4000  # the app's first process; 4001 is a child of it
WATCH = """[ "$1" = start ] || exit 0
exec /bin/bash -c 'echo pressed; while read -rN1 _; do cat {look} 2>/dev/null || echo ok; done'
"""


def _load():
    """The service as a module, with the folder of its sockets still the real one: see `lab`."""
    loader = importlib.machinery.SourceFileLoader("cct_call_into", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def _tool(folder, name, body):
    p = folder / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)


def stream(index, device, pid=None, name="", **more):
    """A row as pactl has it. The devices are numbers there: see the stand-in."""
    props = {"node.name": name, **({"application.process.id": str(pid)} if pid else {})}
    return {"index": index, "device": device, "mute": False, "properties": props, **more}


class Lab:
    def __init__(self, tmp, mod):
        self.tmp, self.mod, self.proc = tmp, mod, tmp / "proc"
        self.graph, self.words = tmp / "graph", tmp / "pressed"
        self.log, self.mode = tmp / "pactl.log", tmp / "mode"
        self.look = tmp / "look"  # what the press helper answers; "ok" when it is not there
        self.host = self.thread = self.switch = None

    def process(self, pid, parent, start=7, exe=None, env=()):
        d = self.proc / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        rest = ["S", str(parent), *["0"] * 17, str(start), "0"]
        (d / "stat").write_text(f"{pid} (odd ) name) " + " ".join(rest))
        (d / "environ").write_bytes(b"\0".join(w.encode() for w in env))
        with contextlib.suppress(FileNotFoundError):
            (d / "exe").unlink()
        if exe:
            (d / "exe").symlink_to(exe)

    def app(
        self, start=7, env=("SECRET=x", "PULSE_SOURCE=cct-into-mic", "PULSE_SINK=cct-into-out")
    ):
        self.process(APP, 1, start, "/opt/app", env)
        self.process(APP + 1, APP, start)  # a sandbox hides its program

    def put(self, source=(), sink=(), devices=("cct-into-in", "cct-into-out", "cct-into-mic")):
        """The streams that are there, besides the one of the sound server itself."""
        fixed = stream(1, "cct-into-in.monitor", name="cct-into-mic.capture")
        new = {"devices": list(devices), "source": [fixed, *source], "sink": list(sink)}
        (self.tmp / "graph.new").write_text(json.dumps(new))
        os.replace(self.tmp / "graph.new", self.graph)

    def did(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def ways(self):
        """The ways of the desk that run now."""
        return sorted(n for n, p in dict(self.switch.ways).items() if p.poll() is None)

    def make(self):
        self.switch = self.mod.Switch("/opt/app", str(self.tmp / "state" / "into-open"))
        return self.switch

    def serve(self):
        self.make().start()
        self.mod.begin(self.switch)
        args = types.SimpleNamespace(mic="cct-into-in", out="cct-into-out")
        self.host = self.mod.Into(args, self.switch)
        self.thread = threading.Thread(target=self.host.run, daemon=True)
        self.thread.start()

    def close(self):
        if self.host:
            self.host.stop = True
            self.thread.join(20)
        if self.switch and self.switch.is_alive():
            self.switch.over = True
            self.switch.set("parked")
            self.switch.join(20)


class Client:
    def __init__(self, lab):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(20)
        self.s.connect(lab.mod.H.SOCK)
        self.f = self.s.makefile("rb")

    def record(self):
        kind, size = struct.unpack(">cH", self.f.read(3))
        return kind, self.f.read(size)

    def told(self):
        """The next word; the sound before it is skipped."""
        kind = b"A"
        while kind == b"A":
            kind, data = self.record()
        return json.loads(data)

    def heard(self):
        """The next record is sound."""
        return self.record()[0] == b"A"

    def leave(self):
        self.s.shutdown(socket.SHUT_WR)
        return self.told()


@pytest.fixture
def patient(lab, monkeypatch):
    """The lab for a test that waits for one reason a call is held: a slow answer of the fake
    helper under load must not hold it as "silent" first (ANSWER_S is 1 s on a real host)."""
    monkeypatch.setattr(lab.mod.H, "ANSWER_S", 10)
    return lab


@pytest.fixture
def lab(tmp_path, monkeypatch):
    mod = _load()
    tools = tmp_path / "bin"
    for d in (tools, tmp_path / "run", tmp_path / "state"):
        d.mkdir(mode=0o700)
    lab = Lab(tmp_path, mod)
    lab.words.touch()
    lab.mode.write_text("ok")
    shutil.copy(PACTL, tools / "pactl")
    _tool(tools, "parec", "exec yes\n")
    _tool(tools, "pacat", f"exec cat > {tmp_path}/heard\n")
    _tool(tools, "pw-loopback", f'echo "$*" >> {tmp_path}/ways\nexec sleep 600\n')
    refuse = f'case "$(cat {lab.mode})" in "$1 refused") echo "no: a test" >&2; exit 40;;'
    refuse += ' "$1 slow") sleep 1;;'
    refuse += ' "$1 slow-refused") sleep 1; echo "no: a test" >&2; exit 40;; esac\n'
    refuse += f'case "$(cat {lab.mode})" in "$1 cut") echo "no: cut" >&2; exit 1;; esac\n'
    _tool(
        tools,
        "press",
        f'echo "$1" >> {lab.words}\n{refuse}' + WATCH.replace("{look}", str(lab.look)),
    )
    _tool(tools, "gdbus", f'echo "$*" >> {tmp_path}/notices\n')
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setattr(mod, "PROC", str(lab.proc))
    lab.mod.places(str(tmp_path / "run"), str(tmp_path / "state"))[0].close()
    monkeypatch.setattr(mod.H, "PRESS", str(tools / "press"))
    monkeypatch.setattr(mod.H, "POLL_S", 0.02)
    (lab.proc / "sys/kernel/random").mkdir(parents=True)
    (lab.proc / "sys/kernel/random/boot_id").write_text("b1\n")
    lab.app()
    lab.put()
    yield lab
    lab.close()


def in_call(lab):
    """A call that is up, with sound: the app records from MIC, and only we play into IN."""
    c = Client(lab)
    assert c.told() == {"hello": "cct-call-into 1"}
    assert c.told()["app"] == "pressed"
    settle(lab)
    assert c.heard()
    return c


def settle(lab, source="cct-into-mic", **more):
    lab.put(
        source=[stream(5, source, APP + 1)],
        sink=[stream(6, "cct-into-in", lab.switch.player), stream(7, "cct-into-out", APP + 1)],
        **more,
    )


# ---- the desk
def test_the_desk_opens_the_microphone_only_while_the_app_records(lab):
    lab.serve()
    wait_for(lambda: lab.ways() == ["out"])
    lab.put(source=[stream(5, "cct-into-mic", 77)])  # another program: not the app's need
    lab.put(source=[stream(5, "cct-into-mic", APP + 1)])
    wait_for(lambda: lab.ways() == ["mic", "out"])
    lab.put()
    wait_for(lambda: lab.ways() == ["out"])
    lines = (lab.tmp / "ways").read_text().splitlines()
    assert sorted(lines) == [
        "-n cct-into-desk-mic -P cct-into-in -o { node.dont-reconnect = true }",
        "-n cct-into-desk-out -C cct-into-out"
        " -i { stream.capture.sink = true node.dont-reconnect = true }",
    ]
    assert not [ln for ln in lab.did() if "move" in ln or "mute" in ln]


def test_at_the_desk_the_human_may_choose_another_microphone(lab):
    switch = lab.make()
    switch.mode = "desk"
    lab.put(source=[stream(5, "room", APP)])
    switch.look()
    assert [ln for ln in lab.did() if "list" not in ln] == []
    switch.set("parked")


def test_a_change_that_a_new_subscription_missed_is_seen_within_a_second(lab):
    switch = lab.make()
    switch.since, switch.events = 100.0, None
    switch.mode = "desk"
    assert switch.pause(200) == lab.mod.LOOK_S  # nobody tells us of changes
    switch.events = object()
    assert [switch.pause(105), switch.pause(200)] == [lab.mod.LOOK_S, lab.mod.IDLE_S]
    switch.mode = "call"
    assert switch.pause(200) == lab.mod.LOOK_S


def test_without_our_devices_the_desk_has_no_way(lab):
    switch = lab.make()
    switch.set("desk")
    lab.put(devices=["cct-into-out", "cct-into-mic"])
    switch.look()
    assert switch.ways == {}


# ---- desk -> call
@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda lab: shutil.rmtree(lab.proc / str(APP)), "is not running, or more than once"),
        (lambda lab: lab.process(4100, 1, exe="/opt/app"), "is not running, or more than once"),
        (lambda lab: lab.app(env=["PULSE_SOURCE=cct-into-mic"]), "was not started with"),
        (lambda lab: (lab.proc / str(APP) / "environ").unlink(), "was not started with"),
        (lambda lab: lab.put(source=[stream(5, "cct-into-mic", APP + 1)]), "using the microphone"),
        (lambda lab: lab.put(devices=["cct-into-in"]), "devices are not there"),
        (lambda lab: lab.graph.write_text("odd"), "devices are not there"),
        (lambda lab: lab.put(sink=[stream(6, "speaker", APP)]), "another microphone or speaker"),
        (lambda lab: lab.put(sink=[stream(6, "cct-into-in", 99)]), "another program played"),
        (lambda lab: lab.put(source=[stream(6, "room")]), "cannot be told apart"),
        (lambda lab: os.unlink(lab.mod.H.PRESS), "press helper is not installed"),
        (lambda lab: Path(lab.mod.H.OFF).touch(), "calls into this computer are switched off"),
        (lambda lab: (lab.tmp / "state" / "into-open.new").mkdir(), "cannot note the call"),
    ],
)
def test_a_call_that_may_not_begin_presses_nothing(lab, monkeypatch, change, why):
    monkeypatch.setattr(lab.mod, "SETTLE_S", 0.2)
    lab.serve()
    change(lab)
    c = Client(lab)
    assert c.told() == {"hello": "cct-call-into 1"}
    assert why in c.told()["end"]
    assert lab.words.read_text() == ""
    assert not os.path.exists(lab.switch.note)
    assert lab.switch.mode == "desk"
    assert not [ln for ln in lab.did() if "move" in ln or "mute" in ln]


def test_the_microphone_of_the_desk_is_off_before_the_call_begins(lab):
    lab.serve()
    wait_for(lambda: lab.ways() == ["out"])
    way = lab.switch.ways["out"]
    c = in_call(lab)
    assert way.returncode == -signal.SIGKILL
    assert lab.ways() == []
    assert json.loads(Path(lab.switch.note).read_text()) == {"boot": "b1", "pid": APP, "start": 7}
    second = Client(lab)
    assert [second.told(), second.told()] == [
        {"hello": "cct-call-into 1"},
        {"end": "another call is on"},
    ]
    c.leave()


# ---- in the call
def test_no_sound_passes_before_the_app_was_seen_to_listen_to_us(lab):
    lab.serve()
    c = Client(lab)
    assert c.told() == {"hello": "cct-call-into 1"}
    assert c.told()["app"] == "pressed"
    c.s.sendall(b"\1" * 1920)
    c.s.settimeout(0.6)
    with pytest.raises(TimeoutError):
        c.record()
    assert (lab.tmp / "heard").read_bytes() == b""
    settle(lab)
    c.s.settimeout(20)
    c.f = c.s.makefile("rb")
    assert c.heard()
    c.s.sendall(b"\2" * 1920)
    wait_for(lambda: b"\2" in (lab.tmp / "heard").read_bytes())
    assert b"\1" not in (lab.tmp / "heard").read_bytes()


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda lab: settle(lab, "room"), "another microphone or speaker"),
        (lambda lab: lab.put(sink=[stream(8, "cct-into-in", 99)]), "another program played"),
        (lambda lab: settle(lab, devices=["cct-into-out"]), "sound system stopped or changed"),
        (lambda lab: lab.app(start=8), "closed or started again"),
        (lambda lab: shutil.rmtree(lab.proc / str(APP)), "closed or started again"),
    ],
)
def test_a_call_is_held(patient, change, why):
    lab = patient
    lab.serve()
    c = in_call(lab)
    change(lab)
    held, end = c.told(), c.told()
    assert why in held["held"]
    assert "new chat" not in held["held"]
    assert end["end"].startswith("held: ")
    wait_for(lambda: lab.switch.mode == "desk")
    assert lab.words.read_text().split() == ["start", "end"]


def test_a_room_microphone_is_taken_from_the_app_at_once(patient):
    lab = patient
    lab.serve()
    c = in_call(lab)
    settle(lab, "room")
    wait_for(lambda: "move-source-output 5 cct-into-mic" in lab.did())
    assert "another microphone" in c.told()["held"]


def test_a_stream_that_does_not_stay_moved_is_muted_until_the_desk(lab):
    switch = lab.make()
    lab.put(source=[stream(5, "room", APP, stuck=True)], sink=[stream(6, "speaker", APP)])
    switch.look()
    switch.look()
    switch.look()
    did = [ln for ln in lab.did() if "list" not in ln]
    assert did == [
        "move-source-output 5 cct-into-mic",
        "move-sink-input 6 cct-into-out",
        "set-source-output-mute 5 1",
    ]
    switch.set("desk")
    switch.look()
    assert lab.did()[-1] == "set-source-output-mute 5 0"
    switch.set("parked")


def test_the_number_of_a_muted_stream_may_be_another_programs_by_now(lab):
    switch = lab.make()
    lab.put(source=[stream(5, "room", APP, refuses=True)])
    switch.look()
    switch.mode = "desk"
    lab.graph.write_text("odd")  # a look that did not work forgets nothing
    switch.look()
    assert switch.muted == {("source", 5)}
    lab.put(source=[{**stream(5, "room", 99), "mute": True}])
    switch.look()
    assert switch.muted == set()
    assert not [ln for ln in lab.did() if ln == "set-source-output-mute 5 0"]
    switch.set("parked")


def test_a_stream_that_cannot_be_moved_is_muted(lab):
    switch = lab.make()
    lab.put(source=[stream(5, "room", APP, refuses=True)])
    switch.look()
    assert lab.did()[-1] == "set-source-output-mute 5 1"


@pytest.mark.parametrize(
    ("seen", "listened", "now", "want"),
    [
        ((0.0, "graph"), 0.0, 101, ""),  # no look yet
        ((99.0, None), 99.0, 101, ""),  # one from before the press
        ((99.0, "feed"), 99.0, 101, "feed"),
        ((99.0, None), 99.0, 104, "graph"),
        ((100.5, None), 100.5, 101, None),
        ((100.5, None), 100.5, 104, "graph"),  # the looks stopped
        ((102.0, None), 0.0, 103, ""),
        ((110.0, None), 0.0, 110.5, "deaf"),
        ((120.0, None), 115.0, 120.5, ""),  # it opens its microphone again
        ((126.0, None), 115.0, 126.5, "deaf"),
    ],
)
def test_when_sound_may_pass(lab, seen, listened, now, want):
    switch = lab.make()
    switch.seen, switch.listened = seen, listened
    assert switch.held(now, 100.0) == want


# ---- the end of a call
def test_after_the_end_was_seen_the_desk_is_back(lab):
    lab.serve()
    c = in_call(lab)
    assert c.leave() == {"end": "hung up"}
    wait_for(lambda: lab.switch.mode == "desk")
    assert not os.path.exists(lab.switch.note)
    lab.put()
    wait_for(lambda: lab.ways() == ["out"])


def test_an_end_that_was_not_seen_keeps_the_app_parked(lab):
    lab.serve()
    c = in_call(lab)
    lab.mode.write_text("end refused")
    assert c.leave() == {"end": "hung up", "app_error": "no: a test"}
    wait_for(lambda: lab.host.call is None)
    assert (lab.switch.mode, lab.ways()) == ("parked", [])
    settle(lab, "room")  # and the app is still kept off the room
    wait_for(lambda: "move-source-output 5 cct-into-mic" in lab.did())
    c = Client(lab)
    assert c.told()["hello"]
    assert "the last call may still be on" in c.told()["end"]
    lab.app(start=9)  # the app was started again: that call is over
    wait_for(lambda: lab.switch.mode == "desk")


def test_a_refused_start_is_no_open_call(lab):
    """And nothing is pressed: an end button that is there now is the human's own call."""
    lab.serve()
    lab.mode.write_text("start refused")
    c = Client(lab)
    assert c.told()["hello"]
    assert c.told() == {"end": "the call did not start: no: a test"}
    wait_for(lambda: lab.switch.mode == "desk")
    assert lab.words.read_text().split() == ["start"]
    assert not (lab.tmp / "notices").exists()


def test_a_hang_up_during_a_refused_start_presses_no_end(lab):
    """The answer comes when the caller is gone already: an end button is still the human's own."""
    lab.serve()
    lab.mode.write_text("start slow-refused")
    c = Client(lab)
    assert c.told()["hello"]
    wait_for(lab.words.read_text)
    assert c.leave() == {"end": "hung up"}
    wait_for(lambda: lab.switch.mode == "desk")
    assert lab.words.read_text().split() == ["start"]


def test_a_start_that_ended_any_other_way_may_be_a_call(lab):
    lab.serve()
    lab.mode.write_text("start cut")
    c = Client(lab)
    assert c.told()["hello"]
    assert "the call did not start: no: cut" in c.told()["end"]
    wait_for(lambda: lab.switch.mode == "desk")
    assert lab.words.read_text().split() == ["start", "end"]


def test_an_end_that_was_not_seen_is_told_on_the_desktop_too(lab):
    lab.serve()
    c = in_call(lab)
    assert not (lab.tmp / "notices").exists()
    lab.mode.write_text("end cut")
    assert c.leave() == {"end": "hung up", "app_error": "no: cut"}
    wait_for((lab.tmp / "notices").exists)
    assert lab.switch.mode == "parked"


def test_no_sound_passes_while_the_helper_says_wait(lab):
    lab.serve()
    lab.look.write_text("wait\n")
    c = Client(lab)
    assert c.told() == {"hello": "cct-call-into 1"}
    assert c.told()["app"] == "pressed"
    settle(lab)
    c.s.sendall(b"\1" * 1920)
    c.s.settimeout(1)
    with pytest.raises(TimeoutError):
        c.record()
    assert (lab.tmp / "heard").read_bytes() == b""
    lab.look.unlink()
    c.s.settimeout(20)
    c.f = c.s.makefile("rb")
    assert c.heard()
    c.s.sendall(b"\2" * 1920)
    wait_for(lambda: b"\2" in (lab.tmp / "heard").read_bytes())
    assert b"\1" not in (lab.tmp / "heard").read_bytes()  # what came before is not kept


@pytest.mark.parametrize(
    ("word", "why"),
    [
        ("lock", "was locked"),
        ("session", "another session"),
        ("noend", "did not start"),
        ("x", "wrong"),
    ],
)
def test_the_helpers_reasons_hold_the_call(patient, word, why):
    lab = patient
    lab.serve()
    c = in_call(lab)
    lab.look.write_text(word + "\n")
    assert why in c.told()["held"]


def test_the_log_tells_a_change_of_the_pictures(lab, monkeypatch):
    monkeypatch.setenv("HOME", str(lab.tmp))
    empty = lab.mod.sums()
    folder = lab.tmp / ".cct" / "calls" / "into"
    folder.mkdir(parents=True)
    (folder / "talk.ppm").write_text("a")
    one = lab.mod.sums()
    (folder / "talk.ppm").write_text("b")
    assert len({empty, one, lab.mod.sums()}) == 3


def test_without_the_sound_tools_nothing_is_pressed(lab, monkeypatch):
    lab.serve()
    (lab.tmp / "bin" / "parec").unlink()
    monkeypatch.setenv("PATH", str(lab.tmp / "bin"))
    c = Client(lab)
    assert c.told()["hello"]
    assert "cannot start the call sound" in c.told()["end"]
    wait_for(lambda: lab.switch.mode == "desk")
    assert lab.words.read_text() == ""


# ---- the service
@pytest.mark.parametrize(("press", "mode"), [("ok", "desk"), ("end refused", "parked")])
def test_a_start_after_a_crash_in_a_call(lab, press, mode):
    note = lab.tmp / "state" / "into-open"
    note.write_text(json.dumps({"boot": "b1", "pid": APP, "start": 7}))
    lab.mode.write_text(press)
    lab.serve()
    assert lab.words.read_text() == "end\n"
    assert (lab.switch.mode, note.exists()) == (mode, mode == "parked")
    if mode == "parked":
        wait_for((lab.tmp / "notices").exists)
    else:
        assert not (lab.tmp / "notices").exists()


@pytest.mark.parametrize("why", ["second start", "old"])
def test_the_end_is_not_pressed_again_and_again(lab, why):
    note = lab.tmp / "state" / "into-open"
    note.write_text(json.dumps({"boot": "b1", "pid": APP, "start": 7}))
    if why == "old":
        os.utime(note, (1, 1))
    else:
        assert lab.make().may_try()
    lab.serve()
    assert lab.words.read_text() == ""
    assert lab.switch.mode == "parked"
    wait_for((lab.tmp / "notices").exists)


@pytest.mark.parametrize(
    ("text", "open_"),
    [
        ("", True),
        ("odd", True),
        ('{"pid": 4000, "start": 7}', True),
        ('{"boot": "b1", "pid": 4000, "start": 7}', True),
        ('{"boot": "", "pid": 4000, "start": 7}', True),
        ('{"boot": "b0", "pid": 4000, "start": 7}', False),
        ('{"boot": "b1", "pid": 4000, "start": 6}', False),
    ],
)
def test_a_note_that_cannot_be_read_is_an_open_call(lab, text, open_):
    (lab.tmp / "state" / "into-open").write_text(text)
    assert lab.make().open() is open_


def test_to_quit_the_app_ends_an_open_call_that_cannot_be_read(lab):
    (lab.tmp / "state" / "into-open").write_text("")
    switch = lab.make()
    (lab.proc / str(APP) / "exe").unlink()
    (lab.proc / str(APP) / "exe").symlink_to("/opt/app (deleted)")  # updated while it runs
    assert switch.open()
    whole, lab.mod.PROC = lab.mod.PROC, str(lab.tmp / "run")  # a look that shows nothing at all
    assert switch.open()
    lab.mod.PROC = whole
    (lab.proc / "sys/kernel/random/boot_id").unlink()
    assert lab.mod.boot() == ""
    lab.process(77, 1, exe="/opt/other")
    shutil.rmtree(lab.proc / str(APP))
    assert not switch.open()


def test_a_caller_who_left_during_the_last_end_starts_no_call(lab, monkeypatch):
    lab.serve()
    c = in_call(lab)
    take, takes = lab.switch.take, []
    monkeypatch.setattr(lab.switch, "take", lambda: (takes.append(1), take())[1])
    lab.put()
    lab.mode.write_text("end slow")
    c.s.shutdown(socket.SHUT_WR)
    wait_for(lambda: lab.words.read_text().split() == ["start", "end"])
    Client(lab).s.shutdown(socket.SHUT_RDWR)
    third = Client(lab)
    assert third.told() == {"hello": "cct-call-into 1"}
    assert third.told()["app"] == "pressed"
    assert lab.words.read_text().split() == ["start", "end", "start"]
    assert len(takes) == 1  # the desk was not even parked for the one who left


def test_a_caller_who_left_during_the_looks_starts_no_call(lab, monkeypatch):
    lab.serve()
    take, clients, taken = lab.switch.take, [], []

    def slow():
        why = take()
        wait_for(lambda: clients)
        clients[0].s.sendall(b"\1" * 100)  # sound that was sent before does not hide it
        clients[0].s.shutdown(socket.SHUT_RDWR)
        taken.append((why, os.path.exists(lab.switch.note)))
        return why

    monkeypatch.setattr(lab.switch, "take", slow)
    clients.append(Client(lab))
    wait_for(lambda: taken and lab.switch.mode == "desk")
    assert taken == [(None, True)]
    assert not os.path.exists(lab.switch.note)
    monkeypatch.undo()
    assert lab.words.read_text() == ""


def test_a_switch_that_fails_ends_the_service(lab, capfd):
    lab.serve()
    wait_for(lambda: lab.ways() == ["out"])
    lab.put(sink=[{**stream(6, "speaker"), "properties": "odd"}])
    lab.thread.join(20)
    assert not lab.thread.is_alive()
    assert lab.ways() == []
    out = capfd.readouterr()
    assert "the switch failed: AttributeError" in out.out + out.err


def test_the_folders_must_be_closed_and_only_one_runs(lab, tmp_path):
    run, state = str(tmp_path / "run"), str(tmp_path / "state")
    lock, note = lab.mod.places(run, state)
    assert note == state + "/into-open"
    with pytest.raises(SystemExit, match="another one runs"):
        lab.mod.places(run, state)
    lock.close()
    os.chmod(state, 0o755)
    with pytest.raises(SystemExit, match="closed to others"):
        lab.mod.places(run, state)


def test_killed_at_the_desk_no_way_to_the_microphone_is_left(lab):
    """SIGKILL: the service can close nothing itself."""
    code = f"""
import importlib.machinery, importlib.util, sys, time
loader = importlib.machinery.SourceFileLoader("into", {str(SCRIPT)!r})
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("into", loader))
loader.exec_module(mod)
mod.PROC = {str(lab.proc)!r}
switch = mod.Switch("/opt/app", "/nowhere")
switch.start()
switch.set("desk")
while len(switch.ways) < 2:
    time.sleep(0.01)
print(*(p.pid for p in switch.ways.values()), switch.events.pid, flush=True)
time.sleep(60)
"""
    lab.put(source=[stream(5, "cct-into-mic", APP)])
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as p:
        kids = [os.pidfd_open(int(w)) for w in p.stdout.readline().split()]
        p.kill()
    assert len(kids) == 3
    for fd in kids:
        assert lab.mod.select.select([fd], [], [], 20)[0]
        os.close(fd)


def test_killed_in_a_call_the_app_stays_parked(lab):
    """SIGKILL: nothing opens the desk, the sound tools end, the next start stays parked."""
    run, state = lab.tmp / "run", lab.tmp / "state"
    code = f"""
import importlib.machinery, importlib.util, json, sys, types
loader = importlib.machinery.SourceFileLoader("into", {str(SCRIPT)!r})
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("into", loader))
loader.exec_module(mod)
lock, note = mod.places({str(run)!r}, {str(state)!r})
mod.PROC, mod.H.PRESS = {str(lab.proc)!r}, {lab.mod.H.PRESS!r}
switch = mod.Switch("/opt/app", note)
switch.start()
mod.begin(switch)
host = mod.Into(types.SimpleNamespace(mic=mod.IN, out=mod.OUT), switch)
take = switch.set
def told(mode):
    take(mode)
    print(mode, flush=True)
switch.set = told
call = mod.Call.__init__
def made(self, *a):
    call(self, *a)
    print(*(p.pid for p in self.tools.values()), flush=True)
mod.Call.__init__ = made
host.run()
"""
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as p:
        try:
            wait_for(lambda: os.path.exists(lab.mod.H.SOCK) and (lab.tmp / "ways").exists())
            c = Client(lab)
            assert c.told() == {"hello": "cct-call-into 1"}
            assert [p.stdout.readline(), p.stdout.readline()] == ["parked\n", "call\n"]
            kids = [os.pidfd_open(int(w)) for w in p.stdout.readline().split()]
            assert c.told()["app"] == "pressed"
        finally:
            p.kill()
    ways = (lab.tmp / "ways").read_text()
    for fd in kids:
        assert lab.mod.select.select([fd], [], [], 20)[0]
        os.close(fd)
    lab.mode.write_text("end refused")
    lab.serve()
    assert lab.switch.mode == "parked"
    assert (lab.tmp / "ways").read_text() == ways


def test_a_sound_server_that_starts_again_is_listened_to_again(lab):
    lab.serve()
    wait_for(lambda: lab.switch.events and lab.ways() == ["out"])
    first = lab.switch.events
    lab.put(devices=[])
    first.kill()
    wait_for(lambda: lab.switch.events is not first and lab.ways() == [])
    lab.put()
    wait_for(lambda: lab.ways() == ["out"])


def test_the_devices_are_the_ones_in_the_sound_servers_file():
    mod, text = _load(), (ETC / "cct-call-into.pipewire.conf").read_text()
    for name in (mod.IN, mod.MIC, mod.OUT, mod.CAPTURE):
        assert f'"{name}"' in text
    unit = (ETC / "cct-call-into.service").read_text()
    assert "KillMode=mixed" in unit
    assert mod.HELLO == "cct-call-into 1"


def test_the_program_stops_when_it_is_told_to(lab, monkeypatch):
    monkeypatch.setattr(
        lab.mod, "places", lambda _run, _state: (open(os.devnull), str(lab.tmp / "o"))
    )
    threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        assert lab.mod.main(["--app", "/opt/app"]) == 0
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    assert not os.path.exists(lab.mod.H.SOCK)


def test_the_hello_is_the_one_the_dash_waits_for(lab):
    assert lab.mod.HELLO == into.HELLO
