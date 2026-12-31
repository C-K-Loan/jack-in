#!/usr/bin/env python3
"""The cold first /api/state took 48 s on a workstation: `_continued_in` searched every transcript back to front for a marker most files do not have (GBs, cold disk). The marker is written at the END
of a finished transcript, so only the last CONTINUED_TAIL bytes are searched. A marker buried under newer rows is superseded anyway (callers stop there), so the answer is unchanged."""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=86, cut=200)
row = lambda k: json.dumps({"type": "assistant", "timestamp": "2026-11-21T06:00:%02dZ" % (k % 60), "message": {"role": "assistant", "content": "x" * 300}}, separators=(",", ":")) + "\n"
marker = json.dumps({"type": "continued-in", "continuedInSessionId": "11111111-1111-1111-1111-111111111111", "timestamp": "2026-11-21T05:00:00Z"}, separators=(",", ":")) + "\n"
d = tempfile.mkdtemp()
def make(name, before, after):
    p = os.path.join(d, name)
    with open(p, "w") as fh:
        fh.write("".join(row(k) for k in range(before))); fh.write(marker); fh.write("".join(row(k) for k in range(after)))
    return p
check("a marker at the END of a transcript is found", (app._continued_in(make("a.jsonl", 20000, 0)) or [None])[0], "11111111-1111-1111-1111-111111111111")
check("a marker inside the tail window is found (and superseded when a newer user/assistant row follows)", (app._continued_in(make("b.jsonl", 100, 5)) or [None, None, None])[2], True)
big = make("c.jsonl", 10, int(app.CONTINUED_TAIL / 330) + 2000)
check("a marker buried under more than CONTINUED_TAIL of newer rows is not searched for (same outcome as superseded: callers stop)", app._continued_in(big), None)
nm = os.path.join(d, "d.jsonl"); open(nm, "w").write("".join(row(k) for k in range(60000)))
t = time.time(); r = app._continued_in(nm); el = time.time() - t
check("a 20 MB transcript with no marker: None, and the search touches only the tail (fast)", (r, el < 0.5), (None, True))
check("terminal() stops at a superseded marker as before", app.terminal("x", {"x": (make("e.jsonl", 10, 3), 0)})[0], "x")
check.finish()