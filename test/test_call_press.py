"""etc/calls/cct-call-press: the helper that clicks the desktop app's call button.

A private Xvfb with a cookie of its own and windows this file draws. Never the call host's
display, never the real app, never sudo: the fixture points every fixed place of the script at
a temp folder and refuses to hand out display :99.
"""

import contextlib
import ctypes as C
import hashlib
import importlib.machinery
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "etc" / "calls" / "cct-call-press"
pytestmark = pytest.mark.skipif(
    not shutil.which("Xvfb"), reason="needs Xvfb (package xvfb) for a private display"
)
RED, BLUE, GREY, WHITE = 0xC83232, 0x3232C8, 0x808080, 0xFFFFFF
AT = (60, 50)  # the end button in the fake app's window
NEW, EMPTY, COMPOSER, BAR = (30, 20), (150, 70), (200, 130), (150, 170)  # BAR: a chat's mic
FLOAT, MIDDLE = (260, 160), (90, 130)  # the two other places of the end button
GREEN, BLACK, YELLOW, CYAN = 0x32C832, 0x000000, 0xC8C832, 0x32C8C8
SIZE = 24
BUTTON_PRESS_MASK, KEY_MASKS = 1 << 2, 0b11


def _load():
    loader = importlib.machinery.SourceFileLoader("cct_call_press", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def _cookie_file(path, cookie):
    """One Xauthority entry that fits any address and display."""
    name = b"MIT-MAGIC-COOKIE-1"
    entry = struct.pack(">HHHH", 0xFFFF, 0, 0, len(name)) + name
    path.write_bytes(entry + struct.pack(">H", len(cookie)) + cookie)


@pytest.fixture(scope="module")
def xvfb(tmp_path_factory):
    auth = tmp_path_factory.mktemp("xvfb") / "auth"
    _cookie_file(auth, b"0123456789abcdef")
    r, w = os.pipe()
    argv = ["Xvfb", "-displayfd", str(w), "-screen", "0", "640x480x24", "-nolisten", "tcp"]
    # -noreset: else the server restarts itself whenever a test's last client leaves, and the next
    # test can meet it in the middle of that
    argv += ["-noreset", "-auth", str(auth)]
    proc = subprocess.Popen(argv, pass_fds=[w], stderr=subprocess.DEVNULL)
    os.close(w)
    with os.fdopen(r) as f:
        display = ":" + f.readline().strip()
    assert display not in (":", ":0", ":99")
    yield types.SimpleNamespace(display=display, auth=auth)
    proc.terminate()
    proc.wait()


class Desk:
    """The fake desktop: a second X client that draws windows and counts the clicks they get."""

    def __init__(self, mod, display):
        self.s = mod.Screen(display)
        self.x, self.d = self.s.x, self.s.d
        win, ptr, n = C.c_ulong, C.c_void_p, C.c_int
        for name, res, *args in (
            ("XCreateSimpleWindow", win, ptr, win, n, n, n, n, n, win, win),
            ("XCreatePixmap", win, ptr, win, n, n, n),
            ("XCreateGC", ptr, ptr, win, win, ptr),
            ("XSetForeground", n, ptr, ptr, win),
            ("XFillRectangle", n, ptr, win, ptr, n, n, n, n),
            ("XSetWindowBackgroundPixmap", n, ptr, win, win),
            ("XClearWindow", n, ptr, win),
            ("XStoreName", n, ptr, win, C.c_char_p),
            ("XSelectInput", n, ptr, win, C.c_long),
            ("XMapWindow", n, ptr, win),
            ("XMoveWindow", n, ptr, win, n, n),
            ("XCheckWindowEvent", n, ptr, win, C.c_long, ptr),
            ("XUnmapWindow", n, ptr, win),
            ("XGrabPointer", n, ptr, win, n, C.c_uint, n, n, win, win, win),
            ("XGrabKeyboard", n, ptr, win, n, n, n, win),
        ):
            fn = getattr(self.x, name)
            fn.restype, fn.argtypes = res, args
        self.s.tst.XTestFakeKeyEvent.argtypes = [ptr, C.c_uint, n, win]

    def clicked(self, w):
        """Where the clicks since the last look landed, in window coordinates."""
        self.x.XSync(self.d, 0)
        event, out = C.create_string_buffer(192), []
        while self.x.XCheckWindowEvent(self.d, w, BUTTON_PRESS_MASK, event):
            out.append(struct.unpack_from("ii", event.raw, 64))  # XButtonEvent x, y
        return out

    def paint(self, w, size, *rects):
        """The window's content: rectangles (x, y, width, height, colour) over grey."""
        pix = self.x.XCreatePixmap(self.d, w, *size, 24)
        gc = self.x.XCreateGC(self.d, pix, 0, None)
        for *box, colour in ((0, 0, *size, GREY), *rects):
            self.x.XSetForeground(self.d, gc, colour)
            self.x.XFillRectangle(self.d, pix, gc, *box)
        self.x.XSetWindowBackgroundPixmap(self.d, w, pix)
        self.x.XClearWindow(self.d, w)
        self.x.XSync(self.d, 0)

    def window(self, title, box, *rects, parent=None):
        w = self.x.XCreateSimpleWindow(self.d, parent or self.s.root, *box, 0, 0, GREY)
        if title:
            self.x.XStoreName(self.d, w, title.encode())
        self.x.XSelectInput(self.d, w, BUTTON_PRESS_MASK | KEY_MASKS)
        self.paint(w, box[2:], *rects)
        self.x.XMapWindow(self.d, w)
        self.x.XSync(self.d, 0)
        return w

    def rename(self, w, title):
        self.x.XStoreName(self.d, w, title.encode())
        self.x.XSync(self.d, 0)

    def key(self, *downs):
        """Another client's key events: down (1) or up (0)."""
        for down in downs:
            self.s.tst.XTestFakeKeyEvent(self.d, 38, down, 0)
        self.x.XSync(self.d, 0)

    def click(self):
        """Another client's click, outside the app, through the same device the helper uses."""
        self.s.down(5, 5)
        self.s.up()

    def got(self, w):
        """(clicks, whether any key event came) since the last look."""
        clicks = len(self.clicked(w))  # it syncs first
        event = C.create_string_buffer(192)
        return clicks, int(bool(self.x.XCheckWindowEvent(self.d, w, KEY_MASKS, event)))


def button(x, y, colour=RED):
    """A square button with a white bar in it, centred on x, y."""
    return (x - 12, y - 12, 24, 24, colour), (x - 8, y - 2, 16, 4, WHITE)


def greeting(x, y):
    """What only the empty new chat page shows."""
    return (x - 12, y - 12, 24, 24, BLACK), (x - 8, y - 6, 16, 12, WHITE)


def greeting_ppm():
    rgb = bytearray(SIZE * SIZE * 3)
    for y in range(6, 18):
        rgb[(y * SIZE + 4) * 3 : (y * SIZE + 20) * 3] = b"\xff" * 48
    return b"P6\n24 24\n255\n" + bytes(rgb)


# the pages of the fake app: what they draw over the grey window
CHAT = (*button(*NEW, GREEN), *button(*AT, BLUE), (40, 100, 200, 8, WHITE), *button(*BAR))
NEW_CHAT = (*button(*NEW, GREEN), *greeting(*EMPTY), *button(*COMPOSER))


def ppm(colour=RED, size=SIZE, bar=True):
    rgb = bytearray(colour.to_bytes(3, "big") * size * size)
    if bar:
        for y in range(10, 14):
            rgb[(y * size + 4) * 3 : (y * size + 20) * 3] = b"\xff" * 48
    return b"P6\n%d %d\n255\n" % (size, size) + bytes(rgb)


def noisy():
    """Grey with faint noise: many colours, nothing to see."""
    rgb = bytearray(b"\x80" * SIZE * SIZE * 3)
    rgb[::9] = b"\x84" * len(rgb[::9])
    return b"P6\n24 24\n255\n" + bytes(rgb)


def ramp():
    """A faint gradient from left to right."""
    return b"P6\n24 24\n255\n" + b"".join(bytes([120 + x] * 3) for x in range(SIZE)) * SIZE


def config(**points):
    at = {"newchat": NEW, "empty": EMPTY, "composer": COMPOSER, "end": AT, **points}
    return "[press]\ntitle = Claude\nuser = cct-voice\n" + "".join(
        f"{k} = {x},{y}\n" for k, (x, y) in at.items()
    )


CONFIG = config()
ANY_CHAT = CONFIG.replace("title = Claude\n", "")  # the title the helper knows by itself


def near_new(at):
    return at[0] == NEW[0] and abs(at[1] - NEW[1]) <= 40


class App:
    """The fake desktop app. It reacts to clicks while the helper sleeps (the screen is free then):
    "New chat" turns the page into `then`, after `slow` sleeps; the voice button shows an
    end button; a click on an end button takes it off the page, when the app `ends`."""

    def __init__(self, desk, w, page, then, slow, ends):
        self.desk, self.w, self.then, self.slow = desk, w, then, slow
        self.page, self.ends = page, ends
        self.clicks, self.waits = [], None

    def sleep(self, _seconds=0):
        new = self.desk.clicked(self.w)
        self.clicks += new
        if any(near_new(at) for at in new) and self.waits is None:
            self.waits = self.slow
        if self.waits is not None and self.then is not None:
            if self.waits == 0:
                self.paint(*self.then)
            self.waits -= 1
        if COMPOSER in new:
            self.paint(*self.page, *button(*AT, BLUE))
        if self.ends and {AT, FLOAT, MIDDLE} & set(new):  # the call is over: no end button anywhere
            gone = {r[:4] for at in (AT, FLOAT, MIDDLE) for r in button(*at)}
            self.paint(*(r for r in self.page if r[:4] not in gone))

    def paint(self, *page):
        self.page = page
        self.desk.paint(self.w, (300, 200), *page)

    def got(self):
        """Every click so far."""
        self.clicks += self.desk.clicked(self.w)
        return self.clicks


@pytest.fixture
def lab(xvfb, tmp_path, monkeypatch):
    """The script with its fixed places in tmp_path, and the fake desktop."""
    mod = _load()
    home, images = tmp_path / "home", tmp_path / "images"
    home.mkdir()
    images.mkdir()
    (home / mod.COOKIE).parent.mkdir(parents=True)
    shutil.copy(xvfb.auth, home / mod.COOKIE)
    conf = tmp_path / "press.conf"
    conf.write_text(CONFIG)
    (images / "newchat.ppm").write_bytes(ppm(GREEN))
    (images / "empty.ppm").write_bytes(greeting_ppm())
    (images / "composer.ppm").write_bytes(ppm())
    (images / "end.ppm").write_bytes(ppm(BLUE))
    for f in (conf, *images.iterdir()):
        f.chmod(0o644)
    me = types.SimpleNamespace(pw_name="cct-voice", pw_dir=str(home))
    for name, value in (
        ("DISPLAY", xvfb.display),
        ("CONF", str(conf)),
        ("IMAGES", str(images)),
        ("RUN", str(tmp_path / "run")),  # never the real /run/cct-call
        ("TRUSTED_UID", os.getuid()),
        ("SETTLE_S", 0),
        ("GAP_S", 0),
        ("pwd", types.SimpleNamespace(getpwuid=lambda _uid: me)),
    ):
        monkeypatch.setattr(mod, name, value)
    env = dict(os.environ)
    monkeypatch.setenv("XAUTHORITY", str(xvfb.auth))
    desk = Desk(mod, xvfb.display)
    # what the caller's environment says must not matter
    monkeypatch.setenv("XAUTHORITY", "/nonexistent")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("HOME", "/nonexistent")
    lab = types.SimpleNamespace(mod=mod, desk=desk, conf=conf, images=images, home=home, me=me)
    lab.apps = []
    real, slept, lab.hooks = mod.time, [], []

    def sleep(seconds):
        slept.append(seconds)
        for one in lab.apps:
            one.sleep()
        for hook in lab.hooks:
            hook(seconds)

    def monotonic():
        return real.monotonic() + 0.3 * len(slept)

    monkeypatch.setattr(
        mod, "time", types.SimpleNamespace(time=real.time, monotonic=monotonic, sleep=sleep)
    )
    real_watch = mod.watch

    def watch(chat):
        """The audio service's part: one question, then it hangs up."""
        r, w = os.pipe()
        os.write(w, b"?")
        os.close(w)
        try:
            return real_watch(chat, r)
        finally:
            os.close(r)

    monkeypatch.setattr(mod, "watch", watch)
    lab.real_watch = real_watch
    yield lab
    desk.s.close()  # the server destroys this client's windows
    os.environ.clear()
    os.environ.update(env)


def app(lab, x=100, y=80, title="Claude", page=CHAT, then=NEW_CHAT, slow=0, ends=True, **kw):
    w = lab.desk.window(title, (x, y, 300, 200), *page, **kw)
    lab.apps.append(App(lab.desk, w, page, then, slow, ends))
    return lab.apps[-1]


def refused(lab, capsys, why, word="start"):
    assert lab.mod.main([word]) == 1
    err = capsys.readouterr().err
    assert err.startswith("cct-call-press: not pressed: ")
    assert why in err
    return True


def test_a_call_starts_in_a_new_chat_and_never_types(lab, capsys):
    a = app(lab)
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]  # never the chat's own voice button
    assert lab.desk.got(a.w) == (0, 0)  # and no key
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [NEW, COMPOSER, AT]
    assert capsys.readouterr() == ("pressed\nok\n", "")
    assert dict(os.environ) == {"XAUTHORITY": f"{lab.home}/{lab.mod.COOKIE}"}


def test_waits_for_a_slow_new_chat_page(lab):
    a = app(lab, slow=20)  # longer than the 3 s it once waited
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]


def not_confirmed(lab, capsys, a):
    assert refused(lab, capsys, "the empty new chat page was not confirmed")
    assert a.got() == [NEW]  # no voice button was clicked, on either spot
    return True


def test_a_page_that_stays_a_chat_gets_no_voice_press(lab, capsys):
    assert not_confirmed(lab, capsys, app(lab, then=None))


def test_a_chat_page_that_is_almost_the_empty_page_is_refused(lab, capsys):
    # the composer's voice button is right there, and the greeting is off by four pixels of 576
    almost = (*NEW_CHAT, (EMPTY[0] - 12, EMPTY[1] - 12, 2, 2, GREY))
    assert not_confirmed(lab, capsys, app(lab, then=almost))


def test_one_wrong_pixel_of_the_empty_page_picture_refuses(lab, capsys):
    one = (*NEW_CHAT, (EMPTY[0], EMPTY[1], 1, 1, GREY))
    assert not_confirmed(lab, capsys, app(lab, then=one))


def test_an_empty_page_without_its_voice_button_is_refused(lab, capsys):
    bare = (*button(*NEW, GREEN), *greeting(*EMPTY))
    assert not_confirmed(lab, capsys, app(lab, then=bare))


def test_a_window_over_the_voice_button_of_the_new_page_is_not_clicked(lab, capsys):
    a = app(lab)
    over = lab.desk.window("Tool permission", (290, 200, 40, 30), *button(10, 10))
    assert not_confirmed(lab, capsys, a)
    assert lab.desk.got(over) == (0, 0)


def test_a_wrong_new_chat_button_clicks_nothing(lab, capsys):
    a = app(lab, page=(*button(*BAR),))
    assert refused(lab, capsys, "does not show the button")
    assert a.got() == []


def test_finds_the_app_inside_a_window_managers_frame(lab):
    frame = lab.desk.window("", (50, 50, 320, 240))
    a = app(lab, 10, 30, parent=frame)
    assert lab.mod.main(["start"]) == 0
    assert (a.got(), lab.desk.got(frame)) == ([NEW, COMPOSER], (0, 0))


def test_a_window_over_the_button_is_not_clicked(lab, capsys):
    a = app(lab, page=NEW_CHAT)
    # it even looks exactly like the button, so only the window check can tell
    over = lab.desk.window("Tool permission", (140, 110, 40, 40), *button(20, 20, BLUE))
    assert refused(lab, capsys, "another window covers the button", "end")
    assert (a.got(), lab.desk.got(over)) == ([], (0, 0))


def test_a_dialog_drawn_inside_the_app_is_not_clicked(lab, capsys):
    a = app(lab)
    lab.desk.paint(a.w, (300, 200), (10, 10, 200, 100, WHITE), (50, 40, 40, 20, GREEN))
    assert refused(lab, capsys, "does not show the button")
    lab.desk.paint(a.w, (300, 200), *button(*NEW, 0x196419))  # the page dimmed behind a dialog
    assert refused(lab, capsys, "does not show the button")
    lab.desk.paint(a.w, (300, 200), *button(NEW[0] + 4, NEW[1], GREEN))  # it moved a little
    assert refused(lab, capsys, "does not show the button")
    assert a.got() == []


def test_the_end_word_does_not_click_a_start_button(lab, capsys):
    lab.conf.write_text(config(end=NEW))
    a = app(lab)
    assert refused(lab, capsys, "does not show the button", "end")
    assert a.got() == []


def test_needs_exactly_one_window_with_the_title(lab, capsys):
    assert refused(lab, capsys, "0 visible windows")
    other = lab.desk.window("Notes about Claude", (450, 300, 100, 100))
    a = app(lab)
    assert lab.mod.main(["start"]) == 0  # the whole title must match
    two = lab.desk.window("Claude", (450, 10, 100, 100))
    assert refused(lab, capsys, "2 visible windows")
    assert (a.got(), lab.desk.got(other), lab.desk.got(two)) == ([NEW, COMPOSER], (0, 0), (0, 0))


def test_a_position_outside_the_window_or_the_screen(lab, capsys):
    side = lab.desk.window("Side", (420, 80, 200, 200), *button(40, 50, GREEN))
    a = app(lab)
    for at in ((360, 50), (295, 50), (60, 195), (5, 50), (60, 5)):
        lab.conf.write_text(config(newchat=at))
        assert refused(lab, capsys, "outside the app's window")
    assert (a.got(), lab.desk.got(side)) == ([], (0, 0))


@pytest.mark.parametrize("corner", [(-28, 80), (100, -15), (600, 80), (100, 455)])
def test_a_window_partly_off_the_screen(lab, capsys, corner):
    a = app(lab, *corner)
    assert refused(lab, capsys, "outside the screen")
    assert a.got() == []


@pytest.mark.parametrize("args", [[], ["start", "end"], ["START"], ["start;id"], ["--help"]])
def test_takes_exactly_one_of_its_words(lab, capsys, args):
    assert lab.mod.main(args) == 2
    assert "start|end|check" in capsys.readouterr().err
    assert not list(lab.home.glob(".cct-call-press*"))


def test_runs_only_as_the_call_hosts_user(lab, capsys):
    lab.me.pw_name = "someone"
    assert refused(lab, capsys, "runs only as cct-voice")


@pytest.mark.parametrize("word", ["start", "end"])
def test_the_config_names_the_user(lab, capsys, word):
    lab.conf.write_text(CONFIG.replace("cct-voice", "vox"))
    app(lab)
    assert refused(lab, capsys, "runs only as vox", word)
    assert os.environ["XAUTHORITY"] == "/nonexistent"  # refused before the cookie's place is set
    lab.me.pw_name = "vox"
    assert lab.mod.main([word]) == 0


@pytest.mark.parametrize(
    "user", ["", "Vox", "vox voice", "1vox", "-vox", "../vox", "v" * 33, "a\n b"]
)
def test_an_odd_user_in_the_config_names_nobody(lab, capsys, user):
    lab.me.pw_name = user or "cct-voice"
    lab.conf.write_text(CONFIG.replace("cct-voice", user))
    assert refused(lab, capsys, "`user` must be a plain user name")


def test_there_is_no_default_user(lab, capsys):
    lab.conf.write_text(CONFIG.replace("user = cct-voice\n", ""))
    assert refused(lab, capsys, "not usable (KeyError)")


def test_a_config_others_can_change_names_nobody(lab, capsys, monkeypatch):
    lab.conf.write_text(CONFIG.replace("cct-voice", "vox"))
    lab.me.pw_name = "vox"
    for mode in (0o664, 0o646):
        lab.conf.chmod(mode)
        assert refused(lab, capsys, "only root can write")
    lab.conf.chmod(0o644)
    monkeypatch.setattr(lab.mod, "TRUSTED_UID", os.getuid() + 1)
    assert refused(lab, capsys, "owned by root")
    lab.conf.write_text(CONFIG + "user = vox\n")
    monkeypatch.setattr(lab.mod, "TRUSTED_UID", os.getuid())
    assert refused(lab, capsys, "not usable")


def test_never_runs_as_root_whatever_its_name(lab, capsys, monkeypatch):
    lab.conf.write_text(CONFIG.replace("cct-voice", "vox"))
    lab.me.pw_name = "vox"  # a second name of uid 0, and the configured one
    monkeypatch.setattr(lab.mod.os, "getuid", lambda: 0)
    assert refused(lab, capsys, "never runs as root")


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("nonsense", "not usable"),
        (CONFIG.replace("Claude", "("), "not usable"),
        ("[press]\ntitle = Claude\nstart = 1,2\n", "not usable"),  # the old config
        (CONFIG.replace("empty = 150,70\n", ""), "not usable"),
        (CONFIG.replace("30,20", "30;20"), "`newchat` must be `x,y`"),
        (CONFIG.replace("200,130", "200"), "`composer` must be `x,y`"),
        (CONFIG.replace("Claude", ""), "`title` must not be empty"),
    ],
)
def test_a_bad_config(lab, capsys, text, why):
    lab.conf.write_text(text)
    assert refused(lab, capsys, why)


def test_config_and_images_must_be_roots_alone(lab, capsys, monkeypatch):
    lab.conf.chmod(0o664)
    assert refused(lab, capsys, "only root can write")
    lab.conf.chmod(0o644)
    (lab.images / "empty.ppm").chmod(0o646)
    assert refused(lab, capsys, "only root can write")
    (lab.images / "empty.ppm").unlink()
    assert refused(lab, capsys, "cannot read")
    monkeypatch.setattr(lab.mod, "TRUSTED_UID", os.getuid() + 1)
    assert refused(lab, capsys, "owned by root")


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"\x89PNG", "not a P6 image"),
        (ppm()[:-1], "not a P6 image"),
        (ppm(size=8, bar=False), "not a P6 image"),
        (ppm(bar=False), "one flat colour"),
        (noisy(), "one flat colour"),
        (ramp(), "one flat colour"),
    ],
)
@pytest.mark.parametrize("name", ["newchat", "empty", "composer", "end", "end_bar", "end_empty"])
def test_a_bad_reference_image(lab, capsys, name, data, why):
    lab.conf.write_text(config(end_bar=FLOAT, end_empty=MIDDLE))
    end_pictures(lab)
    (lab.images / f"{name}.ppm").write_bytes(data)
    assert refused(lab, capsys, why, "end" if name.startswith("end") else "start")


def test_rate_limit_counts_refused_runs_per_word(lab, capsys, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(lab.mod.time, "time", lambda: now[0])
    monkeypatch.setattr(lab.mod, "GAP_S", 3)
    for name in ("newchat", "end"):  # every run that gets past the limit is refused for this
        (lab.images / f"{name}.ppm").unlink()
    assert refused(lab, capsys, "cannot read")
    now[0] += 1
    assert refused(lab, capsys, "too many presses")
    assert refused(lab, capsys, "cannot read", "end")  # the other word has its own count
    for _ in range(lab.mod.MAX_RUNS - 1):
        now[0] += 4
        assert refused(lab, capsys, "cannot read")
    now[0] += 4
    assert refused(lab, capsys, "too many presses")
    now[0] += lab.mod.WINDOW_S
    assert refused(lab, capsys, "cannot read")
    now[0] = 5.0  # a clock set back does not lock the button
    assert refused(lab, capsys, "cannot read")


def test_one_run_at_a_time_and_no_symlinked_count(lab, capsys):
    with lab.mod.rate_limit(str(lab.home), "start"):
        assert refused(lab, capsys, "another press is running")
    count = lab.home / ".cct-call-press.start"
    count.unlink()
    count.symlink_to(lab.home / "elsewhere")
    assert refused(lab, capsys, "symbolic links")
    assert not (lab.home / "elsewhere").exists()


def test_a_wrong_cookie_or_no_server(lab, capsys, monkeypatch):
    _cookie_file(lab.home / lab.mod.COOKIE, b"fedcba9876543210")
    assert refused(lab, capsys, "cannot open the display")
    monkeypatch.setattr(lab.mod, "DISPLAY", ":59999")
    assert refused(lab, capsys, "no X server on :59999")


def test_a_server_of_another_user_never_sees_the_cookie(lab, capsys, monkeypatch):
    monkeypatch.setattr(lab.mod, "DISPLAY", ":59998")
    with socket.socket(socket.AF_UNIX) as fake:
        fake.bind("\0/tmp/.X11-unix/X59998")
        fake.listen()
        uid = os.getuid()
        monkeypatch.setattr(lab.mod.os, "getuid", lambda: uid + 1)
        assert refused(lab, capsys, "belongs to another user")
        conn, _ = fake.accept()
        with conn:
            assert conn.recv(100) == b""


def test_other_screen_formats_and_untitled_windows(lab, monkeypatch):
    w = app(lab, title="").w
    assert lab.desk.s.title(w) == ""
    image = lab.mod.Image(bits_per_pixel=16)
    monkeypatch.setattr(lab.desk.x, "XGetImage", lambda *_a: C.pointer(image))
    with pytest.raises(lab.mod.Refused, match="24-bit"):
        lab.desk.s.grab_rgb(0, 0, 5, 5)


def end_pictures(lab):
    for name, colour in (("end_bar", YELLOW), ("end_empty", CYAN)):
        (lab.images / f"{name}.ppm").write_bytes(ppm(colour))
        (lab.images / f"{name}.ppm").chmod(0o644)


def all_ends(lab, *shown, **kw):
    """A config that names all three places, and an app that shows the `shown` ones."""
    lab.conf.write_text(config(end_bar=FLOAT, end_empty=MIDDLE))
    end_pictures(lab)
    colours = {AT: BLUE, FLOAT: YELLOW, MIDDLE: CYAN}
    page = [r for at in shown for r in button(*at, colours[at])]
    return app(lab, page=page, **kw)


def test_the_click_is_made_without_the_grab(lab, monkeypatch):
    """The app did not take a click made while the server was grabbed."""
    seen, real = [], lab.mod.grabbed

    @contextlib.contextmanager
    def grabbed(screen):
        with real(screen):
            seen.append("grab")
            yield
        seen.append("ungrab")

    monkeypatch.setattr(lab.mod, "grabbed", grabbed)
    for name in ("move", "down", "up"):
        did = getattr(lab.mod.Screen, name)

        def logged(screen, *args, name=name, did=did):
            seen.append((name, *args))
            did(screen, *args)

        monkeypatch.setattr(lab.mod.Screen, name, logged)
    lab.hooks.append(lambda s: seen.append(("sleep", s)) if s else None)
    a = app(lab)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]
    at = next(x for x in seen if x[0] == "move" and x[1:] != (0, 0))
    first = seen.index(at)
    assert seen[first - 1] == "ungrab"
    assert seen[first : first + 7] == [
        at,
        ("sleep", 0.1),
        "grab",
        "ungrab",
        ("down", *at[1:]),
        ("sleep", 0.05),
        ("up",),
    ]


@pytest.mark.parametrize(("what", "why"), [("cover", "another window covers"), ("move", "moved")])
def test_what_changes_under_the_pointer_is_not_clicked(lab, capsys, what, why):
    a = app(lab)
    places = itertools.cycle((105, 100))  # it never stays: a later try must not click either

    def change(seconds):
        if seconds != lab.mod.HOVER_S:
            return
        if what == "move":
            lab.desk.x.XMoveWindow(lab.desk.d, a.w, next(places), 80)
            lab.desk.x.XSync(lab.desk.d, 0)
        else:
            lab.desk.window("Tool permission", (140, 110, 40, 40))

    lab.hooks.append(change)
    assert refused(lab, capsys, why, "end")
    assert a.got() == []


@pytest.mark.parametrize("dy", [9, -8, 40])
def test_a_scrolled_side_bar_still_starts(lab, dy):
    moved = (NEW[0], NEW[1] + dy)
    a = app(lab, page=(*button(*moved, GREEN), *button(*BAR)))
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [moved, COMPOSER]


def test_a_new_chat_button_scrolled_too_far_clicks_nothing(lab, capsys):
    a = app(lab, page=button(NEW[0], NEW[1] + 70, GREEN))
    assert refused(lab, capsys, "does not show the button")
    assert a.got() == []


@pytest.mark.parametrize("at", [AT, FLOAT, MIDDLE])
def test_end_is_found_in_each_of_its_places(lab, capsys, at):
    a = all_ends(lab, at)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [at]
    assert capsys.readouterr() == ("", "")


def test_the_floating_bar_is_tried_first(lab):
    a = all_ends(lab, AT, FLOAT, MIDDLE)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [FLOAT]


def test_an_end_button_that_comes_late_is_waited_for(lab):
    a = all_ends(lab)
    looks = []

    def late(_seconds):
        looks.append(1)
        if len(looks) == 5:
            a.paint(*button(*AT, BLUE))

    lab.hooks.append(late)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]


def test_no_end_button_anywhere_is_said_loudly(lab, capsys):
    a = all_ends(lab)
    assert refused(lab, capsys, "THE APP'S VOICE CALL MAY STILL BE ON: no end button", "end")
    assert a.got() == []


def test_a_place_the_config_does_not_name_is_not_looked_at(lab, capsys):
    a = app(lab, page=button(*FLOAT, YELLOW))
    assert refused(lab, capsys, "no end button found", "end")
    assert a.got() == []


@pytest.mark.parametrize("covered", [False, True])
def test_an_end_click_the_app_ignores_is_said_and_not_repeated(lab, capsys, covered):
    a = app(lab, ends=False)

    def cover(_seconds):
        if covered and a.got() and not lab.over:
            lab.over.append(lab.desk.window("Tool permission", (140, 110, 40, 40)))

    lab.over = []
    lab.hooks.append(cover)
    assert refused(lab, capsys, "`end` was clicked and did not go away", "end")
    assert a.got() == [AT]


def test_a_hand_on_the_mouse_stops_the_click(lab, capsys):
    a = app(lab)

    def hand(seconds):
        if seconds == lab.mod.HOVER_S:
            lab.desk.s.move(5, 5)

    lab.hooks.append(hand)
    why = "an end button is there but was not clicked (the pointer was moved"
    assert refused(lab, capsys, why, "end")
    assert a.got() == []


def test_the_button_goes_down_where_it_was_checked(lab, monkeypatch):
    real = lab.mod.signal.getitimer

    def then_moved(which):  # asked after the last check, before the button goes down
        lab.desk.s.move(5, 5)
        return real(which)

    monkeypatch.setattr(lab.mod.signal, "getitimer", then_moved)
    a = app(lab)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]


def test_no_button_goes_down_at_the_end_of_the_deadline(lab, capsys, monkeypatch):
    monkeypatch.setattr(lab.mod.signal, "getitimer", lambda _which: (0.9, 0.0))
    a = app(lab)
    assert refused(lab, capsys, "no time left for a whole click", "end")
    assert a.got() == []


def test_the_deadline_cannot_fall_between_down_and_up(lab):
    seen = []

    def mask(seconds):
        if seconds == lab.mod.CLICK_S:
            seen.append(signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, []))

    lab.hooks.append(mask)
    app(lab)
    assert lab.mod.main(["end"]) == 0
    assert seen == [True]
    assert signal.SIGALRM not in signal.pthread_sigmask(signal.SIG_BLOCK, [])


@pytest.mark.parametrize(
    ("when", "why"),
    [("CLICK_S", "did not go away"), ("AGAIN_S", "`end_empty` shows an end button")],
)
def test_a_call_the_end_click_started_is_not_called_ended(lab, capsys, when, why):
    """The app ended the call itself just before the click, and the click hit its voice button."""
    a = all_ends(lab, AT, ends=when == "AGAIN_S")  # else the button stays on

    def new_call(seconds):
        if seconds == getattr(lab.mod, when):
            a.paint(*button(*MIDDLE, CYAN))  # the new call's end button, in another place

    lab.hooks.append(new_call)
    assert refused(lab, capsys, why, "end")
    assert a.got() == [AT]  # never a second click


# the script as a program of its own that stays in the grab until a line comes on stdin
HELD = """
import os, signal, sys, types
sys.path.insert(0, sys.argv[1])
import test_call_press as T
m = T._load()
m.DISPLAY, m.CONF, m.IMAGES, home, grab = sys.argv[2:]
m.TRUSTED_UID, m.SETTLE_S, m.DEADLINE_S = os.getuid(), 0, 600
m.RUN = home + "/no-run"  # never the real /run/cct-call
m.GRAB_S = int(grab) or m.GRAB_S
m.pwd = types.SimpleNamespace(
    getpwuid=lambda _u: types.SimpleNamespace(pw_name="cct-voice", pw_dir=home)
)
real = m.differing
def held(a, b, tol=m.PIXEL_TOL):
    if len(a) == len(b) and calls.append(1) is None and len(calls) == 6:
        print("GRABBED", flush=True)
        sys.stdin.readline()
    return real(a, b, tol)
calls, m.differing = [], held
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])  # what a caller could hand down
sys.exit(m.main(["start"]))
"""


def _own_job():
    """A job of its own, with SIGHUP and SIGTERM at their default: a runner started like `nohup`
    hands down an IGNORED SIGHUP, and then the helper this test kills would not die (the gate)."""
    os.setpgid(0, 0)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)


def _held(lab, grab_s):
    """The helper, holding the grab, as a job of its own (so the kernel lets it be stopped).

    `grab_s` replaces the script's own limit on the grab; 0 keeps it.
    """
    places = [lab.mod.DISPLAY, lab.mod.CONF, lab.mod.IMAGES, str(lab.home), str(grab_s)]
    proc = subprocess.Popen(
        [sys.executable, "-c", HELD, str(Path(__file__).parent), *places],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        preexec_fn=_own_job,  # noqa: PLW1509  a shell does the same for a job
    )
    assert proc.stdout.readline() == "GRABBED\n"
    return proc


@pytest.mark.parametrize("stop", [signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU])
def test_the_caller_cannot_stop_it_while_it_holds_the_screen(lab, stop):
    a = app(lab, page=NEW_CHAT)  # the other process has no fake app to turn the page
    with _held(lab, 60) as proc:
        try:
            proc.send_signal(stop)
            proc.communicate("go\n", timeout=30)  # a stopped helper would never read this
        finally:
            proc.kill()
    assert proc.returncode == 1  # its stdin ended before a question
    assert a.got() == [COMPOSER]


def test_the_held_helper_is_its_own_job_with_hup_and_term_at_their_default(monkeypatch):
    """_own_job runs only in the forked child: check what it asks for, with both calls faked."""
    seen = []
    monkeypatch.setattr(os, "setpgid", lambda pid, pgrp: seen.append(("setpgid", pid, pgrp)))
    monkeypatch.setattr(signal, "signal", lambda sig, how: seen.append((sig, how)))
    _own_job()
    assert seen == [
        ("setpgid", 0, 0),
        (signal.SIGHUP, signal.SIG_DFL),
        (signal.SIGTERM, signal.SIG_DFL),
    ]


@pytest.mark.parametrize("sig", [signal.SIGALRM, signal.SIGTERM, signal.SIGHUP])
def test_a_helper_that_dies_in_the_grab_lets_the_screen_go(lab, sig):
    a = app(lab)
    with _held(lab, 0 if sig == signal.SIGALRM else 60) as proc:
        try:
            if sig != signal.SIGALRM:  # SIGALRM comes from the limit on the grab
                proc.send_signal(sig)
            assert proc.wait(timeout=30) == -sig
        finally:
            proc.kill()
    assert a.got() == []  # the X server answers this client again


def test_the_time_inside_a_grab_counts_against_the_deadline(lab, monkeypatch):
    seen, clock = [], iter([100.0, 100.4])

    def setitimer(which, seconds):
        seen.append((which, round(seconds, 3)))
        return (3.0, 0.0)  # what was left of the run's deadline

    monkeypatch.setattr(lab.mod.signal, "setitimer", setitimer)
    monkeypatch.setattr(lab.mod.time, "monotonic", lambda: next(clock))

    def nothing(*_args):
        pass

    screen = types.SimpleNamespace(
        d=None, x=types.SimpleNamespace(XGrabServer=nothing, XUngrabServer=nothing, XSync=nothing)
    )
    with lab.mod.grabbed(screen):
        pass
    assert seen == [(signal.ITIMER_REAL, 1), (signal.ITIMER_REAL, 2.6)]


def test_the_run_has_a_deadline_and_the_file_runs_as_a_program(lab, monkeypatch):
    seen = []
    monkeypatch.setattr(lab.mod.signal, "alarm", seen.append)
    app(lab)
    assert lab.mod.main(["start"]) == 0
    assert seen == [15, 0, 0]  # off for the watch, and at the end
    assert signal.getsignal(signal.SIGALRM) is signal.SIG_DFL
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "x"], capture_output=True, text=True)
    assert (r.returncode, r.stdout) == (2, "")
    assert SCRIPT.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert os.access(SCRIPT, os.X_OK)
    assert "FakeKey" not in SCRIPT.read_text()


# ---- the start: whose click it is, and which call
def test_an_empty_page_is_used_as_it_is(lab):
    """After a call nobody spoke in, the app is still there, with "New chat" drawn as chosen."""
    a = app(lab, page=(*button(*NEW, CYAN), *greeting(*EMPTY), *button(*COMPOSER)))
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [COMPOSER]


@pytest.mark.parametrize("covered", [False, True])
@pytest.mark.parametrize("new", [False, True])
def test_a_voice_call_that_is_still_on_refuses_the_start(lab, capsys, new, covered):
    lab.conf.write_text(config(end_bar=FLOAT, end_empty=MIDDLE))
    end_pictures(lab)
    busy = NEW_CHAT if covered else (*NEW_CHAT, *button(*FLOAT, YELLOW))
    a = app(lab, page=CHAT if new else busy, then=busy)
    if covered:  # it cannot be told whether the button is under it
        lab.desk.window("Tool permission", (350, 230, 40, 30))
    assert refused(lab, capsys, "not pressed: a voice call is still on in the app")
    assert a.got() == ([NEW] if new else [])


def on_sleep(lab, name, do, after=()):
    """Do it once, in the helper's sleep of that length, once the app got the `after` clicks."""
    a, done = lab.apps[0], []

    def hook(seconds):
        if seconds == getattr(lab.mod, name) and a.got() == list(after) and not done:
            done.append(do())

    lab.hooks.append(hook)


@pytest.mark.parametrize(
    ("name", "page", "clicks"),
    [
        ("QUIET_S", NEW_CHAT, []),  # just before the start: the page may be about to change
        ("HOVER_S", CHAT, []),  # on the way to New chat
        ("HOVER_S", NEW_CHAT, []),  # on the way to the voice button
        ("CLICK_S", CHAT, [NEW]),  # while the new page is waited for
    ],
)
def test_a_click_of_somebody_else_stops_the_start(lab, capsys, name, page, clicks):
    a = app(lab, page=page, then=None)

    def click():
        lab.desk.key(1, 0)  # a key: the pointer stays, so only the input can tell

    on_sleep(lab, name, click, clicks)
    assert refused(lab, capsys, "display during the start" if name != "HOVER_S" else "during the")
    assert a.got() == clicks


def test_a_title_that_changes_before_the_voice_click_stops_the_start(lab, capsys):
    lab.conf.write_text(ANY_CHAT)
    a = app(lab, page=NEW_CHAT)
    on_sleep(lab, "HOVER_S", lambda: lab.desk.rename(a.w, "Taxes — Claude"))
    assert refused(lab, capsys, "the app changed during the start")
    assert a.got() == []


def test_no_reason_names_a_chat(lab, capsys):
    a = app(lab, title="Taxes — Claude", then=None)
    lab.conf.write_text(ANY_CHAT)
    assert refused(lab, capsys, "not confirmed")
    lab.desk.window("Doctor — Claude", (450, 10, 100, 100))
    assert lab.mod.main(["start"]) == 1
    lab.conf.write_text(CONFIG.replace("Claude", "Taxes ("))
    assert lab.mod.main(["start"]) == 1
    out = capsys.readouterr()
    assert ("Taxes" in out.err, "Doctor" in out.err, out.out) == (False, False, "")
    assert a.got() == [NEW]


@pytest.mark.parametrize(
    ("version", "bad", "why"),
    [
        ((2, 0), (0, 0), "needs XInput 2.1"),
        ((2, 2), (1, 0), "needs XInput 2.1"),
        ((2, 2), (0, 1), "does not tell"),
    ],
)
def test_a_display_that_cannot_tell_input_refuses_the_start(
    lab, capsys, monkeypatch, version, bad, why
):
    def query(_d, major, minor):
        major._obj.value, minor._obj.value = version
        return bad[0]

    def select(_d, _root, _mask, _n):
        return bad[1]

    real = C.CDLL
    xi = types.SimpleNamespace(XIQueryVersion=query, XISelectEvents=select)
    monkeypatch.setattr(C, "CDLL", lambda name: xi if name == "libXi.so.6" else real(name))
    a = app(lab)
    assert refused(lab, capsys, why)
    assert a.got() == []


# ---- the watch
@pytest.fixture
def during(lab, monkeypatch):
    """during(fn): start a call on the empty page; fn(chat, app) runs in the place of the watch."""

    def run(fn, title="Claude"):
        lab.conf.write_text(ANY_CHAT)
        a = app(lab, page=NEW_CHAT, title=title)
        got = []
        monkeypatch.setattr(lab.mod, "watch", lambda chat: got.append(fn(chat, a)) or 0)
        assert lab.mod.main(["start"]) == 0
        assert a.got() == [COMPOSER]
        return got[0]

    return run


def test_the_app_may_name_the_new_chat_once(lab, during):
    def body(chat, a):
        seen = [chat.look()]
        for title in ("Taxes — Claude", "Taxes — Claude", "Doctor — Claude"):
            lab.desk.rename(a.w, title)
            seen.append(chat.look())
        return seen

    assert during(body) == ["ok", "ok", "ok", "title"]


def test_a_named_chat_does_not_go_back_to_the_bare_title(lab, during):
    def body(chat, a):
        lab.desk.rename(a.w, "Taxes — Claude")
        first = chat.look()
        lab.desk.rename(a.w, "Claude")
        return first, chat.look()

    assert during(body) == ("ok", "title")


def test_only_the_bare_title_is_a_chat_without_a_name(lab, during):
    def body(chat, a):
        lab.desk.rename(a.w, "Doctor — Claude")
        return chat.look()

    assert during(body, title="Taxes — Claude") == "title"


def test_a_new_title_with_a_click_is_another_chat(lab, during):
    def body(chat, a):
        lab.desk.click()
        lab.desk.rename(a.w, "Taxes — Claude")
        return chat.look(), chat.title

    assert during(body) == ("input", "Claude")


def test_a_click_that_comes_during_the_look_is_in_it(lab, during, monkeypatch):
    def body(chat, _a):
        real = chat.screen.title

        def title(w):
            lab.desk.click()
            return real(w)

        monkeypatch.setattr(chat.screen, "title", title)
        return chat.look()

    assert during(body) == "input"


@pytest.mark.parametrize("menu", [False, True])
@pytest.mark.parametrize("what", ["click", "key", "release", "wheel"])
def test_any_input_is_seen_also_under_another_clients_grab(lab, during, what, menu):
    d = lab.desk
    if what == "release":
        d.key(1)  # held down since before the start

    def body(chat, _a):
        if menu:  # an open menu holds the pointer and the keyboard
            assert d.x.XGrabPointer(d.d, d.s.root, 1, 4 | 8, 1, 1, 0, 0, 0) == 0
            assert d.x.XGrabKeyboard(d.d, d.s.root, 1, 1, 1, 0) == 0
            d.x.XSync(d.d, 0)
        before = chat.look()
        if what == "click":
            d.click()
        elif what == "wheel":
            d.s.move(5, 5)
            for down in (1, 0):
                d.s.tst.XTestFakeButtonEvent(d.d, 4, down, 0)
            d.x.XSync(d.d, 0)
        else:
            d.key(*((1, 0) if what == "key" else (0,)))
        return before, chat.look()

    assert during(body) == ("ok", "input")


def test_a_pointer_that_only_moves_is_no_input(lab, during):
    def body(chat, _a):
        lab.desk.s.move(200, 200)
        return chat.look()

    assert during(body) == "ok"


def test_an_event_that_is_no_input_does_not_hold(lab, during):
    def body(chat, _a):
        d, ptr = lab.desk, C.c_void_p  # every client is told of a new button map
        d.x.XGetPointerMapping.argtypes = d.x.XSetPointerMapping.argtypes = [ptr, ptr, C.c_int]
        buttons = C.create_string_buffer(256)
        n = d.x.XGetPointerMapping(d.d, buttons, 256)
        assert d.x.XSetPointerMapping(d.d, buttons, n) == 0
        d.x.XSync(d.d, 0)
        return chat.look()

    assert during(body) == "ok"


@pytest.mark.parametrize("what", ["second", "gone", "other title"])
def test_another_window_is_not_the_calls(lab, during, what):
    def body(chat, a):
        if what == "second":
            lab.desk.window("Taxes — Claude", (450, 10, 100, 100))
        elif what == "gone":
            lab.desk.x.XUnmapWindow(lab.desk.d, a.w)
            lab.desk.x.XSync(lab.desk.d, 0)
        else:
            lab.desk.rename(a.w, "Claude - Google Chrome")
        return chat.look()

    assert during(body) == "window"


@pytest.mark.parametrize(("touch", "said", "rc"), [(False, "ok", 0), (True, "input", 1)])
def test_the_watch_answers_each_question_and_ends(lab, during, capsys, touch, said, rc):
    real = lab.real_watch

    def body(chat, _a):
        assert signal.getitimer(signal.ITIMER_REAL)[0] == 0  # no deadline while the call lasts
        if touch:
            lab.desk.click()
        r, w = os.pipe()
        os.write(w, b"??")
        os.close(w)
        try:
            return real(chat, r)
        finally:
            os.close(r)

    assert during(body) == rc
    assert capsys.readouterr().out == "pressed\n" + f"{said}\n" * (1 if touch else 2)


def test_an_audio_service_that_asks_nothing_gets_no_call(lab, capsys, monkeypatch):
    """The service from before the watch starts the helper on /dev/null and takes 0 for a call."""

    def watch(chat):
        with open(os.devnull) as nothing:
            return lab.real_watch(chat, nothing.fileno())

    monkeypatch.setattr(lab.mod, "watch", watch)
    app(lab, page=NEW_CHAT)
    assert lab.mod.main(["start"]) == 1
    out = capsys.readouterr()
    assert out.out == "pressed\n"
    assert "not pressed: the audio service does not ask about the call's chat" in out.err


# ---- check: the same looks, and nothing else
FLAKE = (EMPTY[0] + 3, EMPTY[1] - 9, 2, 2, WHITE)  # a snow flake on the empty page's picture


def checked(lab, capsys):
    """One `check` -> its answer. Nothing was clicked, and the pointer is where it was."""
    lab.desk.s.move(7, 9)
    assert lab.mod.main(["check"]) == 0
    assert lab.desk.s.pointer() == (7, 9)
    assert all(a.got() == [] for a in lab.apps)
    out, err = capsys.readouterr()
    assert err == ""
    return json.loads(out)


def oks(said):
    return {name for name, one in said["refs"].items() if one["ok"]}


def snow(lab, a, looks):
    """A flake is on the picture for so many of the helper's looks at the empty page."""
    pages = [(*NEW_CHAT, FLAKE)] * (looks - 1) + [NEW_CHAT]
    a.paint(*NEW_CHAT, FLAKE)

    def fall(seconds):
        if seconds == lab.mod.TRY_GAP_S and pages:
            a.paint(*pages.pop(0))

    lab.hooks.append(fall)


def test_check_finds_the_pictures_of_each_page_and_clicks_nothing(lab, capsys):
    lab.conf.write_text(ANY_CHAT)
    a = app(lab, page=NEW_CHAT)
    said = checked(lab, capsys)
    assert (said["bare"], oks(said)) == (True, {"newchat", "empty", "composer"})
    assert said["refs"]["empty"] == {"ok": True, "at": list(EMPTY), "off": 0.0}
    assert 0 <= lab.mod.time.time() - said["at"] < 60
    a.paint(*CHAT)
    lab.desk.rename(a.w, "Groceries — Claude")
    said = checked(lab, capsys)
    assert (said["bare"], oks(said)) == (False, {"newchat", "end"})
    assert "Groceries" not in json.dumps(said)
    assert lab.desk.got(a.w) == (0, 0)


def test_check_knows_the_sign_in_page_and_a_start_does_not_look_for_it(lab, capsys):
    lab.conf.write_text(CONFIG + f"signin = {MIDDLE[0]},{MIDDLE[1]}\n")
    (lab.images / "signin.ppm").write_bytes(ppm(CYAN))
    (lab.images / "signin.ppm").chmod(0o644)
    a = app(lab, page=button(*MIDDLE, CYAN))
    assert oks(checked(lab, capsys)) == {"signin"}
    a.paint(*NEW_CHAT)
    (lab.images / "signin.ppm").unlink()
    assert lab.mod.main(["start"]) == 0


def test_check_finds_a_new_chat_button_that_moved_a_little(lab, capsys):
    app(lab, page=(*button(NEW[0], NEW[1] - 8, GREEN), *button(*BAR)))
    assert checked(lab, capsys)["refs"]["newchat"]["at"] == [NEW[0], NEW[1] - 8]


def test_check_says_what_moved_away_or_looks_new(lab, capsys):
    moved = (*button(*NEW, CYAN), *greeting(*EMPTY), *button(COMPOSER[0], COMPOSER[1] - 9))
    app(lab, page=moved)
    said = checked(lab, capsys)
    assert oks(said) == {"empty"}
    for name, at in (("newchat", NEW), ("composer", COMPOSER)):
        one = said["refs"][name]
        assert (one["ok"], one["at"], one["off"] > 0.02) == (False, list(at), True)


@pytest.mark.parametrize(("looks", "found"), [(1, True), (2, True), (3, False)])
def test_a_flake_may_pass_but_no_look_is_less_strict(lab, capsys, looks, found):
    """`check` and `start` have the same three tries, and a flake in all of them refuses both."""
    a = app(lab, page=NEW_CHAT)
    snow(lab, a, looks)
    said = checked(lab, capsys)
    assert ("empty" in oks(said)) is found
    lab.hooks.clear()
    page = (*button(*NEW, CYAN), *NEW_CHAT[2:])  # as the app draws it: "New chat" is chosen
    a.paint(*page, FLAKE)
    pages = [(*page, FLAKE)] * (looks - 1) + [page]

    def fall(seconds):
        if seconds == lab.mod.TRY_GAP_S and pages:
            a.paint(*pages.pop(0))

    lab.hooks.append(fall)
    if found:
        assert lab.mod.main(["start"]) == 0
        assert a.got() == [COMPOSER]
    else:
        assert refused(lab, capsys, "does not show the button")
        assert a.got() == []


def test_a_page_with_a_name_is_looked_at_once_before_new_chat(lab):
    gaps = []
    lab.hooks.append(gaps.append)
    app(lab, title="Groceries — Claude")
    lab.conf.write_text(ANY_CHAT)
    assert lab.mod.main(["start"]) == 0
    assert lab.mod.TRY_GAP_S not in gaps


def test_check_says_why_a_place_could_not_be_read(lab, capsys):
    app(lab, page=(*NEW_CHAT, FLAKE))
    lab.desk.window("Tool permission", (290, 200, 40, 30))
    lab.desk.s.move(100 + EMPTY[0], 80 + EMPTY[1])
    assert lab.mod.main(["check"]) == 0
    refs = json.loads(capsys.readouterr().out)["refs"]
    assert refs["composer"]["why"] == "another window covers the button"
    assert refs["empty"]["why"] == "the pointer is over it"


def test_check_without_the_app_or_with_a_page_that_changes(lab, capsys):
    assert lab.mod.main(["check"]) == 1
    out, err = capsys.readouterr()
    assert (json.loads(out)["error"][:17], err) == ("0 visible windows", "")
    a = app(lab)
    lab.conf.write_text(ANY_CHAT)
    lab.hooks.append(lambda _s: lab.desk.rename(a.w, "Groceries — Claude"))
    assert lab.mod.main(["check"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "the app changed during the check"


def test_check_cannot_move_or_click(lab, monkeypatch):
    app(lab)
    monkeypatch.setenv("XAUTHORITY", str(lab.home / lab.mod.COOKIE))
    screen = lab.mod.Screen(lab.mod.DISPLAY)
    try:
        _user, title, points = lab.mod.config("check")
        signal.alarm(60)  # a grab puts back what is left of the deadline
        lab.mod.check(screen, title, points, {n: lab.mod.looks(n) for n in points})
        for act in (screen.move, screen.down):
            with pytest.raises(AttributeError):
                act(1, 1)
    finally:
        signal.alarm(0)
        screen.close()


def line_over(colour):
    """The New chat button with a line of the app over the top row of its picture (4.2 % of it)."""
    return (*button(*NEW, GREEN), (NEW[0] - 12, NEW[1] - 12, 24, 1, colour))


LINE31, LINE60 = 0x51C851, 0x6EC86E  # the top row off by 31 (a restarted app) and by 60 (not it)


def test_a_new_chat_button_with_a_grey_line_in_its_top_row_is_still_pressed(lab, capsys):
    a = app(lab, page=(*line_over(LINE31), *button(*AT, BLUE)))
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]


def test_check_says_ok_for_the_line_and_not_for_a_wrong_page(lab, capsys):
    a = app(lab, page=line_over(LINE31))
    said = checked(lab, capsys)["refs"]["newchat"]
    assert (said["ok"], said["off"]) == (True, 0.0)
    a.paint(*line_over(LINE60))  # a top row off by 60 is too far
    assert checked(lab, capsys)["refs"]["newchat"]["ok"] is False
    for wrong in (BLUE, RED, CYAN, YELLOW):  # a project page, a chat row: another picture
        a.paint(*button(*NEW, wrong))
        assert checked(lab, capsys)["refs"]["newchat"]["ok"] is False


def test_the_softer_rule_is_only_for_new_chat(lab, capsys):
    soft_composer = (*button(*COMPOSER), (COMPOSER[0] - 12, COMPOSER[1] - 12, 24, 1, 0xE85A5A))
    app(lab, page=(*line_over(LINE31), *soft_composer))
    assert oks(checked(lab, capsys)) == {"newchat"}


def test_matches_takes_a_tolerance_only_when_asked():
    mod = _load()
    ref = bytes([50, 200, 50]) * 300
    near = bytes([81, 200, 81]) * 300  # off by 31
    far = bytes([110, 200, 110]) * 300  # off by 60
    assert not mod.matches(near, ref)
    assert not mod.matches(near, ref, exact=True)
    assert mod.matches(near, ref, tol=mod.NEWCHAT_TOL)
    assert not mod.matches(far, ref, tol=mod.NEWCHAT_TOL)


# ---- more than one known look, and the crop a refused start keeps
NEWER = (NEW[0], NEW[1] + 9)  # the app's side bar moved


def look_of(lab, name, data):
    path = lab.images / name
    path.write_bytes(data)
    path.chmod(0o644)
    return path


def seen_file(lab):
    return lab.home / lab.mod.SEEN.format("newchat")


@pytest.mark.parametrize("colour", [GREEN, CYAN])
def test_each_known_look_of_new_chat_starts_a_call(lab, capsys, colour):
    look_of(lab, "newchat-9f.ppm", ppm(CYAN))
    a = app(lab, page=(*button(*NEW, colour), *button(*AT, BLUE)))
    assert checked(lab, capsys)["refs"]["newchat"]["ok"] is True
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]
    assert not seen_file(lab).exists()


def test_another_word_may_have_looks_too_and_the_empty_page_stays_exact(lab, capsys):
    look_of(lab, "composer-1.ppm", ppm(YELLOW))
    look_of(lab, "empty-1.ppm", ppm(CYAN))
    page = (*button(*NEW, GREEN), *greeting(*EMPTY), *button(*COMPOSER, YELLOW))
    a = app(lab, page=(*page, (*EMPTY, 1, 1, RED)), then=None)
    refused(lab, capsys, "the empty new chat page was not confirmed")
    assert a.got() == [NEW]
    a.paint(*page)
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]


def test_a_picture_that_is_no_known_look_is_refused_and_kept_for_its_user(lab, capsys):
    look_of(lab, "newchat-9f.ppm", ppm(CYAN))
    moved = (*button(*NEWER, GREEN), (NEWER[0] - 12, NEWER[1] - 12, 24, 2, 0x6EC86E))
    a = app(lab, page=(*moved, *button(*AT, BLUE)))
    seen_file(lab).write_bytes(b"an older one, open to others")
    seen_file(lab).chmod(0o644)
    assert lab.mod.main(["start"]) == 1
    why = capsys.readouterr().err
    assert "does not show the button there" in why and a.got() == []
    path = seen_file(lab)
    assert path.stat().st_mode & 0o777 == 0o600
    data = path.read_bytes()
    look = bytearray(ppm(GREEN))  # the moved button with its new top rows, not the configured place
    top = len(look) - SIZE * SIZE * 3
    look[top : top + SIZE * 2 * 3] = bytes.fromhex("6ec86e") * SIZE * 2
    assert data == bytes(look)
    assert len(data) <= lab.mod.SIDE[-1] ** 2 * 3 + 32
    digits = hashlib.sha256(data).hexdigest()[:16]
    command = f"sudo {lab.mod.RECAL} add {digits}"
    assert why.rstrip().endswith(f"; add: {command}, look first: {path}")
    # the audio service keeps 200 characters of the line: the command must be in them
    assert why.index(command) + len(command) < 200


def test_only_the_new_chat_button_is_ever_kept(lab, capsys):
    app(lab, page=CHAT, then=None)
    not_confirmed(lab, capsys, lab.apps[-1])
    assert not seen_file(lab).exists()


def test_a_crop_that_cannot_be_written_leaves_the_plain_refusal(lab, capsys):
    app(lab, page=button(*NEW, YELLOW))
    seen_file(lab).mkdir()
    assert lab.mod.main(["start"]) == 1
    why = capsys.readouterr().err
    assert "does not show the button there" in why and "add:" not in why


def test_nothing_is_kept_of_a_place_that_cannot_be_looked_at(lab, monkeypatch):
    app(lab, page=CHAT)
    mod = lab.mod
    monkeypatch.setenv("XAUTHORITY", str(lab.home / mod.COOKIE))
    screen = mod.Screen(mod.DISPLAY)
    try:
        title, ref = re.compile(mod.TITLE), mod.looks("newchat")
        assert mod.closest(screen, title, NEW, ref, 40)[:2] == (SIZE, SIZE)
        assert mod.closest(screen, title, (5000, NEW[1]), ref, 40) is None
        lab.desk.window("", (100, 80, 100, 100))  # another window over it
        assert mod.closest(screen, title, NEW, ref, 40) is None
    finally:
        screen.close()


@pytest.mark.parametrize(
    ("name", "data", "mode", "why"),
    [
        ("newchat-1.ppm", ppm(size=30), 0o644, "newchat-1.ppm is not the size of newchat.ppm"),
        ("newchat-1.ppm", ppm(bar=False), 0o644, "almost one flat colour"),
        ("newchat-1.ppm", ppm(CYAN), 0o666, "only root can write"),
    ],
)
def test_a_bad_other_look_refuses(lab, capsys, name, data, mode, why):
    look_of(lab, name, data).chmod(mode)
    refused(lab, capsys, why)


def test_too_many_looks_refuse_and_other_files_are_not_looks(lab, capsys, tmp_path):
    for name in ("newchat.ppm.20260102T030405.0", "newchat-.ppm", "newchat-A.ppm"):
        look_of(lab, name, b"junk")
    a = app(lab)
    assert lab.mod.main(["start"]) == 0
    assert a.got() == [NEW, COMPOSER]
    for n in range(lab.mod.EXTRAS + 1):
        look_of(lab, f"newchat-{n}.ppm", ppm(CYAN))
    refused(lab, capsys, "more than 8 other looks of newchat")
    assert lab.mod.extras(str(tmp_path / "none"), "newchat") == []


# ---- the hang-up: an end button that looks another way while the app talks
TALKING = (
    *button(*AT, BLUE),
    (AT[0] - 6, AT[1] + 4, 4, 4, YELLOW),
    (AT[0] + 2, AT[1] + 4, 4, 4, CYAN),
)


def talking_ppm():
    """The end button with the app's two dots on it: 5.6 % of the picture."""
    rgb = bytearray(ppm(BLUE))
    head = len(rgb) - SIZE * SIZE * 3
    for x, colour in ((6, YELLOW), (14, CYAN)):
        for y in range(16, 20):
            at = head + (y * SIZE + x) * 3
            rgb[at : at + 12] = colour.to_bytes(3, "big") * 4
    return bytes(rgb)


def test_an_end_button_that_looks_another_way_for_some_seconds_is_waited_for(lab):
    a = app(lab, page=TALKING)
    waited = []

    def quiet(seconds):
        waited.append(seconds)
        if len(waited) == 14:  # more than 4 s of the fake clock after the first look
            a.paint(*button(*AT, BLUE))

    lab.hooks.append(quiet)
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]


def test_an_end_button_that_is_not_known_is_said_loudly_kept_and_added_as_a_look(lab, capsys):
    a = app(lab, page=TALKING)
    assert lab.mod.main(["end"]) == 1
    why = capsys.readouterr().err
    assert why.startswith(
        "cct-call-press: not pressed: THE APP'S VOICE CALL MAY STILL BE ON: no end button found; "
    )
    assert a.got() == []
    path = lab.home / lab.mod.SEEN.format("end")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == talking_ppm()
    command = f"add {hashlib.sha256(talking_ppm()).hexdigest()[:16]} end"
    assert "; END button only, not voice/send: sudo " in why
    assert why.index(command) + len(command) < 200  # the audio service cuts the line there
    assert "(the screen does not show the button there)" in why
    look_of(lab, "end-1.ppm", talking_ppm())
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]


def test_end_has_a_deadline_of_its_own_below_the_audio_services_wait(lab, monkeypatch):
    seen = []
    monkeypatch.setattr(lab.mod.signal, "alarm", seen.append)
    app(lab, page=button(*AT, BLUE))
    assert lab.mod.main(["end"]) == 0
    assert seen == [18, 0]
    host = SCRIPT.with_name("cct-call-host").read_text()
    assert f"PRESS_S = {lab.mod.END_DEADLINE_S + 2} " in host


def test_no_end_place_that_can_be_looked_at_keeps_nothing(lab, monkeypatch):
    app(lab, page=CHAT)
    mod = lab.mod
    monkeypatch.setenv("XAUTHORITY", str(lab.home / mod.COOKIE))
    screen = mod.Screen(mod.DISPLAY)
    try:
        refs = {"end": mod.looks("end")}
        assert mod.likeliest(screen, re.compile(mod.TITLE), {"end": (5000, 50)}, refs) is None
    finally:
        screen.close()


# ---- where the X cookie is
@pytest.mark.parametrize(
    ("owners", "new_there", "want"),
    [
        ((1, 2), True, "OLD_COOKIE"),
        ((1, 1), False, "COOKIE"),
        ((None, 2), True, "COOKIE"),
        ((1, None), False, "OLD_COOKIE"),
        ((None, None), False, "OLD_COOKIE"),
    ],
)
def test_the_cookie_is_where_the_host_has_it(tmp_path, monkeypatch, owners, new_there, want):
    mod = _load()
    who = dict(zip(("host", "dash"), owners))
    monkeypatch.setattr(mod, "owner", lambda path: who[os.path.basename(path)])
    if new_there:
        (tmp_path / mod.COOKIE).parent.mkdir(parents=True)
        (tmp_path / mod.COOKIE).write_bytes(b"c")
    assert mod.cookie(str(tmp_path)) == f"{tmp_path}/{getattr(mod, want)}"


def test_only_a_real_folder_tells_its_owner(tmp_path):
    mod = _load()
    (tmp_path / "f").write_bytes(b"")
    (tmp_path / "l").symlink_to(tmp_path)
    assert mod.owner(str(tmp_path)) == os.getuid()
    assert [mod.owner(str(tmp_path / n)) for n in ("f", "l", "none")] == [None] * 3


def test_a_host_that_was_not_migrated_is_pressed_with_its_old_cookie(lab, monkeypatch):
    (lab.home / lab.mod.COOKIE).rename(lab.home / lab.mod.OLD_COOKIE)
    who = {"host": 1, "dash": 2}
    monkeypatch.setattr(lab.mod, "owner", lambda path: who[os.path.basename(path)])
    a = app(lab, page=button(*AT, BLUE))
    assert lab.mod.main(["end"]) == 0
    assert a.got() == [AT]


def end_picture(lab, name, at):
    """One end place in the config, with the end button's picture."""
    lab.conf.write_text(config(**{name: at}))
    look_of(lab, f"{name}.ppm", ppm(BLUE))


@pytest.mark.parametrize("page", [button(*MIDDLE), button(*MIDDLE, GREEN)])
def test_the_voice_button_or_new_chat_is_never_kept_as_an_end_button(lab, capsys, page):
    end_picture(lab, "end_empty", MIDDLE)
    app(lab, page=page)
    assert lab.mod.main(["end"]) == 1
    why = capsys.readouterr().err
    assert "MAY STILL BE ON: no end button found (" in why
    assert not list((lab.home / ".cct" / "calls").glob("*-seen.ppm"))


def test_the_longest_refusal_has_its_command_before_the_cut(lab, capsys):
    end_picture(lab, "end_empty", MIDDLE)
    app(lab, page=(*TALKING, *button(*MIDDLE, YELLOW)))
    assert lab.mod.main(["end"]) == 1
    why = capsys.readouterr().err
    name = re.search(r"add [0-9a-f]{16} (\w+),", why)
    assert name and why.index(name[0]) + len(name[0]) <= 200
    assert why.index("MAY STILL BE ON") < why.index("sudo") < why.index("(the screen")
    # the audio service keeps the last line's first 200 characters, and drops this error after a
    # start that clicked no voice button by these words
    cut = why.strip().splitlines()[-1][:200]
    assert "THE APP'S VOICE CALL MAY STILL BE ON: no end button found" in cut and name[0] in cut


def test_a_moved_end_button_is_said_and_not_kept(lab, capsys):
    a = app(lab, page=button(AT[0], AT[1] + 12, BLUE))
    assert lab.mod.main(["end"]) == 1
    why = capsys.readouterr().err
    assert "; the `end` button moved by 12: grab new positions (" in why
    assert a.got() == [] and not (lab.home / lab.mod.SEEN.format("end")).exists()


def test_alike_looks_at_the_common_middle(lab):
    mod = lab.mod
    small = (SIZE, SIZE, ppm()[13:])
    assert mod.alike(small, small) and not mod.alike(small, (SIZE, SIZE, ppm(BLUE)[13:]))
    assert mod.alike((4, 4, bytes(48)), (8, 6, bytes(144)))
    assert mod.no_end(small)
    (lab.images / "composer.ppm").rename(lab.images / "gone")
    assert mod.no_end((SIZE, SIZE, ppm(BLUE)[13:])) is True  # it cannot be told


def test_a_slow_run_says_the_call_may_be_on_before_the_deadline(lab, capsys, monkeypatch):
    app(lab, page=TALKING)
    monkeypatch.setattr(lab.mod, "time_left", lambda: 2.0)
    assert lab.mod.main(["end"]) == 1
    assert "MAY STILL BE ON: no end button found" in capsys.readouterr().err
    assert not (lab.home / lab.mod.SEEN.format("end")).exists()


def test_a_button_that_stays_is_not_waited_for_past_the_last_seconds(lab, capsys, monkeypatch):
    app(lab, page=button(*AT, BLUE), ends=False)
    left = iter([10.0])
    monkeypatch.setattr(lab.mod, "time_left", lambda: next(left, 2.0))
    slept = []
    lab.hooks.append(slept.append)
    assert lab.mod.main(["end"]) == 1
    assert len(slept) < 8  # GONE_S would be some 17 sleeps of this clock
    assert "`end` was clicked and did not go away" in capsys.readouterr().err


@pytest.mark.parametrize("search", ["moved_by", "likeliest"])
def test_a_slow_compare_stops_the_search_before_the_next_place(lab, monkeypatch, search):
    app(lab, page=TALKING)
    mod = lab.mod
    monkeypatch.setenv("XAUTHORITY", str(lab.home / mod.COOKIE))
    refs = {"end": mod.looks("end")}
    refs["end_bar"] = refs["end"]
    left, compared, real = [10.0], [], mod.differing

    def slow(a, b, tol=mod.PIXEL_TOL):
        compared.append(1)
        left[0] = 2.0
        return real(a, b, tol)

    monkeypatch.setattr(mod, "differing", slow)
    monkeypatch.setattr(mod, "time_left", lambda: left[0])
    looked = []
    for name in ("find_y", "closest"):
        one = getattr(mod, name)
        monkeypatch.setattr(mod, name, lambda *a, one=one: looked.append(a[2]) or one(*a))
    screen = mod.Screen(mod.DISPLAY)
    try:
        points = {"end": AT, "end_bar": FLOAT}
        assert getattr(mod, search)(screen, re.compile(mod.TITLE), points, refs) is None
    finally:
        screen.close()
    assert looked == [AT] and compared
