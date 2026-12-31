#!/usr/bin/env python3
"""DEEP E2E: window tiling in the full chat view, through the REAL handler and page (only `cct send` is faked, see _e2e.py). One desktop session and one phone session, the way a person uses them:
open a chat; Option+\\ splits right and a list pick fills the new tile; Option+- splits down (a sleeping agent gets a tile); typing goes to the FOCUSED tile only and `cct send` gets exactly that
agent; Option+arrows move the focus; with 3 tiles the page polls through ONE /api/chats and never /api/chat; zoom / close / reload keep the layout (per device); Ctrl-click opens a new tab and tabs
switch; a list row dragged onto a tile's left edge splits there; phone: the open chats are a strip, a tap switches, no tiles, the composer sends to the chat shown.
Run (host-b, load < 20): cd dash/tests && PLAYWRIGHT_BROWSERS_PATH=$HOME/.cache/ms-playwright taskset -c 0-3,8-11 nice -n 19 <venv>/bin/python _bootstrap.py deep_e2e_tiling.py
Not named test_*: it stays out of the PR gate (make deep runs deep_e2e_*.py)."""
from _e2e import Dash, check, submit, wait_for
import _e2e

def eq(label, got, want):
    check(label, got == want, f"got {got!r}, wanted {want!r}")

NAMES = ("alpha-dev-1", "alpha-manager", "alpha-review", "alpha-dev-2", "review-agent")
d = Dash()
try:
    pg = d.page(phone=False, voice=True)
    reqs = []
    pg.on("request", lambda r: reqs.append(r.url.split("?")[0].split("/api/")[-1]) if "/api/chat" in r.url and "/api/chat-" not in r.url and "/live" not in r.url else None)
    for n in NAMES:
        pg.evaluate("n=>dkPush({touch:n})", n)
    tiles = lambda: pg.evaluate("[...document.querySelectorAll('.cw.full.tile')].map(e=>e.closest('tr').previousElementSibling.dataset.n)")
    tabs = lambda: pg.evaluate("[...document.querySelectorAll('#wstabs .wst')].map(t=>t.classList.contains('on'))")
    focus = lambda: pg.evaluate("wsActive()&&wsActive().focus")
    def pick(n, key):
        pg.keyboard.press(key); pg.click(f'#dock .dkrow[data-dk="{n}"]')
    def typed(text):   # the way a person does: the keyboard, no click into the box
        pg.keyboard.type(text); before = len(d.sends); pg.keyboard.press("Enter")
        pg.wait_for_timeout(500); return d.sends[before:]

    # ---- open, split right
    d.open_chat(pg, "alpha-dev-1")
    pg.wait_for_selector('#dock .dkrow[data-dk="review-agent"]', timeout=15000)
    eq("open a chat: the tab bar shows ONE tab, active, and no tiles yet", (tabs(), tiles()), ([True], []))
    pick("alpha-manager", "Alt+Backslash")
    check("Option+\\ then a list pick: two tiles, side by side", wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===2") and sorted(tiles()) == ["alpha-dev-1", "alpha-manager"], tiles())
    pg.wait_for_timeout(600)
    ra, rb = (pg.evaluate("n=>{const r=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [r.left,r.top,r.width,r.height]}", n) for n in ("alpha-dev-1", "alpha-manager"))
    check("... the new chat is on the RIGHT, same height, no overlap", ra[0] + ra[2] <= rb[0] and abs(ra[3] - rb[3]) < 2 and abs(ra[1] - rb[1]) < 2, (ra, rb))
    eq("... and it is the focused (outlined) tile", (focus(), pg.evaluate("document.querySelector('.cw.tile.tfocus').closest('tr').previousElementSibling.dataset.n")), ("alpha-manager", "alpha-manager"))

    # ---- typing goes to the focused tile only; the send goes to that agent
    pg.keyboard.press("Alt+ArrowLeft"); pg.wait_for_timeout(300)
    eq("Option+Left moves the focus to the left tile and the cursor into its composer", (focus(), pg.evaluate("!!document.activeElement.closest('.cw.tile.tfocus')")), ("alpha-dev-1", True))
    s = typed("to the dev")
    eq("typing with the left tile focused: `cct send` got exactly alpha-dev-1 and that text", s, [["cct", "send", "--", "alpha-dev-1", "to the dev"]])
    eq("... the other tile's composer stayed empty", pg.evaluate("CH.get('alpha-manager').ta.value"), "")
    pg.keyboard.press("Alt+ArrowRight"); pg.wait_for_timeout(300)
    s = typed("to the manager")
    eq("Option+Right, then typing: `cct send` got alpha-manager", s, [["cct", "send", "--", "alpha-manager", "to the manager"]])

    # ---- split down with a sleeping agent
    pick("alpha-review", "Alt+Minus")
    check("Option+- then a pick: a third tile BELOW the focused one (a sleeping agent)", wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===3") and "alpha-review" in tiles(), tiles())
    pg.wait_for_timeout(800)
    check("the sleeping agent's tile says asleep (a send wakes it)", wait_for(pg, "(CH.get('alpha-review').ta.placeholder||'').toLowerCase().includes('asleep')"), pg.evaluate("CH.get('alpha-review').ta.placeholder"))
    s = typed("wake up")
    eq("typing into the sleeping tile sends to alpha-review", s, [["cct", "send", "--", "alpha-review", "wake up"]])

    # ---- one shared poll for the three tiles
    pg.wait_for_timeout(2500); m = len(reqs); pg.wait_for_timeout(8000); seen = reqs[m:]
    eq("three tiles: the page polls through /api/chats only, never per-chat /api/chat", (seen.count("chat"), len(seen) <= 14), (0, True))
    check("... and at least one shared request was made since the tiles opened", "chats" in reqs, set(reqs))

    # ---- zoom, close, reload
    pg.keyboard.press("Alt+KeyZ"); pg.wait_for_timeout(400)
    vis = pg.evaluate("[...document.querySelectorAll('.cw.full.tile')].filter(e=>getComputedStyle(e).display!=='none').length")
    eq("Option+Z: ONE tile fills the work area; Option+Z again brings the three back", (vis, (pg.keyboard.press("Alt+KeyZ"), pg.wait_for_timeout(400), pg.evaluate("[...document.querySelectorAll('.cw.full.tile')].filter(e=>getComputedStyle(e).display!=='none').length"))[2]), (1, 3))
    pg.keyboard.press("Alt+KeyW"); wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===2")
    eq("Option+W closes the focused tile: two left, the sleeping agent's tile is gone", ("alpha-review" in tiles(), len(tiles())), (False, 2))
    pg.reload(); pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
    d.open_chat(pg, "alpha-dev-1")
    check("after a reload, opening the chat brings the same two tiles back (layout is per device)", wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===2") and sorted(tiles()) == ["alpha-dev-1", "alpha-manager"], tiles())

    # ---- tabs
    pg.click('#dock .dkrow[data-dk="alpha-dev-2"]', modifiers=["Control"])
    check("Ctrl-click on a list row opens a NEW tab (two tabs, the new one active)", wait_for(pg, "document.querySelectorAll('#wstabs .wst').length===2") and tabs() == [False, True], tabs())
    pg.keyboard.press("Alt+BracketLeft"); wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===2")
    eq("Option+[ goes back to the first tab with its two tiles", (tabs(), len(tiles())), ([True, False], 2))

    # ---- drag a row onto the left edge of a tile
    box = pg.evaluate("n=>{const r=CH.get(n).tr.querySelector('.cw').getBoundingClientRect();return [r.left,r.top,r.width,r.height]}", "alpha-dev-1")
    pg.drag_and_drop('#dock .dkrow[data-dk="review-agent"]', "body", target_position={"x": box[0] + 15, "y": box[1] + box[3] / 2})
    check("dragging a row onto a tile's LEFT edge splits there: the dropped chat is first (left)", wait_for(pg, "document.querySelectorAll('.cw.full.tile').length===3") and pg.evaluate("wsLeaves(wsActive().tree)")[0] == "review-agent", pg.evaluate("wsLeaves(wsActive().tree)"))
    pg.context.close()

    # ---- phone: the open chats are a strip, no tiles
    ph = d.page(phone=True, voice=True)
    d.open_chat(ph, "alpha-dev-1")
    eq("phone: one open chat, no strip", ph.evaluate("document.body.classList.contains('wsp')"), False)
    ph.evaluate("leaveFull()"); ph.wait_for_timeout(300); d.open_chat(ph, "alpha-manager")
    eq("phone: two chats opened = a strip of two chips; no tiles", (ph.evaluate("document.body.classList.contains('wsp')"), ph.evaluate("document.querySelectorAll('#wstabs .wst').length"), ph.evaluate("document.querySelectorAll('.cw.tile').length")), (True, 2, 0))
    ph.tap("#wstabs .wst:first-child b"); wait_for(ph, "document.querySelector('#wstabs .wst.on')&&document.querySelector('#wstabs .wst.on').textContent.includes('alpha-dev-1')")
    ph.wait_for_selector(".cw.full .cwin textarea", timeout=15000); ph.wait_for_timeout(500)
    ph.fill(".cw.full .cwin textarea", "phone to dev"); before = len(d.sends); submit(ph, True); ph.wait_for_timeout(800)
    eq("phone: a tap on a chip switches the chat, and the paper-plane sends to THAT agent", d.sends[before:], [["cct", "send", "--", "alpha-dev-1", "phone to dev"]])
    check("no page errors", not d.errs, d.errs)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
