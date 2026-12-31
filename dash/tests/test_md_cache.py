#!/usr/bin/env python3
"""The markdown cache must hold a whole long chat: re-rendering 3000 messages (about 1500 markdown blocks) re-parses none of them. It used to be cleared in full above 800 entries, so every render re-parsed every
message (bench md_per_render 1509 vs budget 5). Also: it stays bounded (oldest entries go first), and a hit keeps an entry alive."""
import _bootstrap  # isolate the host profile/DB before importing the app
from _pageerr import page_errors
import http.server, os, sys, tempfile, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright"); sys.exit(1 if bad else 0)
errs = []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_page(); pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/"); pg.wait_for_function("window.__dkReady", timeout=30000)
    r = pg.evaluate("""()=>{const real=mdBlocks;let n=0;mdBlocks=s=>{n++;return real(s)};
      const src=Array.from({length:1500},(_,i)=>"Step "+i+": **bold** and `code` "+i+" with a [link](https://example.com/"+i+")");
      src.forEach(fmt);const first=n;n=0;src.forEach(fmt);const second=n;
      n=0;const big=Array.from({length:40},(_,i)=>"x".repeat(400000)+i);big.forEach(fmt);const bigFirst=n;
      mdBlocks=real;return {first,second,bigFirst,size:MD_CACHE.size,chars:MD_CHARS,max:MD_MAX_CHARS}}""")
    check("1500 distinct blocks: parsed once", r["first"], 1500)
    check("... and re-rendering them parses none", r["second"], 0)
    check("the cache is bounded by characters, not unbounded (40 x 400 KB messages)", r["chars"] <= r["max"] + 1_000_000)
    check("the bound evicted old entries rather than clearing everything", 1 < r["size"] < 1540)
    check("no page errors", page_errors(errs), [])
    br.close()
sys.exit(1 if bad else 0)
