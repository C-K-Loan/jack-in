#!/usr/bin/env python3
"""ONE speech API (USER 12-05: "everybody just uses the same API, especially the chunking"): cct-stt takes a recording of any length and does the cutting, the loop guard, the retries and the sharing
itself, for the dash and for a TV page alike. Pure (a fake engine and a fake decoder: the 'clip' is its length in seconds; real audio is checked on the speech host with voice/stt_bench.py):
 1  cutting: up to 18 s is one piece; longer = pieces of 7 to 14 s, cut inside a pause, nothing lost or doubled
 2  the loop guard's judgement: a repeated phrase / far too much text = loop, very little text for a long piece = thin; the last resort keeps each repeat once
 3  5 s, 90 s and 5 min through the service: pieces in order, joined, with pieces / audio_s / ms / ms_per_audio_s
 4  a piece that loops is asked for again and the sane answer is used; one that always loops is cleaned; a thin one is asked for once more and the fuller answer wins
 5  a piece fails after some text: 200 + partial + the text so far + done_s (never the whole note lost); nothing done at all: 504 busy / 500 as before
 6  a piece that timed out is tried again inside the request's budget
 7  limits: longer than the maximum = 413 too_long with a plain message; a body over the byte limit = 413 without reading it; garbage = 415
 8  two long recordings at once take turns piece by piece and a short clip sent meanwhile is answered long before either is done; the 5th request at once gets 429
 9  the preview lane: an idle service answers; while real work runs or waits a preview is skipped at once (429 busy + skipped), never queued; real work queued behind a running preview runs before the next preview
 10 one recording sent as several files (X-Voice-Parts): joined in order into one recording; an unreadable file is left out and reported; a wrong header is a 400
 11 the dash client (voiceclient.transcribe): a list of files becomes one request, preview is passed on and a skip stays a skip, a partial answer is an error that carries the text, too long is said plainly"""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, http.server, itertools, json, os, struct, sys, threading, time, urllib.error, urllib.request
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "voice"))
import stt_service as S, voiceclient
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
TOKEN = "t" * 24
R = S.RATE
def serve(handler):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler); threading.Thread(target=s.serve_forever, daemon=True).start(); return s, f"http://127.0.0.1:{s.server_address[1]}"
def post(url, body, q="", headers=None, timeout=60):
    rq = urllib.request.Request(url + "/transcribe" + q, data=body, method="POST", headers={"X-Voice-Token": TOKEN, **(headers or {})})
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
def secs(pcm): return len(pcm) / 4 / R
def tone(seconds, level=0.3): return struct.pack("<f", level) * int(seconds * R)
def pcm_of(body):   # the fake decoder: b"<seconds>" or b"<tag>:<seconds>" -> that much audio whose first sample carries the tag (so the engine can tell recordings apart)
    t = body.decode(); tag, _, n = t.rpartition(":")
    if n == "bad": raise ValueError("could not decode the audio (not a recording ffmpeg understands)")
    return tone(float(n), 0.3 + int(tag or 0) / 100)
def tag_of(pcm): return round((struct.unpack("<f", pcm[:4])[0] - 0.3) * 100)
def W(n): return f"p{n} is a piece with enough words in it to be a normal sentence"
class Eng:
    model_name = "fake.en"; loaded = False; main_name = "fake.en"; swaps = 0; rtfs = ()
    def __init__(self, fn=None, delay=0.0): self.fn, self.delay, self.calls, self.prompts, self.lock = fn, delay, [], [], threading.Lock()
    def transcribe(self, pcm, prompt=""):
        with self.lock: n = len(self.calls); self.calls.append((tag_of(pcm), round(secs(pcm), 2), time.time())); self.prompts.append(prompt)
        time.sleep(self.delay)
        return self.fn(pcm, n) if self.fn else W(n)

# ---- 1 cutting
one = [len(S.split_pieces(tone(x))) for x in (0.5, 5, 14, 18)]
check("1 up to 18 s is ONE piece (a live piece, a TV piece and a short command are untouched)", one == [1, 1, 1, 1] and len(S.split_pieces(tone(18.5))) == 2, one)
p90 = tone(90); ps = S.split_pieces(p90)
check("1 90 s -> pieces of 7 to 14 s (the last one up to 18 s), nothing lost or doubled", b"".join(ps) == p90 and all(7 <= secs(p) <= 14.01 for p in ps[:-1]) and secs(ps[-1]) <= 18.01 and len(ps) >= 6, [secs(p) for p in ps])
talk = tone(10.2) + tone(0.4, 0.0) + tone(12) + tone(0.4, 0.0) + tone(9)   # pauses at 10.2-10.6 s and 22.6-23.0 s
ps = S.split_pieces(talk); cuts = [round(sum(secs(p) for p in ps[:i + 1]), 2) for i in range(len(ps) - 1)]
check("1 the cut lands inside the pause, not in a word", len(cuts) == 2 and 10.2 <= cuts[0] <= 10.6 and 22.6 <= cuts[1] <= 23.0, cuts)
ps = S.split_pieces(tone(15 * 60))
check("1 15 min: every piece at most 14 s (64+ pieces), cut in well under a few seconds", len(ps) >= 64 and max(secs(p) for p in ps) <= 18.01)

# ---- 2 the judgement
loop = "please " + "turn it up " * 6 + "now"
check("2 a phrase 3+ times in a row over 9+ words is a loop; said twice it is speech", S.judge(loop, 12) == "loop" and S.judge("turn it up turn it up and then mute it", 5) == "ok" and S.find_repeat(loop.split()) == (1, 3, 6))
check("2 far more text than fits the time is a loop; very little for 8 s+ is thin; a short quiet clip is ok", (S.judge("x" * 500, 10), S.judge("yes", 12), S.judge("yes", 3), S.judge("", 2)) == ("loop", "thin", "ok", "ok"))
check("2 the last resort keeps each repeated phrase once", S.unloop(loop, 12) == "please turn it up now", S.unloop(loop, 12))

# ---- 3 lengths through the service
eng = Eng(); s3, U = serve(S.make_handler(eng, TOKEN, pcm_of, gate=S.Gate(4)))
c, b = post(U, b"5")
check("3 5 s: one piece, the old answer plus the new fields", c == 200 and b["text"] == W(0) and b["pieces"] == 1 and b["audio_s"] == 5.0 and b["retries"] == 0 and "ms" in b and "ms_per_audio_s" in b and "partial" not in b, (c, b))
eng.calls.clear(); c, b = post(U, b"90"); n = b.get("pieces", 0)
check("3 90 s: several pieces transcribed IN ORDER and joined", c == 200 and n >= 6 and b["text"] == " ".join(W(i) for i in range(n)) and b["audio_s"] == 90.0 and abs(sum(x[1] for x in eng.calls) - 90) < 0.1 and max(x[1] for x in eng.calls) <= 18.01, (c, b))
eng.calls.clear(); c, b = post(U, b"300")
check("3 5 min: 21+ pieces, whole", c == 200 and b["pieces"] >= 21 and b["text"] == " ".join(W(i) for i in range(b["pieces"])) and b["audio_s"] == 300.0, (c, b))
h = json.loads(urllib.request.urlopen(U + "/health", timeout=5).read())
check("3 /health tells the limits a client needs", h.get("max_seconds") == S.MAX_SECONDS and h.get("piece_s") == S.PIECE_S and h.get("queued") == 0 and h.get("inflight") == 0, h)

# ---- 4 the loop guard at work (40 s = 3 pieces)
SANE = "this is what was really said in this piece of the recording okay"
def once_loop(pcm, n): return loop if n == 1 else SANE
eng.fn = once_loop; eng.calls.clear(); c, b = post(U, b"40")
check("4 a piece that looped is asked for again; the sane answer is used, the loop never reaches the text", c == 200 and b["retries"] == 1 and b["text"] == " ".join([SANE] * b["pieces"]) and len(eng.calls) == b["pieces"] + 1, (c, b))
eng.fn = lambda pcm, n: loop if 1 <= n <= 3 else SANE; eng.calls.clear(); c, b = post(U, b"40")
check("4 a piece that loops every time (3 tries): each repeated phrase is kept once", c == 200 and b["retries"] == 2 and b["text"].split(SANE)[1].strip() == "please turn it up now", (c, b))
eng.fn = lambda pcm, n: ("uh" if n == 1 else SANE + " and more" if n == 2 else SANE); eng.calls.clear(); c, b = post(U, b"40")
check("4 very little text for a long piece: asked once more, the fuller answer wins", c == 200 and b["retries"] == 1 and SANE + " and more" in b["text"] and " uh " not in f" {b['text']} ", (c, b))
# the vocabulary prompt: every piece gets it on its first try; a prompt word at the start or end of a piece ("Cct, put that on the list", "...not more than tmux.") is checked with a second
# answer without the prompt: replaced by what that answer has there unless it is the same word in its own spelling
eng.fn = None; eng.calls.clear(); eng.prompts.clear(); c, b = post(U, b"90")
TAILS = [" ".join(" ".join(W(k) for k in range(i)).split()[-S.PROMPT_TAIL_WORDS:]) for i in range(b.get("pieces", 0))]
check("4 every piece gets the vocabulary (without it 'tmux' is heard as 'Teamocks'); after the first piece the last 12 words of the text so far follow it, so the model continues the sentence, not the list",
      c == 200 and b["pieces"] >= 6 and eng.prompts == [(S.PROMPT + " " + x).strip() for x in TAILS] and eng.prompts[1].endswith("to be a normal sentence") and len(eng.prompts[3].split()) == len(S.PROMPT.split()) + 12, eng.prompts[:3])
check("4 sentence_caps: a capital after a full stop, abbreviations left alone", S.sentence_caps("off at 11. lower the volume. the dog, e.g. rex, came at 9 a.m. today! ok? yes. a. b") == "off at 11. Lower the volume. The dog, e.g. rex, came at 9 a.m. today! Ok? Yes. A. b", S.sentence_caps("off at 11. lower the volume. the dog, e.g. rex, came at 9 a.m. today! ok? yes. a. b"))
EDGES = [("Cct, put that on the list", (5, 25)), ("cct, dash, fleet report, put that", (25, 33)), ("Make check. and then", (12, 20)), ("Put cct, on the list", (0, 20)), ("Manager said no", (8, 15)),
         ("Cctv, is on", (0, 11)), ("", (0, 0)), ("Cct,", (4, 4)), ("not more than tmux.", (0, 13)), ("open the dash, Tailscale.", (0, 8)), ("Cct, and then tmux", (5, 13)), ("a redash.", (0, 9))]
check("4 prompt_edges: only a run of the prompt's own words at the very start or end counts", [S.prompt_edges(x) for x, _ in EDGES] == [y for _, y in EDGES], [S.prompt_edges(x) for x, _ in EDGES])
SETTLE = [("Cct, put that on the list", "Put that on the list.", "put that on the list"),                          # nothing there: cut
          ("Cct, put that on the list", "bread. Put that on the list", "bread. put that on the list"),              # another word there (the real leak of 12-06): the plain edge
          ("Cct, show me the dash.", "CCT show me the dash.", "Cct, show me the dash."),                            # said: stays, in the prompt's spelling
          ("tmux is open on Claude.", "T-Mux is open on C-Clough.", "tmux is open on Claude."),
          ("Pull request number 5 is merged.", "Poll Request Number 5 is merged.", "Pull request number 5 is merged."),
          ("Codex, look at the pull request.", "codecs, look at the poll request.", "Codex, look at the pull request."),
          ("not more than tmux.", "not more than-", "not more than-"),
          ("Now look at Claude.", "Now look at C-Clough.", "Now look at Claude."),
          ("Send it over tailscale.", "Send it over tail skill.", "Send it over tailscale."),
          ("Claude is slow today.", "See Chloe slow today.", "Claude is slow today."),                                  # the edge is not found in the plain answer: as it came
          ("Cct, open the pull request on tmux.", "open the poll request on", "open the pull request on"),          # both edges; the middle keeps the prompt's spelling
          ("Cct.", "", ""), ("Cct, go tmux", "go", "Cct, go tmux")]
got = [S.settle(x, *S.prompt_edges(x), y) for x, y, _ in SETTLE]
check("4 settle: nothing or another word at the edge in the plain answer -> the prompt was talking, the plain edge is used; the same word in its own spelling -> it was said and stays", got == [z for _, _, z in SETTLE], got)
HEAD, TAIL = "Cct, " + SANE, SANE + " tmux."
eng.fn = lambda pcm, n: HEAD if n == 1 else SANE; eng.calls.clear(); eng.prompts.clear(); c, b = post(U, b"40")
check("4 a piece starts with a prompt word nobody said: asked again WITHOUT the prompt, the word never reaches the text", c == 200 and b["retries"] == 1 and b["text"] == " ".join([SANE] * b["pieces"])
      and [bool(x) for x in eng.prompts] == [True, True, False, True] and eng.prompts[1] == S.PROMPT + " " + " ".join(SANE.split()[-12:]), (b, eng.prompts))
eng.fn = lambda pcm, n: TAIL if n == 0 else SANE; eng.calls.clear(); c, b = post(U, b"40")
check("4 ... the same for a prompt word at the END of a piece", c == 200 and b["retries"] == 1 and b["text"] == " ".join([SANE] * b["pieces"]), (c, b))
eng.fn = lambda pcm, n: HEAD if n == 1 else "bread. " + SANE if n == 2 else SANE; eng.calls.clear(); c, b = post(U, b"40")
check("4 ... and when the prompt word stands where another word was said, that word comes back", c == 200 and b["retries"] == 1 and b["text"] == " ".join([SANE, "bread. T" + SANE[1:], SANE]), (c, b))
eng.fn = lambda pcm, n: HEAD if n == 1 else "C C T, " + SANE if n == 2 else SANE; eng.calls.clear(); c, b = post(U, b"40")
check("4 ... but a word that WAS said (the plain answer has its own spelling of it there) stays, in the prompt's spelling", c == 200 and b["retries"] == 1 and b["text"] == " ".join([SANE, HEAD, SANE]), (c, b))
def head_then_boom(pcm, n):
    if n == 2: raise RuntimeError("x")
    return HEAD if n == 1 else SANE
eng.fn = head_then_boom; eng.calls.clear(); c, b = post(U, b"40")
check("4 ... and when the second try fails, the first answer is used as it came (the piece is not lost)", c == 200 and "partial" not in b and b["text"] == " ".join([SANE, HEAD, SANE]), (c, b))
eng.fn = lambda pcm, n: "Cct, show me the dash." if n == 0 else "CCT show me the dash."; eng.calls.clear(); eng.prompts.clear(); c, b = post(U, b"5")
check("4 a short TV command that really starts with 'cct': one more try, the same text as before", c == 200 and b["text"] == "Cct, show me the dash." and b["retries"] == 1 and eng.prompts == [S.PROMPT, ""], (b, eng.prompts))
eng.fn = lambda pcm, n: "Turn the volume up a little please."; eng.calls.clear(); c, b = post(U, b"5")
check("4 ... and a command without a prompt word at its edges costs no second try", c == 200 and b["retries"] == 0 and len(eng.calls) == 1, (b, len(eng.calls)))
eng.fn = lambda pcm, n: "Cct, we need oat milk and two lemons." if n == 0 else "kitchen. We need oat milk and two lemons."; eng.calls.clear(); c, b = post(U, b"5")
check("4 a clip that starts mid-sentence and came back with 'Cct,' for the cut word: the cut word is back", c == 200 and b["text"] == "kitchen. we need oat milk and two lemons.", (c, b))
eng.fn = lambda pcm, n: loop if n == 0 else SANE; eng.calls.clear(); eng.prompts.clear(); c, b = post(U, b"40")
check("4 a retry of any kind never repeats the prompt (the same input would loop the same way)", c == 200 and b["retries"] == 1 and [bool(x) for x in eng.prompts] == [True, False] + [True] * (b["pieces"] - 1), (b, eng.prompts))
eng.fn = lambda pcm, n: ""; eng.calls.clear(); c, b = post(U, b"40")
check("4 a silent recording costs at most one extra try per piece and answers with an empty text (the caller says 'no speech heard')", c == 200 and b["text"] == "" and len(eng.calls) <= 2 * b["pieces"], (c, b, len(eng.calls)))
s3.shutdown()

# ---- 5 partial: never lose the whole note
def third_dies(pcm, n):
    if n >= 2: raise RuntimeError("model fell over")
    return W(n)
e5 = Eng(third_dies); s5, U5 = serve(S.make_handler(e5, TOKEN, pcm_of, gate=S.Gate(4)))
c, b = post(U5, b"60")
check("5 the 3rd piece fails: 200 + partial + the text of the first two + how far it reaches", c == 200 and b.get("partial") is True and b["text"] == W(0) + " " + W(1) and 14 <= b["done_s"] <= 28.1 and b["audio_s"] == 60.0 and "RuntimeError" in b.get("error", ""), (c, b))
e5.fn = lambda pcm, n: (_ for _ in ()).throw(RuntimeError("down")); c, b = post(U5, b"60")
check("5 nothing could be transcribed at all: 500 with the reason, as before", c == 500 and b.get("ok") is False, (c, b))
s5.shutdown()
slow = Eng()
def slow_after_two(pcm, n):
    if n >= 2: time.sleep(1.0)
    return W(n)
slow.fn = slow_after_two; s5b, U5b = serve(S.make_handler(slow, TOKEN, pcm_of, gate=S.Gate(4), timeout_s=0.3, per_audio_s=0.012))   # 60 s of audio: a budget of 0.72 s, 0.3 s per piece
t0 = time.time(); c, b = post(U5b, b"60"); dt = time.time() - t0
check("5 the transcriber turns too slow in the middle: partial with the text so far, answered when the budget ends (no hang)", c == 200 and b.get("partial") is True and b["text"] == W(0) + " " + W(1) and "too slow" in b.get("error", "") and dt < 2.5, (c, b, dt))
time.sleep(1.2); slow.fn = lambda pcm, n: time.sleep(1.0) or "late"
t0 = time.time(); c, b = post(U5b, b"5"); dt = time.time() - t0
check("5 FORCED 504: a short clip that gets no answer in time is 504 + busy + retry_s at the deadline", c == 504 and b.get("busy") and b.get("retry_s") and dt < 0.9, (c, b, dt))
s5b.shutdown()

# ---- 6 a timed-out piece is tried again
def first_try_hangs(pcm, n):
    if n == 1: time.sleep(0.8)
    return W(n)
e6 = Eng(first_try_hangs); s6, U6 = serve(S.make_handler(e6, TOKEN, pcm_of, gate=S.Gate(4), timeout_s=0.3, per_audio_s=0.1))
c, b = post(U6, b"40")
check("6 one piece hung (0.8 s against a 0.3 s piece deadline): asked again until the worker is free, the recording comes back whole", c == 200 and "partial" not in b and 1 <= b["retries"] <= 2 and b["text"].count("is a piece") == b["pieces"], (c, b))
s6.shutdown()

# ---- 7 limits
e7 = Eng(); s7, U7 = serve(S.make_handler(e7, TOKEN, pcm_of, gate=S.Gate(4)))
c, b = post(U7, str(S.MAX_SECONDS + 30).encode())
check("7 longer than the maximum: 413 with a plain message, nothing transcribed", c == 413 and b.get("too_long") is True and "15 minutes" in b.get("error", "") and e7.calls == [], (c, b))
c, b = post(U7, str(S.MAX_SECONDS).encode())
check("7 exactly the maximum (15 min) is taken whole", c == 200 and b["audio_s"] == float(S.MAX_SECONDS) and "partial" not in b and "truncated" not in b, (c, str(b)[:200]))
keep = S.MAX_BYTES; S.MAX_BYTES = 10; c, b = post(U7, b"x" * 50); S.MAX_BYTES = keep
check("7 a body over the byte limit is refused (413)", c == 413 and b.get("ok") is False, (c, b))
c, b = post(U7, b"bad")
check("7 a corrupt file / garbage: 415 with the reason, and the service keeps answering", c == 415 and "could not decode" in b.get("error", "") and post(U7, b"3")[0] == 200, (c, b))
s7.shutdown()

# ---- 8 two long recordings at once + a short clip
e8 = Eng(delay=0.05); g8 = S.Gate(4); s8, U8 = serve(S.make_handler(e8, TOKEN, pcm_of, gate=g8))
res = {}
def go(k, body): res[k] = post(U8, body) + (time.time(),)
ts = [threading.Thread(target=go, args=(k, b)) for k, b in (("A", b"1:120"), ("B", b"2:120"))]
[t.start() for t in ts]; time.sleep(0.25); t0 = time.time(); go("tv", b"3:9"); tv_dt = time.time() - t0; [t.join() for t in ts]
tags = [x[0] for x in e8.calls]
longest_run = max(len(list(g)) for _, g in itertools.groupby(t for t in tags if t in (1, 2)))
check("8 both 2 min recordings come back whole", all(res[k][0] == 200 and "partial" not in res[k][1] and res[k][1]["pieces"] >= 8 for k in "AB"), {k: str(v)[:150] for k, v in res.items()})
check("8 the short clip sent in the middle is answered in a fraction of the time (it waits for a piece or two, not for a recording)", res["tv"][0] == 200 and tv_dt < 0.5 and res["tv"][2] < min(res["A"][2], res["B"][2]) - 0.2, (tv_dt, res["tv"]))
check("8 the two recordings take turns piece by piece (neither waits for the other to finish)", longest_run <= 2 and tags.count(1) >= 8 and tags.count(2) >= 8 and tags.count(3) == 1, tags)
hold = threading.Event(); e9 = Eng(lambda pcm, n: hold.wait(10) and "ok"); g9 = S.Gate(4); s9, U9 = serve(S.make_handler(e9, TOKEN, pcm_of, gate=g9))
out = []; ts = [threading.Thread(target=lambda: out.append(post(U9, b"5"))) for _ in range(4)]
[t.start() for t in ts]; time.sleep(0.3); t0 = time.time(); c, b = post(U9, b"5"); dt = time.time() - t0
check("8 the 5th request at once gets 429 busy + retry_s at once (bounded, nothing piles up)", c == 429 and b.get("busy") and b.get("retry_s") and dt < 0.5 and "skipped" not in b, (c, b, dt))

# ---- 9 the preview lane (4 real clips are in: one runs, three wait)
t0 = time.time(); c, b = post(U9, b"4", "?preview=1"); dt = time.time() - t0
check("9 preview while real work runs or waits: skipped at once (429 busy + skipped), not queued", c == 429 and b.get("skipped") is True and b.get("busy") and dt < 0.5 and len(e9.calls) == 1, (c, b, dt))
hold.set(); [t.join() for t in ts]
check("9 ... and the real clips all came back", [x[0] for x in out] == [200] * 4, out)
c, b = post(U9, b"4", "?preview=1")
check("9 preview on an idle service: answered, marked preview", c == 200 and b.get("preview") is True and b["text"] == "ok" and b["pieces"] == 1, (c, b))
c, b = post(U9, b"45", "?preview=1")
check("9 a preview is one short piece: a long one is refused", c == 413, (c, b))
hold.clear(); e9.calls.clear(); order = []
e9.fn = lambda pcm, n: (order.append(tag_of(pcm)), hold.wait(10))[1] and "ok"
pv = threading.Thread(target=lambda: out.append(post(U9, b"7:4", "?preview=1"))); pv.start(); time.sleep(0.2)     # a preview runs (nothing else was there)
c2, b2 = post(U9, b"8:4", "?preview=1")                                                                              # a second preview while one runs: may wait (live pieces follow each other closely)...
rl = threading.Thread(target=lambda: out.append(post(U9, b"9:4"))); rl.start(); time.sleep(0.2)                  # ...real work arrives behind the running preview
c3, b3 = post(U9, b"8:4", "?preview=1")
check("9 real work is waiting: the next preview is skipped", c3 == 429 and b3.get("skipped") is True, (c3, b3))
hold.set(); pv.join(); rl.join()
check("9 a preview that already runs is not cut off, real work runs right after it", order[:1] == [7] and 9 in order, order)
s8.shutdown(); s9.shutdown()

# ---- 10 one recording as several files
e10 = Eng(lambda pcm, n: f"{secs(pcm):g}s"); s10, U10 = serve(S.make_handler(e10, TOKEN, pcm_of, gate=S.Gate(4)))
files = [b"6", b"7", b"5.5"]
c, b = post(U10, b"".join(files), headers={"X-Voice-Parts": ",".join(str(len(f)) for f in files)})
check("10 three files (6 + 7 + 5.5 s) are ONE recording of 18.5 s, cut by the service, not at the file borders", c == 200 and b["audio_s"] == 18.5 and b["pieces"] == 2 and "partial" not in b and abs(sum(float(x[:-1]) for x in b["text"].split()) - 18.5) < 0.01, (c, b))
files = [b"6", b"bad", b"5"]
c, b = post(U10, b"".join(files), headers={"X-Voice-Parts": ",".join(str(len(f)) for f in files)})
check("10 one unreadable file: the rest is transcribed and the gap is reported (partial + bad_parts), never passed off as whole", c == 200 and b.get("partial") is True and b.get("bad_parts") == [1] and b["audio_s"] == 11.0 and b["text"], (c, b))
c, b = post(U10, b"".join(files), headers={"X-Voice-Parts": "1,2"})
check("10 lengths that do not add up to the body: 400", c == 400 and "X-Voice-Parts" in b.get("error", ""), (c, b))
c, b = post(U10, b"badbad", headers={"X-Voice-Parts": "3,3"})
check("10 no readable file at all: 415", c == 415, (c, b))

# ---- 11 the dash client
os.environ["CCT_STT_URL"], os.environ["CCT_STT_TOKEN"] = U10, TOKEN
b64 = lambda x: base64.b64encode(x).decode()
c, b = voiceclient.transcribe([b64(b"6"), b64(b"7"), b64(b"5.5")], "audio/webm")
check("11 dash: a list of files goes out as one request and comes back as one text", c == 200 and b["ok"] and b["audio_s"] == 18.5 and b["pieces"] == 2, (c, b))
c, b = voiceclient.transcribe(b64(b"6"), "audio/mp4", True)
check("11 dash: one file still works (the old `chunk` argument is ignored)", c == 200 and b["text"] == "6s", (c, b))
c, b = voiceclient.transcribe([b64(b"6"), b64(b"bad")], "audio/webm")
check("11 dash: a partial answer is an ERROR that carries the text (the caller keeps the audio)", c == 502 and b.get("partial") is True and b.get("ok") is False and b.get("text") == "6s", (c, b))
c, b = voiceclient.transcribe(b64(str(S.MAX_SECONDS + 60).encode()), "audio/webm")
check("11 dash: too long is said plainly", c == 413 and b.get("too_long") is True and "15 minutes" in b.get("error", ""), (c, b))
c, b = voiceclient.transcribe(b64(b"4"), "audio/webm", preview=True)
check("11 dash: a preview piece is answered when the service is idle", c == 200 and b["text"] == "4s", (c, b))
check("11 dash: a preview is one file; an empty list or a non-audio type is refused", voiceclient.transcribe([b64(b"4"), b64(b"4")], "audio/webm", preview=True)[0] == 400 and voiceclient.transcribe([], "audio/webm")[0] == 400 and voiceclient.transcribe(b64(b"4"), "text/plain")[0] == 415)
hold.clear(); e10.fn = lambda pcm, n: hold.wait(10) and "ok"
th = threading.Thread(target=post, args=(U10, b"5")); th.start(); time.sleep(0.2)
c, b = voiceclient.transcribe(b64(b"4"), "audio/webm", preview=True); hold.set(); th.join()
check("11 dash: a skipped preview stays a skip (busy + skipped: the page drops that piece, it does not retry)", c == 503 and b.get("busy") and b.get("skipped") is True, (c, b))
s10.shutdown()
print("FAILED" if bad else "all ok"); sys.exit(1 if bad else 0)
