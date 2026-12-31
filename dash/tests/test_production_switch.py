#!/usr/bin/env python3
"""One explicit switch for the real dashboard: CCT_DASH_PRODUCTION=1 (prod unit, any port) / 0 (off, any port); unset = the old rule (port 8765). It gates the send queue + voice notes dir, nudges and snapshots. Each case imports the app in a fresh process."""
import _bootstrap  # isolate the host profile/DB
import json, os, subprocess, sys
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:220] + ("" if ok else f"   expected {want!r}"))
def probe(**env):
    e = {k: v for k, v in os.environ.items() if not k.startswith("CCT_DASH_")}; e.update(env)
    code = "import sys;sys.path.insert(0,%r);import app,json;print(json.dumps([app.PRODUCTION,app.SENDQ_ON,app.nudge_enabled(),bool(app.VOICE_NOTES_DIR)]))" % HERE
    return json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=e, timeout=60, cwd=HERE).stdout.strip().splitlines()[-1])
check("unset, port 8765: the real dashboard (old rule, an existing unit keeps working)", probe(CCT_DASH_PORT="8765"), [True, True, True, True])
check("unset, another port: a test instance, everything off", probe(CCT_DASH_PORT="8791"), [False, False, False, False])
check("PRODUCTION=1 on port 8775 (host-b): everything on, no per-feature overrides needed", probe(CCT_DASH_PORT="8775", CCT_DASH_PRODUCTION="1"), [True, True, True, True])
check("PRODUCTION=0 on port 8765: off whatever the port", probe(CCT_DASH_PORT="8765", CCT_DASH_PRODUCTION="0"), [False, False, False, False])
sys.exit(1 if bad else 0)
