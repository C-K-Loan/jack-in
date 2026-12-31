#!/usr/bin/env python3
"""orgs.json agent_prefixes key: tolerated and cleaned by the loader. Run: python3 tests/test_orgprefix.py"""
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
open(app.ORGS_FILE, "w").write(json.dumps({"v": 1, "orgs": [{"org": "A", "fleets": ["f"], "agent_prefixes": ["employer", "", 5, "batch-run", "x" * 99]}, {"org": "B", "fleets": []}, {"org": "C", "agent_prefixes": "nope"}]}))
o = app.load_orgs()
check("prefixes cleaned (blank/non-string dropped, long clamped)", o[0]["agent_prefixes"], ["employer", "batch-run", "x" * 60])
check("absent or malformed key -> no prefixes (today's behaviour)", (o[1]["agent_prefixes"], o[2]["agent_prefixes"]), ([], []))
html = page_source()
check("client groups fleet-less sessions by prefix, fleet tag wins, first org wins", ("const orgOfR=r=>{if(r.fleet)return null;" in html, "for(const o of ORGS)if(o.prefixes.some(p=>r.name.startsWith(p)))return o.org" in html), (True, True))
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
