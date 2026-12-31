#!/usr/bin/env python3
"""E2E SMOKE (gate subset, <= 30 s): the daily send flows through the REAL handler + page, only `cct send` faked (see _e2e.py).
Each check is one that would have caught a breakage this week: a busy and a sleeping agent get the text byte for byte (a text ending in a
backslash included), rc 5 reads 'waiting for the agent' (not a warning, #908), the mic is in the composer with voice on AND off (12-08), the
phone composer sends with the paper-plane. The full set (images, inbox, older, tiling) is test_e2e_deep.py."""
from _e2e import Dash, check, submit, wait_for, res_text
import _e2e

d = Dash()
d.rc["alpha-manager"] = 5  # a busy agent whose Enter is not confirmed: rc 5
try:
    for phone in (False, True):
        tag = "phone" if phone else "desktop"
        cases = [("alpha-dev-1", "busy", "ship it \\")] + ([] if phone else [("alpha-review", "sleeping", "wake up")])
        for name, why, text in cases:
            pg = d.page(phone=phone, voice=True)
            d.open_chat(pg, name)
            seen = pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwmic');if(!e)return null;const r=e.getBoundingClientRect();return {w:r.width,h:r.height,off:e.classList.contains('off')}})()")
            check(f"{tag}: voice on: the mic is in the composer, not dimmed", bool(seen) and seen["w"] > 0 and seen["h"] > 0 and not seen["off"], seen)
            if phone:
                h = pg.evaluate("document.querySelector('.cw.full .cwin').getBoundingClientRect().height")
                check("phone: the composer is ONE slim row (<= 60 px)", h <= 60, h)
            pg.fill(".cw.full .cwin textarea", text)
            before = len(d.sends)
            submit(pg, phone)
            ok = wait_for(pg, "document.querySelector('.cw.full .cwlog').innerText.includes('delivered')")
            check(f"{tag}: a send to a {why} agent shows delivered", ok, res_text(pg))
            check(f"{tag}: ... and cct send got exactly [{name}, {text!r}]", d.sends[before:] == [["cct", "send", "--", name, text]], d.sends[before:])
            pg.context.close()
        pg = d.page(phone=phone, voice=True)
        d.open_chat(pg, "alpha-manager")
        pg.fill(".cw.full .cwin textarea", "are you there")
        submit(pg, phone)
        check(f"{tag}: rc 5 reads 'waiting for the agent to pick it up'", wait_for(pg, "[...document.querySelectorAll('.cw.full .cwres')].some(e=>e.textContent.includes('waiting for the agent'))"), res_text(pg))
        pg.context.close()
        pg = d.page(phone=phone, voice=False)
        d.open_chat(pg, "alpha-dev-1")
        seen = pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwmic');if(!e)return null;const r=e.getBoundingClientRect();return {w:r.width,h:r.height,off:e.classList.contains('off')}})()")
        check(f"{tag}: voice off: the mic is STILL in the composer, dimmed", bool(seen) and seen["w"] > 0 and seen["h"] > 0 and seen["off"], seen)
        pg.context.close()
    check("no page errors", not d.errs, d.errs)
    check("no un-faked cct calls", not d.unfaked, d.unfaked)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
