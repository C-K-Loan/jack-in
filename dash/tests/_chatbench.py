"""The chat-open bench: the REAL dash handler and page (fixture.py, throwaway HOME) over SYNTHETIC transcripts (_chatgen.py), an iPhone 13 viewport in
Chromium with CPU and network throttled. Times, in ms, until the newest messages are on screen:
  cold   a fresh page load of a #chat=<name> address
  tap    the page is loaded, the chat was never opened in it
  again  the chat was opened and closed in this page, and is opened again
Run it by hand:  python3 tests/_chatbench.py [--n 10] [--agents 350] [--dash <other checkout's dash dir>] FILE_OR_MB ...
(a number makes a synthetic file of that many MB on the temp disk; a path is used as it is, never a real transcript)."""

import argparse, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "alpha-dev-1"
CPU, LATENCY_MS, DOWN_BPS, UP_BPS = 4, 80, 1_250_000, 375_000

PAINTED = """(()=>{const l=document.querySelector('.cw.full .cwlog');return !!l&&!!l.querySelector('.m[data-i]:not([data-i="empty"])')&&l.clientHeight>0&&l.scrollTop+l.clientHeight>=l.scrollHeight-5})()"""
OPEN = (
    """name=>new Promise(done=>{const t=performance.now();openFullChat(name);(function w(){if(%s)return done(performance.now()-t);requestAnimationFrame(w)})()})"""
    % PAINTED
)

# the newest messages on screen as the reader sees them: the cold-load preview (#bootchat, index.html) or the real chat
VISIBLE = "(()=>!!document.querySelector('#bootchat')||%s)()" % PAINTED


def phone(p, browser, base, throttle=True):
    ctx = browser.new_context(**p.devices["iPhone 13"])
    pg = ctx.new_page()
    if throttle:
        cdp = ctx.new_cdp_session(pg)
        cdp.send("Network.enable")
        cdp.send(
            "Network.emulateNetworkConditions",
            {
                "offline": False,
                "latency": LATENCY_MS,
                "downloadThroughput": DOWN_BPS,
                "uploadThroughput": UP_BPS,
            },
        )
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": CPU})
    return ctx, pg


def ready(pg):
    pg.wait_for_function(
        "window.__dkReady&&typeof rows!=='undefined'&&rows.length>0", timeout=120000
    )


def close_chat(pg):
    pg.evaluate("document.querySelector('.cw.full [data-a=close]').click()")
    pg.wait_for_function("!document.querySelector('.cw.full')&&!CH.has(%r)" % NAME, timeout=60000)


def one_round(p, browser, base, throttle=True):
    """(cold, tap, again) in ms."""
    ctx, pg = phone(p, browser, base, throttle)
    pg.goto(f"{base}/#chat={NAME}")
    pg.wait_for_function(PAINTED, polling="raf", timeout=120000)
    cold = pg.evaluate("performance.now()")
    ctx.close()
    ctx, pg = phone(p, browser, base, throttle)
    pg.goto(base + "/")
    ready(pg)
    pg.wait_for_timeout(1500)
    tap = pg.evaluate(OPEN, NAME)
    close_chat(pg)
    again = pg.evaluate(OPEN, NAME)
    ctx.close()
    return cold, tap, again


def cold_visible(p, browser, base, throttle=True):
    """ms from navigation to the newest messages being VISIBLE on a cold #chat= load (preview or real chat)."""
    ctx, pg = phone(p, browser, base, throttle)
    pg.add_init_script(
        "(function w(){try{if(%s){window.__seen=performance.now();return}}catch(e){}requestAnimationFrame(w)})()"
        % VISIBLE
    )
    pg.goto(f"{base}/#chat={NAME}")
    pg.wait_for_function("window.__seen", timeout=120000)
    ms = pg.evaluate("window.__seen")
    ctx.close()
    return ms


def serve(path, agents=0):
    """The fixture dash with `path` as NAME's transcript; returns (base, app, stop)."""
    import fixture

    base, app, stop = fixture.serve(0, extra=agents, freeze=False)
    app.transcript_path_fresh = lambda u: path
    return base, app, stop


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--agents", type=int, default=350)
    ap.add_argument("--dash", default=os.path.dirname(HERE))
    a = ap.parse_args(argv)
    sys.path[:0] = [HERE, a.dash]
    import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
    import _chatgen

    os.environ.setdefault(
        "PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.cache/ms-playwright")
    )  # fixture.serve moves HOME
    from playwright.sync_api import sync_playwright

    tmp = tempfile.mkdtemp(prefix="chatbench-")
    files = []
    for f in a.files:
        if f.isdigit():
            path = f"{tmp}/{f}mb.jsonl"
            _chatgen.write(path, int(f) * 1_000_000, int(f) * 435)
            files.append(path)
        else:
            files.append(os.path.abspath(f))
    print(
        f"iPhone 13, Chromium, CPU x{CPU}, {LATENCY_MS} ms latency, {DOWN_BPS * 8 // 10**6} Mbit/s, {a.agents + 14} agents, n={a.n}"
    )
    base, app, stop = serve(files[0], a.agents)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for path in files:
            app.transcript_path_fresh = lambda u, path=path: path
            app._CHATC.clear()
            runs = [one_round(p, browser, base) for _ in range(a.n)]
            for i, label in enumerate(("cold", "tap", "again")):
                v = sorted(r[i] for r in runs)
                print(
                    f"{os.path.basename(path)} ({os.path.getsize(path) // 10**6} MB) {label:5s} median {v[len(v) // 2]:6.0f} ms  max {v[-1]:6.0f} ms"
                )
            v = sorted(cold_visible(p, browser, base) for _ in range(a.n))
            print(
                f"{os.path.basename(path)} ({os.path.getsize(path) // 10**6} MB) seen  median {v[len(v) // 2]:6.0f} ms  max {v[-1]:6.0f} ms  (cold: newest messages visible)"
            )
        browser.close()
    stop()


if __name__ == "__main__":
    main()
