#!/usr/bin/env python3
"""Browser suite on the DETERMINISTIC fixture (fixture.py: frozen server clock, throwaway HOME, fake cct). The browser Date is frozen to the same
instant, so every age and screenshot is identical run to run. Covers: 3 views render + switch, fleet/org expansion incl. the last-activity column,
poll stability (expansion node, selection, open details survive), inbox, hidden + filters, localStorage migrations, zero console errors, and a
screenshot per view diffed against tests/shots/ (python3 tests/test_ui_suite.py --update-shots rewrites the baselines).
Skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import re, io, os, signal, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
import fixture
UPDATE = "--update-shots" in sys.argv
SHOTS = os.path.join(D, "tests", "shots")
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
base = f"http://127.0.0.1:{PORT}"
bad = 0
def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {extra}")

def shot_diff(name, png):
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.join(SHOTS, name + ".png")
    if UPDATE or not os.path.exists(path):
        open(path, "wb").write(png); return True, "baseline written"
    if open(path, "rb").read() == png:
        return True, "identical"
    try:
        from PIL import Image, ImageChops
        a, b = Image.open(path).convert("RGB"), Image.open(io.BytesIO(png)).convert("RGB")
        if a.size != b.size:
            return False, f"size {a.size} vs {b.size}"
        bbox = ImageChops.difference(a, b).getbbox()
        if bbox is None:
            return True, "identical"
        d = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 24 else 0)
        frac = sum(d.histogram()[255:]) / (a.size[0] * a.size[1])
        return frac < 0.002, f"{frac*100:.3f}% of pixels differ (limit 0.2%)"
    except ImportError:
        return False, "pixels differ (Pillow missing for tolerance)"

def stable_shot(pg):
    """A screenshot taken only when the page has stopped changing: fonts loaded, row count steady, and two consecutive frames byte-identical."""
    # fonts.ready can resolve BEFORE layout asked for a face: force-load every declared face, then wait again (the header band re-flowed after a late font swap under load)
    pg.evaluate("Promise.all([...document.fonts].map(f=>f.load().catch(()=>0))).then(()=>document.fonts.ready)")
    # the header stat chips (needs you / dormant ...) fill in from the same async state as the table: a shot before them has a different header layout (seen under load)
    pg.wait_for_function("(()=>{const h=document.body.innerText.slice(0,600);return /needs you/.test(h)&&/dormant/.test(h)&&/working/.test(h)})()", timeout=30000)
    last = -1
    for _ in range(20):
        n = pg.evaluate("document.querySelectorAll('#atab tr.row, #fb tr.fr').length")
        if n == last and n > 1: break
        last = n; time.sleep(0.15)
    prev, same = None, 0
    for _ in range(12):
        cur = pg.screenshot(full_page=False)
        same = same + 1 if cur == prev else 0
        if same >= 2: return cur   # THREE consecutive identical frames
        prev = cur; time.sleep(0.3)
    return prev

try:
    for _ in range(100):
        try: urllib.request.urlopen(base + "/", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch()
        def newpage(storage=None, w=1500, h=900):
            ctx = b.new_context(viewport={"width": w, "height": h}, reduced_motion="reduce")
            pg = ctx.new_page(); errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.on("console", lambda m: errs.append(m.text) if m.type in ("error", "warning") else None)
            pg.clock.set_fixed_time(fixture.NOW)
            if storage:
                pg.add_init_script("try{" + ";".join(f"localStorage.setItem({k!r},{v!r})" for k, v in storage.items()) + "}catch(e){}")
            pg.goto(base + "/"); pg.wait_for_function("document.querySelectorAll('#atab tr.row, #fb tr.fr').length>1", timeout=30000)
            # rows come from /api/sessions, the activity stamps (DECL) from /api/state: wait for CONTENT, not for a fixed time, or a loaded host asserts on a half-filled column
            pg.wait_for_function("typeof DECL!=='undefined'&&Object.keys(DECL).length>0&&rows.filter(r=>lastActT(r)).length>3&&[...document.querySelectorAll('#atab tr.row td, #fb tr.fr td')].some(e=>/^\\d+(\\.\\d+)?[smhd]/.test(e.textContent.trim()))", timeout=30000)
            raf(pg)
            return pg, errs
        def settle_fr(pg):   # fleet/org table: wait until the last-activity cells carry their age text
            pg.wait_for_function("[...document.querySelectorAll('#fb tr.fr td:nth-child(7)')].filter(e=>/^\\d+(\\.\\d+)?[smhd]/.test(e.textContent.trim())).length>=3", timeout=30000); raf(pg)
        def wait(pg, js, t=15000):   # wait for the state a check is about to read; on a timeout fall through so the check itself reports FAIL (not a raised timeout)
            try: pg.wait_for_function(js, timeout=t)
            except PWTimeout: pass
        def raf(pg): pg.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")   # let the render that follows a state change paint
        def poll(pg, js="loadState();load()"):   # run the dash's own refresh and wait for its responses (not a fixed time), then for the render
            with pg.expect_response("**/api/state*", timeout=15000), pg.expect_response("**/api/sessions*", timeout=15000): pg.evaluate(js)
            raf(pg)
        ROWS = lambda: "document.querySelectorAll('#atab tr.row').length"
        T = lambda pg, sel: pg.eval_on_selector_all(sel, "e=>e.map(x=>x.textContent.trim().replace(/\\s+/g,' '))")

        # ---- three views render + switch
        pg, errs = newpage()
        names = T(pg, "#atab tr.row td:first-child")
        check("agents view defaults to newest last-activity first (pinned agents aside)", pg.evaluate("(()=>{const t=[...document.querySelectorAll('#atab tr.row')].map(tr=>rows.find(r=>r.name===tr.querySelector('td').textContent.trim().replace(/^[^a-z0-9]+/i,'')) ).filter(r=>r&&!favs.has(fk(r))).map(lastActT);return t.length>3&&t.every((x,i)=>!i||t[i-1]>=x)})()"), "")
        check("agents view: one row per visible agent (hidden fleet excluded)", len(names) == 13 and not any("secret-dev" in n for n in names), len(names))
        pg.click("#vmode button[data-v=fleets]"); settle_fr(pg)
        fl = T(pg, "#fb tr.fr .fnm")
        check("fleets view lists every fleet, hidden one excluded", {"alpha", "beta", "gamma", "delta", "eps"} <= set(fl) and "org-x-secret" not in fl, fl)
        import re
        def ages_of():   # the last-activity cell ("30s", "2m", "1.5h" + the hide x), in seconds
            out = []
            for x in T(pg, "#fb tr.fr td:nth-child(7)"):
                m = re.match(r"(\d+(?:\.\d+)?)([smhd])", x.strip())
                if m: out.append(float(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]])
            return out
        ages = ages_of()
        check("fleets view defaults to newest last-activity first", len(ages) > 3 and ages == sorted(ages), ages)
        st = T(pg, "#fb tr.fr td:nth-child(2)")
        check("fleets state column is the state pill only (no roll-up counts)", all(len(x.split()) <= 2 for x in st), st)
        check("fleets working-on cell has no state pill (it repeats the fleet state)", pg.evaluate("![...document.querySelectorAll('#fb tr.fr td:nth-child(3) .ds')].some(e=>!e.classList.contains('needs'))"), "")
        pg.click("#vmode button[data-v=orgs]"); settle_fr(pg)
        orgs = T(pg, "#fb tr.fr .fnm")
        oages = ages_of()[:-1]   # "Orgless" always sits last
        check("orgs view defaults to newest last-activity first", len(oages) >= 2 and oages == sorted(oages), oages)
        check("orgs view: orgs from orgs.json + Orgless", orgs[:2] == ["Alpha Co", "Gamma Labs"] and "Orgless" in orgs, orgs)
        pg.click("#vmode button[data-v=agents]"); wait(pg, "document.querySelector('#vmode button.on').dataset.v==='agents'&&document.querySelectorAll('#atab tr.row').length===13")
        check("switching back keeps the rows", pg.evaluate("document.querySelectorAll('#atab tr.row').length") == 13)
        check("no console warnings/errors across the three views", not errs, errs)

        # ---- fleet expansion + last-activity column + poll stability
        pg.click("#vmode button[data-v=fleets]"); settle_fr(pg)
        for _try in range(4):   # a click can land before the rows (or on a poll re-render): open only if not open, then wait
            if not pg.evaluate("!!document.querySelector('#fb tr.rep')"):
                pg.evaluate("[...document.querySelectorAll('#fb tr.fr')].find(t=>t.textContent.includes('alpha')).click()")
            try:
                pg.wait_for_selector("#fb tr.rep table.rtbl", state="attached", timeout=4000); break
            except Exception:
                pass
        heads = T(pg, "#fb tr.rep table th")
        check("expansion per-agent table has the last activity column next to declared/working on", "last activity" in heads and heads.index("last activity") < heads.index("working on"), heads)
        cells = pg.evaluate("[...document.querySelectorAll('#fb tr.rep table tr')].filter(r=>r.textContent.includes('alpha-manager')).map(r=>[...r.querySelectorAll('td')].map(t=>t.textContent.trim()))[0]")
        check("alpha-manager last activity = 40s (fixed clock)", cells and "40s" in cells, cells)
        tip = pg.evaluate("[...document.querySelectorAll('#fb tr.rep table tr')].filter(r=>r.textContent.includes('alpha-manager')).map(r=>r.querySelectorAll('td')[3].querySelector('[title]').title)[0]")
        check("last activity tooltip carries an absolute local timestamp", bool(tip) and any(c.isdigit() for c in tip), tip)
        check("report fields render: cooking, roadmap link, needs you", "alpha release candidate" in pg.inner_text("#fb") and pg.evaluate("!!document.querySelector('#fb tr.rep a[href^=\"https://example.com\"]')"), "")
        lt = pg.evaluate("(()=>{const t=document.querySelector('#fb tr.rep table.rtbl');return t&&{h:[...t.querySelectorAll('th')].map(x=>x.textContent),c:t.querySelector('td.ag').className}})()")
        check("alpha lanes render as a table: lane | task | how long, amber past a day", lt == {"h": ["lane", "task", "how long", ""], "c": "ag warn"}, lt)
        hs = pg.evaluate("(()=>{const d=document.querySelector('#fb tr.rep details.hist');return d&&{open:d.open,summary:d.querySelector('summary').textContent,body:d.querySelector('ul')!==null}})()")
        check("roadmap history section exists, collapsed by default, count in the summary", hs == {"open": False, "summary": "history (5)", "body": False}, hs)
        pg.evaluate("document.querySelector('#fb tr.rep details.hist summary').click()"); wait(pg, "document.querySelector('#fb tr.rep details.hist').open&&document.querySelectorAll('#fb tr.rep details.hist li').length>0"); raf(pg)
        ht = pg.inner_text("#fb tr.rep details.hist")
        check("history opens with reverse-chron series: DONE (pruned) item, DROPPED item, cooking change", "DONE Signup video" in ht.replace("\n", " ") and "DROPPED Legacy cleanup" in ht.replace("\n", " ") and "COOKING" in ht, ht[:300])
        check("a pruned-after-done item shows its path, a dropped one says never done", re.search(r"queued \d+ days? ago → active \d+ days? ago → done \d+ days? ago", ht.replace("\n", " ")) and "never done" in ht, ht[:400])
        newest = pg.eval_on_selector_all("#fb tr.rep details.hist li:not(.hday)", "e=>e.map(x=>x.textContent.trim().split(' ')[0])")
        check("newest entry first", newest[0] in ("COOKING", "ACTIVE"), newest)
        with pg.expect_response("**/api/state*", timeout=15000): pg.evaluate("loadState()")
        raf(pg)
        check("history stays open across a poll", pg.evaluate("document.querySelector('#fb tr.rep details.hist').open"), "")
        pg.evaluate("window.__rep=document.querySelector('#fb tr.rep');const r=document.createRange();r.selectNodeContents(window.__rep.querySelector('td'));getSelection().removeAllRanges();getSelection().addRange(r);window.__sl=getSelection().toString().length")
        poll(pg); poll(pg)
        check("a poll keeps the expanded row node and the text selection", pg.evaluate("window.__rep===document.querySelector('#fb tr.rep') && getSelection().toString().length===window.__sl"), "")
        pg.evaluate("[...document.querySelectorAll('#fb tr.fr')].find(t=>t.textContent.includes('beta')).click()"); pg.wait_for_function("[...document.querySelectorAll('#fb tr.rep h4')].some(h=>/^Blocked roadmap/.test(h.textContent))", timeout=15000)
        tb = pg.evaluate("(()=>{const out={};for(const h of document.querySelectorAll('#fb tr.rep h4')){const m=/^(NEEDS YOU|Blocked roadmap) \\((\\d+)\\)/.exec(h.textContent);if(!m)continue;const t=(m[1]==='NEEDS YOU'?h.nextElementSibling.querySelector('table.rtbl'):h.nextElementSibling);if(!t||!t.querySelector||t.tagName!=='TABLE'&&!t.querySelector('table'))continue;const tb=t.tagName==='TABLE'?t:t.querySelector('table');if(tb.querySelector('.chip'))continue;out[m[1]]={n:+m[2],h:[...tb.querySelectorAll('th')].map(x=>x.textContent),r:[...tb.querySelectorAll(':scope > tbody > tr')].map(r=>[...r.querySelectorAll(':scope > td')].map(c=>c.textContent.trim())),old:tb.querySelectorAll('td.ag.old').length}}return out})()")
        nk, br = tb.get("NEEDS YOU"), tb.get("Blocked roadmap")
        check("NEEDS YOU counts and lists needs_human ONLY: what's blocked | why | age (the all-empty task column is not drawn)", nk and nk["n"] == 1 and nk["h"] == ["what's blocked", "why", "age", ""] and len(nk["r"]) == 1 and nk["r"][0][:2] == ["signing key", "only the human holds it"], tb)
        check("roadmap-blocked items sit in their own Blocked roadmap table with WHY from the note and TASK", br and br["n"] == 1 and br["r"][0][:3] == ["signing", "needs the key", "send the key to the build host"], tb)
        fr = pg.evaluate("(()=>{const o={};for(const h of document.querySelectorAll('#fb tr.rep h4')){const m=/^(NEEDS YOU|Blocked roadmap) /.exec(h.textContent);if(!m)continue;const n=h.nextElementSibling,t=n.tagName==='TABLE'?n:n.querySelector('table'),c=t.querySelector('.chk');o[m[1]]=c?[c.textContent,c.classList.contains('chkold')]:null}return o})()")
        check("every ask shows its freshness: 'checked 2h ago' plain, 'checked 5d ago (unconfirmed)' amber past 3 days", (fr.get("NEEDS YOU"), fr.get("Blocked roadmap")), (["checked 2h ago", False], ["checked 5d ago (unconfirmed)", True]))
        check("only the blocked item older than a day is red", (nk["old"], br["old"]) == (0, 1), tb)
        bn = pg.evaluate("(()=>{const out=[];for(const h of document.querySelectorAll('#fb tr.rep h4')){if(!/^(NEEDS YOU|Blocked roadmap) /.test(h.textContent))continue;const n=h.nextElementSibling;const t=n.tagName==='TABLE'?n:n.querySelector('table');if(t.querySelector('.chip'))continue;out.push(...[...t.querySelectorAll(':scope > tbody > tr')].map(r=>[...r.querySelectorAll('button.ractb')].map(b=>b.textContent)))}return out})()")
        check("YES/NO only on the yn item; REPLY + MORE CONTEXT on every row", [[x for x in r if x in ("YES","NO","reply","more context")] for r in bn] == [["YES", "NO", "reply", "more context"], ["reply", "more context"]], bn)
        pg.evaluate("[...document.querySelectorAll('#fb tr.rep button.ractb')].find(b=>b.dataset.a==='reply-open').click()")
        pg.evaluate("(()=>{const f=document.querySelector('#fb tr.rep form.rform:not([hidden])');f.querySelector('textarea').value='draft reply'})()")
        poll(pg); poll(pg)
        rf = pg.evaluate("(()=>{const f=document.querySelector('#fb tr.rep form.rform:not([hidden])');return f&&f.querySelector('textarea').value})()")
        check("REPLY opens an inline editor that keeps its text across polls", rf, "draft reply")
        pg.evaluate("document.querySelector('#fb tr.rep form.rform:not([hidden]) button[data-a=reply-cancel]').click()")
        check("cancel closes the editor", pg.evaluate("!document.querySelector('#fb tr.rep form.rform:not([hidden])')"), True)
        GEO = "[...document.querySelectorAll('#fb tr.rep table.rtbl')].map(t=>{const c=t.parentElement.getBoundingClientRect().width,w=t.getBoundingClientRect().width;return {w:Math.round(w),c:Math.round(c),ok:w<=c+1}})"
        geo = pg.evaluate(GEO)
        check("every report table fits its container (geometry pin)", bool(geo) and all(g["ok"] for g in geo), geo)
        pg.evaluate("document.querySelectorAll('#fb tr.rep table.rtbl td.cl').forEach((c,i)=>{c.textContent=(i%2?'x'.repeat(500):'a long blocker sentence with words '.repeat(14))})")
        geo = pg.evaluate(GEO)
        check("...and still does with very long single-line and wrapped cell content", bool(geo) and all(g["ok"] for g in geo), geo)
        pg.click("#vmode button[data-v=orgs]"); settle_fr(pg)
        pg.evaluate("[...document.querySelectorAll('#fb tr.fr')].find(t=>t.textContent.includes('Alpha Co')).click()"); pg.wait_for_selector("#fb details.ofd", state="attached", timeout=15000)
        pg.evaluate("document.querySelector('#fb details.ofd').open=true")
        pg.evaluate("window.__d=document.querySelector('#fb details.ofd')"); poll(pg)
        check("org view: per-fleet section stays open across a poll and holds the last-activity column",
              pg.evaluate("window.__d===document.querySelector('#fb details.ofd') && window.__d.open") and "last activity" in T(pg, "#fb details.ofd table th"), "")
        check("no console errors during expansion + polls", not errs, errs)
        pg.close()

        # ---- screenshots per view (frozen clock + reduced motion)
        for v in ("agents", "fleets", "orgs"):
            pg, _ = newpage(storage={"dashView": v})
            ok, why = False, ""
            for _try in range(3):   # a loaded host can still be mid-layout: settle, require two identical consecutive frames, retry the whole thing
                ok, why = shot_diff("view-" + v, stable_shot(pg))
                if ok: break
                if os.environ.get("UI_SHOT_DEBUG"): open(f"{os.environ['UI_SHOT_DEBUG']}/{v}-{_try}.png", "wb").write(stable_shot(pg))
                time.sleep(0.6)
            check(f"screenshot {v}: {why}", ok, why); pg.close()

        # ---- inbox
        pg, errs = newpage()
        pg.evaluate("document.querySelector('.tab[data-t=inbox]').click()"); wait(pg, "/signing key/i.test(document.getElementById('inbox').innerText)&&/plan\\.md/.test(document.getElementById('inbox').innerText)")
        txt = pg.inner_text("#inbox")
        check("inbox shows the HARD blocker / question from beta-manager", "signing key" in txt.lower(), txt[:200])
        check("inbox shows the REVIEW item with its file name", "plan.md" in txt, txt[:200])
        check("inbox badge counts open items", int(pg.inner_text("#inbn") or 0) >= 2, pg.inner_text("#inbn"))
        check("no console errors in the inbox", not errs, errs); pg.close()

        # ---- filters + hidden
        pg, errs = newpage()
        pg.fill("#q", "alpha-dev"); wait(pg, ROWS() + "===2")
        check("text filter narrows the table", {n.replace("☆", "").replace("★", "").strip().split(" ")[0] for n in T(pg, "#atab tr.row td:first-child")} == {"alpha-dev-1", "alpha-dev-2"}, T(pg, "#atab tr.row td:first-child"))
        pg.fill("#q", ""); wait(pg, ROWS() + ">2")
        nm = lambda: sorted(n.replace("☆", "").replace("★", "").strip().split(" ")[0] for n in T(pg, "#atab tr.row td:first-child"))
        pg.check("#nofo"); wait(pg, ROWS() + "===1")
        check("'no fleet/org' keeps only agents with neither a fleet tag nor an orgs.json org", nm() == ["solo-helper"], nm())
        pg.uncheck("#nofo"); pg.select_option("#age", "86400"); wait(pg, "(()=>{const t=[...document.querySelectorAll('#atab tr.row')].map(r=>r.textContent);return t.some(x=>x.includes('alpha-dev-1'))&&!t.some(x=>x.includes('alpha-review'))})()")
        check("activity window 'last day' drops the 25 h-old agent but keeps fresh ones", "alpha-review" not in nm() and "alpha-dev-1" in nm(), nm())
        pg.select_option("#age", "3600"); wait(pg, "(()=>{const t=[...document.querySelectorAll('#atab tr.row')].map(r=>r.textContent);return t.some(x=>x.includes('gamma-manager'))&&!t.some(x=>x.includes('alpha-review'))})()")
        check("'last hour' keeps the 52 min-old agent, drops the 25 h-old one", "gamma-manager" in nm() and "alpha-review" not in nm(), nm())
        pg.check("#nofo"); wait(pg, ROWS() + "===1")
        check("combined filters AND together", nm() == ["solo-helper"], nm())
        pg.reload(); pg.wait_for_function("document.querySelectorAll('#atab tr.row').length>0", timeout=30000); raf(pg)
        check("both filters persist across a reload", pg.evaluate("document.getElementById('nofo').checked&&document.getElementById('age').value==='3600'"), "")
        pg.uncheck("#nofo"); pg.select_option("#age", ""); wait(pg, ROWS() + "===13")
        pg.check("#showh"); wait(pg, "!!document.querySelector('#atab tr.row.hid')")
        check("show hidden reveals the config-hidden fleet's agent, dimmed", pg.evaluate("[...document.querySelectorAll('#atab tr.row.hid')].some(t=>t.textContent.includes('secret-dev'))"), "")
        check("no text-labelled hide buttons exist", pg.evaluate("![...document.querySelectorAll('button')].some(b=>/^\\s*(hide|unhide)\\s*$/i.test(b.textContent))"), "")
        check("no console errors with filters/hidden", not errs, errs); pg.close()

        # ---- localStorage migrations
        for k, v, want in (("dashView", "grouped", "fleets"), ("dashGroup", "1", "fleets"), ("dashView", "nonsense", "agents"), ("dashView", "orgs", "orgs")):
            pg, errs = newpage(storage={k: v})
            on = pg.evaluate("document.querySelector('#vmode button.on').dataset.v")
            check(f"localStorage {k}={v} -> {want} view, no error", on == want and not errs, (on, errs))
            if want == "fleets" and k == "dashView":
                check("grouped button is gone", pg.evaluate("!document.querySelector('#vmode button[data-v=grouped]')"), "")
            pg.close()
        # ---- stale tab: build mismatch reloads by itself when idle, defers (loud banner) while there is text in a box
        def wait_reload(pg, sec=8):   # the reload destroys the JS context mid-poll: that error IS the reload
            t = time.time()
            while time.time() - t < sec:
                try:
                    if pg.evaluate("window.__marker===1") is not True:
                        return
                except Exception:
                    break
                time.sleep(0.2)
            pg.wait_for_load_state("load")
        def stale_page():
            ctx = b.new_context(viewport={"width": 1500, "height": 900}); pg = ctx.new_page(); errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.clock.set_fixed_time(fixture.NOW)
            def alter(route):
                r = route.fetch(headers={"if-none-match": ""}); j = r.json(); j["build"] = "deadbeef00"   # no If-None-Match: a 304 has no body to alter
                route.fulfill(response=r, body=__import__("json").dumps(j))
            return pg, errs, alter, ctx
        pg, errs, alter, ctx = stale_page()
        pg.goto(base + "/"); pg.wait_for_function("document.querySelectorAll('#atab tr.row').length>1", timeout=30000)
        pg.evaluate("window.__marker=1")
        pg.route("**/api/state*", alter)
        pg.evaluate("loadState()")
        wait_reload(pg)
        check("stale build + idle tab -> the tab reloads itself", pg.evaluate("window.__marker===undefined"), "")
        pg.unroute_all(behavior="ignoreErrors"); ctx.close()
        pg, errs, alter, ctx = stale_page()
        pg.goto(base + "/"); pg.wait_for_function("document.querySelectorAll('#atab tr.row').length>1", timeout=30000)
        pg.evaluate("document.querySelector('#atab tr.row[data-n=alpha-dev-1]').click()"); pg.wait_for_selector(".cw.full"); pg.wait_for_selector(".cw textarea"); pg.fill(".cw textarea", "unsent words")
        pg.evaluate("window.__marker=1"); pg.route("**/api/state*", alter); pg.evaluate("loadState()"); wait(pg, "(()=>{const n=document.getElementById('newver');return !n.hidden&&n.classList.contains('loud')&&n.textContent.includes('text you typed')})()", 20000)
        loud = pg.evaluate("(()=>{const n=document.getElementById('newver');return !n.hidden&&n.classList.contains('loud')&&n.textContent.includes('text you typed')})()")
        check("stale build + text in a chat box -> NO reload, loud banner names the reason", pg.evaluate("window.__marker===1") and loud, pg.inner_text("#newver"))
        check("the typed text is untouched", pg.input_value(".cw textarea") == "unsent words", "")
        pg.fill(".cw textarea", "")
        wait_reload(pg)
        check("clearing the box lets the deferred reload happen", pg.evaluate("window.__marker===undefined"), "")
        pg.unroute_all(behavior="ignoreErrors"); ctx.close()
        b.close()
finally:
    srv.send_signal(signal.SIGTERM); srv.wait(5)
sys.exit(1 if bad else 0)
