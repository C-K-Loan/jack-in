"""/api/v1/stream: ONE Server-Sent Events stream per device for everything live (A4), fed by ONE hub thread.

The hub ticks about once a second while at least one stream is open and diffs: the chats list (chat.upsert / chat.remove), the hosts (host.upsert) and, for the union of
the chats some stream WATCHES, the transcript (message.append / message.update through the dash's own chat_payload() and its cheap `since` token path) and the live strip
(chat.live). Events get a monotonic seq and sit in a ring of the last RING_N, so a reconnect with Last-Event-ID replays exactly what it missed or is told to `reset`.
No ssh for unwatched chats: the list diff only reads data the dash already holds. `A` is the dash module, passed in so this file never imports it."""

import json
import os
import queue
import select
import threading
import time
import uuid
from collections import deque

import apiv1_chats
import apiv1_msgs

RING_N = 2000
MAX_STREAMS, MAX_PER_DEVICE, MAX_WATCH = 6, 2, 8
HB_S = 15.0
WRITE_TIMEOUT_S = 20.0  # a half-open TCP connection (a phone that left the network) never FINs: a write blocked this long means the client is gone
QUEUE_MAX = 500
REMOTE_EVERY_S = 3.0  # a watched REMOTE chat costs an ssh per read: slower tick than local ones


def tick_s():
    try:
        return max(0.05, float(os.environ.get("CCT_DASH_STREAM_TICK_S", "1.0")))
    except ValueError:
        return 1.0


class Stream:
    def __init__(self, device_id, watch):
        self.sid = "st_" + uuid.uuid4().hex[:8]
        self.device = device_id
        self.watch = set(watch)
        self.q = queue.Queue(QUEUE_MAX)
        self.closed = threading.Event()
        self.t0 = time.time()

    def push(self, ev):
        try:
            self.q.put_nowait(ev)
        except queue.Full:
            self.closed.set()  # a client that cannot keep up reconnects with Last-Event-ID and resumes from the ring


class Hub:
    def __init__(self):
        self.lock = threading.RLock()
        self.txl = threading.RLock()
        self.seq = 0
        self.ring = deque(maxlen=RING_N)
        self.streams = {}
        self.thread = None
        self.A = None
        self._reset_state()

    def _reset_state(self):
        self.chats = None  # name -> json of the last Chat sent (None: no baseline yet)
        self.hosts = None
        self.inbox = None  # id -> json of the last InboxItem sent
        self.tx = {}  # watched chat -> {"token", "ids": {id: (rev, pending)}, "order": [ids], "live": json, "next": t}

    # ---- events --------------------------------------------------------------------------------------------------------
    def emit(self, typ, data, chat=None):
        """The hook for every producer (A5 send.status, A8 inbox.*): one event with the next seq, to every stream that should see it."""
        with self.lock:
            self.seq += 1
            ev = (self.seq, typ, data, chat)
            self.ring.append(ev)
            for s in self.streams.values():
                if chat is None or chat in s.watch:
                    s.push(ev)
            return self.seq

    def replay(self, n):
        """The events after c<n> if the ring still holds all of them, else None (the caller sends a reset)."""
        with self.lock:
            if n == self.seq:
                return []
            if not self.ring or self.ring[0][0] > n + 1 or n > self.seq:
                return None
            return [e for e in self.ring if e[0] > n]

    # ---- streams -------------------------------------------------------------------------------------------------------
    def add(self, A, device_id, watch):
        with self.lock:
            mine = sorted((s for s in self.streams.values() if s.device == device_id), key=lambda s: s.t0)
            while len(mine) >= MAX_PER_DEVICE:  # a new stream over the per-device cap closes that device's oldest
                mine.pop(0).closed.set()
            live = sorted((s for s in self.streams.values() if not s.closed.is_set()), key=lambda s: s.t0)
            while len(live) >= MAX_STREAMS:  # over the total cap: the oldest of all goes, the newest connection wins
                live.pop(0).closed.set()
            s = Stream(device_id, watch)
            self.streams[s.sid] = s
            self.A = A
            if self.thread is None or not self.thread.is_alive():
                self._reset_state()
                self.emit("reset", {"scope": "all"})  # whoever resumes from before this point cannot trust the gap
                self.thread = threading.Thread(target=self._run, daemon=True, name="v1-stream-hub")
                self.thread.start()
            return s

    def remove(self, s):
        with self.lock:
            self.streams.pop(s.sid, None)

    def set_watch(self, A, sid, device_id, names):
        with self.lock:
            s = self.streams.get(sid)
            if s is None or s.device != device_id or s.closed.is_set():
                return False
            s.watch = set(names)
            new = [n for n in s.watch if n not in self.tx]
        for n in new:  # baseline NOW, before the POST answers: the app fetches the newest page after it, so nothing falls in the gap (a duplicate id is ignored by the client)
            self._poll_chat(A, n, baseline=True)
        return True

    # ---- the hub thread ------------------------------------------------------------------------------------------------
    def _run(self):
        while True:
            with self.lock:
                if not self.streams:
                    self.thread = None
                    self.ring.clear()  # events during the idle gap are not kept: a later resume gets a reset
                    return
                A = self.A
            t = time.time()
            try:
                self.tick(A)
            except Exception as e:  # the hub must never die on one bad poll
                print(f"v1 stream hub: {type(e).__name__}: {e}", flush=True)
            time.sleep(max(0.0, tick_s() - (time.time() - t)))

    def tick(self, A):
        self._diff_lists(A)
        self._diff_inbox(A)
        with self.lock:
            watched = set().union(*(s.watch for s in self.streams.values() if not s.closed.is_set())) if self.streams else set()
        with self.txl:
            for n in [n for n in self.tx if n not in watched]:
                self.tx.pop(n)
        for n in sorted(watched):
            self._poll_chat(A, n)

    def _diff_lists(self, A):
        chats, hosts = apiv1_chats.build(A)
        cur = {c["name"]: json.dumps(c, sort_keys=True) for c in chats}
        byname = {c["name"]: c for c in chats}
        if self.chats is not None:
            for n, j in cur.items():
                if self.chats.get(n) != j:
                    self.emit("chat.upsert", byname[n])
            for n in self.chats:
                if n not in cur:
                    self.emit("chat.remove", {"name": n})
        self.chats = cur
        hj = {h["host"]: json.dumps(h, sort_keys=True) for h in hosts}
        if self.hosts is not None:
            for h in hosts:
                if self.hosts.get(h["host"]) != hj[h["host"]]:
                    self.emit("host.upsert", h)
        self.hosts = hj

    def _diff_inbox(self, A):
        """inbox.upsert / inbox.remove from the same 1 s tick: the data is the dash's memoised state payload and prompt cache, no extra loop."""
        try:
            import apiv1_inbox

            its = apiv1_inbox.items(A)
        except Exception as e:  # an inbox hiccup must not stop the chat diff
            print(f"v1 stream hub inbox: {type(e).__name__}: {e}", flush=True)
            return
        cur = {x["id"]: json.dumps(x, sort_keys=True) for x in its}
        if self.inbox is not None:
            for x in its:
                if self.inbox.get(x["id"]) != cur[x["id"]]:
                    self.emit("inbox.upsert", x)
            for i in self.inbox:
                if i not in cur:
                    self.emit("inbox.remove", {"id": i})
        self.inbox = cur

    def _poll_chat(self, A, name, baseline=False):
        with self.txl:  # the hub thread and a watch POST both poll
            return self._poll_chat_locked(A, name, baseline)

    def _poll_chat_locked(self, A, name, baseline):
        st = self.tx.get(name)
        now = time.time()
        if st is not None and not baseline and now < st["next"]:
            return
        r = (A.known_rows().get(name) or {})
        code, res = A.chat_payload(name, since=(st or {}).get("token", ""), limit=A.CHAT_N_DEFAULT)
        nxt = now + (REMOTE_EVERY_S if r.get("remote") else 0)
        if code != 200:
            self.tx[name] = st or {"token": "", "ids": {}, "order": [], "live": "", "next": nxt}
            self.tx[name]["next"] = nxt
            return
        tok = res.get("token") or ""
        if st is None:
            st = self.tx[name] = {"token": "", "ids": {}, "order": [], "live": "", "next": nxt}
            first = True
        else:
            first = False
        st["next"] = nxt
        if not res.get("unchanged") and tok != st["token"]:
            items = A.VNOTES.annotate(name, res.get("items") or [])
            pend = apiv1_msgs.pending_idx(items, int(res.get("queued") or 0))
            msgs = [apiv1_msgs.map_item(A, it, i in pend) for i, it in enumerate(items)]
            ids = {m["id"]: (m["rev"], bool(m.get("pending"))) for m in msgs}
            if not first and not baseline:
                last = st["order"][-1] if st["order"] else None
                if last is not None and last not in ids:  # the transcript rolled or was compacted past our position: the app refetches this chat
                    self.emit("reset", {"scope": "chat", "name": name}, chat=name)
                else:
                    seen_last = last is None
                    for m in msgs:
                        if m["id"] not in st["ids"]:
                            if seen_last:
                                self.emit("message.append", {"name": name, "message": m}, chat=name)
                        else:  # a known id, the newest one included: a changed rev or pending flag is an update
                            if st["ids"][m["id"]] != ids[m["id"]]:
                                self.emit("message.update", {"name": name, "message": m}, chat=name)
                            if m["id"] == last:
                                seen_last = True
            st["ids"], st["order"], st["token"] = ids, [m["id"] for m in msgs], tok
        lv = json.dumps(apiv1_msgs.live_of(res) or {"working": False, "spinner": "", "tail": ""}, sort_keys=True)
        if lv != st["live"]:
            if st["live"] != "" or json.loads(lv).get("working"):  # the first idle state is not news
                if not baseline:
                    self.emit("chat.live", {"name": name, "live": json.loads(lv)}, chat=name)
            st["live"] = lv


HUB = Hub()


# ---- the HTTP side --------------------------------------------------------------------------------------------------------------
def _gone(sock):
    """True when the client closed its end (readable + EOF): the thread frees within a second, not at the next heartbeat."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        return bool(r) and sock.recv(1, 2) == b""  # 2 = MSG_PEEK
    except (OSError, ValueError):
        return True


def serve(h, A, dev, qs, hub=None):
    hub = hub or HUB
    watch = [n for n in ((qs.get("watch") or [""])[0]).split(",") if n and A.FAV_NAME_RE.fullmatch(n)][:MAX_WATCH]
    last = h.headers.get("Last-Event-ID") or (qs.get("cursor") or [None])[0]
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.send_header("Cache-Control", "no-cache, no-store")
    h.send_header("X-Accel-Buffering", "no")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    h.connection.settimeout(WRITE_TIMEOUT_S)  # socket.timeout is an OSError: the except below treats it as a gone client and the finally frees the stream
    s = hub.add(A, dev["id"], watch)
    for n in watch:  # same rule as the watch POST: baseline before the client fetches the newest page
        hub._poll_chat(A, n, baseline=True)

    def frame(seq, typ, data):
        h.wfile.write(f"id: c{seq}\nevent: {typ}\ndata: {json.dumps(data)}\n\n".encode())
        h.wfile.flush()

    try:
        with hub.lock:  # hello, the replay and the live queue are cut at ONE seq, so nothing is sent twice or skipped
            seq = hub.seq
            backlog = None
            if last and last[:1] == "c" and last[1:].isdigit():
                backlog = hub.replay(int(last[1:]))
            while True:  # whatever was queued before the cut is covered by the replay (or is older than a fresh client cares about): drop it, later events flow normally
                try:
                    s.q.get_nowait()
                except queue.Empty:
                    break
        frame(seq, "hello", {"stream_id": s.sid, "cursor": f"c{seq}", "server_time": time.time()})
        if last and backlog is None:
            frame(seq, "reset", {"scope": "all"})
        for e in backlog or []:
            if e[3] is None or e[3] in s.watch:
                frame(e[0], e[1], e[2])
        t_hb = time.time()
        while not s.closed.is_set():
            try:
                e = s.q.get(timeout=0.5)
                if e[3] is None or e[3] in s.watch:
                    frame(e[0], e[1], e[2])
            except queue.Empty:
                pass
            if _gone(h.connection):
                break
            if time.time() - t_hb >= HB_S:
                h.wfile.write(b": hb\n\n")
                h.wfile.flush()
                t_hb = time.time()
    except (BrokenPipeError, ConnectionError, OSError):
        pass
    finally:
        hub.remove(s)
