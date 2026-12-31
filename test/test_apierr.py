"""APIERR: an idle pane that ended on `API Error:` gets ONE nudge, then a manager note."""

import json
import os
import types

import pytest

from cct import alerts, apierr

P = "❯"
BAR = "─" * 40
FOOT = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"

SAFEGUARD = (
    "  ⎿ API Error: Sonnet 5.5's safeguards flagged this message and it was not\n"
    "    processed. [reasoning_extraction] (request_id: req_011)"
)
KINDS = {
    "safeguard": SAFEGUARD,
    "overloaded": '  ⎿ API Error: 529 {"type":"overloaded_error","message":"Overloaded"}',
    "server": "  ⎿ API Error: 500 Internal server error",
}


def pane(err, *, after=""):
    return f"● did some work\n{err}\n{after}{BAR}\n{P} \n{BAR}\n{FOOT}\n"


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_apierr_01_each_kind_is_detected(kind):
    assert apierr.detect(pane(KINDS[kind]))[0] == kind


@pytest.mark.parametrize(
    "err",
    [
        "  ⎿ API Error: 429 usage limit reached",
        "  ⎿ API Error: 401 authentication_error, please /login",
        "  ⎿ API Error: rate limit exceeded",
        "  ⎿ API Error: something we have no kind for",
        "  ⎿ all good, no error here",
    ],
)
def test_apierr_02_other_paths_and_non_errors_are_not_matched(err):
    assert apierr.detect(pane(err)) is None


def test_apierr_03_an_error_that_is_not_the_last_event_is_ignored():
    # assistant output after the error: the agent went on, it is not stuck on it
    assert apierr.detect(pane(KINDS["server"], after="● carried on with the task\n")) is None
    assert apierr.detect("no prompt at all\nAPI Error: 500") is None


class _Tmux:
    def __init__(self, text, human=False):
        self.text, self.human, self.typed, self.enters = text, human, [], 0

    def capture_pane(self, name, scrollback=None):
        return self.text

    def send_literal(self, name, text):
        self.typed.append(text)

    def send_enter(self, name):
        self.enters += 1

    def has_human_client(self, name):
        return self.human


@pytest.fixture
def world(iso, monkeypatch):
    monkeypatch.setattr(apierr.time, "sleep", lambda *_a: None)
    sent = []
    monkeypatch.setattr(alerts, "_route", lambda cfg, w, dest: "live")
    monkeypatch.setattr(alerts, "_deliver", lambda cfg, w, dest, route, body: sent.append(body))
    return types.SimpleNamespace(tmux=_Tmux(pane(KINDS["safeguard"])), sent=sent)


def visit(iso, w, now, state="idle", eng="claude"):
    return apierr.visit(iso.cfg, w, "ablate", eng, state, now)


def test_apierr_10_one_plain_nudge_then_the_cap(iso, world):
    assert visit(iso, world, 1000.0) == "nudged"
    assert len(world.tmux.typed) == 1 and world.tmux.enters == 1
    text = world.tmux.typed[0]
    assert text.startswith("Your last turn ended with an API error (a safeguard flag")
    assert "do not re-paste the text that was flagged" in text
    # the same idle pane again (agent has not moved yet): no second nudge, no escalation
    assert visit(iso, world, 1100.0) == ""
    assert len(world.tmux.typed) == 1 and world.sent == []


def test_apierr_11_second_identical_error_tells_the_manager_once(iso, world):
    visit(iso, world, 1000.0)
    again = pane(KINDS["safeguard"], after="")
    world.tmux.text = f"{P} {world.tmux.typed[0]}\n" + again  # our nudge, then the same error
    assert visit(iso, world, 1300.0) == "escalated"
    assert len(world.sent) == 1
    assert "/model <other>" in world.sent[0] and "twice in 30 min" in world.sent[0]
    assert len(world.tmux.typed) == 1  # escalation never types a second nudge
    assert visit(iso, world, 1400.0) == ""  # once
    assert len(world.sent) == 1


def test_apierr_12_a_different_kind_does_not_escalate(iso, world):
    visit(iso, world, 1000.0)
    world.tmux.text = f"{P} {world.tmux.typed[0]}\n" + pane(KINDS["server"])
    assert visit(iso, world, 1300.0) == ""
    assert world.sent == []


def test_apierr_13_after_the_window_a_new_nudge_is_allowed(iso, world):
    visit(iso, world, 1000.0)
    assert visit(iso, world, 1000.0 + apierr._WINDOW + 1) == "nudged"
    assert len(world.tmux.typed) == 2


@pytest.mark.parametrize("state", ["dormant", "cooking", "blocked", "usage_capped", "input_busy"])
def test_apierr_14_only_an_idle_pane_is_touched(iso, world, state):
    assert visit(iso, world, 1000.0, state=state) == ""
    assert world.tmux.typed == []


def test_apierr_15_other_engines_and_attached_humans_are_left_alone(iso, world):
    assert visit(iso, world, 1000.0, eng="codex") == ""
    world.tmux.human = True
    assert visit(iso, world, 1000.0) == "refused"
    assert world.tmux.typed == []
    assert apierr._read(iso.cfg, "ablate") is None  # nothing recorded: it retries once alone


def test_apierr_16_no_error_on_screen_does_nothing(iso, world):
    world.tmux.text = f"{BAR}\n{P} \n{BAR}\n{FOOT}\n"
    assert visit(iso, world, 1000.0) == ""


def test_apierr_17_the_monitor_sweep_only_acts_in_auto_mode(iso, monkeypatch):
    from cct import monitor

    seen = []
    monkeypatch.setattr(apierr, "visit", lambda *a, **k: seen.append(a[2]) or "nudged")
    tmux = types.SimpleNamespace(list_session_names=lambda: ["ablate"])
    w = types.SimpleNamespace(tmux=tmux)
    monkeypatch.setattr(monitor, "classify", lambda cfg, world, name: "idle")
    monkeypatch.setattr(monitor, "_visit_parked", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "check_title_drift", lambda *a, **k: None)
    monkeypatch.setattr(monitor.codexid, "backstop", lambda *a, **k: None)
    for fn in ("_db_sweep", "_ttl_sweep", "_net_replay"):
        monkeypatch.setattr(monitor, fn, lambda *a, **k: None)
    monkeypatch.setattr(monitor.budget_mod, "sweep", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "engine_of", lambda cfg, name: "claude")
    monitor.monitor_pass(iso.cfg, w, auto=False, reap="off")
    assert seen == []
    monitor.monitor_pass(iso.cfg, w, auto=True, reap="off")
    assert seen == ["ablate"]


def test_apierr_18_an_unreachable_manager_is_not_a_crash(iso, world, monkeypatch):
    monkeypatch.setattr(alerts, "_route", lambda cfg, w, dest: "")
    visit(iso, world, 1000.0)
    world.tmux.text = f"{P} {world.tmux.typed[0]}\n" + pane(KINDS["safeguard"])
    assert visit(iso, world, 1300.0) == "escalated"
    assert world.sent == []


# ── transcript = the primary detector (real row from nova-ablate-dev, 2026-12-03) ──
FIXROW = os.path.join(os.path.dirname(__file__), "fixtures", "apierr", "safeguard-row.json")


def real_row(**over):
    with open(FIXROW, encoding="utf-8") as fh:
        row = json.load(fh)
    row.update(over)
    return row


def write_jsonl(path, *rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return str(path)


def _block(text):
    return {"type": "text", "text": text}


USER = {"type": "user", "uuid": "u-1", "message": {"role": "user", "content": "go"}}


def test_apierr_20_the_real_row_is_a_safeguard_error(tmp_path):
    assert apierr._kind_of_row(real_row()) == "safeguard"
    jf = write_jsonl(tmp_path / "t.jsonl", USER, real_row(), {"type": "system", "uuid": "s"})
    assert apierr._last_turn_row(jf)["uuid"] == real_row()["uuid"]  # non-turn rows are skipped


@pytest.mark.parametrize(
    ("over", "kind"),
    [
        ({"message": {**real_row()["message"], "stop_details": None}}, "safeguard"),  # text only
        (
            {"message": {"content": [_block("API Error: 529 overloaded")]}},
            "overloaded",
        ),
        (
            {"message": {"content": [_block("API Error: 503 unavailable")]}},
            "server",
        ),
        ({"message": {"content": "API Error: 500 Internal server error"}}, "server"),
        ({"error": "rate_limit"}, None),
        ({"error": "authentication_failed"}, None),
        (
            {"message": {"content": [_block("API Error: usage limit reached")]}},
            None,
        ),
        ({"isApiErrorMessage": False}, None),
        ({"type": "user"}, None),
    ],
)
def test_apierr_21_row_kinds_and_exclusions(over, kind):
    assert apierr._kind_of_row(real_row(**over)) == kind


@pytest.fixture
def tworld(world, monkeypatch, tmp_path):
    from cct import transcripts

    box = {"jf": str(tmp_path / "t.jsonl")}
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: box["jf"])
    world.box = box
    return world


def test_apierr_22_transcript_nudges_then_escalates_on_a_new_row(iso, tworld):
    write_jsonl(tworld.box["jf"], USER, real_row())
    tworld.tmux.text = "scrolled away, nothing recognisable"  # the pane is not needed
    assert visit(iso, tworld, 1000.0) == "nudged"
    assert tworld.tmux.typed[0].startswith("Your last turn ended with an API error")
    # nothing new yet (same row, or the nudge not processed): cap holds, no escalation
    assert visit(iso, tworld, 1100.0) == ""
    # the nudge turn ended in a NEW error row: same kind within the window -> manager, once
    write_jsonl(tworld.box["jf"], USER, real_row(), USER | {"uuid": "u-2"}, real_row(uuid="new-1"))
    assert visit(iso, tworld, 1300.0) == "escalated"
    assert visit(iso, tworld, 1400.0) == ""
    assert len(tworld.sent) == 1 and len(tworld.tmux.typed) == 1


def test_apierr_23_a_readable_transcript_that_moved_on_wins_over_a_stale_pane(iso, tworld):
    write_jsonl(tworld.box["jf"], real_row(), USER | {"uuid": "u-9"})  # the agent went on
    tworld.tmux.text = pane(KINDS["safeguard"])  # but the pane still shows the old error
    assert visit(iso, tworld, 1000.0) == ""
    assert tworld.tmux.typed == []


def test_apierr_24_an_unreadable_transcript_falls_back_to_the_pane(iso, tworld):
    tworld.box["jf"] = "/nonexistent/t.jsonl"
    assert visit(iso, tworld, 1000.0) == "nudged"


def test_apierr_25_torn_lines_are_skipped_and_no_turn_row_is_none(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(USER) + '\n{"type": "assistant", "torn\n', encoding="utf-8")
    assert apierr._last_turn_row(str(p)) == USER  # the torn tail line is skipped
    p.write_text('{"type": "system"}\nnot json at all\n', encoding="utf-8")
    assert apierr._last_turn_row(str(p)) is None  # no user/assistant row at all
    assert apierr._last_turn_row(str(tmp_path / "missing.jsonl")) is None
