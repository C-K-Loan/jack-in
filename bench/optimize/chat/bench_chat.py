#!/usr/bin/env python3
"""OPTIMIZE-tier bench for the dash chat (big chat + phone): open time, long-chat render cost, scroll smoothness, typing latency.

Not part of any gate. Run it weekly or when working on chat performance:

    python3 bench/optimize/chat/bench_chat.py                      # iPhone 15 (WebKit) + desktop tall 4K (Chromium), 150/950/3000 messages
    python3 bench/optimize/chat/bench_chat.py --profiles iphone --sizes 150,950 --shots /tmp/shots --json out.json
    python3 bench/optimize/chat/bench_chat.py --strict             # exit 1 when a budget is missed (budgets are loose: they catch a 2x regression, not noise)

It starts dash/fixture.py (throwaway HOME, no agents, no cct calls, no model calls) and answers /api/chat inside the page from a synthetic
transcript, so the numbers are the page's own cost: JSON parse, markdown, DOM, layout, paint. Needs Playwright with Chromium and WebKit.
Runtime: about 60 s for the default matrix on an idle box.

What each number means (all ms unless said otherwise):
  open_ms         tap on a chat -> the first 150 messages are on screen (two frames after the log is filled)
  grow_ms         the chat grows from 150 to N messages in one load (what "load older" costs in the worst case)
  render_same_ms  renderLog() when nothing changed (every expand/collapse click and every changed poll pays at least this)
  render_add_ms   one new message arrives in an N-message chat: renderLog() + the layout it forces
  md_per_render   markdown blocks parsed again in that render (0 = the cache works; N = the cache was thrown away)
  toggle_ms       tap on a message with hidden tool steps -> next frame
  scroll_p50/p95/max_ms, scroll_slow_pct   frame times while the log scrolls from the newest message to the oldest at 4000 px/s (slow = over 25 ms)
  type_p50/p95_ms keypress in the composer -> the next frame, with the N-message chat open
  older_ms, older_drift_px   scroll-to-top "load older": time until the 200 older messages are in, and how far the message being read moved
                  (-1 / 9999 = nothing was loaded within 8 s)
  dom_nodes       elements in the log
"""
import argparse, json, os, statistics, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DASH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(HERE))), "dash")
sys.path.insert(0, os.path.join(DASH, "tests"))
AGENT = "alpha-dev-1"

# loose budgets (ms): about 2x what an idle host-b measured on 2026-12-08, so only a real regression trips them
BUDGET = {"open_ms": 1500, "render_same_ms": 60, "render_add_ms": 120, "scroll_p95_ms": 40, "type_p95_ms": 60, "older_drift_px": 4, "md_per_render": 5}

# the synthetic transcript and the in-page /api/chat: built in the page so no megabyte bodies cross the Playwright pipe
INIT = r"""
(() => {
  const N = __N__, T0 = Date.parse("2026-11-01T00:00:00Z");
  const code = "```python\ndef handler(req):\n    rows = [r for r in load(req.path) if r.ok]\n    return json.dumps({'rows': rows, 'n': len(rows)})\n```";
  const table = "| file | lines | state |\n|---|---:|---|\n| dash/app.py | 10559 | ok |\n| dash/index.html | 3731 | ok |\n| dash/chat.py | 450 | changed |";
  const para = k => "Step " + k + ": I read `dash/index.html` and the **render path** rebuilds every row. See https://example.com/issue/" + k + " for the trace, then _decide_ if the cache should be keyed by message id (it is keyed by text today).";
  const all = [];
  for (let i = 0; i < N; i++) {
    const ts = new Date(T0 + i * 20000).toISOString(), id = "m" + i, k = i % 10;
    if (k === 0) all.push({id, ts, role: "user", text: "Please look at item " + i + " and tell me what is slow. Keep it short, I am on the phone."});
    else if (k === 1 || k === 2 || k === 5) all.push({id, ts, role: "tool", text: "Bash  grep -n renderLog dash/index.html  # call " + i});
    else if (k === 3) all.push({id, ts, role: "assistant", text: para(i) + "\n\n" + code + "\n\n- first point about row " + i + "\n- second point\n- third point"});
    else if (k === 4) all.push({id, ts, role: "peer", who: "alpha-manager", text: "status for lane " + i + "? reply in one line"});
    else if (k === 6) all.push({id, ts, role: "assistant", text: "## Result " + i + "\n\n" + table + "\n\n" + para(i)});
    else if (k === 7) all.push({id, ts, role: "peer", who: "human", human_cli: true, human_sure: true, text: "ok, go on with " + i});
    else if (k === 8) all.push({id, ts, role: "note", text: "background task " + i + " finished"});
    else all.push({id, ts, role: "assistant", text: para(i) + " " + para(i + 1)});
  }
  window.__ALL = all; window.__rev = 1; window.__chatCalls = 0;
  const real = window.fetch.bind(window);
  window.fetch = async (u, o) => {
    const s = String(u);
    if (!s.startsWith("/api/chat?")) return real(u, o);
    window.__chatCalls++;
    const q = new URLSearchParams(s.split("?")[1]), limit = +(q.get("limit") || 150), tok = "t" + window.__rev + ":" + limit;
    const base = {name: q.get("name"), engine: "claude", live: true, can_send: true, state: null, live_now: null, source: "transcript", file: "bench", rolled: false, mtime: 1};
    if (q.get("since") === tok) {
      const hold = +(q.get("wait") || 0);   // like the server: an unchanged chat asked with wait= is HELD (25 s), then answers held=true
      if (hold) await new Promise((ok, no) => { const t = setTimeout(ok, hold * 1000); if (o && o.signal) o.signal.addEventListener("abort", () => { clearTimeout(t); no(new DOMException("aborted", "AbortError")) }) });
      return new Response(JSON.stringify({...base, unchanged: true, ...(hold ? {held: true} : {})}), {status: 200, headers: {"Content-Type": "application/json"}});
    }
    const have = window.__ALL, items = have.slice(-limit);
    return new Response(JSON.stringify({...base, rev: "r" + window.__rev + ":" + limit, token: tok, items, more: have.length > limit, capped: false, limit}), {status: 200, headers: {"Content-Type": "application/json"}});
  };
})();
"""

JS_LIB = r"""
window.__b = {
  raf: () => new Promise(r => requestAnimationFrame(() => r(performance.now()))),
  async frames(n) { let t = 0; for (let i = 0; i < n; i++) t = await this.raf(); return t },
  c: () => CH.get("__AGENT__"),
  med: a => { a = [...a].sort((x, y) => x - y); return a.length ? a[Math.floor(a.length / 2)] : 0 },
  pct: (a, p) => { a = [...a].sort((x, y) => x - y); return a.length ? a[Math.min(a.length - 1, Math.floor(a.length * p))] : 0 },
  async waitRows(min, ms) { const t0 = performance.now(); for (;;) { const c = this.c(); if (c && c.log.querySelectorAll(".m[data-i]").length >= min && !c.loading) return true; if (performance.now() - t0 > ms) return false; await this.raf() } },
};
"""


def measure(pg, n, shots, tag):
    out = {"n": n}
    ev = pg.evaluate
    # 1. open: tap -> first 150 on screen
    out["open_ms"] = ev("""async () => { const b = window.__b, t0 = performance.now(); dockOpen("__AGENT__");
        for (;;) { const c = b.c(); if (c && c.log.querySelector('.m[data-i]:not([data-i="empty"])')) break; if (performance.now() - t0 > 20000) return -1; await new Promise(r => setTimeout(r, 4)) }
        return (await b.frames(2)) - t0 }""".replace("__AGENT__", AGENT))
    if out["open_ms"] < 0:
        raise RuntimeError("the chat never opened")
    if shots:
        pg.wait_for_timeout(300); pg.screenshot(path=os.path.join(shots, f"{tag}-open.png"))
    # 2. grow to N in one load
    out["grow_ms"] = ev("""async n => { const b = window.__b, c = b.c(); if (n <= 150) return 0; const want = c.log.children.length + 1, t0 = performance.now();
        c.limit = n; c.token = ""; c.rev = ""; loadChat("__AGENT__", true);
        for (;;) { if (c.items.length >= n) break; if (performance.now() - t0 > 60000) return -1; await new Promise(r => setTimeout(r, 4)) }
        return (await b.frames(2)) - t0 }""".replace("__AGENT__", AGENT), n)
    out["dom_nodes"] = ev("() => window.__b.c().log.querySelectorAll('*').length")
    out["rows"] = ev("() => window.__b.c().log.children.length")
    # 3. render costs (the page's own poll is parked: c.busy stops the 1 s timer from racing the samples)
    out.update(ev("""async () => { const b = window.__b, c = b.c(); c.busy = true; if (c.ac) try { c.ac.abort() } catch (e) {} await b.frames(3);
        const real = mdBlocks; let calls = 0; mdBlocks = s => { calls++; return real(s) };
        const same = []; for (let i = 0; i < 15; i++) { const t = performance.now(); renderLog(c); void c.log.scrollHeight; same.push(performance.now() - t) }
        const add = []; let md = 0;
        for (let i = 0; i < 10; i++) { c.items = c.items.concat([{id: "new" + i, ts: new Date().toISOString(), role: "assistant", text: "fresh reply number " + i + " with `code` and **bold**"}]);
          calls = 0; const t = performance.now(); renderLog(c); void c.log.scrollHeight; add.push(performance.now() - t); md = Math.max(md, calls - 1) }
        mdBlocks = real;
        const tg = []; const el = c.log.querySelector(".m.assistant[data-hx]");
        if (el) for (let i = 0; i < 6; i++) { const id = el.dataset.i, t = performance.now(); c.log.querySelector('.m.assistant[data-i="' + id + '"]').click(); tg.push((await b.raf()) - t) }
        return {render_same_ms: b.med(same), render_add_ms: b.med(add), md_per_render: md, toggle_ms: b.med(tg)} }"""))
    # 4. scroll: newest -> oldest at 4000 px/s, frame times
    out.update(ev("""async () => { const b = window.__b, c = b.c(), L = c.log; c.more = false; L.scrollTop = L.scrollHeight; await b.frames(3);
        const dts = []; let last = await b.raf(), t0 = last; const top0 = L.scrollTop;
        while (L.scrollTop > 0 && last - t0 < 6000) { const now = await b.raf(); dts.push(now - last); L.scrollTop = Math.max(0, top0 - (now - t0) * 4); last = now }
        L.scrollTop = L.scrollHeight; await b.frames(2);
        return {scroll_frames: dts.length, scroll_px: Math.round(top0), scroll_p50_ms: b.med(dts), scroll_p95_ms: b.pct(dts, .95), scroll_max_ms: Math.max(0, ...dts), scroll_slow_pct: dts.length ? Math.round(1000 * dts.filter(x => x > 25).length / dts.length) / 10 : 0} }"""))
    # 5. typing latency with the long chat open: real key events
    ev("""() => { const b = window.__b, c = b.c(); b.lat = []; c.ta.focus();
        c.ta.addEventListener("input", e => { const t = e.timeStamp || performance.now(); requestAnimationFrame(() => b.lat.push(performance.now() - t)) }) }""")
    pg.keyboard.type("the quick brown fox jumps over the lazy dog\nand a second line that wraps on a phone", delay=35)
    pg.wait_for_timeout(200)
    out.update(ev("() => { const b = window.__b; return {type_keys: b.lat.length, type_p50_ms: b.med(b.lat), type_p95_ms: b.pct(b.lat, .95)} }"))
    if shots:
        pg.screenshot(path=os.path.join(shots, f"{tag}-typing.png"))
    ev("() => { const c = window.__b.c(); c.ta.value = ''; c.ta.blur() }")
    # 6. load older by scrolling to the top: time + how far the message being read moves
    out.update(ev("""async () => { const b = window.__b, c = b.c(), L = c.log; window.__ALL = Array.from({length: 200}, (_, i) => ({id: "old" + i, ts: "2026-10-30T00:00:00Z", role: i % 3 ? "assistant" : "user", text: "older message " + i + " with some text that wraps on a narrow screen and keeps going for a while"})).concat(window.__ALL);
        c.busy = false; c.more = true; c.limit = c.items.length; window.__rev++;
        // a reader scrolls up once the page has settled: a scroll that lands inside a render's 150-300 ms "pin" window keeps follow=true and the page snaps back to the bottom (that is not what this measures)
        while (performance.now() < c.pinUntil) await new Promise(r => setTimeout(r, 20));
        for (let k = 0; k < 40 && c.follow; k++) { L.scrollTop = 200; await b.frames(2) }
        L.scrollTop = 200; await b.frames(2);
        const r0 = L.getBoundingClientRect(), probe = [...L.children].find(x => x.getBoundingClientRect().top >= r0.top && x.dataset.i && x.dataset.i !== "more"), y0 = probe.getBoundingClientRect().top, pid = probe.dataset.i, n0 = c.items.length, t0 = performance.now();
        loadOlder("__AGENT__");
        for (;;) { if (c.items.length > n0 && !c.loadingOlder) break; if (performance.now() - t0 > 8000) return {older_ms: -1, older_drift_px: 9999}; await new Promise(r => setTimeout(r, 4)) }
        const t1 = await b.frames(2); c.busy = true;
        // the log is re-rendered (nodes replaced), so the message being read is found again by its id; a detached node would read top=0 and fake a drift
        const now = pid && L.querySelector('[data-i="' + CSS.escape(pid) + '"]');
        return {older_ms: t1 - t0, older_drift_px: now ? Math.round(Math.abs(now.getBoundingClientRect().top - y0) * 10) / 10 : 9999, older_probe_kept: !!now, older_pid: String(pid), older_cls: probe.className} }""".replace("__AGENT__", AGENT)))
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in out.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sizes", default="150,950,3000"); ap.add_argument("--profiles", default="iphone,desktop4k")
    ap.add_argument("--json"); ap.add_argument("--shots"); ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("bench_chat: needs Playwright (on host-b: ~/fb-research-venv/bin/python)"); return 2
    from _port import free_port
    if a.shots:
        os.makedirs(a.shots, exist_ok=True)
    port = free_port()
    srv = subprocess.Popen([sys.executable, os.path.join(DASH, "fixture.py"), "--port", str(port), "--no-freeze"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    results, misses = [], []
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sessions", timeout=1); break
            except Exception:
                time.sleep(0.2)
        with sync_playwright() as p:
            for prof in a.profiles.split(","):
                if prof == "iphone":
                    br = p.webkit.launch(); ctx_kw = dict(p.devices["iPhone 15"])
                elif prof == "desktop4k":
                    br = p.chromium.launch(); ctx_kw = {"viewport": {"width": 2160, "height": 3840}}   # a 4K monitor turned upright
                else:
                    print(f"unknown profile {prof}"); return 2
                for n in [int(x) for x in a.sizes.split(",")]:
                    ctx = br.new_context(**ctx_kw); pg = ctx.new_page(); errs = []
                    pg.on("pageerror", lambda e: errs.append(str(e)))
                    pg.add_init_script(INIT.replace("__N__", str(n)))
                    pg.goto(f"http://127.0.0.1:{port}/"); pg.wait_for_function("typeof openChat==='function' && window.__dkReady && rows.length>0", timeout=30000)
                    pg.evaluate(JS_LIB.replace("__AGENT__", AGENT)); pg.wait_for_timeout(500)
                    r = {"profile": prof, **measure(pg, n, a.shots, f"{prof}-{n}"), "page_errors": len(errs)}
                    results.append(r); ctx.close()
                    for k, lim in BUDGET.items():
                        if r.get(k, 0) > lim:
                            misses.append(f"{prof} n={n}: {k} {r[k]} > {lim}")
                    if errs:
                        misses.append(f"{prof} n={n}: page errors: {errs[:2]}")
                br.close()
    finally:
        srv.terminate()
    cols = ["profile", "n", "rows", "dom_nodes", "open_ms", "grow_ms", "render_same_ms", "render_add_ms", "md_per_render", "toggle_ms", "scroll_p50_ms", "scroll_p95_ms", "scroll_max_ms", "scroll_slow_pct", "type_p50_ms", "type_p95_ms", "older_ms", "older_drift_px"]
    print(" | ".join(cols))
    for r in results:
        print(" | ".join(str(r.get(c, "")) for c in cols))
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = -1
    print(f"load1 during the run: {load:.1f} (numbers above load 8 are noisy)")
    for m in misses:
        print("BUDGET MISS " + m)
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"ts": int(time.time()), "load1": load, "results": results, "budget": BUDGET, "misses": misses}, fh, indent=1)
    return 1 if (a.strict and misses) else 0


if __name__ == "__main__":
    sys.exit(main())
