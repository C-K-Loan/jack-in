#!/usr/bin/env python3
"""Recent chats completeness (USER 12-07): the background index of the transcripts (dash/convindex.py) and its use in /api/dock `more`. No real ssh, no real transcripts: temp files.
 * what counts as a HUMAN turn (the rule of cct/humanlog.py): typed text yes; a [from <agent>] line, a [cct-x] tag, a system notice, a tool result, isMeta no; a relay tag yes
 * the newest human turn is found reading BACKWARDS from the end (behind big tool-result lines, across the 4 MB block boundary), within a byte cap
 * the cache (path + size + mtime) persists; an unchanged file costs no read; an appended file reads ONLY the appended bytes
 * dock_payload `more`: chats with a human turn that the send-log list lacks, newest write first; recent and hidden ones are not repeated"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import convindex as ci
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
def user(text, ts, **kw): return json.dumps({"type": "user", "timestamp": ts, "uuid": ts, "message": {"role": "user", "content": text}, **kw})
def asst(ts): return json.dumps({"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}})
def tres(ts, n=100): return json.dumps({"type": "user", "timestamp": ts, "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "y" * n}]}, "toolUseResult": {"a": 1}})
E = lambda s: ci._epoch(s)
# ---- the rule
for label, text, want in (("typed", "please fix the build", True), ("agent line", "[from cct-master@host-a] do x", False), ("agent tag", "[cct-dash-cl] hi", False), ("relay", "[from user via bot] hi", True),
                          ("notice", "<task-notification>x</task-notification>", False), ("continued", "This session is being continued from a previous conversation", False),
                          ("system reminder only", "<system-reminder>x</system-reminder>", False), ("pasted", "<pasted_content id=\"1\">hello</pasted_content id=\"1\">", True)):
    check(f"human rule: {label}", ci.is_human(text), want)
check("human rule: the human's own send", ci.is_human(f"[from {ci.chat.HUMAN_NAME}@laptop] hi"))
check("a tool result line is not a human turn", ci.human_ts_of(tres("2026-04-07T10:00:00Z")), 0.0)
_lo = ci.json.loads
def _boom(*a, **k): raise AssertionError("parsed a tool result")
ci.json.loads = _boom
try: skipped = ci.human_ts_of(tres("2026-04-07T10:00:00Z", 10_000)) == 0.0
except AssertionError: skipped = False
ci.json.loads = _lo
check("... and it is rejected WITHOUT parsing the (often huge) JSON line", skipped)
check("isMeta is not a human turn", ci.human_ts_of(user("hi", "2026-04-07T10:00:00Z", isMeta=True)), 0.0)
d = tempfile.mkdtemp(); f = os.path.join(d, "a.jsonl")
# ---- backwards scan: the newest human turn sits before a wall of tool results bigger than a block
with open(f, "w") as fh:
    fh.write(user("old", "2026-04-01T10:00:00Z") + "\n" + user("newest typed", "2026-04-07T10:00:00Z") + "\n")
    big = tres("2026-04-08T10:00:00Z", 1_000_000)
    for _ in range(6): fh.write(big + "\n" + asst("2026-04-08T10:00:01Z") + "\n")
size = os.path.getsize(f)
check("newest human turn found across several 4 MB blocks (it is 6 MB from the end)", ci.scan_tail(f, size), E("2026-04-07T10:00:00Z"))
check("... and not when the cap is smaller than the distance (0 = none within the cap)", ci.scan_tail(f, size, cap=1_000_000), 0.0)
g = os.path.join(d, "agent-only.jsonl")
open(g, "w").write(user("[from cct-master@host-a] go", "2026-05-01T10:00:00Z") + "\n" + asst("2026-05-01T10:00:02Z") + "\n")
check("a transcript with only agent traffic has no human turn", ci.scan_tail(g, os.path.getsize(g)), 0.0)
# ---- the cache
cache = os.path.join(d, "idx.json"); ix = ci.Index(cache)
done = ix.run_pass([f, g], pause=0)
check("first pass reads the files (backwards) and is complete", (done, ix.lookup(f) == E("2026-04-07T10:00:00Z"), ix.lookup(g), ix.lookup("/nope")), (True, True, 0.0, None))
ix2 = ci.Index(cache)
b0 = ix2.stats["bytes"]; ix2.run_pass([f, g], pause=0)
check("a new Index from the saved cache: unchanged files cost no read at all", (ix2.stats["bytes"] - b0, ix2.lookup(f) == E("2026-04-07T10:00:00Z")), (0, True))
with open(f, "a") as fh: fh.write(user("a later question", "2026-05-02T09:00:00Z") + "\n")
appended = os.path.getsize(f) - size
ix2.run_pass([f], pause=0)
check("an appended file reads ONLY the appended bytes and picks up the newer human turn", (ix2.stats["bytes"] - b0, ix2.lookup(f) == E("2026-05-02T09:00:00Z")), (appended, True))
# a pass is bounded
ix3 = ci.Index(os.path.join(d, "i3.json")); t = [0.0]
def clk(): t[0] += 1.0; return t[0]
check("a pass stops at its time budget and says it is not done (resumes next round)", ix3.run_pass([f, g], budget=1.5, pause=0, clock=clk), False)
# ---- /api/dock `more`
import app
app.CONV_INDEX = ix2
rowsd = {"old-chat": {"name": "old-chat", "mapping_uuid": "u1"}, "recent-chat": {"name": "recent-chat", "mapping_uuid": "u1"}, "agents-only": {"name": "agents-only", "mapping_uuid": "u2"}, "hid": {"name": "hid", "mapping_uuid": "u1"}}
app.known_rows = lambda: rowsd
app._row_paths = lambda r: {"u1": [f], "u2": [g]}.get(r.get("mapping_uuid"), [])
m = app.conv_more({"recent-chat"}, {"hid": 4_000_000_000})
check("more: the chat with a human turn the send log lacks is there; the recent one is not repeated; agent-only and hidden-since-newer are not", [x["name"] for x in m], ["old-chat"])
check("... its time is the last human turn, not the file's write time", bool(m) and m[0]["ts"] == int(ix2.lookup(f)) and m[0]["ts"] != int(os.stat(f).st_mtime))
sys.exit(1 if bad else 0)
