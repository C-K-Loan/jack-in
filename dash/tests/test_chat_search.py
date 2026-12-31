#!/usr/bin/env python3
"""Search across all agents' chats: chat_search(q) scans every local agent's transcript for visible message text (not tool calls / results / thinking), newest match per agent first, snippet + hit count, bounded (2..80 chars,
newest 6 MB per file, a time budget, remote/junk rows skipped); the client shows an 'In chats' section under the name matches (debounced, >= 2 chars) and a tap opens that chat around the match. Browser arm skipped without playwright."""
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import json, os, sys, subprocess, tempfile, time
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
tmp = tempfile.mkdtemp(); REAL_HOME = os.environ.get("HOME", ""); os.environ["HOME"] = tmp
os.environ.setdefault("CCT_DASH_PORT", "8791")
import app
os.environ["HOME"] = REAL_HOME
check = _t.checker("oe", extra='arrow')
def mk(u, lines, mtime):
    p = os.path.join(tmp, u + ".jsonl")
    with open(p, "w") as fh:
        for role, txt, ts, kind in lines:
            if kind == "result":
                msg = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": txt}]}
            elif kind == "tool":
                msg = {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {"command": txt}}]}
            elif role == "user":
                msg = {"role": "user", "content": txt}
            else:
                msg = {"role": "assistant", "content": [{"type": "text", "text": txt}]}
            fh.write(json.dumps({"type": role, "timestamp": ts, "message": msg}) + "\n")
    os.utime(p, (mtime, mtime)); return p
now = time.time()
pa = mk("a" * 8 + "-0000-0000-0000-000000000001", [("user", "please ship the Alpha release", "2026-11-01T10:00:00Z", ""), ("assistant", "ok, shipping alpha now; the alpha tag is cut", "2026-11-01T10:01:00Z", ""), ("assistant", "alpha in a tool call only", "2026-11-01T10:02:00Z", "tool"), ("user", "alpha in a tool result only", "2026-11-01T10:03:00Z", "result")], now - 100)
pb = mk("b" * 8 + "-0000-0000-0000-000000000002", [("user", "unrelated", "2026-11-02T10:00:00Z", ""), ("assistant", "the ALPHA build is green", "2026-11-02T10:05:00Z", "")], now - 50)
pc = mk("c" * 8 + "-0000-0000-0000-000000000003", [("user", "nothing here", "2026-11-03T10:00:00Z", "")], now)
pq = mk("d" * 8 + "-0000-0000-0000-000000000004", [("user", 'he said "quoted" über text', "2026-11-04T10:00:00Z", "")], now - 10)
UA, UB, UC, UQ = (os.path.basename(x)[:-6] for x in (pa, pb, pc, pq))
app.known_rows = lambda: {"a-one": {"mapping_uuid": UA, "engine": "claude", "fleet": "alpha"}, "b-two": {"mapping_uuid": UB, "engine": "claude"}, "c-three": {"mapping_uuid": UC, "engine": "claude"},
                          "q-four": {"mapping_uuid": UQ, "engine": "claude"}, "r-remote": {"mapping_uuid": UA, "engine": "claude", "remote": "h"}, "j-junk": {"mapping_uuid": UA, "engine": "claude", "junk": True}}
app.tmux_sessions = lambda: {}
app.transcript_index_cached = lambda: {UA: [pa], UB: [pb], UC: [pc], UQ: [pq]}
code, j = app.chat_search("alpha")
names = [r["name"] for r in j["results"]]
check("finds the agents whose chat contains the text, case-insensitive, newest first", code == 200 and names == ["b-two", "a-one"], (code, names))
check("remote and junk rows are not searched", "r-remote" not in names and "j-junk" not in names)
a = next(r for r in j["results"] if r["name"] == "a-one")
check("hit count = messages that contain it (tool calls do not count): a-one has 2", a["count"] == 2, a)
check("snippet is the NEWEST matching message, with its role and epoch ts", "alpha tag" in a["text"] and a["role"] == "assistant" and a["ts"] > 1.7e9 and a["fleet"] == "alpha", a)
check("an agent without the text is absent (c-three)", "c-three" not in names)
code, j = app.chat_search('"quoted" über')
check("quotes and non-ascii match (JSON-escaped bytes prefilter)", code == 200 and [r["name"] for r in j["results"]] == ["q-four"], j)
check("too short / too long is a 400", app.chat_search("a")[0] == 400 and app.chat_search("x" * 81)[0] == 400 and app.chat_search("   ")[0] == 400)
check("no match -> empty list, not an error", app.chat_search("zzzzqq")[1]["results"] == [])
app.SEARCH_BUDGET_S = -1
j = app.chat_search("alpha")[1]
check("an exhausted time budget returns partial=true", j["partial"] is True and j["searched"] == 0, j)
app.SEARCH_BUDGET_S = 4.0
app.SEARCH_TAIL = 200
j = app.chat_search("please ship")[1]
check("only the newest SEARCH_TAIL bytes of a file are searched (old match out of range)", j["results"] == [], j)
app.SEARCH_TAIL = 6 * 1024 * 1024
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser arm: no playwright"); sys.exit(1 if check.bad else 0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = f"http://127.0.0.1:{PORT}"
try:
    import urllib.request
    for _ in range(60):
        try: urllib.request.urlopen(B + "/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    errs, calls = [], []
    def run(pg, label, phone):
        names, chat_urls = [], []
        def srch(r):
            q = r.request.url.split("q=")[-1]; calls.append(q)
            nm = names[0]
            r.fulfill(status=200, content_type="application/json", body=json.dumps({"q": q, "partial": False, "searched": 3, "results": [{"name": nm, "count": 3, "text": "…we should ship the alpha release", "role": "assistant", "ts": 1780000000, "fleet": ""}, {"name": "ghost-agent-x", "count": 1, "text": "alpha alpha", "role": "user", "ts": 1780000001, "fleet": ""}]}))
        pg.route("**/api/chat-search*", srch)
        pg.route("**/api/chat*", lambda r: r.fallback() if "chat-search" in r.request.url else (chat_urls.append(r.request.url), r.fulfill(status=200, content_type="application/json", body=json.dumps({"name": "x", "engine": "claude", "live": True, "can_send": True, "state": None, "source": "transcript", "file": "f", "rolled": False, "mtime": 1, "rev": "r", "token": "t", "items": [], "more": False, "capped": False, "limit": 150, "live_now": None}))))
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
        names.extend(pg.evaluate("rows.filter(r=>!r.junk).slice(0,1).map(r=>r.name)"))
        if phone: pg.evaluate("DK.pdash=false;dkRender();dkSearchOpen(true)")   # (the phone search field opens from the header icon)
        else: pg.evaluate("dkSearchOpen(true)")
        pg.wait_for_selector("#dock .dksi"); pg.fill("#dock .dksi", "a"); pg.wait_for_timeout(700)
        check(f"{label}: one character does not search the chats", calls == [] and pg.evaluate("!document.querySelector('#dock .dkcsh')"), calls)
        pg.fill("#dock .dksi", "alpha")
        try: pg.wait_for_selector("#dock .dkrow.cs", timeout=8000)
        except Exception: check(f"{label}: the 'In chats' section appears", False, "timeout"); return
        check(f"{label}: 'In chats' section shows the hit (agents the dash does not know are dropped), with the match marked", pg.evaluate("document.querySelectorAll('#dock .dkrow.cs').length") == 1 and pg.evaluate("((document.querySelector('#dock .dkrow.cs mark')||{}).textContent||'').toLowerCase()") == "alpha" and "3 hits" in pg.evaluate("document.querySelector('#dock .dkrow.cs').textContent"))
        pg.fill("#dock .dksi", "alpb"); pg.fill("#dock .dksi", "alpbe"); pg.wait_for_timeout(1000)
        check(f"{label}: typing is debounced (a burst makes ONE request, for the settled query only)", calls == ["alpha", "alpbe"], calls)
        pg.click("#dock .dkrow.cs")
        pg.wait_for_selector(".cw.full", timeout=15000)
        pg.wait_for_timeout(500)
        check(f"{label}: a tap opens that agent's chat AROUND the matching message (anchor = its ts)", any("anchor=1780000000" in u for u in chat_urls), chat_urls[-3:])
        pg.close()
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_context(viewport={"width": 1300, "height": 900}).new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        run(pg, "desktop", False); b.close(); calls.clear()
        b = p.webkit.launch(); pg = b.new_context(**p.devices["iPhone 15"]).new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        run(pg, "iPhone 15", True)
        check("no page errors", not page_errors(errs), page_errors(errs)[:3]); b.close()
finally:
    srv.terminate()
check.finish()