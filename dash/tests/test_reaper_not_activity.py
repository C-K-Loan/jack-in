#!/usr/bin/env python3
"""A cct-reaper ask ("can I reap you?"), the agent's reply turn (KEEP / `cct kill`, even a fleet-report refresh) are NOT activity:
last_msg_ts (the 'recently active' / stale-report / summary-nudge clock) must skip the whole turn the reaper started, and a real
message after it counts again. Real transcript files, no mocks. (USER: opening model-stats-master's chat showed a reaper ask then a nudge.)"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, json, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
t = tempfile.mkdtemp()
def ts(h, m=0, s=0): return f"2026-12-06T{h:02d}:{m:02d}:{s:02d}.000Z"
def user(at, text): return {"type": "user", "timestamp": at, "message": {"role": "user", "content": text}}
def tool_res(at): return {"type": "user", "timestamp": at, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}}
def asst(at): return {"type": "assistant", "timestamp": at, "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}}
def write(name, rows):
    p = os.path.join(t, name + ".jsonl")
    with open(p, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    return p
REAL = [user(ts(8), "do the thing"), asst(ts(8, 1))]
ASK = [user(ts(10, 11, 56), "[from cct-reaper] cct-reaper: You've been running for 12h without doing anything. If you have nothing left to do, deallocate yourself: run `cct kill x`."), asst(ts(10, 11, 59)), tool_res(ts(10, 12, 0)), asst(ts(10, 12, 1))]
check("only a reaper ask + its reply after real work: activity is the REAL work (08:01), not the ask (10:12)", app.last_msg_ts(write("a", REAL + ASK)), app.parse_ts(ts(8, 1)))
check("a transcript that is ONLY a reaper turn has no activity at all", app.last_msg_ts(write("b", ASK)), None)
real_after = [user(ts(11), "[from user@linux] yo"), asst(ts(11, 0, 5))]
check("a real message after the reaper turn counts again", app.last_msg_ts(write("c", REAL + ASK + real_after)), app.parse_ts(ts(11, 0, 5)))
keep = [user(ts(9), "[from cct-reaper] cct-reaper: idle 3h, reply KEEP"), asst(ts(9, 0, 3)), tool_res(ts(9, 0, 4)), asst(ts(9, 0, 6))]
check("a KEEP reply turn is skipped the same way", app.last_msg_ts(write("d", REAL + keep)), app.parse_ts(ts(8, 1)))
check("an ordinary transcript is unchanged (newest row)", app.last_msg_ts(write("e", REAL)), app.parse_ts(ts(8, 1)))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
