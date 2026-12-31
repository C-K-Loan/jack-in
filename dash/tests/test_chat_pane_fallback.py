#!/usr/bin/env python3
"""A live agent with NO transcript (fresh agent, shell, engine without one) is served the screen. Its answer had no token, so it was never 'unchanged': the page polled a full answer every second forever (no hold, no back-off;
the M38 idle bench leg: 105 requests in 90 s). Now the screen's hash is the token: same screen + since => unchanged (the page backs off), a new screen => a full answer with a new token."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
SCREEN = {"t": "$ idle prompt\n"}
app.known_rows = lambda: {"fresh": {"name": "fresh", "engine": "claude", "mapping_uuid": "u-fresh"}}
app.tmux_sessions_recent = lambda max_age=None: {"fresh": {"wactivity": 0}}
app.tmux_sessions = lambda: {"fresh": {"wactivity": 0}}
app._chat_path = lambda r, live, eng: (None, False)
app._capture = lambda n, *a, **k: SCREEN["t"]
app.send_queue_depth = lambda n: 0; app.agent_queued = lambda n: 0
c, r = app.chat_payload("fresh")
check("first load: source pane, the screen text and a token", (c, r.get("source"), r.get("text"), bool(r.get("token"))), (200, "pane", "$ idle prompt", True))
tok = r["token"]
c, r2 = app.chat_payload("fresh", since=tok)
check("same screen + since: unchanged, no text (the page backs off)", (c, r2.get("unchanged"), "text" in r2, r2.get("token")), (200, True, False, tok))
SCREEN["t"] = "$ idle prompt\nls\n"
c, r3 = app.chat_payload("fresh", since=tok)
check("a new screen: a full answer with a NEW token", (r3.get("unchanged"), r3.get("text"), r3.get("token") != tok), (None, "$ idle prompt\nls", True))
sys.exit(1 if bad else 0)
