"""TOP unit tier — the pure dashboard logic (snapshot schema, state, RSS, aggregate, sort,
render, --json/table, arg parse) + the curses live loop via a scripted fake window. The
loop in a real tmux pane is driven by test_pick.py's sibling test_top.py (integration).

Deterministic and in-process; every created session name goes through iso.name (X-07).
"""

import curses
import json

import pytest
from conftest import FakeWorld

from cct import framed, monitor, picker, top
from cct.errors import EXIT_OK, CctError


# ── pure helpers ─────────────────────────────────────────────────────────────
def _row(name, **kw):
    base = {
        "name": name,
        "kind": "live",
        "state": "idle",
        "engine": "claude",
        "account": "",
        "fleet": "",
        "tags": [],
        "age": "1m",
        "cwd": "/w",
        "pid": 0,
        "rss_kb": None,
        "host": "",
    }
    base.update(kw)
    return base


def test_age_seconds():
    assert top._age_seconds("3m") == 180
    assert top._age_seconds("2h") == 7200
    assert top._age_seconds("5s") == 5
    assert top._age_seconds("1d") == 86400
    assert top._age_seconds("?") > 10**18  # unknown -> very old
    assert top._age_seconds("garbage") > 10**18  # unparsable -> very old


def test_rss_col():
    assert top._rss_col(None) == "-"  # platform-gated / gone
    assert top._rss_col(512) == "512K"
    assert top._rss_col(2048) == "2M"


def test_aggregate_counts():
    rows = [
        _row("a", state="cooking", fleet="grove"),
        _row("b", state="idle", fleet="grove"),
        _row("c", state="cooking", fleet="lunar"),
    ]
    agg = top.aggregate(rows)
    assert "3 sessions" in agg
    assert "cooking 2" in agg and "idle 1" in agg
    assert "2 fleets" in agg


def test_sort_rows_all_keys():
    rows = [
        _row("zebra", state="idle", fleet="b", age="1h"),
        _row("alpha", state="cooking", fleet="a", age="5m"),
    ]
    assert [r["name"] for r in top.sort_rows(rows, "name")] == ["alpha", "zebra"]
    assert [r["name"] for r in top.sort_rows(rows, "state")] == ["alpha", "zebra"]  # cooking<idle
    assert [r["name"] for r in top.sort_rows(rows, "fleet")] == ["alpha", "zebra"]  # a<b
    # R4: activity is FRESHEST FIRST, which is what `sort_rows` has always documented and is
    # NOT what it did. `_age_seconds("1h")` is 3600 and `("5m")` is 300, and `reverse=True`
    # put the LARGER age first, so `cct top`'s activity sort listed the LEAST recently active
    # session at the top. This assertion pinned that, with a comment explaining the mechanism
    # ("1h older sorts first under reverse=True") rather than questioning the intent -- the
    # same shape as SND-13, where a test written against an implementation froze the part
    # nobody intended. Measured both ways on this fixture: old ['zebra','alpha'], new
    # ['alpha','zebra'].
    order = [r["name"] for r in top.sort_rows(rows, "activity")]
    assert order == ["alpha", "zebra"]  # 5m fresher than 1h
    # and the name tiebreak runs ASCENDING here as under every other sort (R4): equal recency
    # used to come back reversed, because reverse= flipped the whole tuple.
    # BOTH INPUT PERMUTATIONS, because asserting one passed BY ACCIDENT OF FIXTURE ORDER.
    # `_row` supplies no `last_activity_epoch`, so these take the old-peer fallback -- which
    # read the clock PER ROW, making two rows with the same rendered age differ by microseconds
    # so the first tuple element never tied and this tiebreak was never reached. The surviving
    # order was reverse INPUT order, which happens to equal ["abel","zulu"] for a fixture listed
    # zulu-then-abel. Swapping these two lines reddened it with production unchanged. Asserting
    # both permutations pins ORDER-INDEPENDENCE, which no fixture ordering can satisfy by luck
    # (cct-rev-lastact, 2026-10-20; third property-by-fixture-accident of the day).
    zulu, abel = _row("zulu", age="5m"), _row("abel", age="5m")
    for tied in ([zulu, abel], [abel, zulu]):
        assert [r["name"] for r in top.sort_rows(tied, "activity")] == ["abel", "zulu"], tied


def test_prescoped():
    r = picker.SessionRow(name="x", kind="live", fleet="grove", tags=["ui", "api"])
    assert top._prescoped(r, "", []) is True  # no scope
    assert top._prescoped(r, "grove", []) is True
    assert top._prescoped(r, "lunar", []) is False  # wrong fleet
    assert top._prescoped(r, "", ["api"]) is True  # tag match
    assert top._prescoped(r, "", ["nope"]) is False  # no tag match


def test_fmt_row_and_truncate():
    r = _row("api-dev", state="cooking", fleet="grove", tags=["ui"], age="3m", rss_kb=2048)
    line = top._fmt_row(r, 120)
    assert line.startswith("● ")  # cooking mark
    assert "api-dev" in line and "grove" in line and "2M" in line
    assert len(top._fmt_row(r, 20)) <= 20  # 20-col hard truncate, no crash


def test_plain_table():
    out = top.plain_table([_row("a", state="cooking"), _row("b", state="dormant")])
    lines = out.splitlines()
    assert "2 sessions" in lines[0]  # aggregate header
    assert any("a" in ln and "●" in ln for ln in lines[1:])


def test_hay():
    assert "grove" in top._hay(_row("x", fleet="grove", cwd="/w/api"))
    assert "/w/api" in top._hay(_row("x", cwd="/w/api"))


# ── arg parse ────────────────────────────────────────────────────────────────
def test_parse_flags_and_errors():
    a = top._parse(
        [
            "--json",
            "--interval",
            "5",
            "--fleet",
            "grove",
            "--tag",
            "ui",
            "--tag",
            "db",
            "--host",
            "h1",
            "--host",
            "h2",
            "--all",
            "--full",
        ]
    )
    assert a == {
        "json": True,
        "interval": 5.0,
        "fleet": "grove",
        "tags": ["ui", "db"],
        "hosts": ["h1", "h2"],
        "all": True,
        "full": True,
    }
    assert top._parse([]) == {
        "json": False,
        "interval": 2.0,
        "fleet": "",
        "tags": [],
        "hosts": [],
        "all": False,
        "full": False,
    }
    assert top._parse(["--interval", "0.05"])["interval"] == 0.2  # clamped floor
    with pytest.raises(CctError, match="number of seconds"):
        top._parse(["--interval", "abc"])
    with pytest.raises(CctError, match="unknown argument"):
        top._parse(["--bogus"])


# ── TOP-08 remote fold ───────────────────────────────────────────────────────
class _CP:
    def __init__(self, out, rc=0):
        self.stdout, self.returncode = out, rc


def test_remote_rows_fold_and_unreachable(iso, monkeypatch):
    def fake_run(cfg, host, args, **k):
        if host == "good":
            return _CP(json.dumps([{"name": "r1", "state": "cooking", "fleet": "grove"}]))
        if host == "badjson":
            return _CP("not json")
        if host == "down":
            return _CP("", rc=255)
        raise OSError  # boom

    monkeypatch.setattr(top.remote, "run", fake_run)
    rows = top._remote_rows(iso.cfg, ["good", "badjson", "down", "boom"])
    by = {r["host"]: r for r in rows}
    assert by["good"]["name"] == "r1" and by["good"]["state"] == "cooking"  # folded, tagged
    assert by["badjson"]["state"] == "unreachable"  # bad json -> placeholder
    assert by["down"]["state"] == "unreachable"  # nonzero rc
    assert by["boom"]["state"] == "unreachable"  # ssh OSError, never blocks


def test_snapshot_folds_remote(iso, monkeypatch):
    monkeypatch.setattr(
        top, "_remote_rows", lambda cfg, hosts: [{**top._BLANK_ROW, "name": "R", "host": hosts[0]}]
    )
    rows = top.snapshot(iso.cfg, FakeWorld(iso.cfg), hosts=["h1"])
    assert any(r["host"] == "h1" and r["name"] == "R" for r in rows)


def test_fmt_row_shows_host():
    line = top._fmt_row(_row("s", host="myhost", state="cooking"), 100)
    assert "myhost" in line and "myhost:s" not in line
    assert top.STATE_MARK["unreachable"] == "⚠"


def test_top_all_resolves_hosts(iso, monkeypatch):
    monkeypatch.setattr(top.remote, "list_hosts", lambda cfg: ["h1", "h2"])
    seen = {}
    monkeypatch.setattr(top, "snapshot", lambda cfg, world, **k: seen.update(k) or [])
    monkeypatch.setattr(picker, "interactive", lambda *a: False)
    top.top(iso.cfg, FakeWorld(iso.cfg), ["--all"])
    assert seen["hosts"] == ["h1", "h2"]  # --all -> list_hosts


# ── RSS / pane pid / state ───────────────────────────────────────────────────
def test_rss_kb_self_and_none():
    import os

    assert isinstance(top._rss_kb(os.getpid()), int)  # our own RSS is readable
    assert top._rss_kb(0) is None  # no pid
    assert top._rss_kb(2**31 - 1) is None  # dead pid -> /proc absent -> None


class _FakeRun:
    def __init__(self, stdout, rc=0):
        self.stdout, self.returncode = stdout, rc


def test_pane_facts(monkeypatch):
    calls = []

    class _T:
        def run(self, *a):
            calls.append(a)
            return _FakeRun("s\t12345\t1700\ns\t67890\t1800\nt\t777\nbad\tnotanum\t5\n")

    w = type("W", (), {"tmux": _T()})()
    assert top._pane_facts(w) == {
        "s": (12345, "1700"),
        "t": (777, ""),
    }  # first pane per session; junk skipped
    assert calls == [
        ("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}\t#{window_activity}")
    ]  # ONE call
    monkeypatch.setattr(_T, "run", lambda self, *a: _FakeRun("", rc=1))
    assert top._pane_facts(w) == {}  # tmux failed -> nothing

    def _boom(self, *a):
        raise OSError

    monkeypatch.setattr(_T, "run", _boom)
    assert top._pane_facts(w) == {}  # tmux raises OSError -> nothing


# ── snapshot (iso for cfg + seeded rows) ─────────────────────────────────────
def test_snapshot_schema_and_scope(iso, monkeypatch):
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: "cooking")
    monkeypatch.setattr(
        top, "_pane_facts", lambda world: dict.fromkeys(world.live_names(), (999, "1"))
    )
    monkeypatch.setattr(top, "_rss_kb", lambda pid: 4096)
    live = iso.name("top-live")
    iso.write_mapping(live, uuid="u1", engine="claude", fleet="grove", cwd="/w/live")
    u, _ = iso.seed_transcript(iso.agent_root, title="top dorm")
    dorm = iso.name("top-dorm")
    iso.write_mapping(dorm, uuid=u, engine="claude", fleet="lunar", cwd=iso.agent_root)
    gone = iso.name("top-gone")
    iso.write_mapping(gone, uuid="u2", engine="codex", fleet="lunar", cwd="/w/gone")
    world = FakeWorld(iso.cfg, live={live})
    rows = top.snapshot(iso.cfg, world)
    by = {r["name"]: r for r in rows}
    assert by[live]["state"] == "cooking" and by[live]["kind"] == "live"
    assert by[live]["pid"] == 999 and by[live]["rss_kb"] == 4096
    assert by[dorm]["state"] == "dormant" and by[dorm]["pid"] == 0  # dormant -> no pane pid
    assert by[gone]["state"] == "broken" and by[gone]["uuid"] == "u2"  # #56 + #57
    # schema keys stable (TOP-09, AMENDED by R4: existing fields frozen, ADDITIVE allowed with
    # their own spec line). `last_activity_epoch` is the numeric behind `age`, added because
    # cct-dashboard-dev was reverse-engineering recency from the rendered string.
    assert set(by[live]) == {
        "name",
        "kind",
        "state",
        "engine",
        "account",
        "fleet",
        "tags",
        "last_activity_epoch",
        "age",
        "cwd",
        "pid",
        "rss_kb",
        "host",
        "uuid",  # #57 additive
    }
    # --fleet pre-scope
    only = top.snapshot(iso.cfg, world, fleet="grove")
    assert [r["name"] for r in only] == [live]


# ── curses loop via a scripted fake window ───────────────────────────────────
class _Pad:
    def __init__(self, keys=(), maxyx=(24, 80)):
        self._keys, self._maxyx = list(keys), maxyx

    def getmaxyx(self):
        return self._maxyx

    def erase(self):
        pass

    def addnstr(self, *a):
        pass

    def refresh(self):
        pass

    def timeout(self, ms):
        pass

    def getch(self):
        if not self._keys:
            return ord("q")  # exhausted -> quit
        return self._keys.pop(0)


@pytest.fixture
def nocurses(monkeypatch):
    monkeypatch.setattr(top.curses, "curs_set", lambda *a: None)


def test_draw_filter_and_sort():
    rows = [_row("alpha", state="cooking"), _row("beta", state="idle")]
    st = {"query": "alph", "sort": "state", "interval": 2.0}
    shown = top._draw(_Pad(), rows, st)
    assert [r["name"] for r in shown] == ["alpha"]  # filtered


def test_ui_refresh_sort_filter_quit(iso, monkeypatch, nocurses):
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: [_row("api", fleet="grove")])
    # tick(-1 refresh) -> KEY_UP (unhandled, falls through) -> 's' (sort) -> 'a' (filter) ->
    # backspace -> q
    pad = _Pad(keys=[-1, curses.KEY_UP, ord("s"), ord("a"), 127, ord("q")])
    top._ui(pad, iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": []})  # returns cleanly


def test_ui_esc_quits(iso, monkeypatch, nocurses):
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: [])
    top._ui(_Pad(keys=[27]), iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": []})


def test_ui_script_exhaustion_quits(iso, monkeypatch, nocurses):
    # a key script that never quits -> getch runs out -> the _Pad fallback returns ord('q'),
    # so _ui exits cleanly (covers the exhaustion branch).
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: [])
    top._ui(_Pad(keys=[curses.KEY_UP]), iso.cfg, FakeWorld(iso.cfg), 2.0, {"fleet": "", "tags": []})


# ── top() entry: --json + non-TTY table ──────────────────────────────────────
def test_top_json(iso, monkeypatch, capsys):
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: [_row("x", state="cooking")])
    assert top.top(iso.cfg, FakeWorld(iso.cfg), ["--json"]) == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out[0]["name"] == "x" and out[0]["state"] == "cooking"


def test_top_non_tty_table(iso, monkeypatch, capsys):
    monkeypatch.setattr(top, "snapshot", lambda *a, **k: [_row("x", state="idle")])
    monkeypatch.setattr(picker, "interactive", lambda *a: False)  # non-TTY
    assert top.top(iso.cfg, FakeWorld(iso.cfg), []) == EXIT_OK
    assert "1 sessions" in capsys.readouterr().out  # plain table snapshot


def test_top_tty_runs_curses(iso, monkeypatch):
    monkeypatch.setattr(picker, "interactive", lambda *a: True)  # TTY
    called = {}
    monkeypatch.setattr(top.curses, "wrapper", lambda fn, *a: called.setdefault("ran", True))
    assert top.top(iso.cfg, FakeWorld(iso.cfg), ["--interval", "1"]) == EXIT_OK
    assert called["ran"]  # dispatched into the curses loop


# ── one-snapshot tmux read memo (_FrameTmux) ─────────────────────────────────
class _World:
    def __init__(self, tmux):
        self.tmux = tmux


def _scripted_tmux(iso, answers):
    """A real Tmux whose `run` is scripted: {first-arg: stdout}; counts every spawn."""
    import subprocess

    from cct.tmuxctl import Tmux

    t = Tmux(iso.cfg)
    t.calls = []

    def run(*args, **_kw):
        t.calls.append(args)
        out = answers.get(args[0])
        if callable(out):
            out = out(args)
        return subprocess.CompletedProcess(args, 0 if out is not None else 1, out or "", "")

    t.run = run
    return t


def _frame_answer(args):
    """What tmux prints for one `Tmux.frame` call: head line, then a separator before each read."""
    from cct.tmuxctl import _FRAME_SEP

    return f"1\t7,3\t99\t/w/a\n{_FRAME_SEP}\nplain{_FRAME_SEP}\nESC"


def test_frame_tmux_asks_each_question_once_per_snapshot(iso):
    t = _scripted_tmux(
        iso,
        {
            "list-sessions": "a\nb\n",
            "send-keys": "",
            "display-message": _frame_answer,
            "capture-pane": lambda a: "ESC" if "-e" in a else "plain",
        },
    )
    fw = top._framed(_World(t)).tmux
    assert fw.has_session("a") and fw.has_session("b") and not fw.has_session("zz")
    assert fw.pane_dead("a") is True and fw.cursor("a") == (7, 3)
    assert fw.capture_pane("a") == "plain" and fw.capture_pane("a") == "plain"
    assert fw.capture_pane_esc("a") == "ESC" and fw.capture_pane_esc("a") == "ESC"
    # finding 4: dead, cursor, both captures, pane_pid and pane_current_path are ONE tmux exec
    assert fw.display("a", "#{pane_pid}") == "99"
    assert fw.display("a", "#{pane_current_path}") == "/w/a"
    assert fw.capture_pane("a", 50) == "plain"  # a scrollback capture is not in the frame: own read
    assert fw.display("a", "#{session_attached}") == _frame_answer(())  # any other format: single
    kinds = sorted(c[0] for c in t.calls)
    assert kinds == sorted(["list-sessions", "display-message", "capture-pane", "display-message"])
    assert fw.send_enter("a") is True  # a non-read passes straight through to the real Tmux
    assert t.calls[-1][0] == "send-keys"


def test_frame_tmux_unreadable_pane_reads_like_the_separate_calls(iso):
    t = _scripted_tmux(iso, {})  # every tmux call fails (rc 1, no output)
    fw = top._framed(_World(t)).tmux
    assert fw.pane_dead("x") is False and fw.cursor("x") is None
    # the failed frame, then each question on its own (the old behaviour, for a pane that failed)
    assert [c[0] for c in t.calls] == ["display-message"] * 3


def test_frame_tmux_formats_match_the_real_tmux_methods(iso):
    # the memo seeds pane_dead/cursor from ONE combined display; if tmuxctl's own formats ever
    # change, this fails instead of the framed view silently answering a different question
    t = _scripted_tmux(iso, {"display-message": "0"})
    from cct.tmuxctl import Tmux

    Tmux.pane_dead(t, "n")
    Tmux.cursor(t, "n")
    fmts = {c[-1] for c in t.calls}
    assert fmts == {framed._FMT_DEAD, framed._FMT_CURSOR}


def test_framed_leaves_a_fake_world_alone(iso):
    w = FakeWorld(iso.cfg)
    assert top._framed(w) is w
