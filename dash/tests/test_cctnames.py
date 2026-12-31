#!/usr/bin/env python3
"""srv/cctnames.py: the human's label, its old spellings and the call agent come from cct.

With cct's file of old names (our machines) /api/v1 keeps sending the role the phone apps know; without it (the public tree) the role is `human` and the old word is nowhere in an answer.
"""
import json
import os
import subprocess
import sys

import _bootstrap  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # made-up old names

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:260] + ("" if ok else f"   expected {want!r}"))
OWN = _bootstrap.ACCOUNT / ".cct" / "config"
OWN.parent.mkdir(parents=True, exist_ok=True)
def own(text):
    OWN.write_text(text)
    from cct import display
    display._OWN.clear()   # two writes in one clock tick look like one file
def fresh():
    """srv.cctnames as a new dash loads it."""
    sys.modules.pop("srv.cctnames", None)
    from srv import cctnames
    return cctnames
root = os.path.dirname(os.path.dirname(here))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != root]
N = fresh()
check("the repo root is put on the path when it is not there", sys.path[0], root)
check("... and only once", (fresh() is not None, sys.path.count(root)), (True, 1))
own("CCT_HUMAN=alex\nCCT_CALL_NAME=ring-master\n")
check("the label and the call agent are the account's own", (N.human_name(), N.call_agent()), ("alex", "ring-master"))
os.environ["CCT_HUMAN"] = os.environ["CCT_CALL_NAME"] = "mallory"
check("the dash's environment changes neither", (N.human_name(), N.call_agent()), ("alex", "ring-master"))
del os.environ["CCT_HUMAN"], os.environ["CCT_CALL_NAME"]
own("CCT_HUMAN=alex\nCCT_CALL_NAME=alex\n")
check("a call agent with the human's name is refused: no name", N.call_agent(), "")
own("")
check("nothing set: the defaults", (N.human_name(), N.call_agent()), ("user", "call-master"))
CHILD = """
import _bootstrap, _oldnames, json, sys
sys.path[:0] = [%r, %r]
from cct import legacy
if sys.argv[1] == "without":
    legacy._read = lambda: None
import apiv1_msgs, chat
from srv import cctnames
class A:
    _iso = staticmethod(lambda ts: 0)
item = lambda role, **k: apiv1_msgs.map_item(A, {"id": "x", "ts": "", "role": role, "text": "hi", **k})
rows = [item("user"), item("peer", who="", human_cli=True), item("peer", who="web-dev"), item("assistant")]
print(json.dumps({"rows": rows, "from": chat.HUMAN_FROM, "old": cctnames.OLD_LABELS, "role": cctnames.HUMAN_ROLE}))
""" % (os.path.dirname(here), root)
def server(how):
    r = subprocess.run([sys.executable, "-c", CHILD, how], cwd=here, capture_output=True, text=True, timeout=60, check=False)
    return json.loads(r.stdout) if r.returncode == 0 else {"rows": [], "error": r.stderr[-300:]}
old = N.OLD_LABELS[0]
a, b = server("with"), server("without")
roles = lambda got: [m["role"] for m in got["rows"]]
check("with the file: today's role, also for a send from the human's shell", roles(a), [old, old, "peer", "agent"])
check("without it: `human`", roles(b), ["human", "human", "peer", "agent"])
check("... and the old word is nowhere in the answer", old in json.dumps(b), False)
check("... the old label is no human's there", (old in a["from"], old in b["from"], "user" in b["from"]), (True, False, True))
import app
check("the page knows the call agent by its name", ('const PC_AGENT="call-master",' in app.HTML, "__CALL_AGENT__" in app.HTML), (True, False))
check("... and by its former names", ("PC_OLD=" + json.dumps(list(N.legacy.names("call_names"))) + ";" in app.HTML, "__CALL_AGENT_OLD__" in app.HTML), (True, False))
check("no usable name: no former ones either, a press would move nothing", N.old_call_agents(""), "[]")
check("a plugin's chat is asked for the call agent only", app.plugin_chat("web-dev", {}, "", "", 1), None)
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
