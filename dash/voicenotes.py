"""Voice notes in the chat history ('like WhatsApp, with a little play button, and below it the text transcription').

The audio of every voice note whose text went to an agent is KEPT, so the chat can show it as a voice bubble: play button, duration, the transcript under it.

 * Where: <dir>/<clip>/  meta.json + p<n>.bin (the recorder's own files, as they came: webm/opus from Chrome, mp4/aac from Safari). Directory 0700, files 0600. Served only by the dash
   (GET /api/voice-note, which wants the page's per-boot token).
 * Never deleted by the dash: a voice note is part of the chat history. Size: what the browser recorded, see the README (voice/README.md, "Voice notes in the chat").
 * Two ways in:
     keep(name, clip, parts, dur, text)   a note the server transcribed AND sent itself (the default: stop = send). `text` is exactly what went to the agent.
     keep(..., text=None)                 'review before send': the text lands in the message box first. The note waits, unlinked, until the page sends that text
     sent(name, clips, text)              ... and names the note(s) it came from (/api/send {"voice": [clip, ...]}). Several notes dictated into one message play as one bubble.
 * How a chat row finds its note: the chat is read from the agent's transcript, which knows nothing of audio. annotate() gives a human row a "voice" field when a kept note for that
   agent has the same text (white space ignored, the first 200 characters decide; of several notes with the same text the one nearest in time). An old row without a note is untouched.
The dash wires this in app.py; the tests use it directly."""
import datetime
import json
import os
import re
import threading
import time

CLIP_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
KEY_N = 200          # characters of the text (white space collapsed) that decide a match
NEAR_S = 6 * 3600    # a row and its note are at most this far apart in time (a message can wait in the send queue; the same sentence said next week is another note)
MIMES = ("audio/", "video/webm", "video/mp4")


def _key(text):
    return " ".join(str(text or "").split())[:KEY_N]


def _epoch(ts):
    """A chat row's time ('2026-12-06T08:15:02.123Z', or already a number) -> seconds, None when it cannot be read."""
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class VoiceNotes:
    def __init__(self, store_dir):
        self.dir = store_dir
        self.lock = threading.Lock()
        self.notes = None   # clip -> meta, loaded on first use

    # ---- storage --------------------------------------------------------------------------------------------------------
    def _load(self):   # caller holds the lock
        if self.notes is not None:
            return
        self.notes = {}
        if not self.dir or not os.path.isdir(self.dir):
            return
        for clip in os.listdir(self.dir):
            try:
                with open(os.path.join(self.dir, clip, "meta.json")) as fh:
                    m = json.load(fh)
                if m.get("clip") == clip and CLIP_RE.fullmatch(clip) and isinstance(m.get("parts"), list):
                    self.notes[clip] = m
            except (OSError, ValueError, AttributeError):
                continue

    def _write_meta(self, m):
        d = os.path.join(self.dir, m["clip"])
        tmp = os.path.join(d, "meta.json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(m, fh)
        os.replace(tmp, os.path.join(d, "meta.json"))

    def keep(self, name, clip, parts, dur=0.0, text=None, now=None):
        """Store one note. parts = [(bytes, mime), ...] in order. -> its meta, or None when it cannot be stored (the send goes on without a bubble: the text matters more).
        The same clip twice changes nothing (a retry of a send whose delivery failed)."""
        if not self.dir or not isinstance(clip, str) or not CLIP_RE.fullmatch(clip) or not parts:
            return None
        with self.lock:
            self._load()
            if clip in self.notes:
                return self.notes[clip]
            try:
                os.makedirs(self.dir, mode=0o700, exist_ok=True)
                d = os.path.join(self.dir, clip)
                os.makedirs(d, mode=0o700, exist_ok=True)
                rows = []
                for i, (data, mime) in enumerate(parts):
                    if not data or not str(mime or "").startswith(MIMES):
                        continue
                    fd = os.open(os.path.join(d, f"p{len(rows)}.bin"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    rows.append({"mime": str(mime).split(";")[0], "size": len(data)})
                if not rows:
                    return None
                try:
                    dur = round(max(0.0, float(dur or 0)), 1)
                except (TypeError, ValueError):
                    dur = 0.0
                m = {"clip": clip, "name": name, "t": now or time.time(), "dur": dur, "parts": rows, "size": sum(r["size"] for r in rows), "text": text if text else None}
                self._write_meta(m)
            except OSError:
                return None
            self.notes[clip] = m
            return m

    def sent(self, name, clips, text, now=None):
        """The page sent `text` and says it was dictated as these notes (review before send). The first one carries the message; the others play after it in the same bubble.
        -> True when a note was linked."""
        if isinstance(clips, str):
            clips = [clips]
        if not isinstance(clips, list) or not str(text or "").strip():
            return False
        with self.lock:
            self._load()
            mine = []
            for c in clips[:20]:
                m = self.notes.get(c) if isinstance(c, str) else None
                if m and m["name"] == name and not m.get("text") and not m.get("of") and m not in mine:
                    mine.append(m)
            if not mine:
                return False
            head = mine[0]
            head.update(text=text, t=now or time.time(), more=[m["clip"] for m in mine[1:]])
            try:
                for m in mine[1:]:
                    m["of"] = head["clip"]
                    self._write_meta(m)
                self._write_meta(head)
            except OSError:
                pass
            return True

    # ---- reading --------------------------------------------------------------------------------------------------------
    def _chain(self, head):   # caller holds the lock: the notes of one bubble, in order
        return [head] + [self.notes[c] for c in head.get("more") or [] if c in self.notes]

    def view(self, head):
        ch = self._chain(head)
        return {"clip": head["clip"], "dur": round(sum(m.get("dur") or 0 for m in ch), 1), "n": sum(len(m["parts"]) for m in ch), "size": sum(m.get("size") or 0 for m in ch),
                "sizes": [p["size"] for m in ch for p in m["parts"]]}

    def annotate(self, name, items):
        """Chat rows -> the same list, where a human row whose text is a kept note of this agent is a COPY with "voice": {clip, dur, n, size, sizes}. Rows are never changed in place
        (the dash caches them)."""
        if not items:
            return items
        with self.lock:
            self._load()
            by = {}
            for m in self.notes.values():
                if m["name"] == name and m.get("text"):
                    by.setdefault(_key(m["text"]), []).append(m)
            if not by:
                return items
            out, used = [], set()
            for it in items:
                hit = None
                if isinstance(it, dict) and (it.get("role") == "user" or (it.get("role") == "peer" and it.get("human_cli"))):
                    cands = [m for m in by.get(_key(it.get("text")), ()) if m["clip"] not in used]
                    if cands:
                        t = _epoch(it.get("ts"))
                        if t is None:
                            hit = cands[0]
                        else:
                            near = min(cands, key=lambda m: abs(m["t"] - t))
                            hit = near if abs(near["t"] - t) <= NEAR_S else None
                if hit:
                    used.add(hit["clip"])
                    out.append({**it, "voice": self.view(hit)})
                else:
                    out.append(it)
            return out

    def read(self, clip, part):
        """-> (bytes, mime) of file `part` (0-based, counted over the whole bubble), or None."""
        with self.lock:
            self._load()
            head = self.notes.get(clip if isinstance(clip, str) else "")
            if not head or not isinstance(part, int) or part < 0:
                return None
            files = [(m["clip"], i, p["mime"]) for m in self._chain(head) for i, p in enumerate(m["parts"])]
        if part >= len(files):
            return None
        c, i, mime = files[part]
        try:
            with open(os.path.join(self.dir, c, f"p{i}.bin"), "rb") as fh:
                return fh.read(), mime
        except OSError:
            return None
