#!/usr/bin/env python3
"""An agent with an engine flag (`cct engine-args`, Remote Control) carries the mark in its dash row."""
import _bootstrap  # noqa: F401 -- isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
tmp = tempfile.mkdtemp(); os.environ["HOME"] = os.path.join(tmp, "home")
maps = os.path.join(tmp, "maps"); os.makedirs(os.path.join(maps, "ids")); app.MAP_DIR = maps
for name, extra in (("voice", {"engine_args": {"flag": "--remote-control"}}), ("plain", {}), ("cleared", {"engine_args": {}})):
    json.dump({"engine": "claude", "cwd": "/tmp", "uuid": "", "tags": ["mine"], **extra}, open(os.path.join(maps, f"{name}.json"), "w"))
app.tmux_sessions = lambda: {}
app.resolve_org = lambda row: ("org", "", "")
app._remote_rows_once = lambda *a, **k: []
tags = {r["name"]: r["tags"] for r in app.collect()["rows"]}
check("the mark is added to the tags of the agent with the flag, and to no other", tags == {"voice": ["mine", "remote-control"], "plain": ["mine"], "cleared": ["mine"]}, tags)
sys.exit(1 if bad else 0)
