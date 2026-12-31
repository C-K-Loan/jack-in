"""Fire-and-forget voice send ('when I stop recording it should just send; I do not want to wait for the chunking').

While the user talks the page shows a live PREVIEW of each stretch. On STOP it hands the WHOLE recording to this module in ONE POST: every audio file its recorder made, in order, plus the
text already in the message box. From then on the SERVER owns the job, even if the phone locks, the tab closes or the network drops: it gives what has no text yet to the shared speech service
(voiceclient.transcribe: the service cuts it into pieces, retries, guards against loops), joins the text and sends it to the agent through the normal ordered send queue.

 * Order: the moment the job is accepted it holds a SLOT at the end of that agent's send queue; a typed message sent right after waits behind the slot, so the
   agent reads the voice message first. The slot is released with the final text (or dropped if the transcription fails, so nothing is blocked for long).
 * review: true ('review before send', a retry of a kept note, an audio file): the same job without a slot and without a send; it ends in state `done` and the page puts its text in the message box.
 * Idempotent per clip id: the same clip id posted again (a phone retry, a double tap) returns the existing job and never queues a second send.
 * No silent loss: on a transcription failure (also a PARTIAL one: the service could only do the first part) the audio is KEPT (memory, and on disk where the dash persists), the job is `failed` with a
   readable reason and a `retry` re-runs it. An empty transcript is never sent ("no speech heard" is a failure too).
 * The chat history: once the text is there, the audio goes to the `keep` hook (voicenotes.py: the voice bubble in the chat).
 * Nothing is deleted (USER): a finished job's folder moves to dash-voice/archive/; a failed one stays where it is.
 * Persistence (real dash only): ~/.cct/dash-voice/<clip>/ job.json + the raw audio files; a dash restart resumes a job that was still transcribing.
 * Transcribed once: a part with a "text" (its live preview) is never transcribed again, its audio is only kept for the voice bubble; a part with no text
   is transcribed here; no text on any part = the whole recording is. Text and audio are joined in seq order.
The dash wires the hooks (transcribe, hold, release, drop); the tests wire fakes."""
import base64
import json
import os
import re
import threading
import time

CLIP_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
MAX_PARTS = 400                 # 15 min in 5 to 12 s files is 75 to 180
DEADLINE_S = 660                # one job may spend this long transcribing before it fails (the agent's queue slot is never held longer than this); 15 min of plain speech takes ~90 s
KEEP_S = 3600                   # a finished or failed job stays queryable this long
MAX_AUDIO_B64 = 64 * 1024 * 1024   # = voiceclient.VOICE_MAX as base64


def _secs(v):
    """The page's recording length in seconds, 0.0 when it is not a plain positive number."""
    return float(v) if isinstance(v, (int, float)) and 0 < v < 86400 else 0.0


class VoiceSend:
    def __init__(self, transcribe, hold, release, drop, send_state, store_dir=None, sleep=time.sleep, keep=None):
        self.transcribe, self.hold, self.release, self.drop, self.send_state = transcribe, hold, release, drop, send_state
        self.keep = keep   # keep(name, clip, [(bytes, mime)], seconds, text | None): the note's audio for the chat history (voicenotes.py); None = not kept
        self.dir, self.sleep = store_dir, sleep
        self.jobs: dict = {}
        self.lock = threading.Lock()

    # ---- persistence -------------------------------------------------------------------------------------------------
    def _jdir(self, clip):
        return os.path.join(self.dir, clip) if self.dir else None

    def _save(self, j):
        d = self._jdir(j["clip"])
        if not d:
            return
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            for p in j["parts"]:
                f = os.path.join(d, f"p{p['seq']}.bin")
                if p.get("data") and not os.path.exists(f):
                    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(base64.b64decode(p["data"]))
            meta = {k: j.get(k) for k in ("clip", "name", "state", "err", "text0", "now", "human", "device", "t", "review", "text", "ident", "dur")}
            meta["parts"] = [{"seq": p["seq"], "text": p.get("text"), "mime": p.get("mime")} for p in j["parts"]]
            tmp = os.path.join(d, "job.json.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(meta, fh)
            os.replace(tmp, os.path.join(d, "job.json"))
        except OSError:
            pass

    def _set_aside(self, clip):
        """The job's folder leaves the working set, whole, for <dir>/archive/<clip>[.N]. If it cannot move it stays."""
        d = self._jdir(clip)
        if not d or not os.path.isdir(d):
            return
        try:
            root = os.path.join(self.dir, "archive")   # shorter than any clip id: never one of the jobs
            os.makedirs(root, mode=0o700, exist_ok=True)
            dest, n = os.path.join(root, clip), 0
            while os.path.exists(dest):
                n += 1
                dest = os.path.join(root, f"{clip}.{n}")
            os.rename(d, dest)
        except OSError:
            pass

    def resume(self):
        """Startup: reload jobs a previous dash process left (transcribing ones run again; failed ones stay retryable)."""
        n = 0
        if not self.dir or not os.path.isdir(self.dir):
            return 0
        for clip in os.listdir(self.dir):
            d = os.path.join(self.dir, clip)
            try:
                with open(os.path.join(d, "job.json")) as fh:
                    m = json.load(fh)
                parts = []
                for p in m["parts"]:
                    q = {"seq": int(p["seq"]), "text": p.get("text"), "mime": p.get("mime") or "audio/webm"}
                    if q["text"] is None or os.path.exists(os.path.join(d, f"p{q['seq']}.bin")):
                        with open(os.path.join(d, f"p{q['seq']}.bin"), "rb") as fh:
                            q["data"] = base64.b64encode(fh.read()).decode()
                    parts.append(q)
                j = {"clip": m["clip"], "name": m["name"], "state": m["state"], "err": m.get("err") or "", "text0": m.get("text0") or "", "now": bool(m.get("now")),
                     "human": bool(m.get("human")), "device": m.get("device"), "t": time.time(), "dur": _secs(m.get("dur")), "parts": parts, "sid": None, "text": None, "review": bool(m.get("review")), "ident": m.get("ident")}
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if j["state"] not in ("transcribing", "failed") or not CLIP_RE.fullmatch(j["clip"]):
                continue
            self.jobs[j["clip"]] = j
            if j["state"] == "transcribing" and j["review"]:
                self._start(j)
                n += 1
            elif j["state"] == "transcribing":   # the held queue place did not survive the restart: take a new one, then carry on
                code, slot = self.hold(j["name"], j["now"], None, (j["device"] or {}).get("sender") or "cct-harness-system", j["device"], *([j["ident"]] if j["ident"] else []))
                if code != 202:
                    j.update(state="failed", err="dash restarted and could not re-queue it: retry")
                    continue
                j["sid"] = slot["send_id"]
                self._start(j)
                n += 1
        return n

    # ---- API ------------------------------------------------------------------------------------------------------------
    def submit(self, req, name, human, device, remote_row=None, sender=None):
        """-> (http code, body). 202 accepted (or already known: same clip id), 4xx refused."""
        clip = req.get("clip")
        if not isinstance(clip, str) or not CLIP_RE.fullmatch(clip):
            return 400, {"ok": False, "error": "bad clip id"}
        with self.lock:
            self._prune()
            j = self.jobs.get(clip)
            if j:
                if req.get("retry") and (j["state"] == "failed" or self._undelivered(j)):
                    return self._retry(j)
                return 202, self._view(j, dup=True)
        text0 = req.get("text")
        text0 = text0 if isinstance(text0, str) else ""
        raw = req.get("parts")
        if not isinstance(raw, list) or len(raw) > MAX_PARTS or len(text0) > 200_000:
            return 400, {"ok": False, "error": "bad voice job"}
        parts, size = [], 0
        for p in raw:
            if not isinstance(p, dict) or not isinstance(p.get("seq"), int):
                return 400, {"ok": False, "error": "bad part"}
            text = p["text"].strip() if isinstance(p.get("text"), str) else None
            if isinstance(p.get("data"), str) and p["data"] and isinstance(p.get("mime"), str) and p["mime"].startswith(("audio/", "video/webm", "video/mp4")):
                size += len(p["data"])
                parts.append({"seq": p["seq"], "text": text, "data": p["data"], "mime": p["mime"]})   # with a text too: the audio is only kept, never transcribed
            elif text is not None:
                parts.append({"seq": p["seq"], "text": text})
            else:
                return 400, {"ok": False, "error": "a part needs text or audio"}
        if size > MAX_AUDIO_B64:
            return 413, {"ok": False, "error": "voice job is too large"}
        if not text0.strip() and not parts:
            return 400, {"ok": False, "error": "nothing to send"}
        parts.sort(key=lambda p: p["seq"])
        review = bool(req.get("review"))
        if review and not parts:
            return 400, {"ok": False, "error": "nothing to transcribe"}
        code, slot = (202, {"send_id": None}) if review else self.hold(name, bool(req.get("now")), remote_row, sender, device)
        if code != 202:
            return code, slot
        j = {"review": review, "clip": clip, "name": name, "state": "transcribing", "err": "", "text0": text0.strip(), "now": bool(req.get("now")), "human": bool(human), "device": device,
             "t": time.time(), "dur": _secs(req.get("dur")), "parts": parts, "sid": slot["send_id"], "text": None, "remote_row": remote_row, "sender": sender, "ident": slot.get("ident")}
        with self.lock:
            if clip in self.jobs:   # two identical POSTs raced: the first one wins, give back the second one's slot
                if slot["send_id"]:
                    self.drop(slot["send_id"], "duplicate clip")
                return 202, self._view(self.jobs[clip], dup=True)
            self.jobs[clip] = j
        self._set_aside(clip)   # an older job of this clip (failed, then forgotten from memory) keeps its own files
        self._save(j)
        self._start(j)
        return 202, self._view(j)

    def _retry(self, j):   # caller holds the lock
        code, slot = (202, {"send_id": None}) if j.get("review") else self.hold(j["name"], j["now"], j.get("remote_row"), j.get("sender"), j.get("device"), *([j["ident"]] if j.get("ident") else []))
        if code != 202:
            return code, slot
        j.update(state="transcribing", err="", sid=slot["send_id"], t=time.time())
        self._save(j)
        self._start(j)
        return 202, self._view(j)

    def status(self, clip):
        with self.lock:
            j = self.jobs.get(clip or "")
            return (200, self._view(j)) if j else (404, {"ok": False, "error": "unknown voice clip"})

    def _undelivered(self, j):
        """True when the text was handed to the send queue but the delivery itself FAILED (a clear failure, not an unknown outcome)."""
        if j["state"] != "sent" or not j.get("sid"):
            return False
        s = self.send_state(j["sid"]) or {}
        r = s.get("result") or {}
        return s.get("state") == "done" and not r.get("ok") and r.get("kind") == "bad"

    def _view(self, j, dup=False):
        v = {"ok": True, "clip": j["clip"], "name": j["name"], "state": j["state"], "duplicate": dup, "send_id": j.get("sid")}
        if j.get("review"):
            v["review"] = True
        if j["state"] == "failed":
            v.update(ok=False, error=j["err"], retry=True)
            if j.get("text"):
                v["text"] = j["text"]   # transcribed, then something else failed: the page shows it
            if j.get("partial"):
                v["partial_text"] = j["partial"]   # what the service did manage: shown, never sent
        elif j["state"] == "done":
            v["text"] = j.get("text")
        elif j["state"] == "sent":
            v["text"] = j.get("text")
            s = self.send_state(j["sid"]) if j.get("sid") else None
            if s:
                v["delivery"] = s   # {"state": queued|sending|done, ...}
            if self._undelivered(j):   # the final state follows the DELIVERY: the text is kept, the page shows the error and a retry
                r = s["result"]
                v.update(ok=False, state="failed", error=r.get("label") or "the message was not delivered", retry=True)
        return v

    def _prune(self):
        now = time.time()
        for k in [k for k, j in self.jobs.items() if j["state"] in ("sent", "done", "failed") and now - j["t"] > KEEP_S]:
            del self.jobs[k]   # memory only: the folder of a failed job stays (a restart makes it retryable again)

    # ---- worker ---------------------------------------------------------------------------------------------------------
    def _start(self, j):
        threading.Thread(target=self._run, args=(j,), daemon=True, name="voicesend-" + j["clip"][:8]).start()

    def _fail(self, j, why):
        j.update(state="failed", err=why, t=time.time())
        if j.get("sid"):
            self.drop(j["sid"], why)   # the agent's queue moves on; the audio stays for a retry
        self._save(j)

    def _run(self, j):
        end = time.time() + DEADLINE_S
        try:
            if j.get("text"):   # already transcribed (a retry of a send whose DELIVERY failed): the text is kept, only the send is done again
                self.release(j["sid"], j["text"])
                j.update(state="sent", t=time.time())
                self._save(j)
                self._set_aside(j["clip"])
                return
            texts, run, runs = [], [], []   # the parts in seq order: a text part as it is, each stretch of audio files as ONE recording in ONE request
            for p in j["parts"]:
                if p.get("text") is not None:
                    run = []
                    texts.append(p["text"])
                else:
                    if not run:
                        run = []
                        runs.append((len(texts), run))
                        texts.append(None)
                    run.append(p)
            j["partial"] = ""
            dur = 0.0
            heard = any(p.get("text") is not None and p.get("data") for p in j["parts"])   # part of it never reaches the transcriber: its length is the page's
            for at, run in runs:
                while True:
                    code, res = self.transcribe([p["data"] for p in run], run[0]["mime"])
                    if res.get("ok"):
                        texts[at] = (res.get("text") or "").strip()
                        dur += res.get("audio_s") or 0 if isinstance(res.get("audio_s"), (int, float)) else 0
                        break
                    if res.get("busy") and time.time() < end:
                        self.sleep(min(float(res.get("retry_s") or 3), 10))
                        continue
                    if res.get("partial"):
                        j["partial"] = " ".join(x for x in [j["text0"]] + [t for t in texts if t] + [(res.get("text") or "").strip()] if x)
                    return self._fail(j, (res.get("error") or "the transcriber failed") if not res.get("busy") else "the transcriber stayed busy")
            text = " ".join(x for x in [j["text0"]] + texts if x).strip()
            if not text:
                return self._fail(j, "no speech heard")
            j["text"] = text
            if self.keep:   # BEFORE the send: the chat row that will carry this text finds its audio from its first second
                try:
                    self.keep(j["name"], j["clip"], [(base64.b64decode(p["data"]), p["mime"]) for p in j["parts"] if p.get("data")], (j.get("dur") or dur) if heard else dur, None if j.get("review") else text)
                except Exception:   # a note that cannot be kept must never cost the message
                    pass
            if j.get("review"):
                j.update(state="done", t=time.time())
            else:
                self.release(j["sid"], text)
                j.update(state="sent", t=time.time())
            self._save(j)   # "sent"/"done" first: should the move fail, a restart still does not send it again
            self._set_aside(j["clip"])
            for p in j["parts"]:
                p.pop("data", None)
        except Exception as e:   # never leave a held slot behind
            if j["state"] == "transcribing":
                self._fail(j, f"voice send error: {e}")
