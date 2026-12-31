#!/usr/bin/env python3
"""Plain-language rule (issue #117 comment): the agent-status bullet + FLEET REPORT bullet of CCT-AGENT-PROMPT.md and NUDGE_TEXT demand WHAT+WHY in everyday words with refs
(#NN, shas, paths) only as a trailing suffix; the dash dims those trailing refs (refSplit / .refs) in the Working-on column and in lane/roadmap cells. Browser arm skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")
PROMPT = os.path.join(D, "CCT-AGENT-PROMPT.md")  # not in every tree
if os.path.exists(PROMPT):
    doc = open(PROMPT).read()
    st = next(l for l in doc.splitlines() if l.startswith("- State, at the END OF EVERY TURN"))
    fr = next(l for l in doc.splitlines() if l.startswith("- FLEET REPORT file"))
    check("agent-status bullet demands plain language, refs as trailing suffix", "PLAIN LANGUAGE" in st and "trailing suffix" in st and "dims them" in st, st[:200])
    check("FLEET REPORT bullet extends the standard to lane doing lines", "doing" in fr and "trailing suffix" in fr and "plain language" in fr, fr[-300:])
else:
    print("note: no CCT-AGENT-PROMPT.md in this tree, so its bullets are not checked")
check("NUDGE_TEXT is the ONE-line stale-status nudge (the plain-language rules live in the agent prompt, not repeated in every nudge)", "\n" not in app.NUDGE_TEXT and len(app.NUDGE_TEXT) < 100 and "cct fleet-report set" in app.NUDGE_TEXT)
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: playwright not installed"); sys.exit(1 if bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_selector("#atab tr.row")
        sp = lambda t: pg.evaluate("t=>refSplit(t)", t)
        cases = [
            ("Un-stick dead-host sends so they stop hanging (#23, PR #34)", ("Un-stick dead-host sends so they stop hanging", "(#23, PR #34)")),
            ("Fix the signing flow 3cbd1da dash/app.py", ("Fix the signing flow", "3cbd1da dash/app.py")),
            ("Ship the report templates tab #114", ("Ship the report templates tab", "#114")),
            ("fix #23 and #24", ("fix", "#23 and #24")),
            ("#23 #24", ("#23 #24", "")),                       # all refs: left alone
            ("Plain sentence with no refs", ("Plain sentence with no refs", "")),
            ("Upgrade to v2 of the 100 percent plan", ("Upgrade to v2 of the 100 percent plan", "")),   # not refs
            ("", ("", "")),
        ]
        for text, want in cases:
            got = tuple(sp(text))
            check(f"refSplit {text[:44]!r}", got == tuple(want) or (got[0].strip(), got[1].strip()) == tuple(want), got)
        pg.evaluate("DECL['solo-helper']={...DECL['solo-helper'],text:'Making dead-host sends give up after 10s (#23, PR #34)',src:'status-file',stale:''};render()")
        time.sleep(0.4)
        html = pg.evaluate("[...document.querySelectorAll('#atab tr.row')].find(r=>r.textContent.includes('solo-helper')).querySelector('td.wo').innerHTML")
        check("agents-table Working-on dims the trailing refs", '<span class="refs">' in html and "(#23, PR #34)" in html.split('<span class="refs">')[1], html)
        check("the plain part is not dimmed", "Making dead-host sends give up after 10s" in html.split('<span class="refs">')[0], html)
        op = pg.evaluate("getComputedStyle(document.createElement('span')).opacity")
        check("no console errors", not errs, str(errs[:3]))
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
