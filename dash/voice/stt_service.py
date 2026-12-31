#!/usr/bin/env python3
"""cct-stt: the LOCAL speech-to-text service, ONE speech API for every client (the cct dashboard's mic, a TV page, anything else on the tailnet).

A separate small process (NOT part of the cct engine, no cloud API): it listens on a Tailscale/loopback address, takes one recording per POST of ANY length up to CCT_STT_MAX_SECONDS (15 min),
decodes it with ffmpeg from memory (a Linux memfd: the audio never touches a disk; any browser or phone format: webm/opus, ogg, mp4/m4a/aac with the index at either end, wav) and transcribes it on the CPU with faster-whisper (CTranslate2, int8).
The model loads on the first clip and is dropped again after an idle spell, so an unused service costs ~nothing.

    POST /transcribe            body = the raw audio bytes, header X-Voice-Token = the shared secret
         -> {"ok": true, "text": "...", "audio_s": 93.1, "ms": 8210, "pieces": 8, "retries": 0, "ms_per_audio_s": 88, "model": "base.en"}
         a piece failed after some text was made: the same 200 with "partial": true, "done_s": <seconds of audio the text covers>, "error": "<why>" (the text so far is never thrown away)
         one recording made of SEVERAL files (a recorder that was restarted every few seconds): all files back to back in the body + header X-Voice-Parts: <byte length of each, comma separated>;
         they are joined into one recording first. A file that cannot be read is left out and reported: "partial": true, "bad_parts": [index, ...]
    POST /transcribe?preview=1  the same for ONE short live piece (at most CCT_STT_PREVIEW_MAX_S = 30 s) whose text is only shown, never sent: lowest priority, answered 429 {"busy", "skipped"} at once
         whenever a real transcription is running or waiting (the caller drops that piece, it does not retry)
    POST /speak                 body = {"text": "..."} (JSON), same token       ->  the spoken text as audio/wav (local piper)
    GET  /health                -> {"ok": true, "model": "base.en", "loaded": false, "inflight": 0, "queued": 0, ...}

LONG AUDIO IS HANDLED HERE, clients send the whole recording and do no chunking of their own ("everybody just uses the same API"):
 * a recording longer than CCT_STT_WHOLE_S (18 s) is cut into pieces of 7 to 14 s (CCT_STT_PIECE_MIN_S / CCT_STT_PIECE_S), each cut at the quietest 0.3 s of that range so words stay whole
   (14 s is the TV page's measured limit: 20 s pieces were unstable on a stress clip). Pieces are transcribed in order and joined with spaces.
 * loop guard: on hard audio whisper sometimes repeats a phrase over and over, runs on after the speech ended or drops most of a piece. Such an answer (a phrase 3+ times in a row over 9+ words, more than
   30 chars per second, or under 4 chars per second on a piece of 8 s or more) is asked for again (a loop 3 tries at most, too little text 2); the fullest sane answer wins, and if every try looped the repeats are kept once.
 * time: every piece has its own deadline (CCT_STT_CHUNK_TIMEOUT_S = 30 s, waiting included; a piece that timed out is tried again) and the whole request a budget of
   max(30 s, CCT_STT_TIMEOUT_PER_AUDIO_S = 1.5 x the audio length). Nothing done when the budget ends = 504 "busy"; some text done = 200 "partial".
 * sharing: ONE model in memory behind ONE worker thread. Every request queues ONE piece at a time, so two long recordings take turns piece by piece and a short clip (a TV command) waits for
   one or two pieces, never for somebody's whole recording. At most CCT_STT_INFLIGHT = 4 requests are inside at once; the 5th gets 429 "busy" + retry_s at once. Previews run only when nothing else waits.
 * limits: over CCT_STT_MAX_BYTES (64 MB) or over CCT_STT_MAX_SECONDS (900) = 413 with a plain message; audio ffmpeg cannot read = 415.
Load-aware fallback: if CCT_STT_FALLBACK_MODEL (default base.en; empty = off) is set and the last 3 pieces each took more than CCT_STT_SLOW_RTF (0.8) x their audio length, the service swaps to the fallback model
(the main one is unloaded first: still one model in memory) and tries the main one again after CCT_STT_RETRY_MAIN_S (300).
Config (environment, see cct-stt.service): CCT_STT_BIND (127.0.0.1), CCT_STT_PORT (8780), CCT_STT_MODEL (base.en), CCT_STT_THREADS (4), CCT_STT_TOKEN_FILE (~/.cct/voice-token, required: one line), CCT_STT_IDLE_S (600),
CCT_TTS_VOICE (~/.local/share/cct-voice/voices/en_US-lessac-medium.onnx), CCT_TTS_MAX_CHARS (1500), CCT_TTS_TIMEOUT_S (60).
Needs `ffmpeg` on PATH and, in the service's own venv, `faster-whisper` and `piper-tts` (nothing else; the cct engine gains no dependency).
"""
import array
import collections
import difflib
import heapq
import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
MAX_BYTES = int(os.environ.get("CCT_STT_MAX_BYTES", str(64 * 1024 * 1024)))   # 15 min as 16 kHz mono WAV is 29 MB
MAX_SECONDS = int(os.environ.get("CCT_STT_MAX_SECONDS", "900"))
IDLE_S = float(os.environ.get("CCT_STT_IDLE_S", "600"))
TTS_VOICE = os.environ.get("CCT_TTS_VOICE", f"{HOME}/.local/share/cct-voice/voices/en_US-lessac-medium.onnx")
TTS_MAX_CHARS = int(os.environ.get("CCT_TTS_MAX_CHARS", "1500"))
TTS_TIMEOUT_S = float(os.environ.get("CCT_TTS_TIMEOUT_S", "60"))
INFLIGHT = int(os.environ.get("CCT_STT_INFLIGHT", "4"))
CHUNK_TIMEOUT_S = float(os.environ.get("CCT_STT_CHUNK_TIMEOUT_S", "30"))
TIMEOUT_PER_AUDIO_S = float(os.environ.get("CCT_STT_TIMEOUT_PER_AUDIO_S", "1.5"))   # a long clip may take this many seconds per second of audio (never less than the flat deadline)
FALLBACK_MODEL = os.environ.get("CCT_STT_FALLBACK_MODEL", "base.en")
SLOW_RTF = float(os.environ.get("CCT_STT_SLOW_RTF", "0.8"))
RETRY_MAIN_S = float(os.environ.get("CCT_STT_RETRY_MAIN_S", "300"))
RATE = 16000
PIECE_S = float(os.environ.get("CCT_STT_PIECE_S", "14"))            # longest piece given to the model
PIECE_MIN_S = float(os.environ.get("CCT_STT_PIECE_MIN_S", "7"))     # earliest cut inside a piece
WHOLE_S = float(os.environ.get("CCT_STT_WHOLE_S", "18"))            # up to this length a clip (or the rest of one) is one piece
PIECE_TRIES = int(os.environ.get("CCT_STT_PIECE_TRIES", "3"))
PREVIEW_MAX_S = float(os.environ.get("CCT_STT_PREVIEW_MAX_S", "30"))
# Nudges the decoder toward this fleet's vocabulary (a prompt, not a constraint). Every piece gets it on its first try: without it base.en hears "Teamocks" for "tmux" and garbles a host name.
# Its price: where a piece was cut in the middle of a sentence the model sometimes puts a word of the list there instead of speech ("Cct, put that on the list" for "bread. Put that on
# the list", "...not more than tmux."), or drops the piece ("I'll be back." for 11 s of speech). Two guards, both measured 2026-12-06 (see README):
#   1. a piece after the first gets the list PLUS the last words of the text so far (piece_prompt), so the model continues the speaker's sentence and not the list;
#   2. a piece whose text still starts or ends with a word of the list is asked for once more WITHOUT any prompt. Where that second answer has nothing there, or a word that does not
#      sound like it ("bread"), the list word is replaced by what it has; where it has its own spelling of the word ("T-Mux", "poll request") the word was said and stays
#      (prompt_edges, settle). A retry of any kind never repeats the prompt.
PROMPT_TAIL_WORDS = 12
PROMPT = "cct, dash, fleet report, manager, pull request, tmux, Claude, Codex, Tailscale, make check."


def _seekable(audio):
    """The clip as something ffmpeg can SEEK in -> (path for ffmpeg, fd to pass on or None, cleanup). In MEMORY wherever the kernel allows it (Linux memfd: an anonymous memory file, never on any disk,
    gone when the fd closes): recordings are private speech and must not touch a disk. Only where there is no memfd (not Linux) it is a 0600 file in a fresh 0700 directory, removed right after the decode."""
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("cct-stt-clip")
        try:
            view = memoryview(audio)
            while view:
                view = view[os.write(fd, view):]
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            os.close(fd)
            raise
        return f"/proc/self/fd/{fd}", fd, lambda: os.close(fd)
    d = tempfile.mkdtemp(prefix="cct-stt-")   # 0700
    path = os.path.join(d, "clip")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(audio)

    def clean():
        for f, rm in ((path, os.unlink), (d, os.rmdir)):
            try:
                rm(f)
            except OSError:
                pass
    return path, None, clean


def decode_pcm(audio, max_seconds=None):
    """Any container/codec -> 16 kHz mono float32 little-endian PCM bytes, capped at max_seconds. Raises ValueError when ffmpeg cannot read it.
    ffmpeg gets a SEEKABLE input, not a pipe: an mp4/m4a whose index (moov) sits at the END (a phone's own recorder, any non-faststart file) cannot be read from a pipe at all.
    The clip stays in memory (see _seekable): nothing is written to disk."""
    max_seconds = MAX_SECONDS + 1 if max_seconds is None else max_seconds   # one second past the limit, so the caller can tell "too long" from "exactly the limit"
    try:
        path, fd, clean = _seekable(audio)
    except OSError as e:
        raise ValueError(f"could not decode the audio ({type(e).__name__})") from e
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn", "-t", str(max_seconds), "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90, pass_fds=(fd,) if fd is not None else ())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"could not decode the audio ({type(e).__name__})") from e
    finally:
        clean()
    if r.returncode != 0 or not r.stdout:
        raise ValueError("could not decode the audio (not a recording ffmpeg understands)")
    return r.stdout[:len(r.stdout) // 4 * 4]


def split_pieces(pcm, piece_s=None, min_s=None, whole_s=None):
    """f32le 16 kHz mono PCM -> a list of PCM pieces of at most piece_s seconds. Up to whole_s the clip (or the rest of it) stays ONE piece. Each cut sits in the middle of the quietest 0.3 s
    between min_s and piece_s after the previous cut, so a word is not cut in two when the speaker paused anywhere in that range. Plain Python on purpose (no numpy): ~20 ms per cut."""
    piece_s, min_s, whole_s = PIECE_S if piece_s is None else piece_s, PIECE_MIN_S if min_s is None else min_s, WHOLE_S if whole_s is None else whole_s
    frame, win = RATE // 50, 15                      # 20 ms frames, a 0.3 s window
    total, out, pos = len(pcm) // 4, [], 0
    while total - pos > whole_s * RATE:
        lo, hi = pos + int(min_s * RATE), pos + int(piece_s * RATE)
        a = array.array("f")
        a.frombytes(pcm[lo * 4:hi * 4])
        if sys.byteorder == "big":
            a.byteswap()
        energy = [sum(x * x for x in a[i:i + frame]) for i in range(0, len(a) - frame + 1, frame)]
        acc = sum(energy[:win])
        best, best_at = acc, 0
        for i in range(1, len(energy) - win + 1):
            acc += energy[i + win - 1] - energy[i - 1]
            if acc <= best:                          # on a tie the later pause: fewer pieces
                best, best_at = acc, i
        cut = lo + (best_at + win // 2) * frame
        out.append(pcm[pos * 4:cut * 4])
        pos = cut
    out.append(pcm[pos * 4:])
    return out


def split_files(body, lens):
    """One recording may arrive as SEVERAL complete audio files back to back in the body (a browser that restarts its recorder every few seconds makes one small file per stretch):
    header X-Voice-Parts = their byte lengths, comma separated, in recorded order. They are decoded one by one and joined into one recording before anything else happens. No header = one file."""
    if not lens.strip():
        return [body]
    try:
        ns = [int(x) for x in lens.split(",")]
    except ValueError:
        ns = []
    if not ns or len(ns) > 2000 or min(ns) <= 0 or sum(ns) != len(body):
        raise ValueError("X-Voice-Parts must list the byte length of every file in the body")
    out, o = [], 0
    for n in ns:
        out.append(body[o:o + n])
        o += n
    return out


def find_repeat(words):
    """(start, length, count) of the first phrase said three or more times in a row covering nine or more words, else None. That is the model stuck in a loop, not the speaker."""
    low = [w.lower().strip(".,!?;:") for w in words]
    for n in range(1, 13):
        for i in range(len(low) - 3 * n + 1):
            reps = 1
            while low[i + reps * n:i + (reps + 1) * n] == low[i:i + n]:
                reps += 1
            if reps >= 3 and reps * n >= 9:
                return i, n, reps
    return None


def judge(text, seconds):
    """"ok" | "loop" (a repeated phrase, or far more text than anyone can say in that time) | "thin" (very little text for a piece of 8 s or more: a real pause, or words dropped)."""
    if len(text) > 30 * seconds + 40 or find_repeat(text.split()):
        return "loop"
    return "thin" if seconds >= 8 and len(text) < 4 * seconds else "ok"


def piece_prompt(so_far):
    """The first-try prompt of a piece: the vocabulary, then (after the first piece) the last words of the text so far."""
    return " ".join([PROMPT] + so_far.split()[-PROMPT_TAIL_WORDS:])


def sentence_caps(text):
    """A capital after a full stop: with a prompt that ends in running text the model often goes on in lower case ("...at 11. lower the volume"). Abbreviations (e.g., a.m.) are left."""
    def fix(m):
        word = re.search(r"[A-Za-z0-9'.]*$", text[:m.start() - 1]).group().lower()   # the word the full stop closes
        plain = "." in word or word in ("vs", "etc", "eg", "ie", "approx") or (len(word) < 2 and not word.isdigit())
        return m.group(0) if plain else m.group(0).upper()
    return re.sub(r"(?<=[.!?]) [a-z]", fix, text)


def _words(text):
    return re.findall(r"[a-z0-9']+", text.lower())


def prompt_edges(text, head=True, tail=True, prompt=None):
    """(a, b): text[a:b] is the text without a leading (head) and a trailing (tail) run of the vocabulary prompt's own words, e.g. "Cct, put that on the list" -> (5, 25) and
    "not more than tmux." -> (0, 13). (0, len(text)) when neither edge is a prompt word. This only finds the suspects: settle() decides with a second answer."""
    terms = sorted({t.strip().lower() for t in (PROMPT if prompt is None else prompt).rstrip(".").split(",") if t.strip()}, key=len, reverse=True)
    low, a, b = text.lower(), 0, len(text)
    while head:
        rest = low[a:]
        hit = next((t for t in terms if rest.startswith(t) and not rest[len(t):len(t) + 1].isalnum()), None)
        if hit is None:
            break
        a += len(hit)
        a += len(low[a:]) - len(low[a:].lstrip(" ,.;:!?-"))
    end = len(low.rstrip(" ,.;:!?-"))
    while tail and end > a:
        rest = low[a:end]
        hit = next((t for t in terms if rest.endswith(t) and not rest[-len(t) - 1:-len(t)].isalnum()), None)
        if hit is None:
            break
        end = a + len(rest[:-len(hit)].rstrip(" ,.;:!?-"))
        b = end
    return a, b


EDGE_SAID = 0.45   # likeness (0..1, letters only) from which the plain answer's edge counts as the same word. Measured: said words 0.5 to 1.0 (a misheard host name: 0.55), leaks 0 to 0.2


def settle(text, a, b, plain):
    """`text` came back with the vocabulary prompt and has a prompt word at an edge (text[a:b] is the rest); `plain` is the same piece asked without any prompt. Each edge is settled
    by what `plain` has there, found by the two words of the rest next to the edge: the same word in its own spelling ("T-Mux" for tmux) -> it was said, the prompt's spelling stays;
    nothing, or another word ("bread." for "Cct,") -> the prompt was talking, the plain edge is used. An edge that cannot be found in `plain` stays as it came. The rest of the text
    keeps the prompt's better spelling either way."""
    body = _words(text[a:b])
    if not body:   # nothing but prompt words: the plain answer is the piece
        return plain
    spans = [(m.group(), m.start(), m.end()) for m in re.finditer(r"[a-z0-9']+", plain.lower())]
    said = [w for w, _, _ in spans]
    like = lambda x, y: difflib.SequenceMatcher(None, re.sub(r"[^a-z0-9]", "", x.lower()), re.sub(r"[^a-z0-9]", "", y.lower())).ratio()
    head, tail = text[:a], text[b:]
    if a > 0 and len(body) >= 2:
        k = next((k for k in range(min(6, len(said) - 1)) if said[k:k + 2] == body[:2]), None)
        if k is not None and like(head, plain[:spans[k][1]]) < EDGE_SAID:
            head = plain[:spans[k][1]]
    if b < len(text) and len(body) >= 2:
        k = next((k for k in range(len(said) - 2, max(len(said) - 8, -1), -1) if said[k:k + 2] == body[-2:]), None)
        if k is not None and like(tail, plain[spans[k + 1][2]:]) < EDGE_SAID:
            tail = plain[spans[k + 1][2]:]
    return (head + text[a:b] + tail).strip()


def unloop(text, seconds):
    """Last resort when every try looped: keep each repeated phrase once and cut the text to what fits in the time."""
    words = text.split()
    while True:
        hit = find_repeat(words)
        if not hit:
            break
        i, n, reps = hit
        del words[i + n:i + reps * n]
    return " ".join(words)[:int(30 * seconds + 40)]


class Worker:
    """ONE thread in front of the one model, with two lanes: real transcriptions (FIFO among themselves) always run before previews. A job that was cancelled while it still waited never runs."""

    class Job:
        def __init__(self, fn):
            self.fn, self.done, self.cancelled, self.res, self.err = fn, threading.Event(), False, None, None

        def result(self, timeout):
            if not self.done.wait(timeout):
                raise TimeoutError
            if self.err is not None:
                raise self.err
            return self.res

        def cancel(self):   # still waiting -> it never runs; already running -> it finishes in the background and its result is dropped
            self.cancelled = True

    def __init__(self):
        self.heap, self.seq, self.cv = [], 0, threading.Condition()
        self.running = None          # lane of the job that runs now (0 real, 1 preview), None when idle
        threading.Thread(target=self._loop, daemon=True, name="stt").start()

    def submit(self, fn, lane=0):
        job = self.Job(fn)
        with self.cv:
            self.seq += 1
            heapq.heappush(self.heap, (lane, self.seq, job))
            self.cv.notify()
        return job

    def waiting(self, lane=None):
        with self.cv:
            return sum(1 for ln, _, j in self.heap if not j.cancelled and (lane is None or ln == lane))

    def free_for_preview(self):
        """A preview may enter only when no real transcription runs or waits and no other preview waits (one may be running: live pieces follow each other closely)."""
        with self.cv:
            return self.running != 0 and not any(not j.cancelled for _, _, j in self.heap)

    def _loop(self):
        while True:
            with self.cv:
                while not self.heap:
                    self.cv.wait()
                lane, _, job = heapq.heappop(self.heap)
                if job.cancelled:
                    continue
                self.running = lane
            try:
                job.res = job.fn()
            except BaseException as e:   # the caller gets it from result()
                job.err = e
            with self.cv:
                self.running = None
            job.done.set()


def clip_deadline(audio_s, base=None, per_audio_s=None):
    """Seconds one whole request may take. A SHORT clip keeps the flat base (30 s); a LONG one gets time in proportion to its length (1.5 x its audio: plain speech takes ~0.1 x, hard audio ~0.4 x,
    two long recordings at once double that). Each PIECE inside has the flat base as its own deadline."""
    base = CHUNK_TIMEOUT_S if base is None else base
    per = TIMEOUT_PER_AUDIO_S if per_audio_s is None else per_audio_s
    return max(base, per * audio_s)


def piper_wav(text, voice=None, timeout=None):
    """text -> a WAV (bytes) from the local piper voice. One short process per reply (~1 s to load, ~0.3x real time to speak); nothing stays resident.
    Raises ValueError when piper is missing or fails."""
    try:
        r = subprocess.run([sys.executable, "-m", "piper", "-m", voice or TTS_VOICE, "-f", "-"], input=text.encode(), capture_output=True, timeout=timeout or TTS_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"could not speak the text ({type(e).__name__})") from e
    if r.returncode != 0 or not r.stdout.startswith(b"RIFF"):
        raise ValueError("could not speak the text (piper failed)")
    return r.stdout


class Whisper:
    """faster-whisper behind ONE lock, loaded lazily, unloaded after IDLE_S without a clip. Exactly one model is ever in memory. With a fallback model configured it is load-aware: when the last
    3 pieces each took more than SLOW_RTF x their audio length the main model is dropped and the fallback answers instead; the main one is tried again after RETRY_MAIN_S."""

    def __init__(self, model="base.en", threads=4, fallback=None):
        self.main_name, self.threads = model, threads
        self.fallback_name = fallback if fallback and fallback != model else None
        self.model_name = model          # the one in use now
        self.lock = threading.Lock()
        self.model = None
        self.last = 0.0
        self.rtfs = collections.deque(maxlen=3)   # recent (seconds taken / seconds of audio) of the model in use
        self.fell_back_at = 0.0
        self.swaps = 0

    @property
    def loaded(self):
        return self.model is not None

    def _swap(self, name):
        self.model = None                # drop first: never two models resident
        self.model_name = name
        self.rtfs.clear()
        self.swaps += 1

    def transcribe(self, pcm, prompt=PROMPT):
        import numpy as np  # the service venv has them; the cct engine does not need to
        with self.lock:
            now = time.time()
            if self.model_name != self.main_name and now - self.fell_back_at > RETRY_MAIN_S:
                self._swap(self.main_name)   # time to see whether the main model keeps up again
            if self.model is None:
                from faster_whisper import WhisperModel
                self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8", cpu_threads=self.threads)
            audio_s = max(len(pcm) / 4 / 16000, 0.1)
            t0 = time.time()
            segs, _ = self.model.transcribe(np.frombuffer(pcm, dtype=np.float32), beam_size=1, language="en" if self.model_name.endswith(".en") else None,
                                            vad_filter=True, initial_prompt=prompt or None, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
            self.last = time.time()
            self.rtfs.append((self.last - t0) / audio_s)
            if self.fallback_name and self.model_name == self.main_name and len(self.rtfs) == self.rtfs.maxlen and min(self.rtfs) > SLOW_RTF:
                self.fell_back_at = self.last
                self._swap(self.fallback_name)
                print(f"too slow ({[round(x, 2) for x in self.rtfs]} x real time): falling back to {self.fallback_name}", flush=True)
            return text

    def maybe_unload(self, now=None):
        if not self.lock.acquire(blocking=False):
            return False   # a clip is running
        try:
            if self.model is not None and (now or time.time()) - self.last > IDLE_S:
                self.model = None
                return True
        finally:
            self.lock.release()
        return False


class Gate:
    """At most `limit` clips in the service at once (running + waiting). admit() never blocks: a full gate answers 429 at once, so a flood cannot pile up threads or memory."""

    def __init__(self, limit):
        self.limit, self.n, self.lock = max(1, limit), 0, threading.Lock()

    def admit(self):
        with self.lock:
            if self.n >= self.limit:
                return False
            self.n += 1
            return True

    def leave(self):
        with self.lock:
            self.n = max(0, self.n - 1)


def make_handler(engine, token, decode=decode_pcm, synth=piper_wav, gate=None, timeout_s=None, per_audio_s=None, worker=None):
    gate = gate or Gate(INFLIGHT)
    worker = worker or Worker()
    base_s = CHUNK_TIMEOUT_S if timeout_s is None else timeout_s

    def piece_text(pcm, end, tries, prompt=PROMPT):
        """One piece -> (text | None, error kind, tries used). Asked again when the answer looks like a loop or lost words, when the piece timed out, and when a prompt word sits at its
        start or end (said, or the prompt talking? see settle), while the request's budget lasts. Only the first try carries the prompt: the same input would give
        the same answer again, and a prompt that made the model loop or echo must not get a second go."""
        secs, sane, last, kind, used, held = len(pcm) / 4 / RATE, [], None, "timeout", 0, None
        while used < tries:
            left = end - time.time()
            if left <= 0:
                break
            used += 1
            hint = prompt if used == 1 else ""
            job = worker.submit(lambda hint=hint: engine.transcribe(pcm, hint))
            try:
                text = " ".join(str(job.result(min(left, base_s)) or "").split())
            except TimeoutError:
                job.cancel()
                kind = "timeout"
                continue
            except Exception as e:   # a model/runtime failure must answer, not hang the caller
                if held is not None:
                    break
                return None, f"transcription failed ({type(e).__name__})", used
            if held is not None:
                text, held = settle(*held, text), None
            elif hint:
                a, b = prompt_edges(text)
                if (a, b) != (0, len(text)):   # a prompt word at an edge: said, or the prompt talking? The answer without the prompt decides
                    held = (text, a, b)
                    continue
            verdict = judge(text, secs)
            if verdict == "ok":
                return text, "", used
            last = text
            if verdict == "thin":
                sane.append(text)
                if len(sane) >= 2:   # little text twice: it is a pause (or noise), not lost words; a third try only costs time
                    break
        if held is not None:   # the try without the prompt never answered: the first answer as it came (what the service did before)
            if judge(held[0], secs) == "loop":
                last = held[0]
            else:
                sane.append(held[0])
        if sane:
            return max(sane, key=len), "", used
        if last is not None:
            return unloop(last, secs), "", used
        return None, kind, used

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet: the journal gets one line per clip from reply()
            pass

        def reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self.reply(200, {"ok": True, "model": engine.model_name, "loaded": engine.loaded, "main": getattr(engine, "main_name", engine.model_name), "inflight": gate.n, "limit": gate.limit,
                                        "queued": worker.waiting(), "max_seconds": MAX_SECONDS, "piece_s": PIECE_S,
                                        "rtf": [round(x, 2) for x in getattr(engine, "rtfs", [])], "swaps": getattr(engine, "swaps", 0)})
            self.reply(404, {"ok": False, "error": "not found"})

        def speak(self, n):
            try:
                text = str(json.loads(self.rfile.read(n)).get("text") or "").strip()
            except (ValueError, AttributeError):
                return self.reply(400, {"ok": False, "error": "body must be JSON {\"text\": ...}"})
            if not text:
                return self.reply(400, {"ok": False, "error": "no text"})
            t0 = time.time()
            try:
                wav = synth(text[:TTS_MAX_CHARS])
            except ValueError as e:
                return self.reply(500, {"ok": False, "error": str(e)})
            print(f"speak {len(text)} chars -> {len(wav) // 1024} KB wav, {int((time.time() - t0) * 1000)} ms", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.end_headers()
            self.wfile.write(wav)

        def refuse(self, code, obj):
            self.close_connection = True   # the body was not read
            self.reply(code, obj)

        def do_POST(self):
            path, _, query = self.path.partition("?")
            if path not in ("/transcribe", "/speak"):
                return self.reply(404, {"ok": False, "error": "not found"})
            if not hmac.compare_digest(self.headers.get("X-Voice-Token", ""), token):
                return self.reply(403, {"ok": False, "error": "bad token"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            if n <= 0:
                return self.reply(400, {"ok": False, "error": "empty body"})
            if path == "/speak":
                return self.speak(n) if n <= 65536 else self.reply(413, {"ok": False, "error": "text too large"})
            if n > MAX_BYTES:
                return self.refuse(413, {"ok": False, "error": f"recording larger than {MAX_BYTES // 1048576 or 1} MB" if MAX_BYTES >= 1048576 else f"clip larger than {MAX_BYTES // 1024} KB"})
            if "preview=1" in query.split("&"):
                return self.preview(n)
            if not gate.admit():   # full: say so at once (the body is not even read), the caller retries a moment later
                return self.refuse(429, {"ok": False, "error": "the transcriber is busy", "busy": True, "retry_s": 3})
            try:
                audio, t0 = self.rfile.read(n), time.time()
                try:
                    files = split_files(audio, self.headers.get("X-Voice-Parts", ""))
                except ValueError as e:
                    return self.reply(400, {"ok": False, "error": str(e)})
                pcms, bad, why = [], [], ""
                for i, f in enumerate(files):
                    try:
                        pcms.append(decode(f))
                    except ValueError as e:
                        bad.append(i)
                        why = str(e)
                if not pcms:
                    return self.reply(415, {"ok": False, "error": why})
                pcm = b"".join(pcms)
                del pcms
                audio_s = len(pcm) / 4 / RATE
                if audio_s > MAX_SECONDS + 0.5:
                    return self.reply(413, {"ok": False, "error": f"the recording is longer than {MAX_SECONDS // 60} minutes; send it in shorter parts", "too_long": True, "max_seconds": MAX_SECONDS})
                pieces = split_pieces(pcm)
                end = t0 + clip_deadline(audio_s, timeout_s, per_audio_s)
                texts, done_s, retries, err = [], 0.0, 0, ""
                for p in pieces:
                    text, err, used = piece_text(p, end, PIECE_TRIES, piece_prompt(" ".join(texts)))
                    retries += max(0, used - 1)
                    if text is None:
                        break
                    texts.append(text)
                    done_s += len(p) / 4 / RATE
                text = " ".join(t for t in texts if t)
                if len(pieces) > 1:
                    text = sentence_caps(text)
                ms = int((time.time() - t0) * 1000)
                failed = len(texts) < len(pieces)
                print(f"clip {n // 1024} KB -> {audio_s:.1f}s audio, {len(pieces)} pieces, {retries} retries, {len(text)} chars, {ms} ms, {engine.model_name}" + (f", FAILED at {done_s:.0f}s ({err})" if failed else ""), flush=True)
                if failed and not text:   # nothing to give back: the old answers (504 busy for too slow, 500 for a broken model)
                    if err == "timeout":
                        return self.reply(504, {"ok": False, "error": f"the transcriber is too slow right now (no answer in {min(base_s, clip_deadline(audio_s, timeout_s, per_audio_s)):g} s)", "busy": True, "retry_s": 5})
                    return self.reply(500, {"ok": False, "error": err})
                res = {"ok": True, "text": text, "audio_s": round(audio_s, 1), "ms": ms, "pieces": len(pieces), "retries": retries, "ms_per_audio_s": round(ms / max(audio_s, 0.1)), "model": engine.model_name}
                if failed:   # never lose the whole note: the text so far, and how far it reaches
                    res.update(partial=True, done_s=round(done_s, 1), error="the transcriber was too slow for the rest" if err == "timeout" else err)
                elif bad:    # some of the files of a several-file recording could not be read: the rest is transcribed, and the caller is told which are missing
                    res.update(partial=True, bad_parts=bad, error=f"{len(bad)} of the {len(files)} files of this recording could not be read")
                self.reply(200, res)
            finally:
                gate.leave()

        def preview(self, n):
            """One short live piece, display only. Never waits behind real work and never makes real work wait in the queue: busy = skipped."""
            if not worker.free_for_preview():
                return self.refuse(429, {"ok": False, "error": "the transcriber is busy (preview skipped)", "busy": True, "skipped": True, "retry_s": 3})
            audio, t0 = self.rfile.read(n), time.time()
            try:
                pcm = decode(audio)
            except ValueError as e:
                return self.reply(415, {"ok": False, "error": str(e)})
            audio_s = len(pcm) / 4 / RATE
            if audio_s > PREVIEW_MAX_S:
                return self.reply(413, {"ok": False, "error": f"a preview piece is at most {PREVIEW_MAX_S:g} s"})
            job = worker.submit(lambda: engine.transcribe(pcm, PROMPT), lane=1)
            try:
                text = " ".join(str(job.result(base_s) or "").split())
            except TimeoutError:
                job.cancel()
                return self.reply(429, {"ok": False, "error": "the transcriber is busy (preview skipped)", "busy": True, "skipped": True, "retry_s": 3})
            except Exception as e:
                return self.reply(500, {"ok": False, "error": f"transcription failed ({type(e).__name__})"})
            if judge(text, audio_s) == "loop":
                text = unloop(text, audio_s)
            ms = int((time.time() - t0) * 1000)
            print(f"preview {n // 1024} KB -> {audio_s:.1f}s audio, {len(text)} chars, {ms} ms, {engine.model_name}", flush=True)
            self.reply(200, {"ok": True, "text": text, "audio_s": round(audio_s, 1), "ms": ms, "pieces": 1, "preview": True, "model": engine.model_name})
    return H


def read_token(path):
    with open(path) as fh:
        tok = fh.readline().strip()
    if len(tok) < 16:
        raise SystemExit(f"cct-stt: {path} must hold a token of at least 16 characters")
    return tok


TAILNET = ipaddress.ip_network("100.64.0.0/10")   # Tailscale's addresses (RFC 6598): not "private" to ipaddress


def bind_address(value):
    """The address to listen on, or SystemExit: the token travels over plain http, so only loopback, a private network or the tailnet, never every interface and never a public address."""
    try:
        addr = socket.gethostbyname(value)   # what the server itself would bind: "" and "0" are every interface
    except OSError as e:
        raise SystemExit(f"cct-stt: CCT_STT_BIND={value!r} is not an address: {e}") from e
    ip = ipaddress.ip_address(addr)
    if ip.is_unspecified or not (ip.is_private or ip in TAILNET):
        raise SystemExit(f"cct-stt: CCT_STT_BIND={value!r} is {addr}: refused. Use 127.0.0.1 or this box's Tailscale address")
    return addr


class QuietServer(ThreadingHTTPServer):
    """A client that hangs up mid-reply is routine (a closed tab, a dropped link): no traceback."""

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def main():
    bind = bind_address(os.environ.get("CCT_STT_BIND", "127.0.0.1"))   # first: a refused start loads nothing
    token = read_token(os.environ.get("CCT_STT_TOKEN_FILE", f"{HOME}/.cct/voice-token"))
    engine = Whisper(os.environ.get("CCT_STT_MODEL", "base.en"), int(os.environ.get("CCT_STT_THREADS", "4")), FALLBACK_MODEL or None)
    srv = QuietServer((bind, int(os.environ.get("CCT_STT_PORT", "8780"))), make_handler(engine, token))

    def reaper():
        while True:
            time.sleep(30)
            if engine.maybe_unload():
                print("model unloaded (idle)", flush=True)
    threading.Thread(target=reaper, daemon=True).start()
    print(f"cct-stt on {srv.server_address[0]}:{srv.server_address[1]}, model {engine.model_name} (loads on the first clip)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
