"""plugins/calls/smokepeer.py: the caller of a test call, with a stand-in for aiortc."""

import asyncio
import contextlib
import io
import json
import os
import sys
import types

import pytest

from plugins.calls import smokepeer as peer

LOUD, QUIET = b"\x00\x10" * peer.FRAME, bytes(peer.BLOCK)


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(t=100.0)
    monkeypatch.setattr(peer, "time", types.SimpleNamespace(monotonic=lambda: now.t))
    return now


@pytest.fixture
def told(monkeypatch):
    lines = []
    monkeypatch.setattr(peer, "tell", lines.append)
    return lines


def _frame(data):
    return types.SimpleNamespace(samples=len(data) // 2, planes=[data + b"padding"])


class Plane:
    def update(self, data):
        self.data = data


class AudioFrame:
    def __init__(self, format, layout, samples):  # noqa: A002
        self.samples, self.planes = samples, [Plane()]


class Gone(Exception):
    """The end of a track."""


class Track:
    """The app's voice: one and a half pieces, then the end."""

    kind = "audio"

    def __init__(self):
        self.left, self.over = [LOUD + LOUD[:960], LOUD[960:]], asyncio.Event()

    async def recv(self):
        if self.left:
            return _frame(self.left.pop(0))
        self.over.set()
        raise Gone


class Connection:
    """RTCPeerConnection, whose answer connects at once and brings the app's track."""

    state = "connected"

    def __init__(self, config):
        assert config == {"iceServers": []}  # none given: the default asks a public server
        self.on_, self.connectionState, self.tracks = {}, "new", []
        Connection.last = self

    def on(self, name):
        return lambda fn: self.on_.__setitem__(name, fn)

    def addTrack(self, track):  # noqa: N802
        self.tracks.append(track)

    async def createOffer(self):  # noqa: N802
        return types.SimpleNamespace(sdp="an offer")

    async def setLocalDescription(self, desc):  # noqa: N802
        self.localDescription = desc

    async def setRemoteDescription(self, desc):  # noqa: N802
        self.remote, track = desc, Track()
        self.on_["track"](track)
        for state in ("connecting", self.state):
            self.connectionState = state
            await self.on_["connectionstatechange"]()
        await asyncio.wait_for(track.over.wait(), 30)

    async def close(self):
        self.connectionState = "closed"


@pytest.fixture
def lib():
    clip = [_frame(LOUD), _frame(LOUD[:10])]
    opened = contextlib.nullcontext(types.SimpleNamespace(decode=lambda audio: clip))
    resampler = types.SimpleNamespace(resample=lambda frame: [frame])
    return {
        "RTCPeerConnection": Connection,
        "RTCConfiguration": lambda **kw: kw,
        "RTCSessionDescription": lambda sdp, type: (sdp, type),  # noqa: A006
        "MediaStreamTrack": object,
        "MediaStreamError": Gone,
        "ice": types.SimpleNamespace(get_host_addresses=lambda **_kw: ["192.0.2.9"]),
        "av": types.SimpleNamespace(
            open=lambda path: opened if path == peer.CLIP else None,
            AudioFrame=AudioFrame,
            AudioResampler=lambda format, layout, rate: resampler,  # noqa: A006
        ),
    }


def test_the_clip_is_there_and_is_played_in_whole_pieces(lib):
    assert os.path.getsize(peer.CLIP) < 50_000
    assert peer.clip(lib) == LOUD + LOUD[:10] + bytes(peer.BLOCK - 10)


def test_the_clip_waits_for_a_silent_app(clock, told):
    voice = peer.Voice(LOUD * 2)
    assert voice.next() == QUIET
    clock.t += 5
    voice.hear(LOUD)  # it talks before it was asked: no news
    voice.play()
    clock.t += 0.9
    assert voice.next() == QUIET
    voice.hear(LOUD)
    clock.t += 0.9
    assert voice.next() == QUIET
    clock.t += 0.2
    assert voice.next() == LOUD
    voice.hear(QUIET)
    voice.hear(LOUD)  # while the clip plays
    assert told == []
    assert voice.next() == LOUD
    assert told == [{"played": 1, "over": 1, "got": 4}]
    assert voice.next() == QUIET


def test_the_app_speaks_after_the_clip(clock, told):
    voice = peer.Voice(LOUD)
    voice.play()
    clock.t += 2
    voice.next()
    for _ in range(peer.SPOKE - 1):
        voice.hear(LOUD)
    assert len(told) == 1  # a click is no speech
    voice.hear(LOUD)
    voice.hear(LOUD)
    assert told[1:] == [{"sound": True}]
    voice.play()
    while len(told) < 3:  # an app that never stops talking is not waited for
        voice.hear(LOUD)
        clock.t += 0.5
        voice.next()
    assert told[2]["played"] == 2
    assert clock.t - voice.last_loud <= 0.5


def test_the_microphone_sends_a_piece_every_20_ms(clock, lib):
    voice = peer.Voice(LOUD)
    mic = peer.make_mic(lib, voice)
    clock.t += 1  # late: no waiting

    async def two():
        return [await mic.recv() for _ in range(2)]

    first, second = asyncio.run(two())
    assert (first.pts, second.pts, first.sample_rate) == (0, peer.FRAME, peer.RATE)
    assert first.planes[0].data == QUIET


def _call(lib, monkeypatch, text):
    r, w = os.pipe()
    os.write(w, text.encode())
    os.close(w)
    with os.fdopen(r) as f:
        monkeypatch.setattr(sys, "stdin", f)
        asyncio.run(peer.call(lib))


def test_a_call(lib, told, monkeypatch):
    heard = []
    monkeypatch.setattr(peer.Voice, "hear", lambda _self, block: heard.append(block))
    monkeypatch.setattr(peer.Voice, "play", lambda _self: told.append("play"))
    _call(lib, monkeypatch, '{"answer": "an answer"}\n{"play": true}\n')
    assert told == [{"offer": "an offer"}, {"up": True}, "play"]
    assert lib["ice"].get_host_addresses(use_ipv4=True, use_ipv6=True) == ["127.0.0.1"]
    assert Connection.last.remote == ("an answer", "answer")
    assert Connection.last.connectionState == "closed"
    assert heard == [LOUD, LOUD]


def test_a_connection_that_fails_ends_the_call(lib, told, monkeypatch):
    monkeypatch.setattr(Connection, "state", "failed")
    r, w = os.pipe()  # the input stays open: only the connection can end it
    os.write(w, b'{"answer": "an answer"}\n')
    with os.fdopen(r) as f:
        monkeypatch.setattr(sys, "stdin", f)
        asyncio.run(asyncio.wait_for(peer.call(lib), 30))
        os.close(w)
    assert told == [{"offer": "an offer"}]


def test_input_after_the_end_is_nobodys(monkeypatch):
    loop = asyncio.new_event_loop()
    loop.close()
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"play": true}\n'))
    peer.read_input(loop, asyncio.Queue())


def test_main(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "aioice", None)
    assert peer.main() == 3
    assert "aiortc is not installed" in json.loads(capsys.readouterr().out)["end"]
    names = ("RTCPeerConnection", "RTCSessionDescription", "RTCConfiguration", "MediaStreamTrack")
    mods = {"aioice": {"__path__": []}, "aioice.ice": {}, "av": {}}
    mods["aiortc"] = {"__path__": [], **dict.fromkeys(names, 1)}
    mods["aiortc.mediastreams"] = {"MediaStreamError": Gone}
    for name, has in mods.items():
        mod = types.ModuleType(name)
        mod.__dict__.update(has)
        monkeypatch.setitem(sys.modules, name, mod)
    seen = []

    async def call(lib):
        seen.append(lib["MediaStreamError"])
        if len(seen) > 1:
            raise ValueError("odd")

    monkeypatch.setattr(peer, "call", call)
    assert [peer.main(), peer.main()] == [0, 0]
    ends = [json.loads(ln)["end"] for ln in capsys.readouterr().out.splitlines()]
    assert ends == ["the connection ended", "ValueError: odd"]
    assert seen == [Gone, Gone]
