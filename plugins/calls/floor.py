"""Who is heard when several agents share one call (the design's sections 2, 3, 10).

Pure logic: no audio device, no network, no thread, no file. The caller feeds 20 ms frames in
(`from_seat`, `from_human`), pulls 20 ms frames out (`to_human`, `to_seat`) and writes the log
rows of `events()`. The clock is injected.

One timeline: at any moment at most one agent's sound goes to the human. Agents never wait to
talk; what waits is the playback, held in memory only. A seat's feed is that same timeline,
filtered by its grid row, plus the human's voice when the seat hears the human.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import array
import collections
import importlib.util
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from plugins.calls import ears
else:  # by path, as dash.py loads this file: there is no package to import from
    _spec = importlib.util.spec_from_file_location(
        "cct_calls_ears", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ears.py")
    )
    ears = importlib.util.module_from_spec(_spec)  # the level that counts as sound is ears'
    _spec.loader.exec_module(ears)

HUMAN = "human"  # the human's name in the grid; no seat may take it
FRAME: int = ears.BLOCK  # bytes: 20 ms of 48 kHz mono s16
FRAME_S = 0.02
SILENCE = bytes(FRAME)
SEATS = 5  # at most this many in a room
FADE = 2400  # samples: 50 ms
HUMAN_END_S = ears.PAUSE * FRAME_S  # quiet that ends the human's utterance
NEW_ANSWER_S = HUMAN_END_S  # quiet that lets a sound count as the start of a new answer
BUFFERED = 5  # frames a seat's feed may lag behind before the oldest goes
NOTES = 4  # the latest notes kept on a seat
ROWS = 1000  # log rows kept until the caller takes them

# Agent-to-agent audio ("discuss"). It stays off until a separate security review.
# No code path changes it.
DISCUSS_ENABLED = False


class _Answer:
    """One stretch of one seat's speech, from its first loud frame to its end."""

    def __init__(self, seat: _Seat, start: float, part: int) -> None:
        self.seat, self.start, self.part = seat, start, part
        self.frames: collections.deque[tuple[bytes, bool]] = collections.deque()  # (frame, loud)
        self.length = 0  # frames ever recorded, played ones included
        self.last_loud = start
        self.recording = True
        self.state = "queued"  # queued | waiting | playing
        self.front = False  # asked for by a tap: plays before the others
        self.since = start  # when it became waiting


class _Seat:
    def __init__(self, name: str, record: bool, order: int, pre_roll: int) -> None:
        self.name, self.record, self.order = name, record, order
        self.gone = False
        self.hears_human = True
        self.own: bool | None = None  # what hears_human was before a solo, to put back
        self.heard_by_human = True
        self.hears: set[str] = set()  # the other seats it hears
        self.before: collections.deque[bytes] = collections.deque(maxlen=pre_roll)
        self.current: _Answer | None = None  # being recorded
        self.skip: float | None = None  # a cut answer goes on: its last loud frame
        self.parts = 0  # answers since the human last spoke
        self.notes: collections.deque[str] = collections.deque(maxlen=NOTES)
        self.voice: collections.deque[bytes] = collections.deque(maxlen=BUFFERED)  # the human's
        self.agent: collections.deque[bytes] = collections.deque(maxlen=BUFFERED)  # the timeline's


def _samples(frame: bytes) -> array.array[int]:
    return array.array("h", frame)


def _mix(a: bytes, b: bytes) -> bytes:
    pairs = zip(_samples(a), _samples(b))
    return array.array("h", (max(-32768, min(32767, x + y)) for x, y in pairs)).tobytes()


def _fade(frames: list[bytes]) -> list[bytes]:
    """The frames with their loudness going down to nothing over FADE samples."""
    out, done = [], 0
    for frame in frames:
        part = _samples(frame)
        for i, x in enumerate(part):
            part[i] = int(x * max(0, FADE - done - i) / FADE)
        done += len(part)
        out.append(part.tobytes())
    return out


class Floor:
    """The one floor of a room: see the module's words."""

    def __init__(
        self,
        clock: Callable[[], float],
        gap_s: float = 2.5,
        end_quiet_s: float = 1.5,
        barge_ms: int = 300,
        max_answer_s: float = 90,
        keep_s: float = 300,
        max_waiting_per_seat: int = 4,
        max_room_bytes: int = 200 * 2**20,
        pre_roll_ms: int = 200,
    ) -> None:
        """An empty, silent room."""
        self.clock = clock
        self.gap_s, self.end_quiet_s, self.keep_s = gap_s, end_quiet_s, keep_s
        self.barge_frames = max(1, round(barge_ms / 1000 / FRAME_S))
        self.max_frames = max(1, round(max_answer_s / FRAME_S))
        self.max_waiting, self.max_bytes = max_waiting_per_seat, max_room_bytes
        self.pre_roll = round(pre_roll_ms / 1000 / FRAME_S)
        self.seats: dict[str, _Seat] = {}  # in join order; a dropped one stays as "gone"
        self.answers: list[_Answer] = []  # every answer still held, in the order they began
        self.playing: _Answer | None = None
        self.floor = "idle"  # idle | playing | gap | human
        self.gap_until = 0.0
        self.heard_at = 0.0  # when the human last got sound from an answer
        self.fading: collections.deque[bytes] = collections.deque()
        self.last = SILENCE  # the timeline's latest frame of an answer
        self.loud_run = 0  # the human's loud frames in a row
        self.human_last = 0.0
        self.solo_seat: str | None = None
        self.joined = 0
        self.rows: collections.deque[dict[str, Any]] = collections.deque(maxlen=ROWS)

    # ---- the room and its grid

    def _log(self, who: str, what: str) -> None:
        self.rows.append({"t": self.clock(), "who": who, "what": what})

    def _seat(self, name: object) -> _Seat | None:
        seat = self.seats.get(name) if isinstance(name, str) else None
        return None if seat is None or seat.gone else seat

    def _live(self) -> list[_Seat]:
        return [s for s in self.seats.values() if not s.gone]

    def seat_add(self, name: object, record: bool = False) -> bool:
        """A new seat: it hears the human, and the human hears it. False = refused."""
        if (
            not isinstance(name, str)
            or not name
            or name == HUMAN
            or self._seat(name)
            or len(self._live()) >= SEATS
        ):
            self._log("?", "seat add refused")
            return False
        old = self.seats.pop(name, None)  # a seat that comes back joins at the end
        record = record or bool(old and old.record)  # and never loses its record mark
        self.joined += 1
        seat = _Seat(name, bool(record), self.joined, self.pre_roll)
        if self.solo_seat is not None:
            seat.hears_human, seat.own = False, True
        self.seats[name] = seat
        self._log(name, "seat added (record)" if record else "seat added")
        return True

    def seat_drop(self, name: object) -> bool:
        """The seat leaves, and what it had to say goes with it."""
        seat = self._seat(name)
        if seat is None:
            self._log("?", "seat drop refused")
            return False
        seat.gone = True
        seat.current = None
        seat.voice.clear()
        seat.agent.clear()
        self.answers = [a for a in self.answers if a.seat is not seat]
        if self.playing and self.playing.seat is seat:
            self.playing = None
            self._gap()
        for other in self.seats.values():
            other.hears.discard(seat.name)
        # the others stay as deaf as the solo left them: they never start to hear by themselves
        if self.solo_seat == seat.name:
            self.solo_seat = None
        self._log(seat.name, "seat dropped")
        return True

    def _may(self, listener: str, speaker: str) -> bool:
        """The locks: every way in and every way out asks here."""
        if listener == speaker:
            return False
        if HUMAN in (listener, speaker):
            return True
        return DISCUSS_ENABLED and not (self.seats[listener].record or self.seats[speaker].record)

    def hear(self, listener: object, speaker: object, on: object) -> bool:
        """One cell of the grid. False = refused (and logged)."""
        names = [n for n in (listener, speaker) if n == HUMAN or self._seat(n)]
        if len(names) != 2 or not isinstance(on, bool):
            self._log("?", "hear refused: unknown name or value")
            return False
        who, whom = str(listener), str(speaker)  # both known names by now
        if not self._may(who, whom):
            self._log(who, f"hear {whom} refused: locked")
            return False
        if who == HUMAN:
            self._output(self.seats[whom], on)
        elif whom == HUMAN:
            self._choose(self.seats[who], on)
        else:
            (self.seats[who].hears.add if on else self.seats[who].hears.discard)(whom)
        self._log(who, f"hear {whom} {'on' if on else 'off'}")
        return True

    def _input(self, seat: _Seat, on: bool) -> None:
        seat.hears_human = on
        if not on:
            seat.voice.clear()

    def _choose(self, seat: _Seat, on: bool) -> None:
        """The human's own choice for one seat. During a solo it ends the solo."""
        self._input(seat, on)
        if self.solo_seat is not None:
            # the cells stay as they are now: nothing is left to put back
            self.solo_seat = None
            for other in self._live():
                other.own = None
            self._log(HUMAN, "solo ended by a grid change")
        elif seat.own is not None:  # the solo seat was dropped: this choice is the one to keep
            seat.own = on

    def _output(self, seat: _Seat, on: bool) -> None:
        seat.heard_by_human = on
        if on:
            return
        # muted: what it had queued or was saying waits for a tap
        if self.playing and self.playing.seat is seat:
            self._stop()
            self._gap()
        for answer in self.answers:
            if answer.seat is seat and answer.state == "queued":
                self._wait(answer)
        self._cap_waiting(seat)

    def solo(self, name: object) -> bool:
        """Only this seat hears the human; None = each seat as it was before the solo."""
        only = self._seat(name)
        if name is not None and only is None:
            self._log("?", "solo refused")
            return False
        self.solo_seat = only.name if only else None
        for seat in self._live():
            if only is not None:
                if seat.own is None:  # from one solo to another the first memory stays
                    seat.own = seat.hears_human
                self._input(seat, seat is only)
            elif seat.own is not None:
                self._input(seat, seat.own)
                seat.own = None
        self._log(HUMAN, f"solo {only.name}" if only else "solo off")
        return True

    def play(self, name: object) -> bool:
        """A tap: the seat's waiting answers go to the front, after a gap."""
        self._settle()
        seat = self._seat(name)
        found = [a for a in self.answers if a.seat is seat and a.state == "waiting"]
        if seat is None or not found:
            self._log(seat.name if seat else "?", "play refused")
            return False
        for answer in found:
            answer.state, answer.front = "queued", True
        if self.floor == "idle":
            self.floor, self.gap_until = "gap", self.clock() + self.gap_s
        self._log(seat.name, "play")
        return True

    # ---- the sound in

    def from_seat(self, name: object, frame: object) -> bool:
        """20 ms from a seat's leg. False = refused."""
        seat = self._seat(name)
        if seat is None or not isinstance(frame, bytes) or len(frame) != FRAME:
            return False
        self._settle()
        now, loud = self.clock(), ears.loud(frame)
        if seat.skip is not None:
            if now - seat.skip < self.end_quiet_s:
                if loud:
                    seat.skip = now
                return True
            seat.skip = None
        answer = seat.current
        if answer is None:
            if not loud:
                seat.before.append(frame)
                return True
            answer = self._begin(seat, now)
        answer.frames.append((frame, loud))
        answer.length += 1
        if loud:
            answer.last_loud = now
        self._cap_room(answer)
        if answer.recording and answer.length >= self.max_frames:
            seat.notes.append("cut: too long")
            self._log(seat.name, "answer cut: too long")
            self._cut(answer)
        return True

    def _begin(self, seat: _Seat, now: float) -> _Answer:
        seat.parts += 1
        answer = _Answer(seat, now, seat.parts)
        answer.frames.extend((f, False) for f in seat.before)
        answer.length = len(answer.frames)
        seat.before.clear()
        seat.current = answer
        self.answers.append(answer)
        if not seat.heard_by_human:
            self._wait(answer)
            self._cap_waiting(seat)
        return answer

    def from_human(self, frame: object) -> bool:
        """20 ms of the human's microphone. False = refused."""
        if not isinstance(frame, bytes) or len(frame) != FRAME:
            return False
        self._settle()
        for seat in self._live():
            if seat.hears_human:
                seat.voice.append(frame)
        if not ears.loud(frame):
            self.loud_run = 0
            return True
        self.loud_run += 1
        if self.floor != "human" and self.loud_run >= self.barge_frames:
            self._barge()
        if self.floor == "human":
            self.human_last = self.clock()
        return True

    def _barge(self) -> None:
        """The human speaks: playback stops, and nothing held plays by itself any more."""
        hit = self.playing is not None
        self._stop()
        self.floor = "human"
        for answer in self.answers:
            if answer.state == "queued":
                self._wait(answer)
                hit = True
        for seat in self._live():
            seat.parts = 0
            self._cap_waiting(seat)
        if hit:
            self._log(HUMAN, "barge-in")

    # ---- the timeline

    def _wait(self, answer: _Answer) -> None:
        answer.state, answer.front, answer.since = "waiting", False, self.clock()

    def _stop(self) -> None:
        """Fade out what plays; the rest of it waits."""
        answer = self.playing
        if answer is None:
            return
        count = -(-FADE // (FRAME // 2))
        head = [frame for frame, _ in list(answer.frames)[:count]]
        # what plays live has nothing ahead of it: the last frame is drawn out to fade
        head += [head[-1] if head else self.last] * (count - len(head))
        self.fading = collections.deque(_fade(head))
        self.playing = None
        self._wait(answer)
        if not answer.frames and not answer.recording:
            self.answers.remove(answer)

    def _gap(self) -> None:
        """Quiet for gap_s, counted from the last sound the human got."""
        self.floor, self.gap_until = "gap", self.heard_at + self.gap_s

    def _end(self, answer: _Answer) -> None:
        """No more frames come. Its trailing quiet is not played."""
        answer.recording = False
        answer.seat.current = None
        while answer.frames and not answer.frames[-1][1]:
            answer.frames.pop()
        if not answer.frames and answer is not self.playing:
            self.answers.remove(answer)

    def _cut(self, answer: _Answer) -> None:
        """End it while the seat still talks: the rest of that talk is not kept."""
        answer.seat.skip = self.clock()
        self._end(answer)

    def _drop(self, answer: _Answer, note: str) -> None:
        if answer.recording:
            answer.recording = False
            answer.seat.current, answer.seat.skip = None, self.clock()
        self.answers.remove(answer)
        answer.seat.notes.append(note)
        self._log(answer.seat.name, note)

    def _cap_waiting(self, seat: _Seat) -> None:
        held = [a for a in self.answers if a.seat is seat and a.state == "waiting"]
        for answer in held[: max(0, len(held) - self.max_waiting)]:
            self._drop(answer, "dropped: too many waiting")

    def _held(self) -> int:
        return sum(len(a.frames) for a in self.answers) * FRAME

    def _cap_room(self, newest: _Answer) -> None:
        """Over the room's memory: the oldest waiting goes, then the oldest queued."""
        while self._held() > self.max_bytes:
            old = [a for a in self.answers if a.state == "waiting"] or [
                a for a in self.answers if a.state == "queued" and not a.recording
            ]
            if not old:
                # only what is still being said or played is left: the newest is not kept whole
                while newest.frames and self._held() > self.max_bytes:
                    newest.frames.pop()
                newest.seat.notes.append("cut: memory full")
                self._log(newest.seat.name, "answer cut: memory full")
                self._cut(newest)
                return
            self._drop(old[0], "dropped: memory full")

    def _settle(self) -> None:
        """Do what time alone brings: ends of answers and utterances, and old answers going."""
        now = self.clock() + 1e-9
        for answer in list(self.answers):
            if answer.recording and now - answer.last_loud >= self.end_quiet_s:
                self._end(answer)
        if self.floor == "human" and now - self.human_last >= HUMAN_END_S:
            # a seat that went quiet while the human spoke says something new next
            for answer in list(self.answers):
                quiet = now - answer.last_loud >= NEW_ANSWER_S
                if answer.recording and answer.state == "waiting" and quiet:
                    self._end(answer)
            self.loud_run = 0
            if any(a.state == "queued" and a.front for a in self.answers):
                self.floor, self.gap_until = "gap", self.clock() + self.gap_s
            else:
                self.floor = "idle"
        for answer in list(self.answers):
            if answer.state == "waiting" and now - answer.since >= self.keep_s:
                self._drop(answer, "dropped: kept too long")

    def _queue(self) -> list[_Answer]:
        """The play order: tapped ones, then who started first; a tie goes to join order."""
        queued = [a for a in self.answers if a.state == "queued"]
        return sorted(queued, key=lambda a: (not a.front, a.start, a.seat.order))

    def _step(self) -> tuple[bytes, _Seat | None]:
        """The next 20 ms of the timeline, and whose they are."""
        if self.fading:
            return self.fading.popleft(), None
        if self.floor == "gap" and self.clock() + 1e-9 >= self.gap_until:
            self.floor = "idle"
        if self.floor == "idle" and (queued := self._queue()):
            self.playing = queued[0]
            self.playing.state = "playing"
            self.floor = "playing"
        answer = self.playing
        if answer is None:
            return SILENCE, None
        frame, loud = answer.frames.popleft() if answer.frames else (SILENCE, False)
        if loud:
            self.heard_at = self.clock()
        self.last = frame
        if not answer.frames and not answer.recording:
            self.playing = None
            self.answers.remove(answer)
            self._gap()
        return frame, answer.seat

    # ---- the sound out

    def to_human(self) -> bytes:
        """The next 20 ms for the human. Pulling it moves the timeline on."""
        self._settle()
        frame, speaker = self._step()
        if speaker:
            for seat in self._live():
                if speaker.name in seat.hears and self._may(seat.name, speaker.name):
                    seat.agent.append(frame)
        return frame

    def to_seat(self, name: object) -> bytes:
        """The next 20 ms for a seat; silence for an unknown one."""
        seat = self._seat(name)
        if seat is None:
            return SILENCE
        parts = [q.popleft() for q in (seat.voice, seat.agent) if q]
        if not parts:
            return SILENCE
        return _mix(*parts) if len(parts) == 2 else parts[0]

    # ---- what the caller shows and writes

    def state(self) -> dict[str, Any]:
        """Names, states and counts; never sound."""
        self._settle()
        queue = self._queue()
        seats = []
        for seat in self.seats.values():
            position = next((i for i, a in enumerate(queue, 1) if a.seat is seat), None)
            waiting = sum(a.seat is seat and a.state == "waiting" for a in self.answers)
            speaking = self.playing is not None and self.playing.seat is seat
            if seat.gone:
                what = "gone"
            elif speaking:
                what = "speaking"
            elif position:
                what = "queued"
            elif not seat.heard_by_human:
                what = "muted"
            else:
                what = "waiting" if waiting else "live"
            seats.append(
                {
                    "name": seat.name,
                    "state": what,
                    "position": position,
                    "waiting": waiting,
                    "part": self.playing.part if speaking and self.playing else None,
                    "record": seat.record,
                    "notes": list(seat.notes),
                }
            )
        live = self._live()
        grid = {HUMAN: {s.name: s.heard_by_human for s in live}}
        for seat in live:
            grid[seat.name] = {HUMAN: seat.hears_human} | {
                o.name: o.name in seat.hears for o in live if o is not seat
            }
        locked = [
            [a.name, b.name]
            for a in live
            for b in live
            if a is not b and not self._may(a.name, b.name)
        ]
        return {
            "seats": seats,
            "floor": self.floor,
            "playing": self.playing.seat.name if self.playing else None,
            "solo": self.solo_seat,
            "grid": grid,
            "locked": locked,
        }

    def events(self) -> list[dict[str, Any]]:
        """The log rows since the last call: who, when, what."""
        rows = list(self.rows)
        self.rows.clear()
        return rows
