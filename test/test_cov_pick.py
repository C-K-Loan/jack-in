"""PICK unit tier — the pure picker logic (row merge/filter/format, TTY gate, dispatch
choke point, key handling). The curses loop itself is driven in a real tmux pane by
test_pick.py; here everything is deterministic and in-process.

Every created session name goes through iso.name (X-07). Fix-revert honest: each assert
flips red if its target line is broken.
"""

import curses
import time

import pytest
from conftest import FakeWorld

from cct import adopt, cli, picker
from cct.errors import EXIT_OK, CctError
from cct.picker import Selection, SessionRow


# ── _age ─────────────────────────────────────────────────────────────────────
def test_age_units_and_unknown():
    now = time.time()
    assert picker._age(None) == "?"
    assert picker._age(0) == "?"
    assert picker._age("garbage") == "?"
    assert picker._age(now - 3) in ("3s", "4s")
    assert picker._age(now - 120) == "2m"
    assert picker._age(now - 7200) == "2h"
    assert picker._age(now - 2 * 86400) == "2d"


# ── _cwd_tail (PICK-10 truncation) ───────────────────────────────────────────
def test_cwd_tail_fit_clip_empty():
    assert picker.cwd_tail("", 10) == ""
    assert picker.cwd_tail("/a/b", 0) == ""  # no room -> nothing
    assert picker.cwd_tail("/short", 20) == "/short"  # fits whole
    clipped = picker.cwd_tail("/very/long/path/here", 8)
    assert clipped.startswith("…") and len(clipped) == 8  # tail kept, ellipsis-prefixed


# ── filter (PICK-03) ─────────────────────────────────────────────────────────
def _row(name, **kw):
    return SessionRow(name=name, kind=kw.pop("kind", "live"), **kw)


def test_filter_empty_returns_all_and_substring_fields():
    rows = [
        _row("api-dev", fleet="grove", cwd="/home/x/api"),
        _row("web-dev", tags=["ui"], cwd="/home/x/web"),
        _row("db", fleet="lunar"),
    ]
    assert picker.filter_rows(rows, "") == rows  # empty = all
    assert picker.filter_rows(rows, "   ") == rows  # whitespace = all
    assert [r.name for r in picker.filter_rows(rows, "API")] == ["api-dev"]  # case-insensitive name
    assert [r.name for r in picker.filter_rows(rows, "grove")] == ["api-dev"]  # fleet
    assert [r.name for r in picker.filter_rows(rows, "ui")] == ["web-dev"]  # tag
    assert [r.name for r in picker.filter_rows(rows, "/home/x/web")] == ["web-dev"]  # cwd
    assert picker.filter_rows(rows, "nomatch") == []  # no match


# ── _interactive (PICK-01 / PICK-10 TERM=dumb) ───────────────────────────────
class _FakeIO:
    def __init__(self, tty):
        self._tty = tty

    def isatty(self):
        return self._tty


def test_interactive_gate():
    tty, notty = _FakeIO(True), _FakeIO(False)
    assert picker.interactive(tty, tty, {"TERM": "xterm"}) is True
    assert picker.interactive(notty, tty, {"TERM": "xterm"}) is False  # stdin not tty
    assert picker.interactive(tty, notty, {"TERM": "xterm"}) is False  # stdout not tty
    assert picker.interactive(tty, tty, {"TERM": "dumb"}) is False  # dumb terminal
    assert picker.interactive(tty, tty, {}) is False  # TERM unset


# ── SessionRow preview (PICK-07 lazy + cache) ────────────────────────────────
def test_row_preview_lazy_cached_and_empty(iso):
    cwd = iso.repo("pk-prev")
    msg = {"type": "user", "message": {"role": "user", "content": "hello preview world"}}
    uuid, _jf = iso.seed_transcript(cwd, title="t", extra_lines=(msg,))
    r = SessionRow(name="t", kind="unmanaged", uuid=uuid)  # resolves jf via find_transcript
    p = r.preview(iso.cfg)
    assert "hello preview world" in p
    assert r._preview == p  # cached
    assert SessionRow(name="n", kind="live").preview(iso.cfg) == ""  # no jf/uuid -> ""


# ── build_rows (PICK-02 merge 3 classes) ─────────────────────────────────────
def test_build_rows_merges_three_classes(iso):
    live_nm = iso.name("pk-live")
    iso.write_mapping(live_nm, uuid="u-live", engine="claude", fleet="grove", cwd="/w/live")
    u, _ = iso.seed_transcript(iso.agent_root, title="pk dorm")
    dorm_nm = iso.name("pk-dorm")
    iso.write_mapping(dorm_nm, uuid=u, engine="claude", cwd=iso.agent_root)
    gone_nm = iso.name("pk-gone")
    iso.write_mapping(gone_nm, uuid="u-gone", engine="codex", cwd="/w/gone")  # #56: broken
    ucwd = iso.repo("pk-un")
    iso.seed_transcript(ucwd, title="stray-work", extra_lines=("last msg",))

    world = FakeWorld(iso.cfg, live={live_nm})
    rows = picker.build_rows(iso.cfg, world)
    by_kind = {}
    for r in rows:
        by_kind.setdefault(r.kind, []).append(r)
    assert [r.name for r in by_kind["live"]] == [live_nm]  # live class
    assert [r.name for r in by_kind["dormant"]] == [dorm_nm]  # dormant class
    assert [r.name for r in by_kind["broken"]] == [gone_nm] and picker.MARK["broken"] == "✗"
    assert any(r.name == "stray-work" for r in by_kind["unmanaged"])  # unmanaged class
    assert picker.MARK["live"] == "●" and picker.MARK["dormant"] == "○"
    assert picker.MARK["unmanaged"] == "◌"
    # live is listed before dormant before unmanaged
    kinds = [r.kind for r in rows]
    assert kinds.index("live") < kinds.index("dormant") < kinds.index("unmanaged")
    # PICK-07: build read NO previews (lazy)
    assert all(r._preview is None for r in rows)


def test_build_rows_empty_when_nothing(iso):
    # PICK-06: zero sessions -> empty list (the picker renders the friendly hint).
    assert picker.build_rows(iso.cfg, FakeWorld(iso.cfg, live=set())) == []
    assert "cct <project> dev" in picker._EMPTY_HINT


# ── _row_line (PICK-02 columns / PICK-10 hard truncate) ──────────────────────
def test_row_line_columns_and_truncation(iso):
    r = SessionRow(
        name="api-dev",
        kind="live",
        engine="claude",
        account="alt",
        fleet="grove",
        tags=["ui"],
        age="3m",
        cwd="/home/x/api",
    )
    line = picker._row_line(r, iso.cfg, 120)
    assert line.startswith("● ")  # live mark
    assert "api-dev" in line and "grove" in line and "#ui" in line and "3m" in line
    # 20-col terminal: hard truncation, never longer than width, no crash
    narrow = picker._row_line(r, iso.cfg, 20)
    assert len(narrow) <= 20


# ── _dispatch (PICK-04 choke point / PICK-09 stale) ──────────────────────────
def test_dispatch_live_goes_through_cmd_spawn(iso, monkeypatch):
    nm = iso.name("pk-disp")
    iso.write_mapping(nm, uuid="u1", engine="claude")
    world = FakeWorld(iso.cfg, live={nm})
    seen = {}

    def _rec(cfg, argv):
        seen["argv"] = argv
        return EXIT_OK

    monkeypatch.setattr(cli, "cmd_spawn", _rec)
    rc = picker._dispatch(iso.cfg, world, Selection(kind="live", name=nm, uuid="u1"))
    assert rc == EXIT_OK
    assert seen["argv"] == [nm]  # SAME path as `cct <name>`, name composed by NOBODY else


def test_dispatch_stale_uuid_refuses(iso):
    # PICK-09: mapping uuid changed since render -> refuse, never connect to wrong target.
    nm = iso.name("pk-stale")
    iso.write_mapping(nm, uuid="NEW", engine="claude")
    world = FakeWorld(iso.cfg, live={nm})
    with pytest.raises(CctError, match="changed since the list was drawn"):
        picker._dispatch(iso.cfg, world, Selection(kind="live", name=nm, uuid="OLD"))


def test_dispatch_unmanaged_goes_through_adopt(iso, monkeypatch):
    world = FakeWorld(iso.cfg, live=set())
    seen = {}
    monkeypatch.setattr(
        adopt, "adopt", lambda cfg, w, target, as_name: seen.update(t=target, a=as_name) or EXIT_OK
    )
    rc = picker._dispatch(iso.cfg, world, Selection(kind="unmanaged", uuid="u9", as_name="rescued"))
    assert rc == EXIT_OK
    assert seen == {"t": "u9", "a": "rescued"}  # adopt choke point, name validated there


# ── _navigate / _enter (key handling) ────────────────────────────────────────
def test_navigate_clamps_and_filters():
    st = picker._UIState(rows=[])
    picker._navigate(st, curses.KEY_UP, 3)
    assert st.cursor == 0  # clamped at top
    picker._navigate(st, curses.KEY_DOWN, 3)
    picker._navigate(st, curses.KEY_DOWN, 3)
    picker._navigate(st, curses.KEY_DOWN, 3)
    assert st.cursor == 2  # clamped at bottom (shown_len-1)
    picker._navigate(st, ord("a"), 3)
    assert st.query == "a" and st.cursor == 0  # printable -> filter, cursor reset
    picker._navigate(st, 127, 3)
    assert st.query == ""  # backspace


class _FakePad:
    """Minimal stdscr for _enter's adopt prompt."""

    def __init__(self, typed):
        self._typed = typed

    def getmaxyx(self):
        return (24, 80)

    def move(self, *a):
        pass

    def clrtoeol(self):
        pass

    def addstr(self, *a):
        pass

    def refresh(self):
        pass

    def getstr(self, *a):
        return self._typed


def test_enter_builds_selection():
    live = [SessionRow(name="s1", kind="live", uuid="u1")]
    st = picker._UIState(rows=live)
    sel = picker._enter(_FakePad(b""), st, live)
    assert sel == Selection(kind="live", name="s1", uuid="u1")
    assert picker._enter(_FakePad(b""), st, []) is None  # empty list -> nothing


def test_enter_unmanaged_prompts_and_cancels(monkeypatch):
    # curses.echo/noecho need a live terminal; stub them (the FakePad supplies the typed name)
    monkeypatch.setattr(picker.curses, "echo", lambda: None)
    monkeypatch.setattr(picker.curses, "noecho", lambda: None)
    un = [SessionRow(name="(untitled)", kind="unmanaged", uuid="u7")]
    st = picker._UIState(rows=un)
    sel = picker._enter(_FakePad(b"rescued"), st, un)
    assert sel == Selection(kind="unmanaged", uuid="u7", as_name="rescued")
    assert picker._enter(_FakePad(b""), st, un) is None  # empty name -> cancel


# ── curses UI internals via a scripted fake window (deterministic, no real tty) ──
class _Pad:
    """Fake curses window: scripted getch keys, a canned typed line, records drawn text."""

    def __init__(self, keys=(), maxyx=(24, 80), typed=b""):
        self._keys, self._maxyx, self._typed = list(keys), maxyx, typed
        self.drawn: list[str] = []

    def getmaxyx(self):
        return self._maxyx

    def erase(self):
        pass

    def addnstr(self, y, x, s, n, *a):
        self.drawn.append(s[:n])

    def addstr(self, *a):
        pass

    def move(self, *a):
        pass

    def clrtoeol(self):
        pass

    def refresh(self):
        pass

    def getstr(self, *a):
        return self._typed

    def getch(self):
        if not self._keys:
            raise KeyboardInterrupt  # exhausted script -> quit
        k = self._keys.pop(0)
        if k == "INT":
            raise KeyboardInterrupt
        return k


@pytest.fixture
def nocurses(monkeypatch):
    for fn in ("curs_set", "echo", "noecho"):
        monkeypatch.setattr(picker.curses, fn, lambda *a: None)


def test_row_line_with_preview(iso):
    r = SessionRow(name="a", kind="live", cwd="/w")
    r._preview = "hello there"  # pre-cached -> the preview-append branch runs
    assert "«hello there»" in picker._row_line(r, iso.cfg, 120)


def test_draw_empty_and_scrolling(iso):
    # empty -> the friendly hint line; then a tall list with a small window -> offset scroll
    pad = _Pad(maxyx=(24, 80))
    assert picker._draw(pad, picker._UIState(rows=[]), iso.cfg) == []
    assert any("cct <project> dev" in d for d in pad.drawn)  # empty hint drawn
    rows = [SessionRow(name=f"s{i}", kind="live") for i in range(10)]
    pad2 = _Pad(maxyx=(6, 80))  # height ~3 -> must scroll to keep cursor visible
    st = picker._UIState(rows=rows, cursor=8)
    shown = picker._draw(pad2, st, iso.cfg)
    assert shown == rows and st.offset > 0  # scrolled down


def test_navigate_unhandled_key_is_noop():
    st = picker._UIState(rows=[], cursor=1)
    picker._navigate(st, curses.KEY_LEFT, 5)  # not up/down/bs/printable -> just clamp
    assert st.cursor == 1


def test_ui_navigate_filter_enter(iso, nocurses):
    rows = [
        SessionRow(name="alpha", kind="live", uuid="u1"),
        SessionRow(name="beta", kind="dormant", uuid="u2"),
    ]
    pad = _Pad(keys=[curses.KEY_DOWN, ord("a"), 127, ord("a"), curses.KEY_ENTER])
    sel = picker._ui(pad, iso.cfg, rows, "seed-error")
    assert sel == Selection(kind="live", name="alpha", uuid="u1")


def test_ui_quit_resize_and_ctrl_c(iso, nocurses):
    rows = [SessionRow(name="x", kind="live")]
    assert picker._ui(_Pad(keys=[curses.KEY_RESIZE, ord("q")]), iso.cfg, rows, "") is None  # q
    assert picker._ui(_Pad(keys=[27]), iso.cfg, rows, "") is None  # Esc
    assert picker._ui(_Pad(keys=["INT"]), iso.cfg, rows, "") is None  # Ctrl-C


def test_ui_script_exhaustion_quits(iso, nocurses):
    # a key script that never quits -> getch runs out -> the _Pad exhaustion fallback raises
    # KeyboardInterrupt, which _ui treats as Ctrl-C/quit and returns None.
    rows = [SessionRow(name="x", kind="live")]
    assert picker._ui(_Pad(keys=[curses.KEY_RESIZE]), iso.cfg, rows, "") is None


def test_ui_enter_empty_list_continues(iso, nocurses):
    # Enter on an empty (fully-filtered) list must not select; next key Esc quits.
    pad = _Pad(keys=[ord("z"), curses.KEY_ENTER, 27])
    assert picker._ui(pad, iso.cfg, [SessionRow(name="a", kind="live")], "") is None


def test_ui_unmanaged_enter_prompts(iso, nocurses):
    un = [SessionRow(name="(untitled)", kind="unmanaged", uuid="u9")]
    pad = _Pad(keys=[curses.KEY_ENTER], typed=b"rescued")
    assert picker._ui(pad, iso.cfg, un, "") == Selection(
        kind="unmanaged", uuid="u9", as_name="rescued"
    )


def test_run_refreshes_on_stale_then_quits(iso, monkeypatch):
    world = FakeWorld(iso.cfg, live=set())
    seq = [Selection(kind="live", name="ghost", uuid="x"), None]  # stale -> refresh -> quit
    monkeypatch.setattr(picker.curses, "wrapper", lambda fn, *a: seq.pop(0))
    assert picker.run(iso.cfg, world) == EXIT_OK


def test_run_returns_dispatch_result(iso, monkeypatch):
    world = FakeWorld(iso.cfg, live=set())
    monkeypatch.setattr(
        picker.curses, "wrapper", lambda fn, *a: Selection(kind="unmanaged", uuid="u", as_name="n")
    )
    monkeypatch.setattr(adopt, "adopt", lambda *a: EXIT_OK)
    assert picker.run(iso.cfg, world) == EXIT_OK


# ── bare_cct non-TTY (PICK-01) ───────────────────────────────────────────────
def test_bare_cct_non_tty_usage_never_spawns(iso, monkeypatch):
    monkeypatch.setattr(picker.sys, "stdin", _FakeIO(False))
    monkeypatch.setattr(picker.sys, "stdout", _FakeIO(False))
    with pytest.raises(CctError) as ei:
        picker.bare_cct(iso.cfg)
    assert ei.value.exit_code == 1  # EXIT_USAGE
    assert "not an interactive terminal" in str(ei.value)


def test_ui_q_is_a_letter_once_a_filter_is_typed(iso, nocurses):
    rows = [SessionRow(name="alpha", kind="live"), SessionRow(name="squad", kind="live")]
    pad = _Pad(keys=[ord("s"), ord("q"), curses.KEY_ENTER])
    assert picker._ui(pad, iso.cfg, rows, "") == Selection(kind="live", name="squad")


def test_dispatch_says_a_broken_row_cannot_be_opened(iso):
    with pytest.raises(CctError, match="'lost' cannot be opened: its transcript is gone"):
        picker._dispatch(iso.cfg, FakeWorld(iso.cfg, live=set()), Selection("broken", "lost", "u1"))
