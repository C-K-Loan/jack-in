#!/usr/bin/env python3
"""Dash review D3: the page polls /api/chat every second per open chat, and every poll forked `tmux list-sessions` and `tmux capture-pane` before it could answer "nothing new" (a
sleeping agent: two list-sessions). Now the chat poll reads the session list through a short memo (TMUX_MEMO_S; every other listing refreshes it, so the dash's own poller keeps it warm) and
the pane through a capture that is reused while the window is quiet:
 * a quiet live chat, 60 polls at 1/s: no capture after the first, at most one listing per poll; with the dash's poller running (it lists every 1.5 s anyway) two polls of three fork nothing
 * three open chats share one listing
 * a chat whose window was active in the last CHAT_BUSY_S seconds asks tmux itself on every poll: a working agent's 'right now' strip is as fresh as before
 * nothing is hidden: the poll after new output shows it (also output in the SAME second as the last capture); a working agent (output every second) is captured every poll, as before
 * a session that starts or ends shows in the chat within TMUX_MEMO_S; sends, wakes and kills never read the memo (they ask tmux)
 * a sleeping agent's chat: one listing per poll at most (was two), `wakes_on_send` unchanged.
tmux is a fake that counts; the clock is a fake that moves 1 s per poll. Run with DASH_DIR=<another checkout>/dash to print the same counts for other code (the 'before' numbers)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
NEW = hasattr(app, "tmux_sessions_recent")
bad = 0
def check(label, ok, extra=""):
    global bad
    if not NEW: return
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
d = tempfile.mkdtemp(); proj = os.path.join(d, "projects", "p"); os.makedirs(proj); app.HOMES = [d]
U = {n: f"{c * 8}-{c * 4}-{c * 4}-{c * 4}-{c * 12}" for n, c in (("bot", "a"), ("bot2", "b"), ("bot3", "c"), ("sleepy", "d"))}
for n, u in U.items(): open(os.path.join(proj, u + ".jsonl"), "w").write(json.dumps({"type": "user", "timestamp": "2026-11-21T06:00:00Z", "message": {"role": "user", "content": "hi " + n}}) + "\n")
app._IDX.update(v=None, t=0.0)
ROWS = {n: {"name": n, "engine": "claude", "live_uuid": u, "mapping_uuid": u} for n, u in U.items()}
app.known_rows = lambda: ROWS
app._norevive_names = lambda: set()
clock = [1_800_000_000.0]; app.time.time = lambda: clock[0]
LIVE = {"bot": 0, "bot2": 0, "bot3": 0}   # name -> window_activity (whole seconds, as tmux gives it)
SCREEN = {"bot": "bot\n● first line\n", "bot2": "bot2\n", "bot3": "bot3\n"}
N = {"list": 0, "capture": 0, "other": 0}
def fake_run(argv, **kw):
    if argv[:2] == ["tmux", "list-sessions"]:
        N["list"] += 1; return subprocess.CompletedProcess(argv, 0, "".join(f"{n}\t1\t80x24\ta\t{w}\t0\t0\t{w}\n" for n, w in LIVE.items()), "")
    if argv[:2] == ["tmux", "capture-pane"]:
        N["capture"] += 1; n = argv[4].strip("=:"); return subprocess.CompletedProcess(argv, 0, SCREEN.get(n, ""), "") if n in LIVE else subprocess.CompletedProcess(argv, 1, "", "")
    N["other"] += 1; return subprocess.CompletedProcess(argv, 0, "", "")
app.subprocess.run = fake_run
app.agent_queued = lambda name: 0
def zero(): N.update(list=0, capture=0, other=0)
def poll(name, tok=""):
    code, res = app.chat_payload(name, "", tok); assert code == 200, res; return res
def run(names, seconds, poller=False, working=()):
    """`seconds` polls at 1/s for every chat in `names`. poller: the dash's own state poller lists the sessions every 1.5 s (as it does while someone watches). -> forks the CHAT polls made."""
    toks = {n: poll(n)["token"] for n in names}; clock[0] += 1; zero(); mine = 0; next_poller = clock[0]
    for _ in range(seconds):
        while poller and next_poller <= clock[0]:
            app.tmux_sessions(); mine += 1; next_poller += 1.5
        for n in working: LIVE[n] = int(clock[0])
        for n in names: toks[n] = poll(n, toks[n]).get("token", toks[n])
        clock[0] += 1
    return {"list": N["list"] - mine, "capture": N["capture"]}
for n in LIVE: LIVE[n] = int(clock[0]) - 30
tag = "after" if NEW else "BEFORE (other code)"
a = run(["bot"], 60); b = run(["bot"], 60, poller=True); c = run(["bot", "bot2", "bot3"], 60, poller=True); w = run(["bot"], 60, poller=True, working=["bot"]); s = run(["sleepy"], 60); s2 = run(["sleepy"], 60, poller=True)
print(f"     {tag}: forks made by 60 chat polls (1/s)")
for label, r, n in (("one quiet live chat, nobody else listing", a, 1), ("one quiet live chat, the dash poller running", b, 1), ("three quiet live chats, the dash poller running", c, 3), ("one WORKING chat (output every second), poller running", w, 1),
                    ("one sleeping agent's chat, nobody else listing", s, 1), ("one sleeping agent's chat, the dash poller running", s2, 1)):
    print(f"       {label:56} list-sessions {r['list']:4}  capture-pane {r['capture']:4}  = {(r['list'] + r['capture']) / 60:.2f} forks per second")
check("1 a quiet live chat: no capture at all in 60 polls, at most one listing per poll (was 1 + 1 per poll)", a["capture"] == 0 and a["list"] <= 60, a)
check("1 ... with the dash's poller running most polls fork NOTHING (the poller's listing is reused): under a third of before", b["capture"] == 0 and b["list"] <= 25, b)
check("1 three open chats share the listing: together no more than one chat (was 6 forks per second)", c["capture"] == 0 and c["list"] <= 25, c)
check("1 a WORKING agent's screen is captured on every poll, as before (it changes every second): the saving is for quiet chats", w["capture"] >= 58, w)
check("1 a sleeping agent's chat: at most one listing per poll (was two), fewer with the poller running; never a capture", s["list"] <= 60 and s["capture"] == 0 and s2["list"] <= 25 and s2["capture"] == 0, (s, s2))

if NEW:
    # ---- 2 nothing is hidden
    LIVE["bot"] = int(clock[0]) - 30; SCREEN["bot"] = "bot\n● old line\n"; r = poll("bot"); clock[0] += 1; r = poll("bot", r["token"])
    check("2 a quiet window: the strip shows its last output", r["live_now"]["tail"] == ["● old line"], r.get("live_now"))
    LIVE["bot"] = int(clock[0]); SCREEN["bot"] = "bot\n● new output\n"; clock[0] += app.TMUX_MEMO_S; r = poll("bot", r["token"])
    check(f"2 a quiet window starts to show output: the chat has it at most TMUX_MEMO_S ({app.TMUX_MEMO_S} s) later", r["live_now"]["tail"] == ["● new output"], r.get("live_now"))
    LIVE["bot"] = int(clock[0]) + 1; SCREEN["bot"] = "bot\n● and it goes on\n"; clock[0] += 0.3; app._TMUX_MEMO["t"] = clock[0] - 0.2; r = poll("bot", r["token"])
    check("2 ... and from then on (the window was active in the last seconds) every poll asks tmux itself: the next line is there at once, even with a fresh memo", r["live_now"]["tail"] == ["● and it goes on"], r.get("live_now"))
    LIVE["bot"] = int(clock[0]); clock[0] = float(int(clock[0])) + 0.1; SCREEN["bot"] = "bot\n● new output\n"; r = poll("bot", r["token"])
    SCREEN["bot"] = "bot\n● more in the SAME second\n"; clock[0] += 0.4; r2 = poll("bot", r["token"])
    check("2 output later in the SAME second as that capture (tmux's activity stamp cannot show it): still seen, a capture from inside the second is never reused", r2["live_now"]["tail"] == ["● more in the SAME second"], r2.get("live_now"))
    clock[0] += 1; zero(); app.tmux_sessions(); r3 = poll("bot", r["token"]); n1 = dict(N); clock[0] += 1; app.tmux_sessions(); zero(); r4 = poll("bot", r["token"])
    check("2 ... one capture after the second is over, then quiet again: reused", n1["capture"] == 1 and N["capture"] == 0 and r3["live_now"] == r4["live_now"] == r2["live_now"], (n1, N))
    r = app.chat_payload("bot", "pane", "")[1]; zero(); app.tmux_sessions(); zero(); rp = app.chat_payload("bot", "pane", r["token"])[1]
    check("2 the pane view (an engine without a transcript) uses the same quiet capture: unchanged without a fork", rp.get("unchanged") is True and N == {"list": 0, "capture": 0, "other": 0}, (rp, N))
    # ---- 3 sessions come and go
    clock[0] += 5; r = poll("sleepy")
    check("3 a sleeping agent: not live, a send wakes it", r["live"] is False and r["wakes_on_send"] is True and r["can_send"] is False, r)
    LIVE["sleepy"] = int(clock[0]); SCREEN["sleepy"] = "sleepy\n"; clock[0] += 1.0; ra = poll("sleepy"); clock[0] += 0.6; rb = poll("sleepy")
    check(f"3 it starts: live in its chat within TMUX_MEMO_S ({app.TMUX_MEMO_S} s) at the latest", rb["live"] is True and "wakes_on_send" not in rb, (ra["live"], rb["live"]))
    zero(); app._TMUX_MEMO.update(t=clock[0], v={"ghost": {"wactivity": 1}}, fn=app.tmux_sessions)
    check("3 decisions never read the memo: wakes_on_send / _asleep (the send path) ask tmux now, whatever the memo holds", app.wakes_on_send("bot") is False and app._asleep("bot") is False and N["list"] == 2, N)
    check("3 ... and each of those listings refreshed the memo for the next chat poll", "ghost" not in app._TMUX_MEMO["v"] and "bot" in app.tmux_sessions_recent(), app._TMUX_MEMO["v"].keys())
    del LIVE["sleepy"]; clock[0] += app.TMUX_MEMO_S + 0.1; r = poll("sleepy")
    check("3 it ends: asleep again in its chat once the memo ran out", r["live"] is False and r["wakes_on_send"] is True, r)
    app.tmux_sessions = lambda: {"bot": 1}; r = poll("bot")
    check("3 a replaced tmux_sessions (the tests' fakes, rows that are not dicts) is used at once, never an older memo", r["live"] is True and poll("sleepy")["live"] is False, r)
print(("FAILED" if bad else "all ok") if NEW else "(no checks: other code)"); sys.exit(1 if bad else 0)
