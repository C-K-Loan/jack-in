#!/usr/bin/env python3
"""E2E DEEP (weekly, `make deep`; NOT in the PR gate): image paste + upload through the REAL handler and page (_e2e.py). Desktop: Ctrl+V of a PNG
puts `[screenshot: <path>]` in the box and a thumbnail under it, the file is on disk (private, a real PNG), and the send carries the path.
Phone: the attachment is a chip INSIDE the bar, the path is never in the box, and the send still carries it. A non-image paste attaches nothing."""
import os
import re

from _e2e import Dash, check, res_text, submit, wait_for
import _e2e

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
PASTE = """([b64, mime, fname])=>{const bin=atob(b64),u=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);
  const dt=new DataTransfer();dt.items.add(new File([u],fname,{type:mime}));
  const ta=document.querySelector('.cw.full .cwin textarea');ta.focus();
  ta.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}))}"""

d = Dash()
try:
    for phone in (False, True):
        tag = "phone" if phone else "desktop"
        pg = d.page(phone=phone, voice=True)
        d.open_chat(pg, "alpha-dev-1")
        pg.evaluate(PASTE, [PNG, "image/png", "shot.png"])
        attached = wait_for(pg, "[...document.querySelectorAll('.cw.full .cwres')].some(e=>/attached/.test(e.textContent))", 8000)
        check(f"{tag}: pasting a PNG attaches it", attached, res_text(pg))
        box = pg.input_value(".cw.full .cwin textarea")
        m = re.search(r"\[screenshot: (\S+)\]", box)
        if phone:
            chip = pg.evaluate("(()=>{const e=document.querySelector('.cw.full .cwchips');return !!e&&!e.hidden&&e.getBoundingClientRect().height>0})()")
            check("phone: the attachment is a chip inside the bar and its path is NOT in the box", chip and not m, (chip, box))
        else:
            check("desktop: the box holds [screenshot: <path>] and a thumbnail shows", bool(m) and pg.evaluate("!!document.querySelector('.cw.full .cwthumbs img, .cw.full img[title]')"), box)
        pg.fill(".cw.full .cwin textarea", ("" if phone else box + " ") + "what is this")
        before = len(d.sends)
        submit(pg, phone)
        wait_for(pg, "document.querySelector('.cw.full .cwlog').innerText.includes('delivered')")
        sent = d.sends[before:]
        path = m.group(1) if m else (re.search(r"(/\S+\.png)", sent[0][-1] or "") or [None, ""])[1] if sent else ""
        check(f"{tag}: the send carries the typed text and the stored path", len(sent) == 1 and "what is this" in sent[0][-1] and bool(path) and path in sent[0][-1], sent)
        ok = bool(path) and os.path.isfile(path) and open(path, "rb").read(8) == b"\x89PNG\r\n\x1a\n" and (os.stat(path).st_mode & 0o077) == 0
        check(f"{tag}: the file is a real PNG on disk, private to its owner", ok, path)
        pg.context.close()
    pg = d.page(voice=True)
    d.open_chat(pg, "alpha-dev-1")
    pg.evaluate(PASTE, ["aGVsbG8=", "text/plain", "x.txt"])
    pg.wait_for_timeout(500)
    check("a pasted non-image attaches nothing", "[screenshot:" not in pg.input_value(".cw.full .cwin textarea"))
    check("no page errors", not d.errs, d.errs)
    check("no un-faked cct calls", not d.unfaked, d.unfaked)
finally:
    d.close()
raise SystemExit(1 if _e2e.bad else 0)
