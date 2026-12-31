#!/usr/bin/env python3
"""Real-audio check of a running cct-stt (voice/stt_service.py): makes spoken test clips with the local piper voice + ffmpeg, posts them and prints one line per case with the
milliseconds spent per second of audio. Run it on the box that has the service venv (host-b), against a TEST instance on loopback or the live one:

    ~/.local/share/cct-voice/venv/bin/python stt_bench.py http://127.0.0.1:8799 /path/to/token-file [workdir]

Cases: 5 s, 90 s and 5 min of plain speech (webm/opus, wav, m4a with the index at the end like an iPhone recording), a loop-prone noisy clip (one phrase said many times under pink noise,
with long noise-only gaps), two 5 min recordings at once with a short TV-style clip and a preview piece sent in the middle, recordings that start mid-sentence (the vocabulary prompt must not leak into the text), fleet words late in a recording, a corrupt file, garbage, a too-long recording. Exit 1 when a case fails."""
import collections
import concurrent.futures
import itertools
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

URL, TOKEN_FILE = sys.argv[1].rstrip("/"), sys.argv[2]
WORK = sys.argv[3] if len(sys.argv) > 3 else os.path.expanduser("~/.cache/cct-stt-bench")
VOICE = os.environ.get("CCT_TTS_VOICE", os.path.expanduser("~/.local/share/cct-voice/voices/en_US-lessac-medium.onnx"))
TOKEN = open(TOKEN_FILE).readline().strip()
os.makedirs(WORK, exist_ok=True)
FAILS = []

PARAS = [
    "This morning I looked at the dashboard and saw that three agents were still waiting for a review. Please go through them one by one and tell me which of them can be merged today.",
    "The second thing is the kitchen. We need oat milk, coffee beans, two lemons and a loaf of dark bread. Put that on the shopping list and remind me on Friday afternoon.",
    "For the trip to Lisbon I want a window seat on the way there and an aisle seat on the way back. The hotel should be close to the river, quiet, and not more than ten minutes from the station.",
    "When the build fails, do not start it again right away. Read the first error, find the file it points to, and fix the cause before you run the whole test suite another time.",
    "My sleep was short last night, about six hours, so keep the training light. Thirty minutes of easy cycling is enough, and no heavy lifting before Thursday.",
    "Send a short message to the team that the meeting moves from nine to half past ten. Nobody has to prepare slides, a few notes are fine.",
    "The television in the living room should switch to the news at eight in the evening and turn itself off at eleven. Lower the volume a little, the neighbours go to bed early.",
    "Last point for now. Write down every decision we made today in plain words, with the reason next to it, so that I can read it again next week without asking anybody.",
]
LOOP = "Turn the volume up. Turn the volume up. Next channel. Next channel. No, no, go back. Go back one channel. Turn the volume up a little. A little more. Okay. Okay, stop. Now mute it. Mute it please."


def sh(*cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, **kw)
    if r.returncode != 0:
        raise SystemExit(f"{cmd[0]} failed: {r.stderr.decode()[-300:]}")
    return r.stdout


def speech(name, text):
    """text -> WORK/name.wav (22 kHz piper voice), cached."""
    path = f"{WORK}/{name}.wav"
    if not os.path.exists(path):
        sh(sys.executable, "-m", "piper", "-m", VOICE, "-f", path, input=text.encode())
    return path


def seconds(path):
    return float(sh("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path).decode().strip() or 0)


def make(name, src, *args):
    path = f"{WORK}/{name}"
    if not os.path.exists(path):
        sh("ffmpeg", "-v", "error", "-y", *src, *args, path)
    return path


def post(body, query="", timeout=1800):
    req = urllib.request.Request(URL + "/transcribe" + query, data=body, method="POST", headers={"X-Voice-Token": TOKEN})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read()), time.time() - t0
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read()), time.time() - t0
        except ValueError:
            return e.code, {}, time.time() - t0


def words(s):
    return re.findall(r"[a-z0-9']+", s.lower())


def match(ref, got):
    """Share of the reference words that are in the transcript (counted, so a dropped or doubled stretch shows), 0 when the transcript is far longer than the reference (a runaway loop)."""
    a, b = collections.Counter(words(ref)), collections.Counter(words(got))
    n = sum(a.values())
    return 0.0 if sum(b.values()) > 1.25 * n + 5 else sum((a & b).values()) / max(n, 1)


def row(label, ok, code, b, wall, extra=""):
    if not ok:
        FAILS.append(label)
    a = b.get("audio_s") or 0
    print(f"{'ok  ' if ok else 'FAIL'} {label:<44} http {code}  audio {a:>6}s  pieces {b.get('pieces', '-'):>3}  retries {b.get('retries', '-'):>2}  wall {wall:6.1f}s  "
          f"{(str(round(wall * 1000 / a)) + ' ms/audio-s') if a else '':<16} {extra}", flush=True)


def plain(label, path, ref, want=0.9):
    c, b, w = post(open(path, "rb").read())
    m = match(ref, b.get("text", "")) if c == 200 else 0
    row(label, c == 200 and b.get("ok") and not b.get("partial") and m >= want, c, b, w, f"words matched {m:.2f}" + (f" err {b.get('error')}" if c != 200 else ""))
    return b


# ---- the clips
t5, t90, t300 = PARAS[5][:75], " ".join((PARAS * 2)[:11]), " ".join((PARAS * 5)[:35])
w5, w90, w300, wloop = speech("s5", t5), speech("s90", t90), speech("s300", t300), speech("loop", LOOP)
print(f"clips in {WORK}: 5 s = {seconds(w5):.0f}s, 90 s = {seconds(w90):.0f}s, 5 min = {seconds(w300):.0f}s, loop = {seconds(wloop):.0f}s", flush=True)
opus = ("-c:a", "libopus", "-b:a", "32k")
c5 = make("s5.webm", ("-i", w5), *opus)
c90 = make("s90.webm", ("-i", w90), *opus)
c90m = make("s90.m4a", ("-i", w90), "-c:a", "aac", "-b:a", "64k", "-movflags", "-faststart")   # index at the END (ffmpeg's default), like a phone's own recorder
c90w = make("s90-16k.wav", ("-i", w90), "-ac", "1", "-ar", "16000")
c300 = make("s300.webm", ("-i", w300), *opus)
c300m = make("s300.m4a", ("-i", w300), "-c:a", "aac", "-b:a", "64k", "-movflags", "-faststart")
# loop-prone: the repeated phrases under pink noise, a 9 s noise-only gap in the middle and at the end
noisy = make("loop-noisy.webm", ("-i", wloop, "-f", "lavfi", "-t", "120", "-i", "anoisesrc=color=pink:amplitude=0.08"),
             "-filter_complex", "[0:a]apad=pad_dur=11,asplit=2[a][b];[a][b]concat=n=2:v=0:a=1,aresample=48000[s];[s][1:a]amix=inputs=2:duration=first:normalize=0[o]", "-map", "[o]", *opus)
toolong = make("toolong.webm", ("-f", "lavfi", "-t", "930", "-i", "anoisesrc=color=pink:amplitude=0.01"), *opus)

# ---- single requests
plain("5 s webm/opus", c5, t5, 0.8)
b90 = plain("90 s webm/opus", c90, t90)
plain("90 s m4a (index at the end)", c90m, t90)
plain("90 s wav 16 kHz", c90w, t90)
b300 = plain("5 min webm/opus", c300, t300)
plain("5 min m4a (index at the end)", c300m, t300)

c, b, w = post(open(noisy, "rb").read())
text = b.get("text", "")
ws = words(text)
run = max((sum(1 for _ in g) for _, g in itertools.groupby(ws)), default=0)
row("loop-prone noisy clip", c == 200 and len(ws) <= 2 * len(words(LOOP)) * 2 and run <= 4, c, b, w, f"{len(ws)} words (said: {2 * len(words(LOOP))}), longest same-word run {run}: {text[:200]!r}")

# ---- the vocabulary prompt must not leak: recordings that START in the middle of a sentence (cut at odd offsets), so the pieces after the first begin mid-sentence too
VOCAB = ("cct", "tmux", "codex", "tailscale", "fleet report", "pull request", "make check")   # prompt words nobody says in these clips
leaks, n_mid = [], 0
for off in ("1.3", "2.9", "4.1", "5.7", "7.2", "9.6"):
    c, b, w = post(open(make(f"mid{off}.webm", ("-ss", off, "-i", w90), *opus), "rb").read())
    text = b.get("text", "")
    n_mid += b.get("pieces") or 0
    leaks += [f"@{off}s {v!r}: ...{text[max(0, text.lower().find(v) - 30):text.lower().find(v) + 40]}..." for v in VOCAB if v in text.lower()]
    last = (c, b, w)
c, b, w = last
row(f"mid-sentence starts: no prompt word in {n_mid} pieces", c == 200 and not leaks, c, b, w, "; ".join(leaks) or "none leaked")
for label, text in (("90 s", b90.get("text", "")), ("5 min", b300.get("text", ""))):
    hit = [v for v in VOCAB if v in text.lower()]
    row(f"no prompt word in the {label} transcript", not hit, 200, {}, 0, str(hit or "clean"))

# ---- ... and the vocabulary must still work late in a recording (the fleet words sit in the second piece)
FLEET = ("First of all I looked at the kitchen list this morning and we still need oat milk, coffee beans and two lemons, so please put that on the shopping list for Friday afternoon. "
         "After that, open tmux on the server and look at the pull request from Codex. Then run make check and send me the fleet report over Tailscale. When that is done, tell the manager that the dash is ready.")
c, b, w = post(open(speech("fleet", FLEET), "rb").read())
got = [v for v in ("tmux", "pull request", "codex", "make check", "fleet report", "tailscale") if v in b.get("text", "").lower()]
row("fleet words in the 2nd piece are heard", c == 200 and (b.get("pieces") or 0) >= 2 and len(got) >= 5, c, b, w, f"{len(got)}/6 heard: {b.get('text', '')[150:330]!r}")

# ---- one recording that arrives as several files (a browser that restarts its recorder every few seconds)
segs = []
for i in range(0, 80, 8):
    segs.append(open(make(f"seg{i:03d}.webm", ("-ss", str(i), "-t", "8", "-i", w90), *opus), "rb").read())
req = urllib.request.Request(URL + "/transcribe", data=b"".join(segs), method="POST", headers={"X-Voice-Token": TOKEN, "X-Voice-Parts": ",".join(str(len(x)) for x in segs)})
t0 = time.time()
with urllib.request.urlopen(req, timeout=600) as r:
    b = json.loads(r.read())
ref80 = " ".join(t90.split()[:int(len(t90.split()) * 80 / seconds(w90))])
m = match(ref80, b.get("text", ""))
row("80 s sent as ten 8 s files (cut mid-word)", b.get("ok") and not b.get("partial") and m >= 0.9, 200, b, time.time() - t0, f"words matched {m:.2f}")

# ---- two 5 min recordings at once + a short TV-style clip and a preview in the middle
with concurrent.futures.ThreadPoolExecutor(4) as ex:
    big = [ex.submit(post, open(p, "rb").read()) for p in (c300, c300m)]
    time.sleep(6)
    pv = ex.submit(post, open(c5, "rb").read(), "?preview=1")
    tv = ex.submit(post, open(c5, "rb").read())
    c, b, w = tv.result()
    row("short clip while 2 long ones run", c == 200 and w < 30, c, b, w, f"text {b.get('text', '')[:50]!r}")
    c, b, w = pv.result()
    row("preview while real work runs: skipped", c == 429 and b.get("skipped") is True and w < 3, c, b, w, str(b.get("error")))
    for i, f in enumerate(big):
        c, b, w = f.result()
        m = match(t300, b.get("text", ""))
        row(f"2 at once: 5 min recording {i + 1}", c == 200 and not b.get("partial") and m >= 0.9, c, b, w, f"words matched {m:.2f}")
c, b, w = post(open(c5, "rb").read(), "?preview=1")
row("preview on an idle service", c == 200 and b.get("preview") is True and match(t5, b.get("text", "")) >= 0.8, c, b, w, f"text {b.get('text', '')[:50]!r}")

# ---- bad input
raw = open(c90, "rb").read()
c, b, w = post(raw[:len(raw) // 2])
row("corrupt: a webm cut off in the middle", c in (200, 415) and (c == 415 or b.get("text")), c, b, w, "what was readable is transcribed" if c == 200 else str(b.get("error")))
c, b, w = post(raw[len(raw) // 2:])
row("corrupt: the second half only (no header)", c == 415, c, b, w, str(b.get("error")))
c, b, w = post(os.urandom(200_000))
row("garbage bytes", c == 415, c, b, w, str(b.get("error")))
c, b, w = post(open(toolong, "rb").read())
row("15.5 min recording", c == 413 and b.get("too_long") is True, c, b, w, str(b.get("error")))
c, b, w = post(open(c5, "rb").read())
row("still answers after the bad input", c == 200, c, b, w)
print("FAILED: " + ", ".join(FAILS) if FAILS else "all cases passed")
sys.exit(1 if FAILS else 0)
