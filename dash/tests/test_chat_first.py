#!/usr/bin/env python3
"""A big chat opens with its last messages at once (USER 12-24): `/api/chat?first=1` answers the newest CHAT_N_FIRST messages of the SAME window the
full request gives, from the END of the file. Real handler over fixture.py and a synthetic transcript. Run: python3 tests/test_chat_first.py"""

import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import _chatgen
import _t
import json, os, sys, tempfile, urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fixture

check = _t.checker("gw", width=78, cut=200, want_default=False)
base, app, stop = fixture.serve(0, freeze=False)
tmp = tempfile.mkdtemp(prefix="chatfirst-")
path = f"{tmp}/t.jsonl"
_chatgen.write(path, 4_000_000, 1800)
app.transcript_path_fresh = lambda u: path
caps, real_tail = [], app.dashchat.iter_tail_lines
app.dashchat.iter_tail_lines = lambda p, cap: (caps.append(cap), real_tail(p, cap))[1]


def get(q=""):
    with urllib.request.urlopen(f"{base}/api/chat?name=alpha-dev-1{q}", timeout=60) as r:
        return json.load(r)


short, full = get("&first=1"), get()
check(
    "first=1 answers the newest CHAT_N_FIRST messages",
    (len(short["items"]), short["limit"], short["more"]),
    (app.CHAT_N_FIRST, app.CHAT_N_FIRST, True),
)
check(
    "... and they are exactly the last ones of the usual window",
    short["items"],
    full["items"][-app.CHAT_N_FIRST :],
)
check(
    "the usual window is unchanged: 150 messages", (len(full["items"]), full["limit"]), (150, 150)
)
check("neither request read past the 2 MB tail of a 4 MB file", set(caps), {2_000_000})
older = get("&limit=350")
check(
    "the older cursor: a bigger limit ends with the same window",
    older["items"][-150:],
    full["items"],
)
check("... and reaches further back", len(older["items"]), 350)
with open(path, "a") as fh:
    fh.write(
        json.dumps(
            {
                "type": "user",
                "uuid": "grown",
                "timestamp": "2026-11-02T00:00:00Z",
                "message": {"role": "user", "content": "written while the chat is open"},
            }
        )
        + "\n"
    )
check(
    "a file that grew while open: the new message is the last of the first page",
    get("&first=1")["items"][-1]["text"],
    "written while the chat is open",
)
check(
    "... and a poll with the old token gets it too",
    get("&since=" + full["token"])["items"][-1]["text"],
    "written while the chat is open",
)

got = app.chat_payload_wait("alpha-dev-1", limit=app.CHAT_LIMIT_FIRST)
check(
    "the long-poll entry passes the first-page limit on",
    (got[0], len(got[1]["items"])),
    (200, app.CHAT_N_FIRST),
)

was = app.dashprivate.is_private_row
app.dashprivate.is_private_row = lambda r: True
priv = get("&first=1")
app.dashprivate.is_private_row = was
check(
    "a private fleet: first=1 carries no message either",
    (priv["source"], priv["items"]),
    ("private", []),
)

asked = []
app.remote_chat_payload = lambda name, r, view="", since="", limit=150: (
    asked.append(limit),
    (200, {"name": name, "items": []}),
)[1]
app.chat_payload("host-a:remote-1", limit=app.CHAT_LIMIT_FIRST)
check("a remote chat has no short first page (one ssh fetch, not two)", asked, [150])
stop()
check.finish()
