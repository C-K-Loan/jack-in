"""The words of a call, by our own speech-to-text (docs/CALLS-BRIDGE.md, "The spoken words").

Two halves. In the call's media child, `Ears` cuts each of the two sound streams at its pauses
into utterances and hands them out on a thread of its own: the sound never waits, and an
utterance that cannot be passed on is dropped. In the dash, `Transcriber` turns them into text,
one at a time, and drops the oldest when it falls behind. Nothing of the sound is kept.

"heard" is the caller's microphone, "said" is the app's voice. Both are OUR transcription of the
sound, not the app's text.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import array
import base64
import collections
import io
import queue
import sys
import threading
import time
import wave
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

RATE = 48000  # the streams: mono s16
OUT_RATE = 16000  # what the speech service is given
BLOCK = 1920  # bytes: 20 ms
LEVEL = 300  # the mean sample size above which a block counts as sound
PRE_ROLL = 10  # blocks kept from before the first sound, so no word loses its start
PAUSE = 35  # blocks of quiet that end an utterance (0.7 s)
LONGEST = 400  # blocks: an utterance is cut here (8 s), so a long sentence shows while it goes on
SHORTEST = 15  # blocks with sound: less is a click or a cough, not speech
IDLE_S = 0.8  # no sound at all for this long (a muted or silent sender) ends the utterance
WAITING = 4  # utterances that may wait; then the oldest goes
TEXT_MAX = 1000  # characters of one line: 8 s of speech is far less
FIRST_N = 1_000_000  # the chat's line numbers for speech: tool lines count from 1


def loud(block: bytes) -> bool:
    """Whether a block holds sound. Every 8th sample is enough to tell."""
    some = memoryview(block[: len(block) & ~1]).cast("h")[::8]
    return bool(some) and sum(map(abs, some)) / len(some) > LEVEL


class Cutter:
    """One stream, cut at its pauses. `out` gets each utterance as 16 kHz mono s16."""

    def __init__(self, out: Callable[[bytes], None]) -> None:
        """Start in silence."""
        self.out = out
        self.rest = b""
        self.before: collections.deque[bytes] = collections.deque(maxlen=PRE_ROLL)
        self.blocks: list[bytes] = []  # of the utterance; empty in silence
        self.sound = self.quiet = 0
        self.last = 0.0

    def hear(self, data: bytes) -> None:
        """Take the next samples of the stream, of any length."""
        self.last = time.monotonic()
        data = self.rest + data
        whole = len(data) - len(data) % BLOCK
        self.rest = data[whole:]
        for i in range(0, whole, BLOCK):
            self._block(data[i : i + BLOCK])

    def _block(self, block: bytes) -> None:
        sound = loud(block)
        if not self.blocks:
            if not sound:
                self.before.append(block)
                return
            self.blocks = list(self.before)
            self.before.clear()
        self.blocks.append(block)
        self.sound += sound
        self.quiet = 0 if sound else self.quiet + 1
        if self.quiet >= PAUSE or len(self.blocks) >= LONGEST:
            self.end()

    def idle(self) -> None:
        """End the utterance when its stream has stopped coming."""
        if self.blocks and time.monotonic() - self.last >= IDLE_S:
            self.end()

    def end(self) -> None:
        """Hand out the utterance, if it holds enough sound to be one."""
        blocks, sound = self.blocks, self.sound
        self.blocks, self.sound, self.quiet = [], 0, 0
        if sound >= SHORTEST:
            self.out(memoryview(b"".join(blocks)).cast("h")[::3].tobytes())


class Ears:
    """The child's side: both streams, and the thread that passes utterances on."""

    def __init__(self, send: Callable[[dict[str, Any]], None]) -> None:
        """`send` writes one line to the dash; it may block, the sound does not."""
        self.send = send
        self.waiting: queue.Queue[dict[str, Any]] = queue.Queue(WAITING)
        self.cutters = {role: Cutter(self._cut(role)) for role in ("heard", "said")}
        self.thread = threading.Thread(target=self._pass, daemon=True, name="call-ears")
        self.thread.start()

    def _cut(self, role: str) -> Callable[[bytes], None]:
        def put(pcm: bytes) -> None:
            line = {"utt": role, "pcm": base64.b64encode(pcm).decode()}
            try:
                self.waiting.put_nowait(line)
            except queue.Full:
                print("calls: an utterance was dropped", file=sys.stderr, flush=True)

        return put

    def _pass(self) -> None:
        while True:
            line = self.waiting.get()
            try:
                self.send(line)
            except (OSError, ValueError):  # the dash is gone
                return

    def hear(self, role: str, data: bytes) -> None:
        """Samples of one stream."""
        self.cutters[role].hear(data)

    def idle(self) -> None:
        """Called now and then: see Cutter.idle."""
        for cutter in self.cutters.values():
            cutter.idle()


def wav(pcm: bytes) -> str:
    """16 kHz mono s16 as a WAV file, base64, as the dash's speech client takes it."""
    if sys.byteorder == "big":  # pragma: no cover  # platform-exclusive (no big-endian call host)
        swapped = array.array("h", pcm)
        swapped.byteswap()
        pcm = swapped.tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(OUT_RATE)
        w.writeframes(pcm)
    return base64.b64encode(out.getvalue()).decode()


class Transcriber:
    """The dash's side: one call's utterances into lines, on one thread.

    `stt(wav_base64)` -> (http code, {"ok", "text" | "error"}), `keep(n=, role=, text=)`
    stores a line, `over()` says that nothing more may be done: the call ended or calls are off.
    """

    def __init__(
        self,
        stt: Callable[[str], tuple[int, dict[str, Any]]],
        keep: Callable[..., None],
        over: Callable[[], bool],
    ) -> None:
        """Nothing runs before the first utterance."""
        self.stt, self.keep, self.over = stt, keep, over
        self.lock = threading.Condition()
        self.waiting: collections.deque[tuple[str, str]] = collections.deque(maxlen=WAITING)
        self.thread: threading.Thread | None = None
        self.closed = False
        self.n = FIRST_N
        self.told = False  # that there is no transcript was said once

    def put(self, role: object, pcm64: object) -> None:
        """One utterance from the child. Never waits for the speech service."""
        if role not in ("heard", "said") or not isinstance(pcm64, str):
            return
        with self.lock:
            if self.closed:
                return
            self.waiting.append((str(role), pcm64))  # a full deque drops its oldest
            if not self.thread:
                self.thread = threading.Thread(target=self._work, daemon=True, name="call-stt")
                self.thread.start()
            self.lock.notify()

    def close(self) -> None:
        """Stop: what waits is dropped, what is being transcribed is not stored. Does not wait."""
        with self.lock:
            self.closed = True
            self.waiting.clear()
            self.lock.notify()

    def _work(self) -> None:
        while True:
            with self.lock:
                while not self.waiting and not self.closed:
                    self.lock.wait()
                if self.closed:
                    return
                role, pcm64 = self.waiting.popleft()
            try:
                self._one(role, pcm64)
            except Exception as e:  # noqa: BLE001 -- the next utterance is still wanted
                print(f"calls: an utterance got no text: {type(e).__name__}", file=sys.stderr)

    def _one(self, role: str, pcm64: str) -> None:
        if self.over():
            return
        code, res = self.stt(wav(base64.b64decode(pcm64, validate=True)))
        with self.lock:
            if self.closed or self.over():
                return
            text = " ".join(str(res.get("text") or "").split())[:TEXT_MAX]  # one line, one speaker
            if code == 200 and res.get("ok"):
                if text:
                    self.n += 1
                    self.keep(n=self.n, role=role, text=text)
            elif not res.get("busy") and not self.told:
                self.told = True
                self.n += 1
                why = "no transcript: " + str(res.get("error"))[:200]
                self.keep(n=self.n, role="call", text=why, bad=True)
