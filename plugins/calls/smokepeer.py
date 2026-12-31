"""The caller of a test call: a WebRTC peer that plays one clip and hears when the app speaks.

`cct calls smoke` (smoke.py) runs it with the calls venv's python: `python -I smokepeer.py`. It is
the only part that needs aiortc. JSON lines, one object each. Out: {"offer": sdp}; {"up": true} when
the connection stands; {"played": n, "over": blocks, "got": blocks} after the n-th time the clip
was played (`got`: the 20 ms pieces that came from the app until then, `over`: those with sound
while the clip played); {"sound": true} once after each playing, when the app speaks; last,
{"end": why}.
In: {"answer": sdp}, then {"play": true} for each playing; the end of the input is the hang-up.

It keeps and writes no sound. Its only network is 127.0.0.1, and it asks no STUN server.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import sys
import threading
import time
from fractions import Fraction
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
CLIP = os.path.join(HERE, "smoke.ogg")
ADDRESS = "127.0.0.1"
RATE = 48000
FRAME = 960  # samples: 20 ms
BLOCK = FRAME * 2  # bytes, s16
QUIET_S = 1.0  # the app must be silent for this long before the clip starts
QUIET_WAIT_S = 8.0  # and no longer is waited for that: it may talk all the time
SPOKE = 15  # pieces with sound that count as speech, as ears.SHORTEST


def _ears() -> Any:
    """ears.py, by its path: `python -I` has no package to import from."""
    spec: Any = importlib.util.spec_from_file_location("cct_smoke_ears", f"{HERE}/ears.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


loud = _ears().loud


def tell(obj: dict[str, Any]) -> None:
    """One line to smoke.py."""
    print(json.dumps(obj), flush=True)


def load() -> dict[str, Any]:
    """The aiortc pieces; ImportError when this python has none."""
    ice = importlib.import_module("aioice.ice")
    av = importlib.import_module("av")
    aiortc = importlib.import_module("aiortc")
    streams = importlib.import_module("aiortc.mediastreams")
    names = ("RTCPeerConnection", "RTCSessionDescription", "RTCConfiguration", "MediaStreamTrack")
    lib = {name: getattr(aiortc, name) for name in names}
    return {**lib, "ice": ice, "av": av, "MediaStreamError": streams.MediaStreamError}


def resampler(lib: dict[str, Any]) -> Any:
    """Turns decoded audio into 48 kHz mono s16."""
    return lib["av"].AudioResampler(format="s16", layout="mono", rate=RATE)


def pcm(parts: Any) -> bytes:
    """The samples of resampled frames."""
    return b"".join(bytes(p.planes[0])[: p.samples * 2] for p in parts)


def clip(lib: dict[str, Any]) -> bytes:
    """The sentence, in whole pieces."""
    turn = resampler(lib)
    with lib["av"].open(CLIP) as f:
        data = b"".join(pcm(turn.resample(frame)) for frame in f.decode(audio=0))
    return data + bytes(-len(data) % BLOCK)


class Voice:
    """What the caller says and hears: silence, and the clip each time it is asked for."""

    def __init__(self, data: bytes) -> None:
        """Nothing is played before play()."""
        self.data, self.at = data, 0
        self.asked: float | None = None  # when the clip was asked for, until it was played
        self.playing = False
        self.told = True  # that the app spoke; it counts only after a playing
        self.n = self.over = self.got = self.spoke = 0
        self.last_loud = time.monotonic()

    def play(self) -> None:
        """Play the clip as soon as the app is silent."""
        self.asked = time.monotonic()
        self.at, self.over, self.told = 0, 0, True

    def next(self) -> bytes:
        """The next 20 ms to send."""
        if self.asked is not None and not self.playing:
            now = time.monotonic()
            quiet = now - max(self.last_loud, self.asked) >= QUIET_S
            self.playing = quiet or now - self.asked >= QUIET_WAIT_S
        if not self.playing:
            return bytes(BLOCK)
        piece = self.data[self.at : self.at + BLOCK]
        self.at += BLOCK
        if self.at >= len(self.data):
            self.playing, self.asked, self.told, self.spoke = False, None, False, 0
            self.n += 1
            tell({"played": self.n, "over": self.over, "got": self.got})
        return piece

    def hear(self, block: bytes) -> None:
        """20 ms from the app."""
        self.got += 1
        if not loud(block):
            return
        self.last_loud = time.monotonic()
        self.over += self.playing
        self.spoke += 1
        if not self.told and self.spoke >= SPOKE:
            self.told = True
            tell({"sound": True})


def make_mic(lib: dict[str, Any], voice: Voice) -> Any:
    """The caller's microphone: 20 ms every 20 ms."""
    base: Any = lib["MediaStreamTrack"]

    class Mic(base):  # type: ignore[misc]
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self.pts, self.t0 = 0, time.monotonic()

        async def recv(self) -> Any:
            await asyncio.sleep(max(0.0, self.t0 + self.pts / RATE - time.monotonic()))
            frame = lib["av"].AudioFrame(format="s16", layout="mono", samples=FRAME)
            frame.planes[0].update(voice.next())
            frame.sample_rate, frame.pts, frame.time_base = RATE, self.pts, Fraction(1, RATE)
            self.pts += FRAME
            return frame

    return Mic()


async def listen(lib: dict[str, Any], track: Any, voice: Voice) -> None:
    """The app's voice, until its track ends."""
    turn, rest = resampler(lib), b""
    with contextlib.suppress(lib["MediaStreamError"]):
        while True:
            rest += pcm(turn.resample(await track.recv()))
            while len(rest) >= BLOCK:
                voice.hear(rest[:BLOCK])
                rest = rest[BLOCK:]


def read_input(loop: asyncio.AbstractEventLoop, lines: asyncio.Queue[Any]) -> None:
    """smoke.py's lines into the loop; None is their end. On a thread: a pipe cannot be awaited."""
    with contextlib.suppress(RuntimeError):  # the loop is closed
        for ln in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, json.loads(ln))
        loop.call_soon_threadsafe(lines.put_nowait, None)


async def call(lib: dict[str, Any]) -> None:
    """One call, until the hang-up or the connection's end."""
    lib["ice"].get_host_addresses = lambda *_a, **_k: [ADDRESS]  # aioice binds only what this says
    pc = lib["RTCPeerConnection"](lib["RTCConfiguration"](iceServers=[]))  # none: else a public one
    voice = Voice(clip(lib))
    lines: asyncio.Queue[Any] = asyncio.Queue()
    tasks: list[Any] = []

    async def changed() -> None:
        if pc.connectionState == "connected":
            tell({"up": True})
        elif pc.connectionState in ("failed", "closed"):
            lines.put_nowait(None)

    def heard(track: Any) -> None:
        tasks.append(asyncio.ensure_future(listen(lib, track, voice)))

    pc.on("connectionstatechange")(changed)
    pc.on("track")(heard)
    try:
        pc.addTrack(make_mic(lib, voice))
        await pc.setLocalDescription(await pc.createOffer())
        tell({"offer": pc.localDescription.sdp})
        args = (asyncio.get_running_loop(), lines)
        threading.Thread(target=read_input, args=args, daemon=True).start()
        while (got := await lines.get()) is not None:
            if "answer" in got:
                answer = lib["RTCSessionDescription"](sdp=got["answer"], type="answer")
                await pc.setRemoteDescription(answer)
            else:
                voice.play()
    finally:
        for t in tasks:
            t.cancel()
        await pc.close()


def main() -> int:
    """Run one call."""
    try:
        lib = load()
    except ImportError as e:
        tell({"end": f"aiortc is not installed for this python ({e.name})"})
        return 3
    why = "the connection ended"
    try:
        asyncio.run(call(lib))
    except Exception as e:  # noqa: BLE001 -- aiortc raises types of its own; smoke.py must be told
        why = f"{type(e).__name__}: {e}"[:300]
    tell({"end": why})
    return 0


if __name__ == "__main__":
    sys.exit(main())
