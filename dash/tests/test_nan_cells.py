#!/usr/bin/env python3
"""No NaN / undefined / bare '?' / '...' in the dash for sparse rows: a counts block without totals, rows without flags, remote and unreachable-host rows,
a session the pane poll has not classified yet, a blank declared state. Each shows a clear label instead."""

from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request, json, re

D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)

PORT = free_port()
srv = subprocess.Popen(
    [sys.executable, f"{D}/fixture.py", "--port", str(PORT)],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
bad = 0


def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)


BADRE = re.compile(r"NaN|undefined|\bnull\b|\[object|Infinity|Invalid Date")
try:
    for _ in range(60):
        try:
            base = json.load(
                urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1)
            )
            break
        except Exception:
            time.sleep(0.2)
    j = json.loads(json.dumps(base))
    j["counts"] = {}
    live = [r for r in j["rows"] if r["state"] == "live"]
    live[0].pop("flags")
    live[1]["flags"] = None
    j["rows"] += [
        {
            "name": "host-b2: (unreachable)",
            "engine": "",
            "cwd": "",
            "fleet": "",
            "account": "",
            "tags": [],
            "model": "",
            "state": "dormant",
            "flags": ["host did not answer `cct top --json` over ssh"],
            "loc": "linux/host-b2",
            "remote": True,
            "junk": False,
            "org": "",
            "org_source": "",
            "org_detail": "",
        },
        {
            "name": "fresh-claude",
            "engine": "claude",
            "cwd": "/x",
            "fleet": "",
            "account": "",
            "tags": [],
            "model": "",
            "state": "live",
            "flags": [],
            "loc": "linux/host-c",
            "junk": False,
            "org": "",
            "org_source": "",
            "org_detail": "",
        },
    ]
    with sync_playwright() as p:
        br = p.chromium.launch()
        errs = []
        for lay in ("table", "cards", "tree"):
            pg = br.new_page(viewport={"width": 1400, "height": 900})
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.route(
                "**/api/sessions",
                lambda r, *_: r.fulfill(
                    status=200, content_type="application/json", body=json.dumps(j)
                ),
            )
            pg.goto(f"http://127.0.0.1:{PORT}/")
            pg.evaluate(
                f"localStorage.clear();localStorage.setItem('dashLayout','{lay}');localStorage.setItem('dashActive','all')"
            )
            pg.reload()
            pg.wait_for_timeout(2500)
            txt = pg.evaluate("document.body.innerText")
            check(
                f"{lay}: no NaN/undefined/null anywhere", not BADRE.search(txt), BADRE.findall(txt)
            )
            check(
                f"{lay}: header totals derived from rows when counts is empty",
                pg.inner_text("#n-total").strip() == str(len(j["rows"]))
                and "NaN" not in pg.inner_text("#n-ram"),
                (pg.inner_text("#n-total"), pg.inner_text("#n-ram")),
            )
            if lay == "table":
                check(
                    "table: unclassified live session says 'classifying', not '...'",
                    "classifying" in txt and "..." not in pg.inner_text("#tb"),
                )
                check(
                    "table: unreachable host shows 'host down' for engine (a 'down' label), not '?'",
                    pg.evaluate(
                        "[...document.querySelectorAll('#tb tr')].some(t=>t.textContent.includes('unreachable')&&!!t.querySelector('td span.nil[title^=\"host down: it did not\"]'))"
                    )
                    and not pg.evaluate(
                        "[...document.querySelectorAll('#tb td')].some(t=>t.textContent.trim()==='?')"
                    ),
                )
            pg.close()
        check("no page errors (rows without flags used to crash the page)", not page_errors(errs), page_errors(errs))
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
