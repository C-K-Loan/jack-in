#!/usr/bin/env python3
"""Rerunnable bench for window tiling (run on host-b only, nice'd, load < 20): 1 vs 4 vs 6 tiles in the full chat view. In-process dashboard with fixture agents (no real agent, no store), Chromium 1440x900.
Per tile count it reports, over a settled window: API bytes/min and requests/min (all /api/chat*), page CPU % (CDP TaskDuration / wall), scroll frame p95 (ms, scrolling the focused tile's log), and
send-visible (ms from the Send click until the message is in the focused tile). The 1-tile row is the budget that must not move; N tiles must not cost N polls (requests/min and bytes/min grow far less than Nx).
  nice -n 10 python3 tools/bench_tiles.py [--window 20] [--json out.json]"""
import argparse, http.server, json, os, sys, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "tests"))
import _bootstrap  # noqa: F401  (isolates the host profile/DB before importing the app)
from playwright.sync_api import sync_playwright
import app

ap = argparse.ArgumentParser(); ap.add_argument("--window", type=float, default=20.0); ap.add_argument("--json", default=""); ap.add_argument("--counts", default="1,4,6")
a = ap.parse_args()
NAMES = [f"bot{i}" for i in range(1, 7)]; VER = {n: 1 for n in NAMES}; now = int(time.time())
def items(n): return [{"id": str(i), "role": "assistant" if i % 2 else "user", "text": f"{n} message {i}: " + "lorem ipsum dolor sit amet " * 6, "ts": "2026-01-01T00:00:00Z"} for i in range(120)]
def payload(name, view="", since="", anchor=None, limit=0):
    tok = f"t{VER[name]}"; base = {"name": name, "engine": "claude", "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript", "file": "f", "live_now": None}
    if since == tok: return 200, {**base, "unchanged": True}
    return 200, {**base, "token": tok, "rev": tok, "more": False, "items": items(name)}
app.chat_payload = payload
def mk(n): return {"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "", "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-a", "ram_mb": 10, "procs": 1, "junk": False, "msg_ts": now, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"}
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": [mk(n) for n in NAMES]}; app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: {n: 1 for n in NAMES}
app.known_rows = lambda: {n: {"name": n, "engine": "claude", "mapping_uuid": "u-" + n} for n in NAMES}
app._chat_probe = lambda n, l: (VER[n],)
def bump():   # one chat gets a new message every 5 s: a realistic trickle of changes
    while True:
        time.sleep(5); VER[NAMES[int(time.time()) % len(NAMES)]] += 1
threading.Thread(target=bump, daemon=True).start()
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_address[1]}"
out = []
with sync_playwright() as p:
    br = p.chromium.launch()
    for k in [int(x) for x in a.counts.split(",")]:
        pg = br.new_page(viewport={"width": 1440, "height": 900}); cdp = pg.context.new_cdp_session(pg); cdp.send("Performance.enable")
        stat = {"n": 0, "bytes": 0}; live = {"on": False}
        def on_resp(r):
            if live["on"] and "/api/chat" in r.url and "/api/chat-" not in r.url:
                try: stat["bytes"] += len(r.body())
                except Exception: pass
                stat["n"] += 1
        pg.on("response", on_resp)
        pg.goto(B + "/"); pg.wait_for_function("window.__dkReady", timeout=30000)
        pg.evaluate(f"openFullChat('{NAMES[0]}')"); pg.wait_for_selector(".cw.full .cwin textarea", timeout=20000)
        for n in NAMES[1:k]: pg.evaluate("n=>dkPush({touch:n})", n)
        for i, n in enumerate(NAMES[1:k]):
            pg.wait_for_selector(f'#dock .dkrow[data-dk="{n}"]', timeout=20000)
            pg.keyboard.press("Alt+Backslash" if i % 2 == 0 else "Alt+Minus"); pg.click(f'#dock .dkrow[data-dk="{n}"]')
            pg.wait_for_function("c=>document.querySelectorAll('.cw.full.tile').length===c", arg=i + 2, timeout=20000)
        pg.wait_for_timeout(3000)
        m = lambda: {x["name"]: x["value"] for x in cdp.send("Performance.getMetrics")["metrics"]}
        m0, t0 = m(), time.time(); live["on"] = True; pg.wait_for_timeout(int(a.window * 1000)); live["on"] = False
        m1, dt = m(), time.time() - t0
        cpu = 100 * ((m1["TaskDuration"] - m0["TaskDuration"]) / dt)
        sel = ".cw.tile.tfocus .cwlog" if k > 1 else ".cw.full .cwlog"
        fr = pg.evaluate("""async sel=>{const L=document.querySelector(sel),d=[];let last=performance.now();for(let i=0;i<90;i++){L.scrollTop=(i%2?L.scrollHeight:0);await new Promise(r=>requestAnimationFrame(r));const t=performance.now();d.push(t-last);last=t}d.sort((a,b)=>a-b);return d[Math.floor(d.length*.95)]}""", sel)
        ta = ".cw.tile.tfocus textarea" if k > 1 else ".cw.full textarea"
        pg.fill(ta, "bench-msg"); t1 = time.perf_counter(); pg.press(ta, "Enter")
        try: pg.wait_for_function("()=>[...document.querySelectorAll('.cwlog')].some(l=>l.textContent.includes('bench-msg'))", timeout=5000); sv = (time.perf_counter() - t1) * 1000
        except Exception: sv = None
        row = {"tiles": k, "api_bytes_per_min": round(stat["bytes"] * 60 / dt), "api_req_per_min": round(stat["n"] * 60 / dt, 1), "cpu_pct": round(cpu, 1), "scroll_p95_ms": round(fr, 1), "send_visible_ms": None if sv is None else round(sv)}
        out.append(row); print(json.dumps(row)); pg.close()
    br.close()
if len(out) > 1 and out[0]["api_req_per_min"]:
    for r in out[1:]: print(f"{r['tiles']} tiles vs 1: requests x{r['api_req_per_min'] / out[0]['api_req_per_min']:.1f}, bytes x{r['api_bytes_per_min'] / max(1, out[0]['api_bytes_per_min']):.1f}, cpu {r['cpu_pct']} vs {out[0]['cpu_pct']}")
if a.json: json.dump(out, open(a.json, "w"), indent=1)
