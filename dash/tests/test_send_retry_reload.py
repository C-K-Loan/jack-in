#!/usr/bin/env python3
"""A refused send the dashboard retries, across a page reload (JANK-SIM F-A2), and 'load older' pressed while a refresh runs (F-A3). Playwright, mocked /api/send, /api/failed-sends and
/api/chat on the fixture server: nothing reaches an agent. A retried message is its own 'retrying' row and is NOT in the message box; it comes back into the box by itself only when the server
says nothing was typed (rc 2/3/6) and the box and the saved draft are empty. Run: python3 tests/test_send_retry_reload.py"""
from _fakechat import FakeChat
from _port import free_port
from _pageerr import page_errors
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import json, os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
import _check
from _check import check
A = "alpha-dev-1"
FC = FakeChat([{"id": f"id{i}", "ts": "2026-10-05T01:00:00Z", "role": "assistant", "text": f"message {i} " + "words to wrap on a screen " * 3} for i in range(400)])
ANS = {"mode": "ok", "items": []}   # what /api/failed-sends answers
SENT = []
HELD_F = []   # fetches of /api/failed-sends the test answers later


def send_route(r):
    body = json.loads(r.request.post_data)
    SENT.append(body["text"])
    r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": False, "kind": "warn", "label": "NOT delivered yet (blocked): kept", "retry_queued": True, "fs_id": f"f{len(SENT)}"}))


def failed_route(r):
    m = ANS["mode"]
    if m == "hold":
        return HELD_F.append(r)
    if m == "abort":
        return r.abort()
    if m == "500":
        return r.fulfill(status=500, content_type="application/json", body='{"items":[]}')
    r.fulfill(status=200, content_type="application/json", body="not json" if m == "broken" else json.dumps({"items": ANS["items"]}))


def rec(i, state="failed", rc=2, **kw):
    return {"id": i, "state": state, "rc": rc, "label": "NOT delivered: blocked", **kw}


def answer(*items, mode="ok"):
    ANS["mode"], ANS["items"] = mode, list(items)


def boot(pg):
    pg.wait_for_function("typeof openChat==='function'&&window.__dkReady&&rows.length>0", timeout=20000)
    pg.evaluate("n=>dockOpen(n)", A)
    pg.wait_for_function("n=>CH.get(n)&&CH.get(n).items.length>0", arg=A, timeout=15000)


def reload(pg):
    pg.reload(); boot(pg)


def box(pg):
    return pg.evaluate("n=>CH.get(n).ta.value", A)


def fill(pg, t):
    pg.evaluate("([n,t])=>{const e=CH.get(n).ta;e.value=t;e.dispatchEvent(new Event('input'));drSync(n)}", [A, t])


def send(pg, t):
    n = len(SENT)
    fill(pg, t); pg.evaluate("n=>sendChat(n)", A)
    pg.wait_for_function("([n,i])=>(CH.get(n).pend||[]).some(p=>p.rid===i)", arg=[A, f"f{n + 1}"], timeout=8000)
    return f"f{n + 1}"


def rows(pg):
    return pg.evaluate("[...document.querySelectorAll('.m.pend')].map(e=>e.textContent)")


def wait_rows(pg, frag, ms=8000):
    try:
        pg.wait_for_function("f=>[...document.querySelectorAll('.m.pend')].some(e=>e.textContent.includes(f))", arg=frag, timeout=ms); return True
    except Exception:
        return False


def stored(pg):
    return pg.evaluate("n=>rqGet(n).map(x=>x.id)", A)


def draft(pg):
    return pg.evaluate("n=>(drGet(n)||{}).t||''", A)


def press(pg, text, act):
    pg.evaluate("([t,a])=>[...document.querySelectorAll('.m.pend')].find(e=>e.textContent.includes(t)).querySelector('[data-pa='+a+']').click()", [text, act])


def fresh(pg):
    pg.evaluate("localStorage.clear()"); answer(); reload(pg)


try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); ctx = b.new_context(); errs = []
        ctx.route("**/api/chat?*", FC.route); ctx.route("**/api/send", send_route); ctx.route("**/api/failed-sends", failed_route)
        pg = ctx.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); boot(pg)

        # 1. refused, reload, no answer of any kind, then delivered
        i = send(pg, "restart the build once"); answer(rec(i, "retrying"))
        check("a retried message is a 'retrying' row, kept by id and not part of the draft", (wait_rows(pg, "retrying"), stored(pg), draft(pg), box(pg)) == (True, [i], "", ""), (rows(pg), stored(pg), draft(pg)))
        reload(pg)
        check("after a reload: the row says retrying, the box is empty", (wait_rows(pg, "retrying"), box(pg)) == (True, ""), (rows(pg), box(pg)))
        for mode in ("abort", "500", "broken"):
            answer(mode=mode); pg.wait_for_timeout(1500)
            check(f"a {mode} fetch is no answer: still retrying, box empty", ("retrying" in " ".join(rows(pg)), box(pg), stored(pg)) == (True, "", [i]), (rows(pg), box(pg)))
        answer(rec(i, "delivered", 0))
        check("delivered: the row says so, the entry is gone, the box stays empty", (wait_rows(pg, "✓ delivered"), stored(pg), box(pg), draft(pg)) == (True, [], "", ""), (rows(pg), stored(pg), box(pg)))

        # 2. two refused messages: both come back; one fills the empty box, the other keeps a button and never joins it
        fresh(pg)
        a, c = send(pg, "first words"), send(pg, "second words"); answer(rec(a, "retrying"), rec(c, "retrying"))
        reload(pg)
        check("two messages kept, two rows", (stored(pg), wait_rows(pg, "first words"), wait_rows(pg, "second words")) == ([a, c], True, True), (stored(pg), rows(pg)))
        answer(rec(a), rec(c))
        check("rc 2: 'not sent', one of them is back in the empty box", (wait_rows(pg, "✗ not sent"), wait_rows(pg, "look at the chat before") or wait_rows(pg, "Look at the chat before"), box(pg)) == (True, True, "first words"), (rows(pg), box(pg)))
        check("the other stays in its row, with its entry", (stored(pg), box(pg)) == ([c], "first words"), stored(pg))
        press(pg, "second words", "put"); pg.wait_for_timeout(200)
        check("put into the box with words in it: nothing is replaced or joined", (box(pg), stored(pg)) == ("first words", [c]), (box(pg), stored(pg)))
        fill(pg, ""); press(pg, "second words", "put"); pg.wait_for_timeout(200)
        check("put into the empty box: there, saved, forgotten by the retry store", (box(pg), draft(pg), stored(pg)) == ("second words", "second words", []), (box(pg), draft(pg), stored(pg)))

        # 3. outcomes that do not say 'nothing typed' are never put back by themselves
        for what, make in (("rc null (timeout)", lambda i: [rec(i, rc=None)]), ("a dash restart", lambda i: [rec(i, stale=True)]), ("an id a good answer no longer holds", lambda i: [])):
            fresh(pg)
            i = send(pg, "perhaps arrived"); answer(rec(i, "retrying")); reload(pg); answer(*make(i))
            check(f"{what}: 'may have arrived', box empty, button", (wait_rows(pg, "may have arrived"), box(pg), stored(pg)) == (True, "", [i]), (rows(pg), box(pg), stored(pg)))
        reload(pg)
        check("the row is still there after another reload", wait_rows(pg, "may have arrived"), rows(pg))
        press(pg, "perhaps arrived", "dismiss"); pg.wait_for_timeout(200)
        check("dismiss forgets it", (stored(pg), rows(pg), box(pg)) == ([], [], ""), (stored(pg), rows(pg)))

        # 4. superseded: forgotten, not put back
        fresh(pg)
        i = send(pg, "sent again"); answer(rec(i, "retrying")); reload(pg); answer(rec(i, "superseded"))
        check("superseded: forgotten, not in the box, no retry button", (wait_rows(pg, "replaced by a newer send"), stored(pg), box(pg), pg.evaluate("document.querySelectorAll('.m.pend [data-pa=retry]').length")) == (True, [], "", 0), (rows(pg), box(pg)))

        # 5. a box (and saved draft) with words is left alone
        fresh(pg)
        i = send(pg, "refused one"); answer(rec(i, "retrying")); fill(pg, "other words"); reload(pg); answer(rec(i))
        check("box not empty: untouched, the text stays in the row", (wait_rows(pg, "✗ not sent"), box(pg), stored(pg)) == (True, "other words", [i]), (rows(pg), box(pg)))

        # 6. a recording owns the box: decided when it is over
        fresh(pg)
        i = send(pg, "during a recording"); answer(rec(i, "retrying")); reload(pg)
        pg.evaluate("n=>{CH.get(n).liveBox=true}", A); answer(rec(i)); pg.wait_for_timeout(1500)
        check("live box: still retrying, not dropped", ("retrying" in " ".join(rows(pg)), box(pg), stored(pg)) == (True, "", [i]), (rows(pg), box(pg)))
        pg.evaluate("n=>{CH.get(n).liveBox=false}", A)
        check("after it: back in the box", wait_rows(pg, "✗ not sent") and box(pg) == "during a recording", (rows(pg), box(pg)))

        # 7. two tabs: exactly one of them gets the text
        fresh(pg)
        i = send(pg, "one copy only"); answer(rec(i, "retrying")); reload(pg)
        pg2 = ctx.new_page(); pg2.on("pageerror", lambda e: errs.append(str(e))); pg2.goto(f"http://127.0.0.1:{PORT}/"); boot(pg2)
        answer(rec(i))
        both = lambda: (wait_rows(pg, "✗ not sent"), wait_rows(pg2, "✗ not sent"), [box(pg), box(pg2)].count("one copy only"))
        got = both()
        check("two tabs: one box has it", got == (True, True, 1), (got, rows(pg), rows(pg2)))
        pg2.close()

        # 7b. closed and opened again while the answer is on its way: the old box gets nothing, the text is not lost
        fresh(pg)
        i = send(pg, "reopened meanwhile"); answer(rec(i, "retrying")); reload(pg)
        answer(mode="hold")
        for _ in range(100):
            if HELD_F: break
            pg.wait_for_timeout(50)
        pg.evaluate("n=>{window.__old=CH.get(n);leaveFull();open.delete(n);render();dockOpen(n)}", A); pg.wait_for_function("n=>CH.get(n)&&CH.get(n)!==window.__old", arg=A, timeout=8000)
        answer(rec(i))
        for r in HELD_F: r.fulfill(status=200, content_type="application/json", body=json.dumps({"items": ANS["items"]}))
        HELD_F.clear()
        check("reopened during the fetch: the text is in the new box", wait_rows(pg, "✗ not sent") and box(pg) == "reopened meanwhile", (rows(pg), box(pg), stored(pg), draft(pg)))

        # 8. text and label with HTML stay text
        fresh(pg)
        evil = "<img src=x onerror=window.__pwn=1> hi"
        i = send(pg, evil); answer(rec(i, "retrying")); reload(pg); answer(rec(i, rc=None, label="<img src=y onerror=window.__pwn=2>"))
        check("HTML in text and label is shown, not run", (wait_rows(pg, "may have arrived"), pg.evaluate("window.__pwn||0"), pg.evaluate("document.querySelectorAll('.m.pend img').length")) == (True, 0, 0), rows(pg))

        # 9. in the page that sent it: rc 2 keeps the old buttons; retry claims the entry and the draft holds the text at once
        fresh(pg)
        i = send(pg, "stay here"); answer(rec(i))
        check("same page: not sent with retry, box not touched, not in the draft", (wait_rows(pg, "✗ not sent"), box(pg), draft(pg), stored(pg)) == (True, "", "", [i]), (rows(pg), box(pg), draft(pg)))
        nxt = f"f{len(SENT) + 1}"
        answer(); press(pg, "stay here", "retry"); pg.wait_for_function("([n,i])=>(CH.get(n).pend||[]).some(p=>p.rid===i)", arg=[A, nxt], timeout=8000)
        check("retry sends it once more and keeps the new id", (SENT[-1], stored(pg)) == ("stay here", [f"f{len(SENT)}"]), (SENT[-2:], stored(pg)))
        answer(rec(f"f{len(SENT)}")); wait_rows(pg, "✗ not sent"); pg.evaluate("n=>rqPut(n,[])", A); n = len(SENT); press(pg, "stay here", "retry"); pg.wait_for_timeout(300)
        check("another tab took it: retry sends nothing", (len(SENT), "another tab has the text" in " ".join(rows(pg))) == (n, True), (len(SENT), n, rows(pg)))

        # 10. closed and reopened before the answer came; full store
        fresh(pg)
        pg.evaluate("n=>{const old=CH.get(n);drPut(n,'typed again\\n\\nkeep me');closeChat(n);CH.set(n,{pend:[],ta:{value:'typed again\\n\\nkeep me',dispatchEvent(){}}});rqTake(n,old,{rid:'z1',text:'typed again',retryT0:Date.now(),t0:Date.now()});}", A)
        got = pg.evaluate("n=>[CH.get(n).ta.value,(drGet(n)||{}).t,CH.get(n).pend.map(p=>p.rid)]", A)
        check("reopened chat: the block leaves box and draft, the row is there", got == ["keep me", "keep me", ["z1"]], got)
        full = pg.evaluate("n=>{rqPut(n,[]);const r=[];for(let k=0;k<21;k++)r.push(rqAdd(n,{rid:'k'+k,text:'t'+k,t0:1}));return [r.filter(x=>x).length,r[20]]}", A)
        check("20 per agent, the 21st is not kept", full == [20, False], full)

        # 11. load older pressed while a refresh runs (F-A3)
        fresh(pg)
        pg.wait_for_function("n=>CH.get(n).items.length===150&&CH.get(n).more", arg=A, timeout=10000)
        FC.hold_limit(150); n0 = len(FC.seen)
        pg.evaluate("n=>{const c=CH.get(n);if(c.ac)c.ac.abort();c.gen++;c.loading=false;c.holding=false;c.token='';loadChat(n)}", A)
        for _ in range(100):
            if FC.stash: break
            pg.wait_for_timeout(50)
        pg.evaluate("n=>loadOlder(n)", A)
        check("pressed during the refresh: nothing asked yet", bool(FC.stash) and not any("limit=350" in u for u in FC.seen[n0:]), FC.seen[n0:])
        FC.stash.pop().fulfill(status=200, content_type="application/json", body=FC.body(150)); FC.hold_limit(None)
        try:
            pg.wait_for_function("n=>CH.get(n).items.length===350", arg=A, timeout=8000); got = True
        except Exception:
            got = False
        check("it loads when the refresh is done", got, FC.seen[n0:])
        check("no page errors", not page_errors(errs), page_errors(errs)[:3])
        FC.release()
        pg.unroute_all(behavior="ignoreErrors"); b.close()
finally:
    srv.terminate()
print("ALL OK" if not _check.bad else f"{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
