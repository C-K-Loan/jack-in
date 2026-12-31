#!/usr/bin/env python3
"""Cards layout (Netflix-style tiles) on the deterministic fixture: the table|cards toggle, fleet/org/agent cards, the fleet profile page (URL /fleet/<name>,
back button, report actions present), the per-fleet logo override (localStorage) and the layout/logo persistence. Zero console errors. Skipped without playwright."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, subprocess, sys, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check = _t.checker("oe", extra='arrow')
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}); pg.add_init_script("document.addEventListener('DOMContentLoaded',()=>document.body.classList.add('edit'))")   # these arms use the Org/archive buttons, which show only in edit mode
        errs = []; pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None); pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_selector("#atab tr.row", timeout=15000)
        ev = pg.evaluate
        check("default layout is the table", ev("document.getElementById('cards').hidden") and not ev("document.getElementById('atab').hidden"))
        check("icon-style toggle is invisible in table layout", ev("getComputedStyle(document.getElementById('vico')).display") == "none")
        pg.click("#vmode button[data-v=fleets]"); pg.click("#vlay button[data-l=cards]"); pg.wait_for_selector("#cards .pc[data-p]")
        check("cards on: both tables hidden, grid shown", ev("document.getElementById('ftab').hidden&&document.getElementById('atab').hidden&&!document.getElementById('cards').hidden"))
        check("fleet cards: one per fleet incl. beta with its needs-human badge", ev("!!document.querySelector('#cards .pc[data-p=\"f:beta\"] .pneed')") and ev("document.querySelectorAll('#cards .pc[data-p^=\"f:\"]').length") >= 5)
        check("hard-blocked fleet card (beta) carries the red hard class, a calm one (alpha) does not", ev("document.querySelector('#cards .pc[data-p=\"f:beta\"]').classList.contains('hard')") is True)
        check("calm fleet card is not marked hard", ev("document.querySelector('#cards .pc[data-p=\"f:alpha\"]').classList.contains('hard')") is False)
        n0 = ev("document.querySelectorAll('#cards .pc[data-p^=\"f:\"]').length")
        pg.click("#cards .pc[data-p='f:gamma'] button.arc"); time.sleep(0.6)
        check("archive hides the card (no profile opened)", ev("document.querySelectorAll('#cards .pc[data-p^=\"f:\"]').length") == n0 - 1 and not ev("!!document.querySelector('#cards .prof')"))
        pg.check("#showh"); time.sleep(0.5)
        check("Show hidden brings it back dimmed with an unarchive button", ev("document.querySelector('#cards .pc[data-p=\"f:gamma\"]').classList.contains('hid')") and ev("document.querySelector('#cards .pc[data-p=\"f:gamma\"] button.arc').textContent") == "unarchive")
        pg.click("#cards .pc[data-p='f:gamma'] button.arc"); time.sleep(0.5); pg.uncheck("#showh"); time.sleep(0.5)
        check("unarchive restores it", ev("document.querySelectorAll('#cards .pc[data-p^=\"f:\"]').length") == n0)
        pairs = ev("[...document.querySelectorAll('#cards .pc[data-p^=\"f:\"] .lg')].map(x=>x.textContent)")
        check("emoji icons by default: every fleet card has its own pair", len(pairs) >= 5 and len(set(pairs)) == len(pairs) and all(len([c for c in __import__('re').findall(r'[^\x00-\x7f]', p) if c]) >= 2 for p in pairs), pairs)
        many = ev("(()=>{const o=new Set();for(let i=0;i<500;i++){rows.push({fleet:'zz'+i,name:'zz'+i,state:'dormant',flags:[]})}EKEY='';const m=emoAssign();rows.length-=500;EKEY='';return [m.size,new Set([...m.values()]).size,[...m.values()].every(v=>v.length>=2)]})()")
        check("500 fleet names get 500 distinct pairs", many[0] >= 500 and many[1] == many[0] and many[2], many)
        pg.click("#vico button[data-i=letters]"); time.sleep(0.4)
        check("letters option swaps to monograms", ev("document.querySelector('#cards .pc[data-p=\"f:alpha\"] .lg').textContent") == "AL" and ev("localStorage.getItem('dashIcons')") == "letters")
        pg.click("#vico button[data-i=emoji]"); time.sleep(0.4)
        pg.reload(); pg.wait_for_selector("#cards .pc[data-p]")
        check("emoji pair is deterministic across a reload", ev("[...document.querySelectorAll('#cards .pc[data-p^=\"f:\"] .lg')].map(x=>x.textContent)") == pairs)
        check("emoji option restores the pair", ev("document.querySelector('#cards .pc[data-p=\"f:alpha\"] .lg').textContent") != "AL")
        pg.click("#cards .pc[data-p='f:beta']"); pg.wait_for_selector("#cards .prof")
        check("profile opens at /fleet/beta", ev("location.pathname") == "/fleet/beta" and ev("document.querySelector('#cards .prof h2').textContent") == "beta")
        check("profile shows the report actions (reply on needs-human row)", ev("!!document.querySelector('#cards .prof button.ractb')"))
        check("profile has stat tiles + agents table", ev("document.querySelectorAll('#cards .pst').length") >= 6 and ev("!!document.querySelector('#cards .prof table')"))
        # logo override: persisted in localStorage, rendered on the profile and on the card
        pg.once("dialog", lambda d: d.accept("🚀")); pg.click("#cards .plogoedit"); time.sleep(0.3)
        check("logo override renders in the profile", "🚀" in ev("document.querySelector('#cards .plogo').textContent"))
        pg.go_back(); pg.wait_for_selector("#cards .cgrid")
        check("back returns to the grid and the card carries the logo", ev("!document.querySelector('#cards .prof')") and "🚀" in ev("document.querySelector('#cards .pc[data-p=\"f:beta\"] .pbn').textContent"))
        pg.reload(); pg.wait_for_selector("#cards .pc[data-p]")
        check("layout + logo survive a reload", ev("localStorage.getItem('dashLayout')") == "cards" and "🚀" in ev("document.querySelector('#cards .pc[data-p=\"f:beta\"] .pbn').textContent"))
        pg.goto(f"http://127.0.0.1:{PORT}/#p=f:beta"); pg.reload(); pg.wait_for_selector("#cards .prof")
        check("deep link #p=f:beta opens the profile", ev("document.querySelector('#cards .prof h2').textContent") == "beta")
        pg.click("#cards .pback"); pg.wait_for_selector("#cards .cgrid", timeout=5000)
        pg.click("#vmode button[data-v=orgs]"); pg.wait_for_selector("#cards .pc[data-p^='o:']")
        pg.click("#cards .pc[data-p^='o:']"); pg.wait_for_selector("#cards .prof")
        check("org profile opens (rollup view)", ev("!!document.querySelector('#cards .prof .rep')") and ev("location.pathname").startswith("/org/"))
        nf = ev("document.querySelectorAll('#cards .prof .cgrid.big .pc[data-p^=\"f:\"]').length")
        check("org profile = one BIG card per fleet of that org (and only those)", nf == 2 and ev("[...document.querySelectorAll('#cards .prof .cgrid.big .pnm')].map(x=>x.textContent).sort().join()") == "alpha,beta", nf)
        check("org profile has no per-fleet accordion list any more", ev("!document.querySelector('#cards .prof details.ofd')"))
        pg.click("#cards .prof .cgrid.big .pc[data-p='f:beta']"); pg.wait_for_selector("#cards .prof h2")
        check("clicking a fleet card in the org opens that fleet's profile", ev("location.pathname") == "/fleet/beta" and ev("document.querySelector('#cards .prof h2').textContent") == "beta")
        pg.go_back(); pg.wait_for_selector("#cards .prof .cgrid.big")
        check("back from the fleet returns to the org overview", ev("location.pathname").startswith("/org/"))
        # open tasks: per-fleet section + aggregate view; done items excluded; blocked first
        pg.click("#cards .pback"); pg.click("#vmode button[data-v=fleets]"); pg.wait_for_selector("#cards .pc[data-p='f:alpha']")
        pg.click("#cards .pc[data-p='f:alpha']"); pg.wait_for_selector("#cards .prof table.otl")
        ot = ev("[...document.querySelectorAll('#cards .prof table.otl tbody tr')].map(r=>r.textContent)")
        check("fleet profile lists only OPEN roadmap items (done excluded)", len(ot) == 2 and any("parser rewrite" in t for t in ot) and not any("bench" in t for t in ot), ot)
        lg = ev("(()=>{const t=document.querySelector('#cards .prof table.pln');if(!t)return null;const f=t.querySelector('td.cl:first-child').getBoundingClientRect().width,w=t.getBoundingClientRect().width;return [Math.round(f/w*100),parseFloat(getComputedStyle(t.querySelector('td:nth-child(2)')).paddingTop)]})()")
        check("lanes table: lane column <=25% of the table and rows have room (padding >=10px)", lg and lg[0] <= 25 and lg[1] >= 10, lg)
        pg.click("#cards .pback"); pg.click("#vmode button[data-v=tasks]"); pg.wait_for_selector("#cards .tfh")
        heads = ev("[...document.querySelectorAll('#cards .tfh')].map(h=>h.dataset.p)")
        check("aggregate open-tasks view: one section per fleet with open items, blocked fleet first", heads[:1] == ["f:beta"] and "f:alpha" in heads, heads)
        check("aggregate view hides done items and shows state chips + owners", "bench" not in ev("document.querySelector('#cards').innerText") and ev("document.querySelectorAll('#cards table.otl .ds').length") >= 3 and ev("document.querySelectorAll('#cards table.otl .chip[data-go]').length") >= 1)
        pg.click("#cards .tfh[data-p='f:alpha']"); pg.wait_for_selector("#cards .prof h2")
        check("clicking a fleet heading opens its profile", ev("document.querySelector('#cards .prof h2').textContent") == "alpha")
        pg.click("#cards .pback"); pg.click("#vmode button[data-v=orgs]"); pg.wait_for_selector("#cards .pc[data-p^='o:']"); pg.click("#cards .pc[data-p^='o:']"); pg.wait_for_selector("#cards .prof")
        pg.click("#cards .pback"); pg.click("#vmode button[data-v=agents]"); pg.wait_for_selector("#cards .pc.ag")
        check("agent cards render", ev("document.querySelectorAll('#cards .pc.ag').length") >= 10)
        pg.click("#cards .pc.ag"); time.sleep(0.4)
        check("clicking an agent card opens the full chat view", ev("!!document.querySelector('.cw.full')"))
        pg.keyboard.press("Escape"); time.sleep(0.3)
        check("... and Esc leaves the cards page as it was", ev("!document.querySelector('.cw.full')") and not ev("document.getElementById('cards').hidden"))
        pg.click("#vlay button[data-l=cards]"); pg.click("#vlay button[data-l=table]"); pg.click("#vmode button[data-v=fleets]")
        check("toggle back to table restores the fleet table", ev("document.querySelectorAll('#fb tr.fr').length") >= 2 and ev("document.getElementById('cards').hidden"))
        check("no console errors", not errs, str(errs[:3]))
        b.close()
finally:
    srv.terminate()
check.finish()