"""TFR (Fable perf finding 4): a classify's tmux reads ride ONE tmux exec (`Tmux.frame`)."""

import dataclasses
import subprocess
import types

import pytest

from cct import engines, messaging, top
from cct.tmuxctl import _FRAME_SEP, Frame, Tmux


def _tmux(stdout="", rc=0):
    t = Tmux(types.SimpleNamespace(tmux_socket="", tmux_bin="tmux", tmux_timeout=5, child_env=dict))
    calls = []

    def run(*args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, rc, stdout, "")

    t.run = run
    return t, calls


def _out(head, *reads):
    return head + "\n" + "".join(f"{_FRAME_SEP}\n{r}" for r in reads)


def test_tfr_01_one_exec_returns_every_read_cut_on_tmuxs_own_separators():
    t, calls = _tmux(_out("0\t5,7", "SCROLL\nrow\n", "VIS\n", "ESC\n"))
    fr = t.frame("x", 50)
    assert fr == Frame(
        dead=False, cursor=(5, 7), scroll="SCROLL\nrow\n", plain="VIS\n", esc="ESC\n"
    )
    assert len(calls) == 1  # ONE tmux invocation for all of it
    argv = list(calls[0])
    assert argv.count(";") == 6 and "-S" in argv and "-e" in argv and "=x:" in argv


def test_tfr_02_without_scrollback_there_is_no_scroll_capture():
    t, calls = _tmux(_out("1\t0,0", "VIS\n", "ESC\n"))
    fr = t.frame("x")
    assert fr is not None and fr.dead is True and fr.scroll == "" and fr.plain == "VIS\n"
    assert "-S" not in calls[0] and list(calls[0]).count(";") == 4


def test_tfr_03_a_refusal_or_unsplittable_output_is_none_never_a_guess():
    assert _tmux("", rc=1)[0].frame("gone", 50) is None  # the session is gone
    assert _tmux("garbage with no separators")[0].frame("x", 50) is None
    # a missing cursor reads as None, not a crash
    fr = _tmux(_out("0\t,", "A", "B"))[0].frame("x")
    assert fr is not None and fr.cursor is None


class _NoTmux:
    """Every legacy read blows up: the frame path must not touch them."""

    def __getattr__(self, name):
        raise AssertionError(f"single tmux read {name!r} used although a frame was given")


def _cfg():
    return types.SimpleNamespace(
        tmux_socket="",
        tmux_bin="tmux",
        send_settle_timeout=5,
        send_total_timeout=5,
        send_wait_idle=False,
    )


def test_tfr_04_classify_from_a_frame_reads_no_single_tmux_state(monkeypatch):
    seen = {}

    def fake_classify(eng, tail, input_empty=None):
        seen.update(eng=eng, tail=tail, empty=input_empty)
        return "idle"

    monkeypatch.setattr(engines, "classify", fake_classify)
    monkeypatch.setattr(engines, "input_is_empty", lambda eng, plain, cur, esc: (plain, cur, esc))
    monkeypatch.setattr(messaging.transcripts, "time_gate_error", lambda c, m, e, raw, t: raw)
    fr = Frame(dead=False, cursor=(2, 1), scroll="a\n\nb\n", plain="P", esc="E")
    world = types.SimpleNamespace(tmux=_NoTmux())
    obs = types.SimpleNamespace(pane_text=lambda: pytest.fail("a frame replaces pane_text"))
    assert messaging._classify(_cfg(), None, "claude", obs, world, "n", fr) == "idle"
    assert seen["tail"] == "a\nb" and seen["empty"] == ("P", (2, 1), "E")
    dead = Frame(dead=True, cursor=None, scroll="", plain="", esc="")
    assert messaging._classify(_cfg(), None, "claude", obs, world, "n", dead) == "dead-pane"


def test_tfr_05_a_settle_tick_with_a_frame_spends_no_has_session(monkeypatch):
    fr = Frame(dead=False, cursor=(2, 0), scroll="x", plain="x", esc="x")
    obs = types.SimpleNamespace(frame=lambda: fr, pane_text=lambda: "x", wait_tick=lambda: None)
    monkeypatch.setattr(messaging, "_classify", lambda *a: "idle")
    world = types.SimpleNamespace(tmux=_NoTmux())
    assert messaging._settle(_cfg(), world, "n", "claude", obs, None, None) == "idle"


def test_tfr_06_without_a_frame_the_old_single_reads_and_has_session_still_run(monkeypatch):
    calls = []
    obs = types.SimpleNamespace(frame=lambda: None, pane_text=lambda: "x", wait_tick=lambda: None)
    monkeypatch.setattr(messaging, "_die_if_dead", lambda w, n: calls.append("die"))
    monkeypatch.setattr(messaging, "_classify", lambda *a: calls.append("classify") or "idle")
    assert (
        messaging._settle(_cfg(), types.SimpleNamespace(), "n", "claude", obs, None, None) == "idle"
    )
    assert calls == ["die", "classify"]


def test_tfr_07_a_double_with_no_frame_method_falls_back_to_single_reads():
    assert messaging._obs_frame(types.SimpleNamespace()) is None
    assert messaging._frame_of(types.SimpleNamespace(), "x") is None
    calls = []
    fake = types.SimpleNamespace(frame=lambda n, sb: calls.append((n, sb)) or "F")
    assert messaging._frame_of(fake, "x") == "F" and calls == [("x", 50)]


class _CountTmux:
    def __init__(self, frame):
        self.frames, self._f = 0, frame

    def frame(self, name):
        self.frames += 1
        return self._f

    def capture_pane(self, name, scrollback=None):
        return f"single-{scrollback}"

    def capture_pane_esc(self, name):
        return "single-esc"

    def display(self, name, fmt):
        return f"single-{fmt}"


def test_tfr_08_top_snapshot_answers_every_classify_read_from_one_frame():
    fr = Frame(dead=False, cursor=(4, 2), scroll="", plain="VIS", esc="ESC")
    ct = _CountTmux(fr)
    ft = top._FrameTmux(ct)  # type: ignore[arg-type]
    assert ft.capture_pane("n") == "VIS" and ft.capture_pane_esc("n") == "ESC"
    assert ft.pane_dead("n") is False and ft.cursor("n") == (4, 2)
    assert ct.frames == 1  # four reads, one exec
    # a scrollback capture is not in the frame: it keeps its own single read
    assert ft.capture_pane("n", 50) == "single-50"


def test_tfr_09_top_falls_back_to_single_reads_when_the_frame_fails():
    ct = _CountTmux(None)
    ft = top._FrameTmux(ct)  # type: ignore[arg-type]
    assert ft.capture_pane("n") == "single-None" and ft.capture_pane_esc("n") == "single-esc"
    assert ft.display("n", "#{pane_dead}") == "single-#{pane_dead}"
    assert ct.frames == 1  # asked once, remembered as failed


def test_tfr_10_a_dead_pane_and_a_cursorless_pane_render_the_single_read_shapes():
    dead = Frame(dead=True, cursor=None, scroll="", plain="", esc="")
    ft = top._FrameTmux(_CountTmux(dead))  # type: ignore[arg-type]
    assert ft.pane_dead("n") is True and ft.cursor("n") is None


def test_tfr_11_the_separator_can_never_be_read_as_a_tmux_flag():
    # `display-message -p --sep--` failed on a real tmux 3.4 ("invalid flag --"): found live
    assert not _FRAME_SEP.startswith("-")


def _batch_out(*blocks):
    """What tmux prints for frames(): a separator line before each of the three reads per pane."""
    return "".join(f"{_FRAME_SEP}\n{h}\n{_FRAME_SEP}\n{p}{_FRAME_SEP}\n{e}" for h, p, e in blocks)


def test_tfr_12_frames_reads_many_panes_in_one_exec_and_matches_single_frames():
    t, calls = _tmux(_batch_out(("0\t1,2", "A\n", "a\n"), ("1\t,", "B\n", "b\n")))
    got = t.frames(["x", "y"])
    assert got == {
        "x": Frame(dead=False, cursor=(1, 2), scroll="", plain="A\n", esc="a\n"),
        "y": Frame(dead=True, cursor=None, scroll="", plain="B\n", esc="b\n"),
    }
    assert len(calls) == 1 and list(calls[0]).count("=x:") == 3 and list(calls[0]).count("=y:") == 3
    assert t.frames([]) == {} and len(calls) == 1  # nothing to read: no exec at all


def test_tfr_13_a_failed_or_unsplittable_batch_is_none_so_each_pane_reads_its_own():
    assert _tmux("", rc=1)[0].frames(["x", "gone"]) is None
    assert _tmux("junk")[0].frames(["x"]) is None
    assert _tmux("leading text" + _batch_out(("0\t1,2", "A", "a")))[0].frames(["x"]) is None


class _BatchTmux:
    def __init__(self, batch):
        self.batch, self.batches, self.singles = batch, 0, 0

    def frames(self, names):
        self.batches += 1
        return self.batch

    def frame(self, name):
        self.singles += 1
        return Frame(dead=False, cursor=(0, 0), scroll="", plain=f"single-{name}", esc="")


def test_tfr_14_top_prefetch_seeds_every_row_from_one_batch_and_the_rest_fall_back():
    fa = Frame(dead=False, cursor=(1, 1), scroll="", plain="batch-a", esc="")
    bt = _BatchTmux({"a": fa})
    ft = top._FrameTmux(bt)  # type: ignore[arg-type]
    ft.prefetch(["a", "b"])
    assert ft.capture_pane("a") == "batch-a" and bt.singles == 0
    assert ft.capture_pane("b") == "single-b" and bt.singles == 1  # the batch missed b
    # a batch that failed outright leaves every row to its own frame
    bt2 = _BatchTmux(None)
    ft2 = top._FrameTmux(bt2)  # type: ignore[arg-type]
    ft2.prefetch(["a"])
    assert ft2.capture_pane("a") == "single-a" and bt2.batches == 1 and bt2.singles == 1


@pytest.mark.integration
def test_tfr_15_a_real_tmux_answers_frame_and_frames_like_the_single_reads(iso):
    """Unit doubles cannot catch what a real tmux rejects (the `--sep` flag read, found live)."""
    name = iso.name("tfr")
    iso.tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "10", "cat")
    t = Tmux(iso.cfg)
    fr = t.frame(name, 50)
    assert fr is not None and fr.dead is False
    assert fr.plain == t.capture_pane(name) and fr.esc == t.capture_pane_esc(name)
    assert fr.scroll == t.capture_pane(name, 50) and fr.cursor == t.cursor(name)
    assert fr.pid == t.display(name, "#{pane_pid}") and fr.pid.isdigit()
    assert fr.path == t.display(name, "#{pane_current_path}") and fr.path.startswith("/")
    assert t.frames([name]) == {name: dataclasses.replace(fr, scroll="")}
    assert t.frame("no-such-session", 50) is None
    assert t.frames([name, "no-such-session"]) is None  # all-or-nothing, so the caller falls back


def test_tfr_14b_classify_takes_the_prefetched_frame_and_costs_no_exec_per_row():
    """`monitor.classify` asks `world.tmux.frame(name)`: the snapshot answers from its batch."""
    fa = Frame(dead=False, cursor=(1, 1), scroll="", plain="batch-a", esc="")
    bt = _BatchTmux({"a": fa})
    ft = top._FrameTmux(bt)  # type: ignore[arg-type]
    ft.prefetch(["a", "b"])
    assert ft.frame("a") is fa and ft.frame("a") is fa and bt.singles == 0
    assert ft.frame("b").plain == "single-b" and ft.frame("b").plain == "single-b"
    assert bt.singles == 1 and bt.batches == 1  # the row the batch missed: one read, then memo
    # a scrollback frame is not what the batch holds: straight to tmux, never the memo
    asked = []
    sb = types.SimpleNamespace(frame=lambda name, scrollback: asked.append((name, scrollback)))
    assert top._FrameTmux(sb).frame("a", 50) is None and asked == [("a", 50)]  # type: ignore[arg-type]


@pytest.mark.integration
def test_tfr_14c_a_real_snapshot_reads_every_live_pane_in_one_batch(iso, monkeypatch):
    """Two live sessions: one `frames` exec, and no `frame` exec per row behind it (#1177 slip)."""
    from cct.resolve import World

    names = [iso.name("tfr-s1"), iso.name("tfr-s2")]
    for n in names:
        iso.run(n, "--new", "--detach", check=0)
        iso.wait_ready(n)
    singles, batches = [], []
    real_frame, real_frames = Tmux.frame, Tmux.frames
    monkeypatch.setattr(Tmux, "frame", lambda s, *a: singles.append(a) or real_frame(s, *a))
    monkeypatch.setattr(Tmux, "frames", lambda s, n: batches.append(list(n)) or real_frames(s, n))
    rows = top.snapshot(iso.cfg, World(iso.cfg), unmanaged=[], remote=[])
    live = {r["name"]: r for r in rows if r["name"] in names}
    assert sorted(live) == sorted(names) and all(r["state"] == "idle" for r in live.values())
    assert [sorted(b) for b in batches] == [sorted(names)] and singles == []


def test_tfr_16_top_serves_pane_pid_and_path_from_the_frame_too():
    fr = Frame(dead=False, cursor=(0, 0), scroll="", plain="", esc="", pid="4242", path="/w/a")
    ct = _CountTmux(fr)
    ft = top._FrameTmux(ct)  # type: ignore[arg-type]
    assert ft.display("n", "#{pane_pid}") == "4242"
    assert ft.display("n", "#{pane_current_path}") == "/w/a"
    assert ct.frames == 1  # inbound.detect's two reads cost no exec of their own


def test_tfr_17_the_no_single_read_tripwire_itself_fires():
    """`_NoTmux` backs tests that must stay red if a single read sneaks back in."""
    with pytest.raises(AssertionError, match="single tmux read 'capture_pane'"):
        _NoTmux().capture_pane("x")
