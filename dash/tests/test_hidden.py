#!/usr/bin/env python3
"""Hidden config (spec s9): read from the "hidden" block of orgs.json, no write path. Run: python3 tests/test_hidden.py"""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, json
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:66} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
d = tempfile.mkdtemp(); app.ORGS_FILE = os.path.join(d, "o.json")
check("missing file -> nothing hidden", app.load_hidden_cfg(), {"fleets": [], "agent_prefixes": []})
open(app.ORGS_FILE, "w").write("{{{"); check("unreadable file -> nothing hidden", app.load_hidden_cfg(), {"fleets": [], "agent_prefixes": []})
open(app.ORGS_FILE, "w").write(json.dumps({"v": 1, "orgs": [], "hidden": {"fleets": ["org-b-sandbox", "org-x", 5, "", " "], "agent_prefixes": ["demo-run", None, "x" * 300], "extra": 1}}))
h = app.load_hidden_cfg()
check("fleets cleaned", h["fleets"], ["org-b-sandbox", "org-x"]); check("prefixes cleaned and clamped", h["agent_prefixes"], ["demo-run", "x" * 100])
open(app.ORGS_FILE, "w").write(json.dumps({"v": 1, "hidden": ["not", "a", "dict"]})); check("odd shape -> nothing hidden", app.load_hidden_cfg(), {"fleets": [], "agent_prefixes": []})
open(app.ORGS_FILE, "w").write(json.dumps({"v": 2, "hidden": {"fleets": ["a"]}})); check("other schema version ignored", app.load_hidden_cfg(), {"fleets": [], "agent_prefixes": []})
app.HIDDEN_FILE = os.path.join(d, "clicks.json")
check("click store: hide, idempotent, unhide", (app.set_hidden("hide", "fleet:x")[0], app.set_hidden("hide", "fleet:x")[1]["hidden"], app.set_hidden("unhide", "fleet:x")[1]["hidden"]), (200, ["fleet:x"], []))
for k in ("", "fleet:", "x:y", "fleet:a b", "fleet:a\x00", "fleet:" + "x" * 300, None, 5):
    check(f"bad click key {k!r:.20} refused", app.set_hidden("hide", k)[0], 400)
open(app.HIDDEN_FILE, "w").write(json.dumps({"v": 1, "hidden": ["fleet:ok", 5, "bad key", "agent:x"]})); check("junk in the click store is skipped", app.load_hidden(), ["fleet:ok", "agent:x"])
open(app.ORGS_FILE, "w").write(json.dumps({"v": 1, "orgs": [{"org": "A", "fleets": ["org-a", "org-b-sandbox*", "a*b", "*"]}]}))
check("org fleets: exact names, one trailing * glob kept, junk dropped", app.load_orgs()[0]["fleets"], ["org-a", "org-b-sandbox*"])
html0 = page_source()
check("fleet match is exact unless a trailing *", ('p.endsWith("*")?f.startsWith(p.slice(0,-1)):f===p' in html0, "f.startsWith(p))" in html0.split("const fleetHiddenRaw")[1][:80]), (True, False))
html = page_source()
import re
labels = [m.lower() for m in re.findall(r"<button[^>]*>([^<$]*)</button>", html)]
check("no text-labelled hide/unhide button anywhere (only the tiny far-right control, glyph only)", [l for l in labels if "hide" in l], [])
check("one minimal control: x / unhide arrow, no label", ('class="hidex' in html, ">×</button>" in html, "↺</button>" in html), (True, True, True))
check("union of config + click hides, one render path for all views", ("fleetCfgHidden(f)||HIDK.has" in html, "hx(" in html and html.count('hx("')==3), (True, True))
check("safety rule present: hidden fleets' needs counted + hint line", ("hidden fleets with open needs" in html, "hfl.forEach(x=>{needs+=x.n})" in html), (True, True))
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
