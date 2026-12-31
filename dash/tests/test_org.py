#!/usr/bin/env python3
"""Org resolver ladder tests: tag > org folder > fleet (orgs.json) > default; never a value outside the orgs.json names (and the default). Run: python3 tests/test_org.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

import json, tempfile
tmp = tempfile.mkdtemp()
app.ORGS_FILE = os.path.join(tmp, "orgs.json")
def put_orgs(orgs): json.dump({"v": 1, "orgs": orgs}, open(app.ORGS_FILE, "w"))
put_orgs([{"org": "org-a", "fleets": ["a-fleet"], "folder": "fa"}, {"org": "org-b", "fleets": ["b-one", "b-*"]}, {"org": "org-c", "fleets": ["c*"], "folder": "fc"}])
R = app.resolve_org
AR = app.AGENT_ROOT
CASES = [
    ("tag beats folder+fleet", {"tags": ["org:ORG-B"], "cwd": f"{AR}/fa/x", "fleet": "a-fleet"}, ("org-b", "tag")),
    ("invalid tag ignored, visibly", {"tags": ["org:nonsense"], "cwd": "/tmp"}, (app.DEFAULT_ORG, "default")),
    ("org folder by cwd", {"cwd": f"{AR}/fa/proj/sub"}, ("org-a", "folder")),
    ("folder beats fleet", {"cwd": f"{AR}/fc/p", "fleet": "a-fleet"}, ("org-c", "folder")),
    ("the org folder itself, with no project, is not a hit", {"cwd": f"{AR}/fa", "fleet": "a-fleet"}, ("org-a", "fleet")),
    ("a folder-less org never matches a cwd", {"cwd": f"{AR}/org-b/p"}, (app.DEFAULT_ORG, "default")),
    ("fleet exact entry", {"fleet": "b-one"}, ("org-b", "fleet")),
    ("fleet prefix entry c*", {"fleet": "carrot"}, ("org-c", "fleet")),
    ("nothing matches -> default", {"fleet": "mystery", "cwd": "/tmp"}, (app.DEFAULT_ORG, "default")),
    ("empty row -> default", {}, (app.DEFAULT_ORG, "default")),
]
bad = 0
for label, row, (org, src) in CASES:
    o, s, d = R(row)
    ok = (o, s) == (org, src) and (o == app.DEFAULT_ORG or o in {x["org"] for x in app.load_orgs()})
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:70} -> {o}/{s}" + ("" if ok else f"  expected {org}/{src}"))
ok = "ignored invalid tag" in R({"tags": ["org:nonsense"]})[2]
bad += not ok
print(f"{'ok  ' if ok else 'FAIL'} an invalid org tag is reported in the detail, not silently dropped")
put_orgs([{"org": "org-z", "fleets": ["a-fleet"]}])
ok = R({"fleet": "a-fleet"})[:2] == ("org-z", "fleet")
bad += not ok
print(f"{'ok  ' if ok else 'FAIL'} mutation: editing orgs.json changes the answer (the file is load-bearing)")
put_orgs([])
ok = R({"fleet": "a-fleet"})[1] == "default"
bad += not ok
print(f"{'ok  ' if ok else 'FAIL'} no orgs.json entry -> the default (no built-in org list answers)")
app.ORGS_FILE = os.path.join(tmp, "missing.json")
ok = R({"fleet": "a-fleet", "tags": ["org:x"], "cwd": f"{AR}/fa/p"})[:2] == (app.DEFAULT_ORG, "default") and app.load_orgs() == [] and app.DEFAULT_ORG == "default"
bad += not ok
print(f"{'ok  ' if ok else 'FAIL'} orgs.json missing -> no crash, the neutral default org")
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
