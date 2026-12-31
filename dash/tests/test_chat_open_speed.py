#!/usr/bin/env python3
"""Browser test of the fast chat open (USER 12-24) on an iPhone viewport: the first request is the short page and goes out before the chat is built,
the usual window follows, a chat already seen paints BEFORE the server answers, and older lines still load. The bound is generous on purpose (a loaded
box); the measured numbers are printed, and tests/_chatbench.py is the throttled bench. Run: python3 tests/test_chat_open_speed.py"""

import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import _chatbench, _chatgen
import _t
import json, os, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault(
    "PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.cache/ms-playwright")
)  # fixture.serve moves HOME
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright")
    sys.exit(0)

check = _t.checker("oe", extra="repr")
tmp = tempfile.mkdtemp(prefix="chatspeed-")
path = f"{tmp}/t.jsonl"
_chatgen.write(path, 3_000_000, 1300)
base, app, stop = _chatbench.serve(path)
NAME = _chatbench.NAME
COUNT = "CH.get(%r).items.length" % NAME

with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx, pg = _chatbench.phone(p, browser, base, throttle=False)
    asked = []
    pg.on(
        "request",
        lambda r: asked.append(r.url.split("/api/chat?")[1]) if "/api/chat?" in r.url else None,
    )
    pg.goto(base + "/")
    _chatbench.ready(pg)
    pg.evaluate(
        "window.__siv=[];const siv=Element.prototype.scrollIntoView;Element.prototype.scrollIntoView=function(o){__siv.push(''+(this.className||''));siv.call(this,o)}"
    )
    ms = pg.evaluate(_chatbench.OPEN, NAME)
    print(f"tap -> newest messages: {ms:.0f} ms (unthrottled)")
    check("a first open paints the newest messages (generous bound)", ms < 30000, ms)
    check("the first request is the short page", asked[:1] == [f"name={NAME}&first=1"], asked)
    pg.wait_for_function(COUNT + "===150", timeout=30000)
    check(
        "then the usual window of 150 arrives",
        [a for a in asked if "first" not in a][:1] == [f"name={NAME}"],
        asked,
    )
    check("the reader stays at the newest message", pg.evaluate(_chatbench.PAINTED))
    check(
        "a full-screen open forces no scroll to the chat (it held the first paint of a phone)",
        [c for c in pg.evaluate("__siv") if c.startswith("cw")] == [],
        pg.evaluate("__siv"),
    )
    scrolled = pg.evaluate(
        """()=>new Promise(done=>{__siv.length=0;const chat=cls=>{const e=document.createElement("div");e.className=cls;document.body.appendChild(e);return{tr:{querySelector:()=>e},live:false,e}};
        const a=chat("cw inline"),b=chat("cw full");focusChat(a);focusChat(b);requestAnimationFrame(()=>requestAnimationFrame(()=>{a.e.remove();b.e.remove();done(__siv.slice())}))})"""
    )
    check("a chat that is not full-screen is still scrolled to", scrolled == ["cw inline"], scrolled)
    pg.evaluate("CH.get(%r).log.scrollTop=0" % NAME)
    pg.wait_for_function(COUNT + "===350", timeout=30000)
    check(
        "scrolling to the top loads older messages (the cursor)",
        any("limit=350" in a for a in asked),
        asked,
    )

    _chatbench.close_chat(pg)
    held = []
    pg.route("**/api/chat?*", lambda r: held.append(r))  # the server does not answer
    ms = pg.evaluate(_chatbench.OPEN, NAME)
    print(f"opened again -> messages from the page's own cache: {ms:.0f} ms")
    check(
        "a chat seen before paints with no answer from the server",
        pg.evaluate(COUNT) == app.CHAT_N_FIRST,
        pg.evaluate(COUNT),
    )
    for r in held:
        r.continue_()
    pg.unroute("**/api/chat?*")
    pg.wait_for_function(COUNT + "===150", timeout=30000)
    check("... and the answer brings the full window", True)

    _chatbench.close_chat(pg)
    was = app.dashprivate.is_private_row
    app.dashprivate.is_private_row = lambda r: True
    pg.evaluate(
        _chatbench.OPEN.replace(
            _chatbench.PAINTED,
            "CH.get(name)&&CH.get(name).seen&&!CH.get(name).loading&&!SNAP.has(name)",
        ),
        NAME,
    )
    check(
        "a chat that turned private drops its cached lines",
        pg.evaluate("SNAP.size") == 0,
        pg.evaluate("[...SNAP.keys()]"),
    )
    app.dashprivate.is_private_row = was
    # a table render formats every row: no toLocale* call (each builds a formatter), and the same text as those would give
    got = pg.evaluate(
        """()=>{const n=[0],P=[[Number.prototype,"toLocaleString"],[Date.prototype,"toLocaleString"],[Date.prototype,"toLocaleTimeString"]],was=P.map(([o,k])=>o[k]);
        const r=rows[0];r.tx_bytes=1234567;r.msg_ts=1700000000;r.tx_mtime=1700009999;SUMM[r.name]={summary:"s",updated_at:"2026-11-01T14:05:00Z"};
        const want=[(1234567).toLocaleString()+" bytes","last message "+new Date(1700000000000).toLocaleString(),", written "+new Date("2026-11-01T14:05:00Z").toLocaleTimeString([],{hour:"2-digit",minute:"2-digit",hour12:false})];
        P.forEach(([o,k],i)=>o[k]=function(...a){n[0]++;return was[i].apply(this,a)});
        const have=[tokCell(r),ageCell(r),summaryTip(r)];P.forEach(([o,k],i)=>o[k]=was[i]);
        return{calls:n[0],missing:want.filter((w,i)=>!have[i].includes(w)),have}}"""
    )
    check("a table row calls no toLocale* formatter", got["calls"] == 0, got["calls"])
    check("its numbers and times read as before", got["missing"] == [], got)
    ctx.close()

    ctx, pg = _chatbench.phone(p, browser, base, throttle=False)
    order = []
    pg.on(
        "request",
        lambda r: order.append(
            r.url.split(base)[1].split("?")[0] + ("?first" if "first=1" in r.url else "")
        ),
    )
    pg.goto(f"{base}/#chat={NAME}")
    pg.wait_for_function(_chatbench.PAINTED, timeout=60000)
    check(
        "a #chat= address asks for its messages beside the fleet list, once",
        order.count("/api/chat?first") == 1
        and order.index("/api/chat?first") < order.index("/api/sessions"),
        order,
    )
    check(
        "a cold #chat= load builds no table rows behind the chat but its own",
        pg.evaluate("RC.size===document.querySelectorAll('#tb tr.row').length&&RC.size<4"),   # RC: every row element ever built
        pg.evaluate("[RC.size,rows.length]"),
    )
    pg.evaluate("document.querySelector('.cw.full [data-a=close]').click()")
    pg.wait_for_function("!document.querySelector('.cw.full')&&document.querySelectorAll('#tb tr.row').length>3", timeout=30000)
    check("closing it brings the list back", True)
    ctx.close()
    # the cold-load preview (index.html #boot): the app's script is HELD, so only the inline script can have drawn what is on screen
    with open(path, "a") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "x",
                    "timestamp": "2026-11-02T00:00:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": "newest <img src=x onerror=window.__pwn=1> line",
                            }
                        ],
                    },
                }
            )
            + "\n"
        )

    def held_page(phone=True):
        if phone:
            ctx, pg = _chatbench.phone(p, browser, base, throttle=False)
        else:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            pg = ctx.new_page()
        held = []
        pg.route("**/assets/*.js", lambda r: held.append(r))
        pg.goto(f"{base}/#chat={NAME}", wait_until="commit")
        return ctx, pg, held

    def release(pg, held):
        for r in held:
            r.continue_()
        pg.unroute("**/assets/*.js")

    ctx, pg, held = held_page()
    pg.wait_for_selector("#bootchat", timeout=60000)
    text = pg.inner_text("#bootchat")
    check(
        "a cold #chat= load shows the newest message before the app has run",
        "newest <img" in text,
        text[-200:],
    )
    check(
        "... as plain text: markup in a message is never run",
        pg.evaluate("!window.__pwn&&!document.querySelector('#bootchat img')"),
    )
    release(pg, held)
    pg.wait_for_function(
        _chatbench.PAINTED + "&&!document.querySelector('#bootchat')", timeout=60000
    )
    check("the real chat replaces the preview", True)
    ctx.close()

    ctx, pg, held = held_page()
    pg.wait_for_selector("#bootchat button", timeout=60000)
    pg.click("#bootchat button")
    release(pg, held)
    _chatbench.ready(pg)
    pg.wait_for_timeout(1000)
    check(
        "back on the preview: it goes and no chat opens",
        pg.evaluate(
            "!location.hash&&!document.querySelector('#bootchat')&&!document.querySelector('.cw.full')"
        ),
    )
    ctx.close()

    for label, phone, private in (
        ("a private chat has no preview", True, True),
        ("a desktop window has no preview", False, False),
    ):
        if private:
            app.dashprivate.is_private_row = lambda r: True
        ctx, pg, held = held_page(phone)
        pg.wait_for_timeout(1500)
        check(label, pg.evaluate("!document.querySelector('#bootchat')"))
        release(pg, held)
        app.dashprivate.is_private_row = was
        ctx.close()
    browser.close()
stop()
check.finish()
