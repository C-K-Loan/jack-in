#!/usr/bin/env python3
"""The chat widget sorts by the human's last message TO an agent (USER 12-24): typed, voice and upload sends and a `cct send` of the human move an agent up; agent-to-agent traffic moves
nobody. Agents the human never wrote to follow by name, the call agent stays first on a phone. The sends are the real routes with a stand-in `cct`; the transcripts are temp files."""
from _pageerr import page_errors
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # made-up old names
import base64, http.client, http.server, json, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))
WORK = tempfile.mkdtemp(prefix="widget-order-")
with open(os.path.join(WORK, "cct"), "w") as f:
    f.write("#!/bin/sh\nexit 0\n")
os.chmod(os.path.join(WORK, "cct"), 0o700)
os.environ.update(PATH=WORK + os.pathsep + os.environ["PATH"], CCT_DASH_SENDLOG=os.path.join(WORK, "sends.jsonl"), CCT_PLUGINS="calls")

import app
import _t

check = _t.checker("wo", width=100, cut=300)
now = int(time.time())
NAMES = ["old-oncall", "alpha", "beta", "gamma", "delta"]
ROWS = [{"name": n, "engine": "claude", "cwd": "/tmp", "mapping_uuid": "u-" + n, "fleet": "t", "state": "live", "flags": [], "loc": "linux/host-a", "ram_mb": 10, "procs": 1, "junk": False,
         "msg_ts": now - 60, "tx_bytes": 1, "tx_mtime": now, "age_ts": now, "age_src": "message", "age_txt": "", "model": "m", "live_uuid": "unknown"} for n in NAMES]
app.CACHE["data"] = {"generated": now, "map_dir": "x", "counts": {}, "rows": ROWS}
app.CACHE["t"] = time.time() + 10**9
app.tmux_sessions = lambda: dict.fromkeys(NAMES, 1)
app.known_rows = lambda: {r["name"]: dict(r) for r in ROWS}
app._capture = lambda n: "screen"
app.live_tail = lambda n, e: None
app._last_msgs = lambda n: (None, [])
app._row_paths = lambda r: [os.path.join(WORK, r["name"] + ".jsonl")]
app.VOICESEND.transcribe = lambda *a, **k: (200, {"ok": True, "text": "said by voice", "ms": 1})


def transcript(name, text, at):
    """One prompt row in `name`'s transcript, then index it as the background thread would."""
    path = os.path.join(WORK, name + ".jsonl")
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), "message": {"role": "user", "content": text}}) + "\n")
    app.CONV_INDEX.update(path)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"
PAGE = {"Origin": BASE, "User-Agent": "Mozilla/5.0 test", "Content-Type": "application/json", "X-Dash": app.DASH_TOKEN}


def post(path, body, headers=PAGE):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=60)
    c.request("POST", path, body=json.dumps(body), headers=headers)
    r = c.getresponse()
    out = r.status, json.loads(r.read())
    c.close()
    return out


def human():
    app._RECENT_C[0] = 0.0
    return app.dock_payload()["human"]


def until_human(name, after):
    end = time.time() + 20
    while human().get(name, 0) <= after and time.time() < end:
        time.sleep(0.1)
    return human().get(name, 0) > after


# ---- what counts as a message of the human
check("nothing written yet: nobody has a human time", human(), {})
transcript("beta", "[from alpha] the build is green", now - 50)
transcript("beta", "[from cct-harness-system] status?", now - 40)
app._sendlog({"ts": now, "name": "alpha", "sender": "cct-harness-system", "rc": 1})
check("agent-to-agent traffic and the service's own sends are no human message", human(), {})
transcript("delta", "typed into the pane", now - 500)
transcript("gamma", f"[from {app.dashchat.HUMAN_NAME}@laptop] from my shell", now - 400)
check("typed into a pane, and the human's own `cct send`", human(), {"delta": now - 500, "gamma": now - 400})

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # no browser on this host (lane 2): the checks above still count, only the page part is skipped
    srv.shutdown()
    print(f"{check.bad} FAILED" if check.bad else "all passed (skip: playwright not installed, page part not run)")
    sys.exit(1 if check.bad else 0)

LIST = "[...document.querySelectorAll('#dock .dklist [data-dk]')].map(e=>e.dataset.dk)"
with sync_playwright() as p:
    br = p.chromium.launch()
    pages, errs = {}, []
    for label, size in (("desktop", {"width": 1440, "height": 900}), ("phone", {"width": 390, "height": 800})):
        pg = pages[label] = br.new_page(viewport=size)
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(BASE + "/")
        pg.wait_for_function("window.__dkReady&&rows.length>=5", timeout=30000)
    pages["desktop"].evaluate("openFullChat('alpha')")

    def order(label, names):
        pg = pages[label]
        pg.evaluate("(async()=>{await dkPoll();DKF.role='';DK.lhtml=null;dkRender()})()")
        pg.wait_for_function("([js,n])=>JSON.stringify(eval(js).filter(x=>n.includes(x)))===JSON.stringify(n)", arg=[LIST, names], timeout=20000)
        return [n for n in pg.evaluate(LIST) if n in names]

    def both(what, names):
        app._RECENT_C[0] = 0.0
        check(f"desktop: {what}", order("desktop", names), names)
        want = ["old-oncall", *[n for n in names if n != "old-oncall"]]
        check(f"phone, the call agent first: {what}", order("phone", want), want)

    both("by the human's last message", ["gamma", "delta"])

    time.sleep(1.1)
    st, res = post("/api/send", {"name": "delta", "text": "typed on the dash"})
    check("a typed send is taken", (st, until_human("delta", now - 100)), (202, True))
    both("a typed send moves its agent to the top", ["delta", "gamma"])

    time.sleep(1.1)
    mark = int(time.time()) - 1
    st, res = post("/api/voice-send", {"name": "gamma", "clip": "clip-order-1", "parts": [{"seq": 0, "mime": "audio/webm", "data": base64.b64encode(b"a" * 4000).decode()}]})
    check("a voice send is taken", (st, until_human("gamma", mark)), (202, True))
    both("a voice send moves its agent to the top", ["gamma", "delta"])

    time.sleep(1.1)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 32).decode()
    st, res = post("/api/upload", {"name": "delta", "data": png})
    check("an upload is taken", (st, res["ok"]), (200, True))
    both("an upload moves its agent to the top", ["delta", "gamma"])

    held = human()
    st, res = post("/api/upload", {"name": "alpha", "data": png}, {k: v for k, v in PAGE.items() if k != "User-Agent"})
    check("an upload that is not from the page is no message of the human", (st, human()), (200, held))
    transcript("alpha", "[from beta] please look", int(time.time()) + 60)
    check("a later agent-to-agent message changes no human time", human(), held)
    both("... and nobody moves", ["delta", "gamma"])

    pg = pages["desktop"]
    check("agents the human never wrote to follow, by name", pg.evaluate("(()=>{DKF.role='devs';const k=DKROLES.devs,re=k.re;k.re=/./;const o=dkFilterList().map(f=>f.r.name);k.re=re;DKF.role='';return o})()"),
          ["delta", "gamma", "alpha", "beta", "old-oncall"])
    check("no page errors", page_errors(errs), [])
    br.close()
srv.shutdown()
print("all passed" if not check.bad else f"{check.bad} FAILED")
sys.exit(1 if check.bad else 0)
