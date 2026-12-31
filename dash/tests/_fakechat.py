"""A fake /api/chat that behaves like the real server (FINDINGS-chat J): an unchanged chat is HELD (a long-poll: ?since=..&wait=25 is parked, not answered) instead of answered at once, so the page is in the state it is in
for real almost all the time (finding 1, 'load older does nothing', lived there unseen). Use:

    fc = FakeChat(items, name="alpha-dev-1")           # items = the whole transcript, oldest first
    pg.route("**/api/chat?*", fc.route)
    ...
    fc.seen          # every URL asked, in order
    fc.held          # parked long-poll routes (the page aborts them; fc.release() answers what is left)
    fc.hold_limit(550)   # the next /api/chat?limit=550 is parked in fc.stash until you call fc.answer_stash()
    fc.release()     # call before closing the browser

A plain (non-wait) request gets the last `limit` items (default 150), `more` while older items exist."""
import json


class FakeChat:
    def __init__(self, items, name="alpha-dev-1", engine="claude", live=True, hold_polls=True):
        self.items, self.name, self.engine, self.live, self.hold_polls = list(items), name, engine, live, hold_polls
        self.seen, self.held, self.stash, self._hold_n = [], [], [], None

    def body(self, n):
        n = min(n, len(self.items))
        return json.dumps({"name": self.name, "engine": self.engine, "live": self.live, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1,
                           "rev": f"r{n}", "token": f"t{n}", "items": self.items[-n:] if n else [], "more": n < len(self.items), "capped": False, "limit": n, "live_now": None})

    def route(self, r):
        u = r.request.url; self.seen.append(u)
        if self.hold_polls and "wait=" in u and "since=" in u:
            self.held.append(r); return   # held like the real server does
        n = int(u.split("limit=")[1].split("&")[0]) if "limit=" in u else 150
        if self._hold_n is not None and n == self._hold_n and not self.stash:
            self.stash.append(r); return
        r.fulfill(status=200, content_type="application/json", body=self.body(n))

    def hold_limit(self, n):
        self._hold_n = n

    def answer_stash(self):
        if self.stash:
            u = self.stash[0].request.url; n = int(u.split("limit=")[1].split("&")[0])
            self.stash[0].fulfill(status=200, content_type="application/json", body=self.body(n))

    def release(self):
        for r in self.held:
            try: r.fulfill(status=200, content_type="application/json", body="{}")
            except Exception: pass   # already aborted by the page
        self.held.clear()
