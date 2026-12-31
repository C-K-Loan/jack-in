"""etc/calls/cct-call-into-press: the two clicks on the human's own desktop.

A private Xvfb with a drawn app; stand-ins for the login service and the screensaver; a made-up
/proc. The helper runs as a program of its own, since a second process of it may kill it. Never a
real desktop, app, session or login service.
"""

import contextlib
import ctypes as C
import json
import os
import pty
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import test_call_press as press
from conftest import wait_for
from test_call_press import BLACK, BLUE, GREEN, GREY, RED, WHITE, xvfb  # noqa: F401

pytestmark = press.pytestmark
SCRIPT = Path(__file__).resolve().parent.parent / "etc" / "calls" / "cct-call-into-press"
APP = 4000
SIZE = (420, 220)
AT = {"session": (150, 20), "talk": (380, 180), "end": (380, 180), "rest": (200, 100)}
NAME = ((60, 12, 90, 16, BLACK), (64, 16, 30, 6, WHITE))
OTHER = ((60, 12, 90, 16, BLACK), (64, 16, 60, 6, WHITE))
HELPER = """
import importlib.machinery, importlib.util, json, os, sys, time, types
script, given = sys.argv[1], json.loads(sys.argv[2])
loader = importlib.machinery.SourceFileLoader("helper", script)
m = importlib.util.module_from_spec(importlib.util.spec_from_loader("helper", loader))
loader.exec_module(m)
home, tmp = given["home"], given["tmp"]
m.pwd = types.SimpleNamespace(getpwuid=lambda _: types.SimpleNamespace(pw_dir=home))
m.RUNTIME, m.INTO.PROC = tmp + "/run-{}", tmp + "/proc"
m.P.server_is_ours = lambda _display: None
real = m.answer
m.answer = lambda *argv: real(f"{tmp}/bin/{argv[0]}", *argv[1:])
m.Desktop.dark = lambda _self: os.path.exists(tmp + "/dark")
m.P.GAP_S, m.P.MAX_RUNS = 0, 99
m.IDLE_S = {"start": 0, "end": 0}  # the test moved the pointer just now
m.AIM_S, m.READY_S, m.GRAB_S, m.ANSWER_S = 9, 9, 9, 9
exec(given["more"])
sys.exit(m.main(given["args"]))
"""


def draw(rects, at, size):
    """The w x h picture around `at` of a page drawn with `rects`, as a P6 file."""
    (w, h), out = size, bytearray()
    for y in range(at[1] - h // 2, at[1] - h // 2 + h):
        for x in range(at[0] - w // 2, at[0] - w // 2 + w):
            colour = GREY
            for a, b, c, d, paint in rects:
                if a <= x < a + c and b <= y < b + d:
                    colour = paint
            out += colour.to_bytes(3, "big")
    return b"P6\n%d %d\n255\n" % (w, h) + bytes(out)


def button(colour, bar=WHITE):
    x, y = AT["talk"]
    return (x - 12, y - 12, 24, 24, colour), (x - 8, y - 2, 16, 4, bar)


TALK, END, OVER = button(RED), button(BLUE), button(BLUE, GREEN)


class Fake:
    """The drawn app, and the desktop around it. `pump` is its life; the test calls it."""

    def __init__(self, tmp, desk):
        self.tmp, self.desk, self.x, self.d = tmp, desk, desk.x, desk.d
        win, ptr, n = C.c_ulong, C.c_void_p, C.c_int
        self.x.XChangeProperty.argtypes = [ptr, win, win, win, n, n, C.c_char_p, n]
        self.x.XSetInputFocus.argtypes = [ptr, win, n, win]
        self.x.XRaiseWindow.argtypes = [ptr, win]
        self.name, self.on, self.ends, self.starts = NAME, False, True, True
        self.clicks, self.at_hover, self.hover, self.drawn = [], None, False, None
        self.extra = ()
        self.w = self.open()

    def text(self, w, name, value):
        atom = self.x.XInternAtom(self.d, name, 0)
        self.x.XChangeProperty(self.d, w, atom, 31, 8, 0, value, len(value))

    def number(self, w, name, value):
        atom, one = self.x.XInternAtom(self.d, name, 0), C.c_ulong(value)
        self.x.XChangeProperty(self.d, w, atom, 33, 32, 0, C.string_at(C.byref(one), 8), 1)

    def open(self, box=(30, 40, *SIZE), cls=b"com.x.app\0com.x.App\0", pid=APP):
        w = self.desk.window("Claude", box)
        self.text(w, b"WM_CLASS", cls)
        self.number(w, b"_NET_WM_PID", pid)
        self.active(w)
        return w

    def active(self, w, focus=None):
        self.number(self.desk.s.root, b"_NET_ACTIVE_WINDOW", w)
        self.x.XSetInputFocus(self.d, focus or w, 1, 0)
        self.x.XSync(self.d, 0)

    def pump(self):
        for at in self.desk.clicked(self.w):
            self.clicks.append(at)
            if not self.on:
                self.on = self.starts
            elif self.ends:
                self.on = False
        px, py = self.desk.s.pointer()
        hover = abs(px - 30 - AT["talk"][0]) < 12 and abs(py - 40 - AT["talk"][1]) < 12
        if hover and not self.hover and self.at_hover:
            self.at_hover()
        self.hover = hover
        page = (*self.name, *((OVER if hover else END) if self.on else TALK), *self.extra)
        if page != self.drawn:
            self.drawn = page
            self.desk.paint(self.w, SIZE, *page)

    def held(self):
        """Whether a mouse button is down."""
        out = [C.c_ulong(), C.c_ulong(), *[C.c_int() for _ in range(4)], C.c_uint()]
        self.x.XQueryPointer(self.d, self.desk.s.root, *map(C.byref, out))
        return bool(out[-1].value & 0x1F00)

    def move(self, x, y):
        self.desk.s.move(x, y)


class Run:
    """One run of the helper, with the app alive beside it."""

    def __init__(self, lab, *args, more="", stdin=subprocess.PIPE):
        given = {"home": str(lab.home), "tmp": str(lab.tmp), "args": args, "more": more}
        self.lab = lab
        self.p = subprocess.Popen(
            [sys.executable, "-c", HELPER, str(SCRIPT), json.dumps(given)],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=press._own_job,  # noqa: PLW1509
        )
        self.lines, self.got = [], 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.p.stdout:
            self.lines.append(line.strip())

    def until(self, done):
        stop = time.monotonic() + 30
        while not done():
            assert time.monotonic() < stop, (self.lines, self.p.poll())
            self.lab.app.pump()
            time.sleep(0.005)

    def line(self):
        self.until(lambda: len(self.lines) > self.got or not self.reader.is_alive())
        self.got += 1
        return self.lines[self.got - 1] if len(self.lines) >= self.got else None

    def ask(self):
        self.p.stdin.write("?")
        self.p.stdin.flush()
        return self.line()

    def ask_until(self, word):
        """Ask until another word than `wait` and `ok` comes, or `word`."""
        said = self.ask()
        stop = time.monotonic() + 20
        while said in ("ok", "wait") and said != word and time.monotonic() < stop:
            time.sleep(0.02)
            said = self.ask()
        return said

    def end(self):
        """-> (exit code, what it said on stderr)."""
        self.until(lambda: self.p.poll() is not None)
        for _ in range(20):  # the app may still have to see a click
            self.lab.app.pump()
            time.sleep(0.005)
        self.reader.join(10)
        with contextlib.suppress(BrokenPipeError):
            if self.p.stdin:
                self.p.stdin.close()
        err = self.p.stderr.read()
        self.p.stderr.close()
        self.p.stdout.close()
        return self.p.returncode, err


class Lab:
    def __init__(self, tmp, xvfb):  # noqa: F811
        self.tmp, self.home = tmp, tmp / "home"
        self.folder = self.home / ".cct" / "calls" / "into"
        self.note = self.home / ".cct" / "calls" / "into-open"
        self.folder.mkdir(parents=True, mode=0o700)
        (tmp / "bin").mkdir()
        run = tmp / f"run-{os.getuid()}"
        run.mkdir()
        self.cookie = run / "Xauthority"
        self.cookie.write_bytes(xvfb.auth.read_bytes())
        self.cookie.chmod(0o600)
        self.conf = {"display": xvfb.display, "cookie": str(self.cookie), "app": "/opt/app"}
        self.conf |= {"class": "com.x.app", "size": f"{SIZE[0]}x{SIZE[1]}", "other": "differs"}
        self.conf |= {name: f"{x},{y}" for name, (x, y) in AT.items()}
        self.save()
        self.picture("session", NAME, (200, 28))
        self.picture("talk", TALK)
        self.picture("end", END)
        self.picture("end-over", OVER, at="end")
        self.sessions("7")
        self.tool("gdbus", "echo '(false,)'")
        self.process(APP, 1, env=("PULSE_SOURCE=cct-into-mic", "PULSE_SINK=cct-into-out"))
        self.wait_call()

    def save(self, **new):
        self.conf |= new
        text = "".join(f"{k} = {v}\n" for k, v in self.conf.items() if v is not None)
        (self.folder / "press.conf").write_text(f"[press]\n{text}")
        (self.folder / "press.conf").chmod(0o600)

    def picture(self, name, rects, size=(32, 32), at=None):
        path = self.folder / f"{name}.ppm"
        path.write_bytes(draw(rects, AT[at or name], size))
        path.chmod(0o600)

    def tool(self, name, body):
        path = self.tmp / "bin" / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def sessions(self, *ids, **new):
        now = {"Class": "user", "Type": "x11", "Active": "yes", "Remote": "no", "Seat": "seat0"}
        said = "\\n".join(f"{k}={v}" for k, v in {**now, "LockedHint": "no", **new}.items())
        rows = "\\n".join(f"{one} {os.getuid()} me seat0" for one in ids)
        self.tool("loginctl", f"case $1 in list-sessions) echo '{rows}';; *) echo '{said}';; esac")

    def process(self, pid, parent, env=(), comm="app", exe="/opt/app"):
        d = self.tmp / "proc" / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "stat").write_text(f"{pid} ({comm}) S {parent} " + "0 " * 17 + "7 0")
        (d / "comm").write_text(comm + "\n")
        (d / "environ").write_bytes(b"\0".join(w.encode() for w in ("SECRET=x", *env)))
        if not (d / "exe").is_symlink():
            (d / "exe").symlink_to(exe)

    def wait_call(self):
        self.note.write_text("{}")

    def refuse(self, why, word="start", more=""):
        """The run clicks nothing and says why."""
        rc, err = Run(self, word, more=more, stdin=subprocess.DEVNULL).end()
        assert (rc, self.app.clicks) == (40, []), err
        assert why in err


@pytest.fixture
def lab(xvfb, tmp_path, monkeypatch):  # noqa: F811
    lab = Lab(tmp_path, xvfb)
    monkeypatch.setenv("XAUTHORITY", str(xvfb.auth))
    lab.desk = press.Desk(press._load(), xvfb.display)
    lab.app = Fake(tmp_path, lab.desk)
    lab.app.move(5, 5)
    lab.app.pump()
    yield lab
    lab.desk.s.close()


def up(lab):
    """A call that is up."""
    r = Run(lab, "start")
    said = r.line()
    assert said == "pressed", r.end()
    assert r.ask_until("ok") == "ok"
    assert lab.app.clicks == [AT["talk"]]
    return r


# ---- before the click
def pixel(lab):
    lab.app.extra = ((240, 20, 1, 1, WHITE),)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda lab: lab.note.unlink(), "no call is waiting"),
        (lambda lab: os.utime(lab.note, (1, 1)), "no call is waiting"),
        (lambda lab: lab.save(other=None), "not compared with another one"),
        (lambda lab: lab.sessions("7", LockedHint="yes"), "the computer is locked"),
        (lambda lab: lab.sessions("7", Type="wayland"), "no single X11 session"),
        (lambda lab: lab.sessions("7", Active="no"), "no single X11 session"),
        (lambda lab: lab.sessions("7", Remote="yes"), "no single X11 session"),
        (lambda lab: lab.sessions("7", "8"), "no single X11 session"),
        (lambda lab: lab.tool("loginctl", "exit 1"), "no single X11 session"),
        (lambda lab: lab.tool("gdbus", "echo '(true,)'"), "the computer is locked"),
        (lambda lab: lab.tool("gdbus", "exit 1"), "the screensaver does not answer"),
        (lambda lab: (lab.tmp / "dark").touch(), "the screen is dark"),
        (lambda lab: lab.app.open(), "2 visible windows"),
        (lambda lab: lab.app.text(lab.app.w, b"WM_CLASS", b"a\0b\0"), "0 visible windows"),
        (lambda lab: lab.app.number(lab.app.w, b"_NET_WM_PID", 5), "not the one of the running"),
        (lambda lab: lab.process(APP, 1), "not started with the call's devices"),
        (lambda lab: lab.save(size="421x220"), "another size"),
        (lambda lab: lab.app.number(lab.desk.s.root, b"_NET_ACTIVE_WINDOW", 1), "not the active"),
        (lambda lab: lab.app.active(lab.app.w, lab.desk.s.root), "not the active"),
        (lambda lab: lab.desk.window("", (440, 60, 90, 9)), "another window lies over"),
        (pixel, "does not show the button"),
        (lambda lab: setattr(lab.app, "name", OTHER), "does not show the button"),
        (lambda lab: setattr(lab.app, "on", True), "still on in the app"),
        (lambda lab: lab.picture("talk", button(GREEN)), "does not show the button"),
        (lambda lab: lab.save(rest="370,170"), "too near"),
        (lambda lab: lab.save(end=None), "no end button is set up"),
        (lambda lab: lab.save(session=None), "`session` is not set up"),
        (lambda lab: (lab.folder / "end-over.ppm").unlink(), "cannot read"),
        (lambda lab: (lab.folder / "talk.ppm").chmod(0o644), "your own file"),
        (lambda lab: lab.folder.chmod(0o755), "your own folder"),
        (lambda lab: lab.cookie.chmod(0o644), "your own file"),
        (lambda lab: lab.cookie.unlink(), "set up the display again"),
        (lambda lab: lab.save(cookie=str(lab.note)), "real path below"),
        (lambda lab: lab.save(display="1"), "must be like :1"),
        (lambda lab: (lab.folder / "press.conf").write_text("odd"), "not usable"),
    ],
)
def test_no_click(lab, change, why):
    change(lab)
    lab.app.pump()
    lab.refuse(why)


def test_somebody_was_there_a_moment_ago(lab):
    lab.desk.click()
    lab.refuse("somebody is using", more="m.IDLE_S['start'] = 60")


def test_a_held_key(lab):
    lab.desk.key(1)
    try:
        lab.refuse("is held")
    finally:
        lab.desk.key(0)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda lab: setattr(lab.app, "name", OTHER), "does not show the button"),
        (lambda lab: lab.desk.key(1, 0), "somebody is using"),
        (lambda lab: lab.desk.click(), "somebody is using"),
        (lambda lab: lab.app.move(300, 90), "somebody is using"),
        (lambda lab: lab.desk.window("", (35, 45, 9, 9)), "another window lies over"),
        (lambda lab: (lab.tmp / "dark").touch(), "the screen is dark"),
    ],
)
def test_a_change_between_the_look_and_the_click(lab, change, why):
    lab.app.at_hover = lambda: change(lab)
    lab.refuse(why)


def test_too_slow_between_the_look_and_the_click(lab):
    lab.refuse("too slow", more="m.AIM_S = 0")


def test_no_look_without_the_watching_process(lab):
    dead = "init = m.Desktop.__init__\ndef made(self, conf, dog):\n    init(self, conf, dog)\n"
    dead += "    os.kill(dog.pid, 9); os.waitpid(dog.pid, 0)\nm.Desktop.__init__ = made"
    lab.refuse("watches the grab does not answer", more=dead)


# ---- the click and the call
def test_a_call_and_its_end(lab):
    r = up(lab)
    assert r.ask() == "ok"
    r.p.stdin.close()
    r.p.stdin = None
    assert r.end()[0] == 0
    rc, err = Run(lab, "end").end()
    assert (rc, err) == (0, "")
    assert lab.app.clicks == [AT["talk"], AT["end"]]
    assert not lab.app.on


def test_wait_until_the_end_button_is_there(lab):
    lab.app.starts = False
    r = Run(lab, "start", more="m.SECOND_S = 1")
    assert r.line() == "pressed"
    assert r.ask() == "wait"
    assert r.ask_until("noend") == "noend"
    assert r.end()[0] == 0
    assert len(lab.app.clicks) == 1


@pytest.mark.parametrize(
    ("change", "word"),
    [
        (lambda lab: lab.desk.key(1, 0), "input"),
        (lambda lab: lab.app.move(50, 60), "input"),
        (lambda lab: setattr(lab.app, "name", OTHER), "session"),
        (lambda lab: lab.desk.window("", (35, 45, 9, 9)), "window"),
        (lambda lab: lab.sessions("7", LockedHint="yes"), "lock"),
        (lambda lab: lab.tool("gdbus", "exit 1"), "lock"),
        (lambda lab: (lab.tmp / "dark").touch(), "lock"),
    ],
)
def test_what_stops_a_call(lab, change, word):
    r = up(lab)
    change(lab)
    assert r.ask_until(word) == word
    r.end()
    assert len(lab.app.clicks) == 1


def test_an_old_answer_about_the_lock_is_none(lab):
    r = Run(lab, "start", more="m.LOCK_OLD_S, m.SECOND_S = 0, 2")
    assert r.line() == "pressed"
    assert r.ask_until("ok") == "noend"
    r.end()


# ---- the end
def test_the_app_ended_its_call_between_the_look_and_the_click(lab):
    """The place of the end button is the one of the button that starts a call."""
    lab.app.on = True
    lab.app.at_hover = lambda: setattr(lab.app, "on", False)
    lab.app.pump()
    rc, err = Run(lab, "end", more="m.P.END_WAIT_S = 1").end()
    assert (rc, lab.app.clicks) == (40, [])
    assert "VOICE CALL MAY STILL BE ON" in err


def test_an_end_click_the_app_ignores_is_not_repeated(lab):
    lab.app.on, lab.app.ends = True, False
    lab.app.pump()
    rc, err = Run(lab, "end", more="m.P.GONE_S = 0.5").end()
    assert (rc, len(lab.app.clicks)) == (1, 1)
    assert "did not go away" in err


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda lab: lab.sessions("7", LockedHint="yes"), "locked"),
        (lambda lab: lab.desk.window("", (35, 45, 9, 9)), "lies over"),
        (lambda lab: lab.app.active(lab.app.w, lab.desk.s.root), "not the active"),
    ],
)
def test_an_end_that_may_not_be_clicked(lab, change, why):
    lab.app.on = True
    lab.app.pump()
    change(lab)
    lab.refuse(why, "end")


def test_the_end_waits_for_the_human_but_not_for_long(lab):
    lab.app.on = True
    lab.app.at_hover = None
    lab.desk.click()
    lab.refuse(
        "somebody is using",
        "end",
        more="m.IDLE_S['end'] = 60; m.time.monotonic = iter(range(0, 9999, 50)).__next__",
    )


def test_somebody_who_comes_during_the_end_stops_it_at_once(lab):
    """Waiting does not help: no tries until the time is over, each with questions on the screen."""
    lab.app.on = True
    lab.app.at_hover = lambda: lab.desk.key(1, 0)
    lab.app.pump()
    more = "plain = m.press\ndef counted(*a, **k):\n    sys.stderr.write('TRY ')\n"
    more += "    plain(*a, **k)\nm.press = counted"
    rc, err = Run(lab, "end", more=more).end()
    assert (rc, lab.app.clicks, err.count("TRY ")) == (40, [], 1)
    assert "VOICE CALL MAY STILL BE ON" in err
    assert "somebody is using" in err


# ---- windows that close while they are asked about
TORN = """
kids = m.P.Screen.children
def torn(self, w):
    found = kids(self, w)
    flag = tmp + "/torn"
    if w == self.root and os.path.exists(flag):
        if open(flag).read() == "once":
            os.unlink(flag)
        found = [*found, 0x7FFFFF0]  # a window that is not there any more
    return found
m.Desktop.children = torn
"""


def test_a_window_that_closes_before_the_click_is_no_click(lab):
    (lab.tmp / "torn").write_text("always")
    lab.refuse("closed during the look", more=TORN)


@pytest.mark.parametrize(("how", "word"), [("once", "ok"), ("always", "window")])
def test_a_window_that_closes_in_the_call(lab, how, word):
    r = Run(lab, "start", more=TORN)
    assert r.line() == "pressed"
    assert r.ask_until("ok") == "ok"
    (lab.tmp / "torn").write_text(how)
    assert r.ask_until("wait") == "wait"  # it is looked at once more
    assert r.ask_until(word) == word
    r.p.stdin.close()  # a call that goes on ends when its questions end
    r.p.stdin = None
    r.end()
    assert len(lab.app.clicks) == 1


def test_an_x_error_just_before_the_click_is_no_click(lab):
    more = "still = m.Call.still\ndef then(self):\n    still(self)\n"
    more += "    self.screen.x.XGetWindowAttributes(self.screen.d, 0x7FFFFF0,"
    more += " m.C.byref(m.P.Attributes()))\nm.Call.still = then"
    lab.refuse("changed just before the click", more=more)


def test_a_window_that_lets_every_click_through_does_not_lie_over_the_app(lab):
    """As the compositor's own window over the whole screen. It is small here: this server does not
    composite, so a window hides what is below it."""
    over = lab.desk.window("", (35, 45, 9, 9))
    ext, ptr, n = C.CDLL("libXext.so.6"), C.c_void_p, C.c_int
    ext.XShapeCombineRectangles.argtypes = [ptr, C.c_ulong, n, n, n, ptr, n, n, n]
    ext.XShapeCombineRectangles(lab.desk.d, over, 2, 0, 0, None, 0, 0, 0)  # input: nothing
    lab.desk.x.XSync(lab.desk.d, 0)
    r = up(lab)
    r.p.stdin.close()
    r.p.stdin = None
    assert r.end()[0] == 0


def test_the_end_does_not_ask_for_the_session(lab):
    lab.app.on, lab.app.name = True, OTHER
    lab.app.pump()
    assert Run(lab, "end").end()[0] == 0


# ---- when it dies
UP = """
def cut(self, *_):
    WHAT
first = m.Desktop.__init__
def made(self, *a):
    first(self, *a)
    send = self.tst.XTestFakeButtonEvent
    def one(d, button, down, wait):
        if not down:
            self.x.XSync(self.d, 0)
            cut(self)
        return send(d, button, down, wait)
    self.tst = types.SimpleNamespace(
        XTestFakeButtonEvent=one, XTestFakeMotionEvent=self.tst.XTestFakeMotionEvent)
m.Desktop.__init__ = made
"""


@pytest.mark.parametrize(
    ("what", "code"),
    [
        ("import signal; os.kill(os.getpid(), signal.SIGKILL)", -signal.SIGKILL),
        ("raise RuntimeError", 1),
        (
            "import socket; socket.socket(fileno=os.dup(self.x.XConnectionNumber("
            "m.C.c_void_p(self.d)))).shutdown(2)",
            1,
        ),
    ],
)
def test_dying_between_down_and_up_lets_go_the_button(lab, what, code):
    """And it never ends with the code that says "no button went down"."""
    rc, err = Run(lab, "start", more=UP.replace("WHAT", what)).end()
    assert rc == code, err
    wait_for(lambda: not lab.app.held())
    lab.app.pump()
    assert lab.app.clicks == [AT["talk"]]  # it had gone down


def test_a_stopped_helper_does_not_freeze_the_screen(lab):
    more = "m.GRAB_S = 0.5\nplain = m.P.look\ndef stop(*a, **k):\n"
    more += "    import signal; os.kill(os.getpid(), signal.SIGSTOP)\nm.P.look = stop"
    run, t0 = Run(lab, "start", more=more), time.monotonic()
    rescue = threading.Timer(25, run.p.kill)  # a grab nobody ends freezes our own X calls
    rescue.start()
    rc, _ = run.end()  # the app's own calls wait while it is frozen
    rescue.cancel()
    assert rc == -signal.SIGKILL
    assert time.monotonic() - t0 < 20  # ended by the helper's watchdog, not by the rescue
    assert lab.app.clicks == []


def test_a_crash_is_not_the_code_for_no_click(lab):
    assert Run(lab, "start", more="m.ready = None").end()[0] == 1
    assert Run(lab, "nothing").end()[0] == 2


def test_the_limits_and_what_it_never_reads():
    text = SCRIPT.read_text() + press.SCRIPT.read_text()
    for name in ("XGetEventData", "keycode", "XLookup", "XkbKey", "FakeKey"):
        assert name not in text
    text = SCRIPT.read_text()
    limits = (
        "NO_CLICK = 40",
        "GRAB_S = 0.5",
        "READY_S = 0.1",
        "AIM_S = 0.2",
        '{"start": 60, "end": 5}',
    )
    for limit in limits:
        assert limit in text
    assert text.count("NO_CLICK\n") == 1  # one place gives it


# ---- check and enrol
def test_check_says_it_all_and_does_nothing(lab):
    r = Run(lab, "check")
    said = json.loads(r.line())
    assert r.end()[0] == 0
    assert {k for k, v in said.items() if v == "ok"} == {
        "lock", "screen", "window", "session", "talk", "other", "ends"
    }  # fmt: skip
    assert "does not show" in said["end"]
    assert lab.desk.s.pointer() == (5, 5)
    lab.save(talk=None, other=None, end=None)
    r = Run(lab, "check")
    said = json.loads(r.line())
    assert (said["talk"], said["other"], said["end"]) == ("not enrolled",) * 3
    assert "no end button" in said["ends"]


QUICK = """
real_time = m.time
m.time = types.SimpleNamespace(
    time=time.time, monotonic=time.monotonic, sleep=lambda s: time.sleep(s / 10))
os.makedirs(f"{tmp}/proc/{os.getpid()}")
open(f"{tmp}/proc/{os.getpid()}/comm", "w").write("python3")
row = f"{os.getpid()} (python3) S PARENT " + "0 " * 17 + "7 0"
open(f"{tmp}/proc/{os.getpid()}/stat", "w").write(row)
"""


def enrol(lab, what, at=None, parent=1):
    main, side = pty.openpty()
    try:
        r = Run(lab, "enrol", what, more=QUICK.replace("PARENT", str(parent)), stdin=side)
        r.line()
        if at:
            lab.app.move(30 + at[0], 40 + at[1])
            r.line()
            lab.app.move(5, 5)
        return (*r.end(), r.lines)
    finally:
        os.close(main)
        os.close(side)


def test_enrol_takes_what_start_and_end_need(lab):
    lab.note.unlink()
    whole = {p.name: p.read_bytes() for p in lab.folder.glob("*.ppm")}
    for path in lab.folder.glob("*.ppm"):
        path.unlink()
    lab.save(size=None, other=None, **dict.fromkeys(AT))
    for what in ("session", "rest", "talk"):
        assert enrol(lab, what, AT[what])[0] == 0
    lab.app.on = True
    assert enrol(lab, "end", AT["end"])[0] == 0
    lab.app.on = False
    assert {p.name: p.read_bytes() for p in lab.folder.glob("*.ppm")} == whole
    rc, err, _ = enrol(lab, "other")
    assert rc == 40
    assert "proves nothing" in err
    lab.app.name = OTHER
    assert enrol(lab, "other")[0] == 0
    lab.app.name = NAME
    lab.wait_call()
    up(lab).p.kill()


def test_enrol_is_for_a_human_while_no_call_is_open(lab):
    assert "a call is open" in enrol(lab, "talk")[1]
    lab.note.unlink()
    lab.process(50, 1, comm="claude", exe="/opt/c")
    assert "not for an agent" in enrol(lab, "talk", parent=50)[1]
    assert "cannot tell who" in enrol(lab, "talk", parent=51)[1]
    lab.refuse_enrol = Run(lab, "enrol", "talk")
    assert "in a terminal" in lab.refuse_enrol.end()[1]
