#!/usr/bin/env python3
"""Rerunnable bench for the dashboard send path: POST /api/send latency (request time and time-to-delivered) and GET /api/chat latency
while a send is in flight, for {idle local, busy local, remote} x N, sync (the old behaviour) vs async.

Default mode is IN-PROCESS: the real HTTP handler on a loopback port, with `cct send` replaced by a sleep that models the target
(idle ~1.3 s, busy until its turn ends, remote = ssh hop + wait). It touches no real agent and no store. Usage:
  python3 tools/bench_send.py [--n 3] [--idle 1.3] [--busy 15] [--remote 5]
  python3 tools/bench_send.py --url http://127.0.0.1:8765 --agent NAME [--n 3]   # LIVE: POSTs real sends to NAME
For --url/--agent use ONLY a throwaway test agent you spawned and will kill afterwards; never a live conversation partner."""
import argparse, json, os, statistics, subprocess, sys, threading, time, types, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


_TOK = {}
def token(base):   # RC2 (#24): every POST needs the page's per-boot X-Dash token; read it from the served page, none on older builds
    if base not in _TOK:
        import re
        html = urllib.request.urlopen(urllib.request.Request(base + "/", headers={"User-Agent": "Mozilla/5.0 bench"}), timeout=30).read().decode()
        m = re.search(r'DASH_TOKEN="([0-9a-f]{8,})"', html)
        _TOK[base] = m.group(1) if m else ""
    return _TOK[base]

def call(base, path, body=None):
    host = base.split("//")[1]
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Origin": base, "User-Agent": "Mozilla/5.0 bench", **({"X-Dash": token(base)} if token(base) else {})} if body is not None else {"User-Agent": "Mozilla/5.0 bench"})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=200) as r:
            code, out = r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        code, out = e.code, {}
    return code, out, (time.perf_counter() - t) * 1000


def one(base, target, i, mode):
    """returns (post_ms, delivered_ms, chat_ms list while in flight)"""
    chat, stop = [], threading.Event()
    def poll():
        while not stop.is_set():
            chat.append(call(base, "/api/chat?name=" + urllib.parse.quote(target))[2]); time.sleep(0.25)
    th = threading.Thread(target=poll, daemon=True); th.start()
    t0 = time.perf_counter()
    code, res, post_ms = call(base, "/api/send", {"name": target, "text": f"bench {mode} {i} {time.time()}"})
    delivered = post_ms
    if code == 202:
        while True:
            c2, st, _ = call(base, "/api/send-status?id=" + res["send_id"])
            if st.get("state") == "done":
                break
            time.sleep(0.2)
        delivered = (time.perf_counter() - t0) * 1000
    stop.set(); th.join()
    return code, post_ms, delivered, chat


def report(label, rs):
    posts = [r[1] for r in rs]; dl = [r[2] for r in rs]; ch = [c for r in rs for c in r[3]] or [0]
    print(f"  {label:<12} POST {statistics.median(posts):8.0f} ms  delivered {statistics.median(dl):8.0f} ms  GET /api/chat during: median {statistics.median(ch):.0f} ms max {max(ch):.0f} ms  (codes {sorted(set(r[0] for r in rs))})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=3); ap.add_argument("--idle", type=float, default=1.3)
    ap.add_argument("--busy", type=float, default=15); ap.add_argument("--remote", type=float, default=5)
    ap.add_argument("--url"); ap.add_argument("--agent")
    a = ap.parse_args()
    if a.url:
        if not a.agent:
            sys.exit("--url needs --agent <throwaway test agent>")
        print(f"LIVE {a.url} -> {a.agent} x{a.n}")
        report("live", [one(a.url, a.agent, i, "live") for i in range(a.n)])
        return
    import urllib.parse, http.server
    import app
    delay = {"idle-a": a.idle, "busy-a": a.busy, "gpu-host:rem-a": a.remote}
    real = subprocess.run
    def run(cmd, **kw):
        if cmd[:2] == ["cct", "draft"]:
            return types.SimpleNamespace(returncode=0, stdout="cct draft: 'x' input line is empty\n", stderr="")
        if "send" not in cmd[:4]:
            return real(cmd, **kw)
        tgt = [c for c in cmd[2:] if c in delay][0]
        time.sleep(delay[tgt])
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    app.known_rows = lambda: {"idle-a": {"name": "idle-a", "engine": "claude"}, "busy-a": {"name": "busy-a", "engine": "claude"},
                              "gpu-host:rem-a": {"name": "gpu-host:rem-a", "remote": True, "state": "live", "remote_state": "working"}}
    app.tmux_sessions = lambda: {"idle-a": 1, "busy-a": 1}
    app._capture = lambda n: ""
    app.remote_chat_payload = lambda n, r, v, s: (404, {"error": "remote chat has no data path"})
    app.DUP_WINDOW_S = 0
    orig = app.send_message
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    print(f"in-process bench, N={a.n}, modeled cct send: idle {a.idle}s busy {a.busy}s remote {a.remote}s")
    for mode in ("sync (old)", "async (new)"):
        app.send_message = (lambda *x, **k: orig(*x, **{**k, "asyncmode": False})) if mode.startswith("sync") else orig
        print(mode)
        for label, tgt in (("idle local", "idle-a"), ("busy local", "busy-a"), ("remote", "gpu-host:rem-a")):
            report(label, [one(base, tgt, i, mode) for i in range(a.n)])
    srv.shutdown()


if __name__ == "__main__":
    main()
