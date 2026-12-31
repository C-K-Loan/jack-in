"""Which agents did the human ever TALK to, and when did each chat last move: a background index over the transcripts (Recent chats completeness).

The dash's send log only knows the sends since it started; a chat from April is in no list. This reads the transcripts themselves: per transcript file the time of the newest HUMAN turn (the rule of cct/humanlog.py,
ported: a `[from <agent>]` line, a system notice, a tool result is agent traffic; unlike there, the human's own labelled send counts too, the chat widget sorts by it) and its last write. The dash never imports cct, so the rule is a copy; test_convindex pins the cases.

COST, by construction (11 GB of transcripts on host-b, 3834 files): one low-priority thread (nice 19 for that thread), a short pause between files, and
 * a file seen for the first time is read BACKWARDS from its end in 4 MB blocks until the newest human turn is found, at most TAIL_CAP_BYTES per file (a chat the human really had has one near the end; an agent that never had one costs its tail once)
 * the result is cached by path + size + mtime in ~/.cct/dash-convindex.json: a later pass reads only the bytes appended since (forward from the old size), an unchanged file costs one stat
 * a pass is bounded (PASS_BUDGET_S) and resumes next round; a file nobody asked about is never touched.
"""
import json
import os
import re
import threading
import time

import chat  # who the human is in a `[from ...]` label

TAIL_CAP_BYTES = 48 * 1024 * 1024
BLOCK = 4 * 1024 * 1024
PASS_BUDGET_S = 20.0
PAUSE_S = 0.02
ROUND_S = 60   # how late a message typed straight into a pane may move its chat up; an unchanged file costs one stat
SAVE_EVERY = 25

_FROM = re.compile(r"^\s*\[from ([^\]\s]+)", re.IGNORECASE)
_RELAY = re.compile(r"^\s*\[from user via ", re.IGNORECASE)
_AGENT_TAG = re.compile(r"^\s*\[(cct-[a-z0-9-]+|[a-z0-9]+(?:-[a-z0-9]+)+)\]\s")
_LEGACY = re.compile(r"^\s*\[(?![Ff]rom [Cc][Kk][Ll])([^\]]*(?:→|->|heartbeat|review|kickoff|manager)[^\]]*)\]", re.IGNORECASE)
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_PASTE = re.compile(r"^\s*<pasted_content[^>]*>\s*(.*?)\s*</pasted_content[^>]*>\s*$", re.DOTALL)
_SKIP = ("<task-notification>", "This session is being continued from a previous conversation", "<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
         "[Request interrupted by user", "Caveat: The messages below were generated")


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(x.get("text", "")) for x in content if isinstance(x, dict) and x.get("type") == "text")
    return ""


def is_human(raw):
    t = _REMINDER.sub("", raw).strip()
    if not t or t.startswith(_SKIP):
        return False
    m = _PASTE.match(t)
    inner = m.group(1) if m else t
    if _RELAY.match(inner):
        return True
    m = chat._PEER.match(inner)   # the human's own `cct send`, labelled with their name (and device)
    if m and (m.group(1).strip().lower() in chat.HUMAN_FROM or chat._HUMAN_DEVICE.fullmatch(m.group(1).strip())):
        return True
    return not (_FROM.match(inner) or _AGENT_TAG.match(inner) or _LEGACY.match(inner))


def _epoch(ts):
    try:
        import datetime as dt
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def human_ts_of(line):
    """The epoch of the human turn this transcript line is, else 0. Cheap rejects first (most lines are tool results and assistant turns)."""
    if '"type":"user"' not in line and '"type": "user"' not in line:
        return 0.0
    if '"tool_use_id"' in line or '"toolUseResult"' in line:
        return 0.0
    try:
        r = json.loads(line)
    except ValueError:
        return 0.0
    if r.get("type") != "user" or r.get("isMeta") or r.get("isCompactSummary") or r.get("toolUseResult") is not None:
        return 0.0
    ts = _epoch(r.get("timestamp") or "")
    if not ts or not is_human(_text((r.get("message") or {}).get("content"))):
        return 0.0
    return ts


def scan_tail(path, size, cap=TAIL_CAP_BYTES):
    """Newest human turn of `path`, reading backwards from `size` (0 when none within `cap` bytes)."""
    pos, carry, read = size, b"", 0
    try:
        with open(path, "rb") as fh:
            while pos > 0 and read < cap:
                n = min(BLOCK, pos)
                pos -= n
                fh.seek(pos)
                buf = fh.read(n) + carry
                read += n
                lines = buf.split(b"\n")
                carry = lines[0] if pos > 0 else b""   # the first piece may be a cut line: it joins the next block
                for raw in reversed(lines[1:] if pos > 0 else lines):
                    if raw:
                        t = human_ts_of(raw.decode("utf-8", "replace"))
                        if t:
                            return t
    except OSError:
        return 0.0
    return 0.0


def scan_range(path, a, b):
    """Newest human turn in the bytes [a, b) (the part appended since the last pass; `a` was the end of a complete line)."""
    best = 0.0
    try:
        with open(path, "rb") as fh:
            fh.seek(a)
            data = fh.read(max(0, b - a))
    except OSError:
        return best
    for raw in data.split(b"\n"):
        if raw:
            t = human_ts_of(raw.decode("utf-8", "replace"))
            if t > best:
                best = t
    return best


class Index:
    def __init__(self, cache_path):
        self.path = cache_path
        self.d = {}        # file -> {"size", "mtime", "lh"}
        self.lock = threading.Lock()
        self.stats = {"files": 0, "scanned": 0, "bytes": 0, "cpu_s": 0.0, "passes": 0}
        try:
            with open(cache_path) as fh:
                v = json.load(fh)
            if isinstance(v, dict):
                self.d = {k: x for k, x in v.items() if isinstance(x, dict)}
        except (OSError, ValueError):
            pass

    def save(self):
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            with self.lock, open(tmp, "w") as fh:
                json.dump(self.d, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def lookup(self, path):
        """Newest human turn (epoch, 0 = none found) of a transcript, or None when it is not indexed yet."""
        e = self.d.get(path)
        return None if e is None else e.get("lh", 0.0)

    def update(self, path):
        """Bring one file up to date; returns the bytes read."""
        try:
            st = os.stat(path)
        except OSError:
            self.d.pop(path, None)
            return 0
        e = self.d.get(path)
        if e and e["size"] == st.st_size and e["mtime"] == st.st_mtime:
            return 0
        if e and st.st_size >= e["size"]:   # appended: read only the new bytes
            t = scan_range(path, e["size"], st.st_size)
            lh, rd = max(e.get("lh", 0.0), t), st.st_size - e["size"]
        else:                                # new file (or one that shrank): the tail, backwards
            lh, rd = scan_tail(path, st.st_size), min(st.st_size, TAIL_CAP_BYTES)
        with self.lock:
            self.d[path] = {"size": st.st_size, "mtime": st.st_mtime, "lh": lh}
        return rd

    def run_pass(self, paths, budget=PASS_BUDGET_S, pause=PAUSE_S, clock=time.monotonic):
        """One bounded pass over `paths` (newest-changed first is the caller's business); True when every path is up to date."""
        t0, n, done = clock(), 0, True
        c0 = time.process_time()
        for p in paths:
            if clock() - t0 > budget:
                done = False
                break
            rd = self.update(p)
            if rd:
                self.stats["scanned"] += 1
                self.stats["bytes"] += rd
                n += 1
                if n % SAVE_EVERY == 0:
                    self.save()
                if pause:
                    time.sleep(pause)
        self.stats["files"] = len(self.d)
        self.stats["passes"] += 1
        self.stats["cpu_s"] += time.process_time() - c0
        if n:
            self.save()
        return done


def start_thread(index, get_paths):
    """The one background thread: nice 19 (this thread only), a bounded pass, then rest."""
    def loop():
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        except (OSError, AttributeError):
            pass
        time.sleep(15)   # let the dash come up first
        while True:
            try:
                done = index.run_pass(get_paths())
            except Exception:
                done = True
            time.sleep(5 if not done else ROUND_S)
    t = threading.Thread(target=loop, name="convindex", daemon=True)
    t.start()
    return t
