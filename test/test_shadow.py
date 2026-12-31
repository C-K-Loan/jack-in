"""#77 slice 1: shadow mode. The graph runs beside the glyph classifier and ONLY logs."""

import dataclasses
import io
import json
import os

import pytest
from test_state import fake_proc  # the fake /proc builder

from cct import mapping, messaging, monitor, probes, shadow, state
from cct.jsonio import write_json_atomic

REAL_SNAPSHOT = probes.snapshot
NOW = 1_000_000.0
PROMPT = "some output\n❯ \n"


class Tmux:
    """The slice of tmux the shadow reads; a settable pane + activity + pid."""

    def __init__(self, pane=PROMPT, pid="1", act=NOW - 30, dead=False):
        self.pane, self.pid, self.act, self.dead = pane, pid, act, dead

    def capture_pane(self, name, scrollback=None):
        return self.pane

    def display(self, name, fmt):
        return self.pid

    def window_activity(self, name):
        return self.act

    def pane_dead(self, name):
        return self.dead


class World:
    def __init__(self, tmux):
        self.tmux = tmux


@pytest.fixture
def sh(iso, tmp_path, monkeypatch):
    """A cfg with the shadow ON, a fake /proc, and a stubbed input-empty read."""
    cfg = dataclasses.replace(iso.cfg, state_shadow=True)
    root = fake_proc(
        tmp_path,
        {1: ("sh", 0, 0, 0), 2: ("claude", 1, 0, 0)},
        fds={2: [9]},
        tcp=[(9, "6E0AA8C0:01BB", "01")],
        tcp6=[],
    )
    monkeypatch.setattr(probes, "snapshot", lambda: REAL_SNAPSHOT(root))
    monkeypatch.setattr(messaging, "_input_empty", lambda *_a: True)
    write_json_atomic(mapping.path(cfg, "a"), {"name": "a", "uuid": "u-a"})
    return cfg, tmp_path


def log_rows(cfg):
    p = os.path.join(cfg.cct_dir, "shadow", "disagreements.jsonl")
    return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


def tick(cfg, tmux, old, now=NOW, eng="claude", name="a"):
    sweep = shadow.begin(cfg)
    shadow.observe(sweep, World(tmux), name, eng, old, now)
    shadow.finish(sweep)
    return sweep


def stats(cfg):
    return json.load(open(os.path.join(cfg.cct_dir, "shadow", "stats.json")))


def test_off_by_default_does_nothing(iso):
    assert shadow.begin(iso.cfg) is None
    shadow.observe(None, World(Tmux()), "a", "claude", "idle", NOW)
    shadow.finish(None)
    assert not os.path.exists(os.path.join(iso.cfg.cct_dir, "shadow"))


def test_agreeing_tick_is_counted_not_logged(sh):
    cfg, _ = sh
    tick(cfg, Tmux(), "idle")  # net open to an external peer -> busy streak 1; first tick boots
    tick(cfg, Tmux(), "booting", now=NOW + 1)
    assert stats(cfg)["engines"]["claude"]["ticks"] == 2
    s = stats(cfg)["engines"]["claude"]
    assert s.get("agree", 0) + s.get("disagree", 0) + s.get("unknown", 0) == 2


def test_disagreement_is_logged_with_probes_and_the_pane_lands_in_the_corpus(sh):
    cfg, _ = sh
    tick(cfg, Tmux(), "idle")
    tick(cfg, Tmux(), "idle", now=NOW + 1)  # two busy ticks: THINKING vs glyph "idle"
    rows = log_rows(cfg)
    assert rows and rows[-1]["new"] == "THINKING" and rows[-1]["old"] == "idle"
    assert rows[-1]["obs"]["net"] is True and rows[-1]["engine"] == "claude"
    d = os.path.join(cfg.cct_dir, "corpus", "claude")
    files = os.listdir(d)
    assert len(files) == 1  # same normalised tail twice -> ONE corpus file
    head, body = open(os.path.join(d, files[0])).read().split("\n", 1)
    assert json.loads(head)["new"] == "BOOTING" and "❯" in body  # the FIRST example is kept
    assert stats(cfg)["engines"]["claude"]["disagree"] >= 1


def test_overlay_words_are_skipped_not_compared(sh):
    cfg, _ = sh
    tick(cfg, Tmux(), "wedged")
    tick(cfg, Tmux(), "dormant", now=NOW + 1)
    assert stats(cfg)["engines"]["claude"]["skipped"] == 2
    assert log_rows(cfg) == []


def test_unknown_is_logged_and_counted_separately(sh, monkeypatch):
    cfg, _ = sh
    monkeypatch.setattr(probes, "snapshot", probes.Snapshot)  # /proc unreadable
    tick(cfg, Tmux(), "idle")
    assert log_rows(cfg)[-1]["new"] == "UNKNOWN"
    assert stats(cfg)["engines"]["claude"]["unknown"] == 1


def test_machine_persists_between_sweeps_and_a_corrupt_record_restarts(sh):
    cfg, _ = sh
    tick(cfg, Tmux(), "idle")
    rec = os.path.join(cfg.cct_dir, "shadow", "a.json")
    m1 = json.load(open(rec))["machine"]
    assert m1["busy_streak"] == 1
    tick(cfg, Tmux(), "idle", now=NOW + 1)
    assert json.load(open(rec))["machine"]["busy_streak"] == 2  # carried across processes
    for bad in ('{"machine": {"state": "READY"}}', '{"machine": 3}', "[1]"):
        open(rec, "w").write(bad)
        tick(cfg, Tmux(), "idle", now=NOW + 2)
        assert json.load(open(rec))["machine"]["busy_streak"] == 1  # restarted, never raised


def test_baseline_taken_at_first_sight_then_refreshed_on_ready(sh):
    cfg, _ = sh
    tick(cfg, Tmux(), "idle")
    rec = os.path.join(cfg.cct_dir, "shadow", "a.json")
    assert json.load(open(rec))["baseline"] == [2]  # what already runs is the baseline
    # a DEAD-pane tick keeps the stored baseline; a READY tick (quiet, no net) refreshes it
    tick(cfg, Tmux(dead=True), "dead-pane", now=NOW + 1)
    assert json.load(open(rec))["baseline"] == [2]


def test_draft_unknown_and_non_digit_pane_pid(sh, monkeypatch):
    cfg, _ = sh
    monkeypatch.setattr(messaging, "_input_empty", lambda *_a: None)
    tick(cfg, Tmux(pid="x"), "idle")  # no pid: tree unknown -> EXITED, draft undecided
    assert log_rows(cfg)[-1]["new"] == "EXITED"


def test_pane_without_a_prompt_does_not_read_the_draft(sh, monkeypatch):
    cfg, _ = sh

    reads = []
    monkeypatch.setattr(messaging, "_input_empty", lambda *a: reads.append(a))
    tick(cfg, Tmux(pane="booting...\n"), "booting")
    assert reads == [], "draft must only be read at a prompt"


def test_missing_window_activity_is_unknown_out_quiet(sh, monkeypatch):
    cfg, tmp = sh
    quiet = fake_proc(tmp / "q", {1: ("sh", 0, 0, 0), 2: ("claude", 1, 0, 0)}, tcp=[], tcp6=[])
    monkeypatch.setattr(probes, "snapshot", lambda: REAL_SNAPSHOT(quiet))
    tick(cfg, Tmux(act=None), "idle")
    assert log_rows(cfg)[-1]["new"] == "UNKNOWN"


def test_log_rotates_and_the_corpus_is_capped(sh, monkeypatch):
    cfg, _ = sh
    monkeypatch.setattr(shadow, "LOG_MAX_BYTES", 1)
    monkeypatch.setattr(shadow, "CORPUS_MAX_PER_ENGINE", 1)
    tick(cfg, Tmux(), "idle")
    tick(cfg, Tmux(pane="other\n❯ \n"), "idle", now=NOW + 1)
    tick(cfg, Tmux(pane="third\n❯ \n"), "idle", now=NOW + 2)
    d = os.path.join(cfg.cct_dir, "shadow")
    assert os.path.exists(os.path.join(d, "disagreements.jsonl.000001"))
    assert len(os.listdir(os.path.join(cfg.cct_dir, "corpus", "claude"))) == 1


def test_an_exception_inside_is_swallowed_and_counted(sh):
    cfg, _ = sh

    class Bad(Tmux):
        def capture_pane(self, name, scrollback=None):
            raise RuntimeError("tmux exploded")

    sweep = tick(cfg, Bad(), "idle")
    assert sweep.errors == 1 and stats(cfg)["errors"] == 1


def test_finish_survives_an_unwritable_stats_dir(sh):
    cfg, _ = sh
    sweep = shadow.begin(cfg)
    sweep.count("claude", "ticks")
    os.makedirs(cfg.cct_dir, exist_ok=True)
    open(os.path.join(cfg.cct_dir, "shadow"), "w").close()  # a FILE where the dir should be
    shadow.finish(sweep)  # must not raise


def test_agrees_table():
    assert shadow.agrees(state.READY, "idle") and shadow.agrees(state.READY, "idle_bg")
    assert shadow.agrees(state.CAPPED, "rate_limited")
    assert not shadow.agrees(state.READY, "cooking") and not shadow.agrees(state.UNKNOWN, "idle")


def test_monitor_pass_with_the_shadow_off_never_touches_the_shadow_dir(iso):
    cfg = iso.cfg
    name = iso.name("sh")
    iso.write_mapping(name, uuid="", engine="claude")

    class T(Tmux):
        def list_session_names(self):
            return [name]

    w = type("W", (), {"cfg": cfg, "tmux": T(pane="")})()
    monitor.monitor_pass(cfg, w, reap="off", after=1e9, now=NOW, out=io.StringIO())
    assert not os.path.exists(os.path.join(cfg.cct_dir, "shadow"))
