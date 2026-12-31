#!/usr/bin/env python3
"""The home render's hot spot (M29 profile on the real 737-row map: workTip -> hhmm -> toLocaleTimeString was a third of every render): hhmm formats through ONE cached Intl.DateTimeFormat and a memo, gives the same
text as toLocaleTimeString, and an invalid time is "". Runs the page's own two lines in node."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, re, subprocess, sys, json, shutil
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
if not shutil.which("node"):
    print("skip: node not installed"); sys.exit(0)
html = page_source()
m = re.search(r"const HHMM_F=.*?\nconst hhmm=.*?\n", html, re.S)
check("the page has the cached formatter + hhmm", bool(m))
# count formatter constructions and toLocaleTimeString calls made while hhmm runs
spy = r'''
let made=0,loc=0;const _D=Intl.DateTimeFormat;Intl.DateTimeFormat=function(...a){made++;return new _D(...a)};Intl.DateTimeFormat.prototype=_D.prototype;
const _L=Date.prototype.toLocaleTimeString;Date.prototype.toLocaleTimeString=function(...a){loc++;return _L.apply(this,a)};
'''
src = spy + (m.group(0) if m else "") + r'''
const isos=["2026-11-30T12:31:14Z","2026-12-02T03:00:00Z","2026-12-02T23:59:59Z"];
made=0;loc=0;const out=[];for(let k=0;k<3000;k++)out.push(hhmm(isos[k%3]));
const m0=made,l0=loc;Date.prototype.toLocaleTimeString=_L;
const want=isos.map(i=>new Date(i).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"}));
console.log(JSON.stringify({made:m0,loc:l0,same:isos.every((i,k)=>out[k]===want[k]),bad:hhmm("not a time"),empty:hhmm("")}));
'''
r = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=30)
try:
    j = json.loads(r.stdout.strip().splitlines()[-1])
except Exception:
    j = {"err": (r.stdout + r.stderr)[-300:]}
check("3000 calls over 3 distinct times: at most ONE formatter built (the format, not a new one per call), no toLocaleTimeString", (j.get("made", 99) <= 1, j.get("loc")), (True, 0))
check("same text as toLocaleTimeString; an invalid or empty time is ''", (j.get("same"), j.get("bad"), j.get("empty")), (True, "", ""))
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
