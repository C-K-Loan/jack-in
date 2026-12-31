"""A fake `aiortc` for test_calls.py (the real one is not in the gate venv). FAKE_RTC_MODE picks the behaviour:
ok (the caller's track ends after 3 frames) | hold | badoffer (setRemoteDescription raises) | leak (an unbound-address candidate) | srflx (a non-host candidate) | fail (the connection fails after the answer)
| two (the library saw a second media section) | sctp (it saw a data channel) | assert (it raises what aiortc raises on odd input)."""
import asyncio
import os

import aioice.ice as ice
from aiortc.mediastreams import MediaStreamError  # noqa: F401


class RTCConfiguration:
    def __init__(self, iceServers=None):
        self.iceServers = iceServers


class RTCSessionDescription:
    def __init__(self, sdp, type):
        self.sdp, self.type = sdp, type


class MediaStreamTrack:
    kind = None

    def stop(self):
        pass


PULLED = None  # set once the outgoing track was pulled twice: only then may the caller's track end (so a test never races the helper)


class _Remote(MediaStreamTrack):
    """The caller's audio: three frames, then (mode ok) the track ends once the outgoing side was pulled, or (hold, fail) it stays open."""
    kind = "audio"

    def __init__(self):
        self.n = 0

    async def recv(self):
        import av
        self.n += 1
        if self.n > 3:
            if os.environ.get("FAKE_RTC_MODE") in ("hold", "fail"):
                await asyncio.Event().wait()
            await PULLED.wait()
            raise MediaStreamError
        f = av.AudioFrame(format="s16", layout="mono", samples=960)
        f.planes[0].update(bytes([self.n]) * 1920)
        return f


class RTCPeerConnection:
    def __init__(self, config):
        assert config.iceServers == []  # no STUN: the default would ask a public server
        self.handlers, self.tracks, self.connectionState, self.localDescription = {}, [], "new", None
        self.mode = os.environ.get("FAKE_RTC_MODE", "ok")

    def on(self, name):
        def deco(fn):
            self.handlers[name] = fn
            return fn
        return deco

    async def setRemoteDescription(self, desc):
        if self.mode == "badoffer":
            raise ValueError("bad sdp")
        if self.mode == "assert":
            raise AssertionError("odd sdp")
        self.remote = desc
        open(os.environ["FAKE_PA_DIR"] + "/remote.sdp", "w", newline="").write(desc.sdp)  # what reached the library
        global PULLED
        PULLED = asyncio.Event()
        self.handlers["track"](_Remote())
        self.handlers["track"](_Remote())  # a second audio track is ignored (one caller)

    def getTransceivers(self):
        return [_Remote()] * (2 if self.mode == "two" else 1)

    @property
    def sctp(self):
        return object() if self.mode == "sctp" else None

    def addTrack(self, track):
        self.tracks.append(track)

    async def createAnswer(self):
        return RTCSessionDescription("v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "answer")

    async def setLocalDescription(self, desc):
        cands = "".join(f"a=candidate:1 1 udp 2130706431 {ip} 5000 typ host\r\n" for ip in ice.get_host_addresses(use_ipv4=True, use_ipv6=False))
        if self.mode == "leak":
            cands += "a=candidate:2 1 udp 2130706431 192.0.2.9 5001 typ host\r\n"
        if self.mode == "srflx":
            cands += "a=candidate:3 1 udp 1694498815 127.0.0.1 5002 typ srflx\r\n"
        self.localDescription = RTCSessionDescription(desc.sdp + cands, "answer")
        if self.mode in ("ok", "hold", "fail"):
            asyncio.ensure_future(self._media())

    async def _media(self):
        """Pull what the outgoing track makes, as a real connection would, and log it for the test. FAKE_RTC_LOG is a FIFO: the write blocks
        until the test reads it, so the test learns without polling that parec ran and frames flowed."""
        out = []
        for _ in range(2):
            out.append((await self.tracks[0].recv()).pts)
        def tell():
            with open(os.environ["FAKE_RTC_LOG"], "w") as f:
                f.write(repr(out))

        await asyncio.get_running_loop().run_in_executor(None, tell)  # not in the loop: the test reads only after the helper has answered
        self.connectionState = "connected"  # a state change that is not an end: the child keeps the call
        await self.handlers["connectionstatechange"]()
        PULLED.set()
        if self.mode == "fail":
            self.connectionState = "failed"
            await self.handlers["connectionstatechange"]()

    async def close(self):
        self.connectionState = "closed"
