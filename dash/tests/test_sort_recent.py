#!/usr/bin/env python3
"""Card order: inside an org the fleet cards are favorites first, then most recent activity; an org holding a favorite fleet leads the org list."""
from _port import free_port
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, subprocess, time, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(0)
PORT = free_port()
srv = subprocess.Popen([sys.executable, f"{D}/fixture.py", "--port", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
try:
    for _ in range(60):
        try: urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/sessions", timeout=1); break
        except Exception: time.sleep(0.2)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(); pg.goto(f"http://127.0.0.1:{PORT}/"); pg.wait_for_function("typeof orgStats==='function'")
        got = pg.evaluate("""()=>{const mk=(f,last)=>({f,last,n:1,live:0,ram:0,tok:0,flags:0,q:0,done:0,sk:3,inf:{cnt:{},hard:[],mgr:null}});
          const o=()=>orgStats('X','',[mk('old',10),mk('new',300),mk('mid',100),mk('fav',5)],0,[]).fss.map(x=>x.f).join(',');
          const a=o();favs.add('fleet:fav');const c=o();favs.delete('fleet:fav');return [a,c]}""")
        for label, ok in [("no favorites: most recent activity first", got[0] == "new,mid,old,fav"), ("favorite first, then by recent activity", got[1] == "fav,new,mid,old")]:
            print(("ok   " if ok else "FAIL ") + label, "" if ok else got); bad += not ok
        b.close()
finally:
    srv.terminate()
sys.exit(1 if bad else 0)
