"""plugins/calls/floor.py: who is heard in a room of several agents. Fake clock, made-up tones."""

import array
import json
import math

import pytest

from plugins.calls import floor


def tone(hz, amplitude=3000):
    return array.array(
        "h", (int(amplitude * math.sin(2 * math.pi * hz * i / 48000)) for i in range(960))
    ).tobytes()


A, B, C, D, E = (tone(hz) for hz in (440, 660, 880, 1100, 1320))
TONES = [A, B, C, D, E]
QUIET = bytes(floor.FRAME)
MINE = tone(550)


class Room:
    """A floor on a fake clock, ticked 20 ms at a time."""

    def __init__(self, *names, **kw):
        self.t = 100.0
        self.f = floor.Floor(lambda: self.t, **kw)
        for name in names:
            assert self.f.seat_add(name)
        self.out = []  # (time, frame) the human got

    def tick(self, seats=None, human=None, n=1):
        """`seats` maps a name to the frame it sends on each of the n ticks."""
        for _ in range(n):
            self.t += 0.02
            for name, frame in (seats or {}).items():
                self.f.from_seat(name, frame)
            if human is not None:
                self.f.from_human(human)
            self.out.append((self.t, self.f.to_human()))

    def run(self, seconds, **kw):
        self.tick(n=round(seconds / 0.02), **kw)

    def spans(self):
        """The loud stretches the human got: (first, last, which frame)."""
        spans = []
        for t, frame in self.out:
            if frame == QUIET:
                continue
            if spans and spans[-1][2] == frame and t - spans[-1][1] < 0.5:
                spans[-1][1] = t
            else:
                spans.append([t, t, frame])
        return spans

    def seat(self, name):
        return next(s for s in self.f.state()["seats"] if s["name"] == name)


def says(room, names_frames, seconds):
    room.run(seconds, seats=dict(names_frames))


def hushed(room, names, seconds):
    room.run(seconds, seats=dict.fromkeys(names, QUIET))


@pytest.mark.parametrize("count", [2, 3, 5])
def test_overlapping_answers_play_one_at_a_time_in_start_order_with_a_gap(count):
    names = [f"s{i}" for i in range(count)]
    room = Room(*names)
    # each one starts 0.2 s after the one before it, and all talk at once
    for i in range(count):
        says(room, zip(names[: i + 1], TONES), 0.2)
    says(room, zip(names, TONES), 2)
    hushed(room, names, 2)
    room.run(25)
    spans = room.spans()
    assert [s[2] for s in spans] == TONES[:count]
    for before, after in zip(spans, spans[1:]):
        assert 2.0 <= after[0] - before[1] <= 3.0
    assert {f for _, f in room.out} <= set(TONES[:count]) | {QUIET}


def test_a_tie_goes_to_join_order_and_the_first_plays_live():
    room = Room("one", "two")
    start = room.t
    # "two" is read first on every tick, both start at the same time
    room.run(1, seats={"two": B, "one": A})
    assert room.seat("one")["state"] == "speaking"
    assert (room.seat("two")["state"], room.seat("two")["position"]) == ("queued", 1)
    assert room.out[0] == (pytest.approx(start + 0.02), A)
    hushed(room, ["one", "two"], 2)
    room.run(6)
    assert [s[2] for s in room.spans()] == [A, B]


def test_pre_roll_keeps_the_sound_before_the_first_loud_frame():
    room = Room("one")
    soft = tone(440, 100)  # under the level: not a start, but kept
    room.run(1, seats={"one": soft})
    assert room.seat("one")["state"] == "live"
    room.run(0.1, seats={"one": A})
    room.run(1, seats={"one": QUIET})
    heard = [f for _, f in room.out if f != QUIET]
    assert heard == [soft] * 10 + [A] * 5


def test_a_long_pause_makes_a_new_part_and_trailing_quiet_is_not_played():
    room = Room("one")
    room.run(0.5, seats={"one": A})
    assert room.seat("one")["part"] == 1
    room.run(1.4, seats={"one": QUIET})  # under end_quiet_s: the same answer
    room.run(0.5, seats={"one": A})
    assert room.f.state()["playing"] == "one" and room.seat("one")["part"] == 1
    room.run(4)  # the leg sends nothing: the clock ends it
    assert room.f.state()["floor"] == "idle"
    room.run(0.5, seats={"one": A})
    assert room.seat("one")["part"] == 2


def barged():
    """Three seats talking, one played, then the human talks."""
    room = Room("one", "two", "three")
    says(room, [("one", A), ("two", B), ("three", C)], 2)
    room.run(0.4, seats={"one": A, "two": B, "three": C}, human=MINE)
    return room


def test_barge_in_fades_out_and_everything_waits():
    room = Room("one", "two")
    says(room, [("one", A), ("two", B)], 2)
    start = len(room.out)
    room.run(1, seats={"one": A, "two": B}, human=MINE)
    after = [f for _, f in room.out[start:]]
    assert after[:14] == [A] * 14  # 300 ms to be sure that it is speech
    faded = after[14:17]
    peaks = [max(array.array("h", f)) for f in faded]
    assert peaks[0] > peaks[1] > peaks[2] >= 0 and max(array.array("h", faded[2])[480:]) == 0
    assert set(after[17:]) == {QUIET}
    state = room.f.state()
    assert state["floor"] == "human" and state["playing"] is None
    assert [s["state"] for s in state["seats"]] == ["waiting", "waiting"]
    assert [r["what"] for r in room.f.events()].count("barge-in") == 1


def test_what_waited_never_plays_by_itself_and_a_tap_brings_it_back():
    room = barged()
    hushed(room, ["one", "two", "three"], 2)
    start = len(room.out)
    room.run(10)
    assert {f for _, f in room.out[start:]} == {QUIET}
    assert room.f.state()["floor"] == "idle"
    tapped = room.t
    assert room.f.play("two")
    assert room.f.state()["floor"] == "gap"
    room.run(8)
    spans = [s for s in room.spans() if s[0] > tapped]
    assert [s[2] for s in spans] == [B]
    assert spans[0][0] - tapped == pytest.approx(2.5, abs=0.05)
    assert room.seat("two")["state"] == "live" and room.seat("one")["state"] == "waiting"


def test_a_tapped_answer_goes_before_the_ones_that_began_earlier():
    room = barged()
    hushed(room, ["one", "two", "three"], 2)
    room.run(0.5, seats={"one": A})  # a new one, playing
    assert room.f.play("three")
    assert room.seat("three")["position"] == 1
    room.run(0.5, seats={"one": A, "two": B})
    hushed(room, ["one", "two"], 2)
    room.run(20)
    assert [s[2] for s in room.spans()][-3:] == [A, C, B]


def test_a_tap_while_the_human_speaks_plays_after_a_gap():
    room = barged()
    assert room.f.play("one")
    room.run(0.2, human=MINE)
    said = room.t
    room.run(8)
    spans = [s for s in room.spans() if s[0] > said]
    assert [s[2] for s in spans] == [A]
    assert spans[0][0] - said >= 2.0


def test_an_answer_after_the_human_plays_and_a_seat_that_went_quiet_starts_anew():
    room = Room("one", "two")
    says(room, [("one", A), ("two", B)], 1)
    room.run(1, seats={"one": QUIET, "two": B}, human=MINE)
    room.run(1, seats={"one": QUIET, "two": B})
    start = len(room.out)
    # "one" had stopped: this is a new answer. "two" talked on: still the waiting one.
    room.run(1, seats={"one": C, "two": B})
    assert [f for _, f in room.out[start:]].count(C) >= 40
    assert room.seat("two")["state"] == "waiting"


def test_a_loud_click_is_no_barge_in_and_speech_with_nothing_held_logs_nothing():
    room = Room("one")
    room.f.events()
    room.run(0.1, human=MINE)
    room.run(0.02, human=QUIET)
    assert room.f.state()["floor"] == "idle"
    room.run(0.5, human=MINE)
    assert room.f.state()["floor"] == "human"
    room.run(0.8)
    assert room.f.state()["floor"] == "idle"
    assert room.f.events() == []


def test_barge_in_in_a_gap_moves_the_queue_to_waiting():
    room = Room("one", "two")
    says(room, [("one", A), ("two", B)], 1)
    hushed(room, ["one", "two"], 2)
    assert room.f.state()["floor"] == "gap"
    room.run(0.4, human=MINE)
    assert room.seat("two")["state"] == "waiting"


def test_an_answer_wholly_played_leaves_nothing_to_wait():
    room = Room("one")
    room.run(1, seats={"one": A})
    room.f.from_seat("one", QUIET)
    # everything recorded has been played and it is still being said
    room.run(0.4, human=MINE)
    room.run(3)
    assert room.seat("one")["waiting"] == 0
    assert room.f.answers == []


def test_barge_in_on_the_last_frames_of_a_finished_answer_drops_nothing_it_still_has():
    room = Room("one", barge_ms=20, end_quiet_s=0.1)
    room.run(0.2, seats={"one": A})
    room.f.answers[0].frames.clear()
    room.f.answers[0].recording = False
    room.tick(human=MINE)
    assert room.f.answers == []


def test_a_seat_hears_the_human_and_never_itself_or_another_agent():
    room = Room("one", "two")
    room.f.from_human(MINE)
    assert room.f.to_seat("one") == MINE and room.f.to_seat("two") == MINE
    assert room.f.to_seat("one") == QUIET
    room.run(1, seats={"one": A, "two": B})
    assert room.f.to_seat("one") == QUIET and room.f.to_seat("two") == QUIET


def test_solo_and_all():
    room = Room("one", "two")
    assert room.f.solo("two")
    assert room.f.state()["solo"] == "two"
    room.f.from_human(MINE)
    assert (room.f.to_seat("one"), room.f.to_seat("two")) == (QUIET, MINE)
    assert room.f.seat_add("late")  # it does not hear in on a private word
    assert room.f.state()["grid"]["late"][floor.HUMAN] is False
    assert room.f.solo(None)
    room.f.from_human(MINE)
    assert [room.f.to_seat(n) for n in ("one", "two", "late")] == [MINE] * 3
    assert not room.f.solo("nobody")


def test_dropping_the_solo_seat_leaves_the_others_deaf():
    room = Room("one", "two")
    room.f.solo("two")
    assert room.f.seat_drop("two")
    assert room.f.state()["solo"] is None
    assert room.f.state()["grid"]["one"][floor.HUMAN] is False


def cells(room):
    return {
        name: row[floor.HUMAN]
        for name, row in room.f.state()["grid"].items()
        if name != floor.HUMAN
    }


def test_solo_off_puts_back_each_seats_own_cell():
    room = Room("a", "b", "c")
    room.f.hear("c", floor.HUMAN, False)
    room.f.solo("a")
    room.f.solo("b")
    assert cells(room) == {"a": False, "b": True, "c": False}
    assert room.f.seat_add("late")
    assert room.f.solo(None)
    assert cells(room) == {"a": True, "b": True, "c": False, "late": True}
    room.f.hear("b", floor.HUMAN, False)
    room.f.solo(None)  # with no solo before it, it opens nothing
    assert cells(room)["b"] is False


def test_a_choice_after_the_solo_seat_left_is_the_one_kept():
    room = Room("a", "b", "c")
    room.f.solo("a")
    room.f.seat_drop("a")
    assert room.f.hear("c", floor.HUMAN, False)
    assert room.f.seat_add("late")
    assert cells(room) == {"b": False, "c": False, "late": True}
    assert room.f.solo(None)
    assert cells(room) == {"b": True, "c": False, "late": True}


def test_a_grid_change_during_a_solo_ends_the_solo_mark():
    room = Room("a", "b", "c")
    room.f.solo("a")
    room.f.events()
    assert room.f.hear("b", floor.HUMAN, True)
    assert room.f.state()["solo"] is None
    assert "solo ended by a grid change" in [r["what"] for r in room.f.events()]
    assert cells(room) == {"a": True, "b": True, "c": False}
    room.f.solo(None)
    assert cells(room) == {"a": True, "b": True, "c": False}


def test_a_name_that_was_a_record_seat_stays_one(monkeypatch):
    monkeypatch.setattr(floor, "DISCUSS_ENABLED", True)
    room = Room("one")
    room.f.seat_add("mac", record=True)
    room.f.seat_drop("mac")
    room.f.seat_add("mac")
    assert room.seat("mac")["record"] is True
    assert not room.f.hear("mac", "one", True)


def test_a_cell_that_stops_the_human_takes_what_was_on_its_way():
    room = Room("one")
    room.f.from_human(MINE)
    assert room.f.hear("one", floor.HUMAN, False)
    assert room.f.to_seat("one") == QUIET
    assert room.f.hear("one", floor.HUMAN, True)
    room.f.from_human(MINE)
    assert room.f.to_seat("one") == MINE


def test_a_muted_output_column_waits_for_a_tap():
    room = Room("one", "two")
    assert room.f.hear(floor.HUMAN, "one", False)
    assert room.seat("one")["state"] == "muted"
    says(room, [("one", A), ("two", B)], 1)
    hushed(room, ["one", "two"], 2)
    room.run(6)
    assert [s[2] for s in room.spans()] == [B]
    assert (room.seat("one")["state"], room.seat("one")["waiting"]) == ("muted", 1)
    assert room.f.hear(floor.HUMAN, "one", True)
    assert room.seat("one")["state"] == "waiting"
    room.run(3)
    assert [s[2] for s in room.spans()] == [B]
    assert room.f.play("one")
    room.run(6)
    assert [s[2] for s in room.spans()] == [B, A]


def test_muting_the_one_that_plays_fades_it_and_the_next_follows():
    room = Room("one", "two")
    says(room, [("one", A), ("two", B)], 1)
    assert room.f.hear(floor.HUMAN, "two", False)  # queued, not playing
    assert room.seat("two")["waiting"] == 1
    assert room.f.hear(floor.HUMAN, "two", True)
    says(room, [("one", A), ("two", B)], 0.5)
    assert room.f.hear(floor.HUMAN, "one", False)
    assert room.f.state()["floor"] == "gap"
    assert room.seat("one")["waiting"] == 1
    room.run(0.04)
    assert room.out[-1][1] not in (A, QUIET)  # the fade


def test_locked_cells_are_refused_and_logged_however_they_arrive():
    room = Room("one", "two")
    assert room.f.seat_add("mac", record=True)
    room.f.events()
    # a crafted POST body and a crafted stdin line reach the same method
    crafted = [
        json.loads('{"listener": "one", "speaker": "two", "on": true}'),
        json.loads('{"op": "hear", "listener": "mac", "speaker": "one", "on": true}'),
        {"listener": "one", "speaker": "mac", "on": True},
        {"listener": "one", "speaker": "one", "on": True},
        {"listener": floor.HUMAN, "speaker": floor.HUMAN, "on": True},
    ]
    for op in crafted:
        assert not room.f.hear(op["listener"], op["speaker"], op["on"])
    assert all("refused: locked" in r["what"] for r in room.f.events())
    state = room.f.state()
    assert ["one", "two"] in state["locked"] and ["mac", "one"] in state["locked"]
    assert state["grid"]["one"]["two"] is False
    assert state["seats"][2]["record"] is True


def test_when_discuss_is_reviewed_agents_hear_the_timeline_and_the_record_seat_never(monkeypatch):
    assert floor.DISCUSS_ENABLED is False
    monkeypatch.setattr(floor, "DISCUSS_ENABLED", True)
    room = Room("one", "two", "three")
    room.f.seat_add("mac", record=True)
    assert room.f.hear("two", "one", True)
    assert room.f.hear("two", "three", True)
    assert not room.f.hear("mac", "one", True)
    assert not room.f.hear("two", "mac", True)
    says(room, [("one", A), ("three", C)], 0.1)
    assert room.f.to_seat("two") == A  # one voice, the timeline's
    assert room.f.to_seat("one") == room.f.to_seat("mac") == QUIET
    room.f.from_human(tone(440, 30000))
    room.f.from_seat("one", tone(440, 30000))
    for _ in range(4):
        room.f.to_seat("two")
    room.tick(human=MINE)
    mixed = array.array("h", room.f.to_seat("two"))
    assert max(mixed) > 3000
    assert floor._mix(tone(440, 30000), tone(440, 30000)) != tone(440, 30000)
    assert max(array.array("h", floor._mix(tone(440, 30000), tone(440, 30000)))) == 32767
    assert room.f.hear("two", "one", False)
    assert room.f.state()["grid"]["two"]["one"] is False
    monkeypatch.setattr(floor, "DISCUSS_ENABLED", False)
    room.tick(seats={"one": A})
    assert room.f.to_seat("two") in (QUIET, MINE)


def test_unknown_names_and_bad_values_are_refused_and_never_raise():
    room = Room("one")
    room.f.events()
    for bad in ("nobody", "", floor.HUMAN, None, 5, ["one"], {"a": 1}):
        assert not room.f.seat_drop(bad)
        assert bad == floor.HUMAN or not room.f.hear(bad, "one", True)
        assert not room.f.play(bad)
        assert not room.f.from_seat(bad, A)
        assert room.f.to_seat(bad) == QUIET
        if bad is not None:
            assert not room.f.solo(bad)
    assert not room.f.hear("one", floor.HUMAN, "yes")
    assert not room.f.from_seat("one", A[:10])
    assert not room.f.from_seat("one", "x" * floor.FRAME)
    assert not room.f.from_human(A[:10])
    assert not room.f.from_human(None)
    assert {r["who"] for r in room.f.events()} == {"?"}
    assert not room.f.play("one")
    assert room.f.events()[0]["who"] == "one"


def test_at_most_five_seats_and_a_seat_may_come_back():
    room = Room("s0", "s1", "s2", "s3", "s4")
    for bad in ("s5", "s0", "", floor.HUMAN, 3):
        assert not room.f.seat_add(bad)
    assert room.f.seat_drop("s0")
    assert room.seat("s0")["state"] == "gone"
    assert not room.f.seat_drop("s0")
    assert room.f.seat_add("s0")
    assert [s["name"] for s in room.f.state()["seats"]] == ["s1", "s2", "s3", "s4", "s0"]


def test_a_seat_dropped_mid_answer_goes_and_the_queue_moves_on():
    room = Room("one", "two")
    says(room, [("one", A), ("two", B)], 1)
    assert room.f.seat_drop("one")
    says(room, [("two", B)], 1)
    hushed(room, ["two"], 2)
    room.run(6)
    assert [s[2] for s in room.spans()] == [A, B]
    first, second = room.spans()
    assert 2.0 <= second[0] - first[1] <= 3.0
    assert room.seat("one")["state"] == "gone"
    assert room.f.seat_drop("two")


def test_an_answer_over_the_time_cap_is_cut_with_a_note():
    room = Room("one", max_answer_s=1)
    room.run(3, seats={"one": A})
    assert [f for _, f in room.out].count(A) == 50
    assert room.seat("one")["notes"] == ["cut: too long"]
    room.run(1, seats={"one": QUIET})  # still the same talk
    room.run(0.2, seats={"one": A})
    assert len(room.f.answers) == 0
    room.run(1.6, seats={"one": QUIET})
    room.run(0.2, seats={"one": B})
    assert room.seat("one")["state"] == "speaking"


def speak(room, name, frame):
    room.run(0.2, seats={name: frame})
    room.run(0.2, seats={name: QUIET})
    room.run(1.6)


def test_only_four_answers_wait_per_seat_and_the_oldest_goes():
    room = Room("one")
    room.f.hear(floor.HUMAN, "one", False)
    for i in range(6):
        speak(room, "one", TONES[i % 5])
    seat = room.seat("one")
    assert seat["waiting"] == 4
    assert seat["notes"] == ["dropped: too many waiting"] * 2
    assert room.f.answers[0].frames[0][0] == C


def test_barge_in_keeps_to_the_waiting_cap():
    room = Room("one", "two", max_waiting_per_seat=1, end_quiet_s=0.1)
    room.run(1, seats={"one": A})
    for frame in (B, C):
        room.run(0.2, seats={"two": frame})
        room.run(0.2, seats={"two": QUIET})
    room.run(0.4, seats={"one": A}, human=MINE)
    assert room.seat("two")["waiting"] == 1


def test_muting_keeps_to_the_waiting_cap():
    room = Room("one", "two", max_waiting_per_seat=1, end_quiet_s=0.1)
    room.run(1, seats={"one": A})
    for frame in (B, C):
        room.run(0.2, seats={"two": frame})
        room.run(0.2, seats={"two": QUIET})
    assert room.f.hear(floor.HUMAN, "two", False)
    assert room.seat("two")["waiting"] == 1


def test_over_the_room_memory_the_oldest_waiting_goes_then_the_oldest_queued():
    room = Room("one", "two", "three", max_room_bytes=40 * floor.FRAME, end_quiet_s=0.1)
    room.f.hear(floor.HUMAN, "one", False)
    room.run(0.3, seats={"one": A})  # waiting, 15 frames
    room.run(0.2)
    room.run(1, seats={"two": B})  # playing: it drains as it comes
    room.run(0.3, seats={"three": C})  # queued, 15 frames
    room.run(0.2, seats={"two": B})
    room.run(0.6, seats={"two": B, "one": D})
    assert "dropped: memory full" in room.seat("one")["notes"]
    room.run(0.6, seats={"two": B, "one": D})
    assert room.seat("three")["notes"] == ["dropped: memory full"]
    assert sum(len(a.frames) for a in room.f.answers) <= 40


def test_over_the_room_memory_with_nothing_to_drop_the_answer_is_cut():
    room = Room("one", "two", max_room_bytes=10 * floor.FRAME)
    room.run(1, seats={"one": A, "two": B})
    assert room.seat("two")["notes"] == ["cut: memory full"]
    assert sum(len(a.frames) for a in room.f.answers) <= 10
    room.run(0.5, seats={"two": B})
    assert sum(len(a.frames) for a in room.f.answers) <= 10


def test_over_the_room_memory_the_one_still_being_said_can_be_the_one_to_go():
    room = Room("one", max_room_bytes=5 * floor.FRAME)
    room.f.hear(floor.HUMAN, "one", False)
    room.run(1, seats={"one": A})
    assert room.f.answers == []
    assert room.seat("one")["notes"] == ["dropped: memory full"]


def test_what_waits_goes_after_five_minutes():
    room = barged()
    hushed(room, ["one", "two", "three"], 2)
    room.t += 295
    assert room.seat("one")["waiting"] == 1
    room.t += 5
    assert room.seat("one")["waiting"] == 0
    assert room.seat("one")["notes"] == ["dropped: kept too long"]
    assert room.f.answers == []


def test_events_and_state_hold_no_sound():
    room = barged()
    room.f.solo("one")
    room.f.play("one")
    rows = room.f.events()
    assert rows and room.f.events() == []
    assert all(set(r) == {"t", "who", "what"} for r in rows)
    json.dumps([rows, room.f.state()])  # bytes would not go through
