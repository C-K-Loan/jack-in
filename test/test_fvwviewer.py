"""FVV: the built-in fleet-report viewer (no less, five keys, a bar that is always there)."""

import io
import os
import re
import threading

from cct import fvwviewer as v

BODY = "\n".join(f"line {i}" for i in range(30))


def test_fvv_01_parse_key():
    for raw, name in [
        (b"q", "q"),
        (b"r", "r"),
        (b"\x1b", "esc"),
        (b"\x1b[A", "up"),
        (b"\x1b[B", "down"),
        (b"\x1bOA", "up"),
        (b"\x1bOB", "down"),
        (b"\x1b[5~", "pgup"),
        (b"\x1b[6~", "pgdn"),
    ]:
        assert v.parse_key(raw) == name
    for raw in (b"/", b"j", b"G", b"h", b"\x1b[C", b"\x1bR", b":", b"\x03"):
        assert v.parse_key(raw) == ""  # search, help, jump, quit-all: nothing happens


class Script:
    """Scripted keys, a clock that moves one second per read, and a size that can change."""

    def __init__(self, keys, size=(40, 10)):
        self.keys, self.size_now, self.t, self.calls = list(keys), size, 0.0, []
        self.sizes = {}

    def key(self, _timeout):
        self.t += 1.0
        k = self.keys.pop(0)
        if isinstance(k, tuple):  # ("resize", cols, rows)
            self.size_now = (k[1], k[2])
            return None
        return k

    def source(self, width, force):
        self.calls.append((width, force))
        return f"TITLE w={width}", BODY

    def go(self, stamp=lambda: 0.0):
        out = io.StringIO()
        v.view(self.source, self.key, out, lambda: self.size_now, lambda: self.t, stamp)
        return out.getvalue()


def test_fvv_02_title_body_and_the_bar_are_always_drawn():
    s = Script(["q"])
    text = s.go()
    assert "TITLE w=40" in text and "line 0" in text and v.BAR[:40].strip() in text
    assert "\x1b[10;1H" in text  # the bar sits on the last row
    assert s.calls == [(40, False)]  # the first frame may come from the cache (never forced)
    assert "line 7" in text and "line 8" not in text  # 10 rows: title + 8 body + bar


def test_fvv_03_scrolling_clamps_and_other_keys_do_nothing():
    s = Script(["down", "down", "x", "", "up", "pgdn", "pgdn", "pgdn", "pgdn", "pgup", "q"])
    text = s.go()
    assert text.count("\x1b[2J") == 1  # no clear but the first: scrolling only repaints
    # the first body row of every frame: x and "" move nothing, pgdn stops at the last page
    tops = [int(n) for n in re.findall(r"\x1b\[2;1Hline (\d+)", text)]
    assert tops == [0, 1, 2, 2, 2, 1, 8, 15, 22, 22, 15]
    last = text.rsplit("\x1b[1;1H", 1)[-1]
    assert "line 0" not in last  # scrolled down: the last frame is not the top
    s = Script(["up", "up", "q"])
    assert "line 0" in s.go().rsplit("\x1b[1;1H", 1)[-1]  # the top is a floor


def test_fvv_04_esc_and_eof_close_it():
    assert Script(["esc"]).go()
    assert Script(["eof"]).go()


def test_fvv_05_resize_rerenders_at_the_new_width():
    s = Script([("resize", 60, 12), "q"])
    s.go()
    assert s.calls == [(40, False), (60, False)]


def test_fvv_06_refreshes_by_itself_and_on_r():
    s = Script([None] * 12 + ["r", "q"])
    s.go()
    assert s.calls.count((40, False)) == 2  # first frame from the cache + one timed refresh
    assert s.calls[-1] == (40, True)  # `r` forces


def test_fvv_07_the_cache_moving_refreshes_without_a_key():
    ticks = iter([1.0, 1.0, 2.0, 2.0, 2.0])
    s = Script([None, None, "q"])
    s.go(stamp=lambda: next(ticks))
    assert s.calls == [(40, False), (40, False)]


def test_fvv_08_tty_keys_reads_real_bytes():
    r, w = os.pipe()
    read = v.tty_keys(r)
    assert read(0.01) is None
    for raw, name in [
        (b"q", "q"),
        (b"\x1b[A", "up"),
        (b"\x1b", "esc"),  # alone: a key of its own
        (b"/", ""),
    ]:
        os.write(w, raw)
        assert read(0.2) == name
    os.close(w)
    assert read(0.2) == "eof"
    os.close(r)


def test_fvv_08b_an_escape_sequence_split_across_two_reads_is_one_key(monkeypatch):
    """Line 58 (`raw += os.read(...)`) ran only when the rest of the sequence arrived AFTER the
    first read and inside the follow-up window: a timer-based write raced both. Here the rest is
    written by the follow-up `select` itself, i.e. exactly after the lone ESC was read and before
    the second read, so the branch runs every time, with no sleep and no thread."""
    r, w = os.pipe()
    real = v.select.select
    calls = []

    def select_then_write_rest(rl, wl, xl, timeout=None):
        calls.append(timeout)
        if len(calls) == 2:  # the follow-up wait after the lone ESC: the rest arrives now
            os.write(w, b"[B")
        return real(rl, wl, xl, timeout)

    monkeypatch.setattr(v.select, "select", select_then_write_rest)
    os.write(w, b"\x1b")
    assert v.tty_keys(r)(1.0) == "down"
    assert calls == [1.0, v._ESC_WAIT]
    os.close(w)
    os.close(r)


def test_fvv_09_run_on_a_pty_and_refusing_a_pipe():
    master, slave = os.openpty()
    # the key arrives once the viewer has switched the terminal to cbreak
    threading.Timer(0.3, os.write, (master, b"q")).start()
    out = io.StringIO()
    assert v.run(lambda w, f: ("T", "body"), fd=slave, out=out) is True
    assert out.getvalue().startswith("\x1b[?1049h") and out.getvalue().endswith("\x1b[?1049l")
    os.close(master)
    os.close(slave)
    r, w = os.pipe()
    assert v.run(lambda w, f: ("T", "body"), fd=r, out=io.StringIO()) is False
    os.close(r)
    os.close(w)
