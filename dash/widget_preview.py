#!/usr/bin/env python3
"""PREVIEW of the chat widget on the fixture dash (fixture.py): a throwaway HOME, one fake agent, nothing is ever typed or run.
Not a test. It listens on 127.0.0.1 only; put a TLS front that listens on the tailnet address before it (an https app cannot load
a widget over http). The front sends `Host` with its port and overwrites `X-Cct-Peer` with the real client.

    python3 widget_preview.py --port 8799 --front dash.example --origin https://app.example --client 100.64.0.1

--client: the tailnet address of a device that may use the preview (repeat it). The microphone is on for the given origins; what
it "hears" is a fixed line, no speech service is asked and no sound is stored."""
import argparse
import json
import os
import sys
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8799)
ap.add_argument("--front", required=True, help="host name of the TLS front")
ap.add_argument("--origin", action="append", required=True, help="an app that may show the chat (repeat)")
ap.add_argument("--client", action="append", default=[], help="tailnet address of an owner's device (repeat)")
args = ap.parse_args()
os.environ["CCT_DASH_ORIGINS"] = args.front

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixture  # noqa: E402

AGENT = "preview-agent"
home, rows = fixture.build_home()
app = fixture.install(home, rows, freeze=False)
row = {"name": AGENT, "fleet": "preview", "cct_uuid": "c1", "mapping_uuid": "u1", "state": "live", "started": "2026-12-29T00:00:00", "engine": "claude"}
app.known_rows = lambda: {AGENT: row}
app.tailnet_owner_ok = lambda ip: ip in args.client
items = [{"id": "1", "ts": "2026-12-29T00:00:00Z", "role": "assistant", "text": "This is the preview. Nothing you write here reaches an agent."}]


def chat(name, view="", since="", anchor=None, limit=0):
    token = str(len(items))
    return 200, {"live": True, "source": "transcript", "token": token, **({"unchanged": True} if since == token else {"items": items})}


def wait(name, view="", since="", anchor=None, limit=0, wait=0.0, gone=None):
    end = time.monotonic() + 5
    while time.monotonic() < end and since == str(len(items)):
        time.sleep(0.2)
    code, got = chat(name, since=since)
    return code, {**got, "held": True}


def send(name, text, now=False, human=False, park=False, asyncmode=False, device=None, verb=None):
    items.append({"id": str(len(items) + 1), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "role": "user", "text": text})
    job = f"s{len(items)}"
    app._SENDJOBS[job] = {"id": job, "name": name, "state": "done", "t": time.time(), "code": 200, "result": {"ok": True, "rc": 0, "label": "delivered"}}
    return 202, {"ok": True, "send_id": job}


app.chat_payload, app.chat_payload_wait, app.send_message = chat, wait, send
app.prewake = lambda name, who=None: (202, {"ok": True, "started": False})
app.voiceclient.transcribe = lambda data, mime: (200, {"ok": True, "text": "these words stand in for what you said"})
os.makedirs(f"{home}/.cct", mode=0o700, exist_ok=True)  # a private dir, like every cct home folder
with open(f"{home}/.cct/widget-apps.json", "w", encoding="utf-8") as fh:
    apps = [{"origin": o, "label": f"preview{n}", "agent": AGENT, "fleet": "preview", "ids": ["c1", "u1"], "added": 1, "mic": True} for n, o in enumerate(args.origin)]
    json.dump({"v": 1, "apps": apps}, fh)

from http.server import ThreadingHTTPServer  # noqa: E402

server = ThreadingHTTPServer(("127.0.0.1", args.port), app.H)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
print(f"widget preview on 127.0.0.1:{args.port} (fixture HOME {home}); Ctrl-C to stop", flush=True)
try:
    while True:
        time.sleep(3600)
except KeyboardInterrupt:
    pass
