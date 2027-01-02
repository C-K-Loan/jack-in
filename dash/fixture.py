#!/usr/bin/env python3
"""Deterministic FIXTURE / DEMO mode for cct-dash: the real handler and page, fed by a throwaway HOME with fixed data, frozen clock, no
tmux/ssh/cct calls, and a fake `cct send`. Nothing touches ~/.cct or any real agent. Used by the browser tests; also a safe demo:
    python3 fixture.py --port 8798 [--rows 150] [--no-freeze]      (loopback only)
The clock is frozen at NOW (a fixed epoch) so every age, stamp and screenshot is identical run to run: the browser must freeze Date to
the same instant (tests use page.clock.set_fixed_time(NOW))."""
import argparse, atexit, json, os, shutil, signal, sys, tempfile, time, types

NOW = 1793500000          # 2026-11-01 02:26:40 UTC
ISO = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - dt))
HERE = os.path.dirname(os.path.abspath(__file__))


_HOMES: list = []


@atexit.register
def _drop_homes():
    """The fixture HOMEs of this process go with it."""
    for home in _HOMES:
        shutil.rmtree(home, ignore_errors=True)


def build_home(n_extra=0):
    """Write the fixture HOME; returns (home, rows). n_extra adds that many filler agents (long-list perf)."""
    home = tempfile.mkdtemp(prefix="cctdash-fixture-")
    _HOMES.append(home)
    os.makedirs(f"{home}/.cct/fleet-reports"); os.makedirs(f"{home}/.claude/agent-status")
    W = lambda p, o: open(f"{home}/{p}", "w").write(json.dumps(o))
    rows, status = [], []

    def agent(name, fleet, state="live", engine="claude", ram=300, age=120, st=None, reason="", task="", uuid=None, tx=500_000):
        u = uuid or f"00000000-0000-4000-8000-{len(rows):012d}"
        rows.append({"name": name, "engine": engine, "cwd": f"/home/user/{fleet or 'misc'}", "mapping_uuid": u, "cct_uuid": u, "v2_uuid": u, "fleet": fleet,
                     "account": "", "tags": [], "parent": "", "model": "claude-sonnet-5-5" if engine == "claude" else "gpt-6", "started": NOW - 7200, "state": state,
                     "flags": [], "loc": "linux/host-a", "ram_mb": ram if state == "live" else None, "procs": 2, "acct": "a", "size": "62x42", "attached": False,
                     "activity": NOW - age, "live_uuid": u if state == "live" else "", "cfg": "default", "tok": u[-6:], "proc": "node", "org": "", "org_source": "",
                     "org_detail": "", "junk": False, "msg_ts": NOW - age, "tx_bytes": tx, "tx_mtime": NOW - age, "age_ts": NOW - age, "age_src": "message", "age_txt": ""})
        if st:
            status.append({"session_name": name, "identifier": u, "state": st, "reason": reason, "task": task, "updated_at": ISO(age), "started_at": ISO(7000)})
        return u

    agent("alpha-manager", "alpha", ram=900, age=40, st="working", reason="coordinating lanes", task="ship the alpha release")
    agent("alpha-dev-1", "alpha", ram=500, age=75, st="working", reason="writing the parser", task="parser rewrite")
    agent("alpha-dev-2", "alpha", ram=480, age=2900, st="waiting", reason="waiting on alpha-dev-1 --on agent")
    agent("alpha-review", "alpha", state="dormant", age=90000, st="done", reason="review finished")
    agent("beta-manager", "beta", ram=800, age=30, st="blocked", reason="HARD: need the signing key | Q: which signing key should the beta build use? --on human", task="beta signing")
    agent("beta-dev", "beta", ram=420, age=300, st="working", reason="building", task="beta build")
    agent("gamma-manager", "gamma", ram=700, age=3100, st="idle", reason="between tasks")
    agent("gamma-codex", "gamma", engine="codex", ram=350, age=500, st="working", reason="refactor", task="codex refactor")
    agent("solo-helper", "", ram=200, age=15, st="working", reason="one-off helper", task="one-off helper")
    agent("secret-dev", "org-x-secret", ram=250, age=600, st="working", reason="hidden fleet work", task="hidden work")
    agent("delta-manager", "delta", ram=260, age=100, st="working", reason="legacy report fleet", task="legacy fleet")
    agent("eps-manager", "eps", ram=240, age=100, st="working", reason="sparse report fleet", task="sparse fleet")
    agent("review-agent", "alpha", ram=300, age=200, st="working",
          reason="drafted the plan | REVIEW: /home/user/alpha/plan.md please look at the plan", task="plan review")
    rows.append({**rows[0], "name": "host-a:remote-1", "remote": True, "state": "live", "remote_state": "working", "fleet": "gamma", "loc": "linux/host-a",
                 "mapping_uuid": "", "live_uuid": "", "msg_ts": NOW - 90, "age_ts": NOW - 90, "age_str": "1m", "ram_mb": 410, "tx_bytes": None})
    for i in range(n_extra):
        f = ("alpha", "beta", "gamma", "")[i % 4]
        agent(f"filler-{i:03d}", f, state="live" if i % 5 else "dormant", ram=200 + i, age=60 + i * 37, st="working" if i % 3 else "idle", reason=f"filler task {i}", task=f"filler task {i}")
    for s in status:
        W(f".claude/agent-status/{s['session_name']}.json", s)
    W(".cct/fleet-repos.json", {"alpha": ["acme/widgets", "acme/missing"], "beta": ["acme/broken"], "bad name!": ["x/y"], "gamma": ["not a repo"]})
    W(".cct/orgs.json", {"v": 1, "orgs": [{"org": "Alpha Co", "mission": "ship alpha and beta", "fleets": ["alpha", "beta"]}, {"org": "Gamma Labs", "mission": "gamma research", "fleets": ["gamma"]}],
                         "hidden": {"fleets": ["org-x-*"], "agent_prefixes": []}})
    W(".cct/fleet-reports/alpha.json", {"v": 1, "fleet": "alpha", "manager": "alpha-manager", "host": "host-a", "ts": ISO(600), "cooking": "alpha release candidate in progress",
        "roadmap": [{"item": "parser rewrite", "state": "active", "note": "see https://example.com/spec"}, {"item": "docs", "state": "queued"}, {"item": "bench", "state": "done"}],
        "lanes": [{"lane": "core", "agents": ["alpha-dev-1", "alpha-dev-2"], "doing": "parser", "since": ISO(200000)}], "needs_human": []})
    W(".cct/fleet-reports/beta.json", {"v": 1, "fleet": "beta", "manager": "beta-manager", "host": "host-a", "ts": ISO(4000), "cooking": "beta build blocked on signing",
        "roadmap": [{"item": "signing", "state": "blocked", "note": "needs the key", "task": "send the key to the build host", "since": ISO(200000), "checked": ISO(400000)}], "lanes": [],
        "needs_human": [{"item": "signing key", "why": "only the human holds it", "since": ISO(9000), "checked": ISO(7300), "answer_type": "yn"}]})
    W(".cct/fleet-reports/delta.json", {"v": 1, "fleet": "delta", "ts": ISO(100), "cooking": "legacy report: no roadmap, lanes or needs fields"})
    W(".cct/fleet-reports/eps.json", {"v": 1, "fleet": "eps", "manager": "eps-manager", "ts": ISO(100), "roadmap": [{"item": "x"}], "lanes": [{"lane": "solo"}, "junk", {"doing": "no lane name"}], "needs_human": [{"item": "n"}]})
    # alpha's roadmap journal: consistent with alpha.json's current roadmap (parser active, docs queued, bench done) so startup adds no events
    os.makedirs(f"{home}/.cct/fleet-reports-journal")
    D_ = lambda days: NOW - days * 86400
    J = [{"ts": D_(9), "k": "appeared", "item": "Signup video", "state": "queued"}, {"ts": D_(7), "k": "state", "item": "Signup video", "from": "queued", "to": "active"},
         {"ts": D_(5), "k": "state", "item": "Signup video", "from": "active", "to": "done"}, {"ts": D_(3), "k": "pruned", "item": "Signup video", "last": "done"},
         {"ts": D_(8), "k": "appeared", "item": "Legacy cleanup", "state": "queued"}, {"ts": D_(6), "k": "state", "item": "Legacy cleanup", "from": "queued", "to": "active"},
         {"ts": D_(2), "k": "dropped", "item": "Legacy cleanup", "last": "active"},
         {"ts": D_(4), "k": "appeared", "item": "parser rewrite", "state": "queued"}, {"ts": D_(1), "k": "state", "item": "parser rewrite", "from": "queued", "to": "active"},
         {"ts": D_(4), "k": "appeared", "item": "docs", "state": "queued"}, {"ts": D_(4), "k": "appeared", "item": "bench", "state": "active"}, {"ts": D_(2), "k": "state", "item": "bench", "from": "active", "to": "done"},
         {"ts": D_(4), "k": "cooking", "to": "docs sprint"}, {"ts": NOW - 600, "k": "cooking", "from": "docs sprint", "to": "alpha release candidate in progress"}]
    open(f"{home}/.cct/fleet-reports-journal/alpha.jsonl", "w").write("".join(json.dumps(e) + "\n" for e in J))
    os.makedirs(f"{home}/alpha"); open(f"{home}/alpha/plan.md", "w").write("# Plan\n\n- step one\n- step two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    return home, rows


def install(home, rows, freeze=True):
    """Point the app at the fixture. Call BEFORE `import app` for the env part: this function sets HOME then imports."""
    os.environ["HOME"] = home
    profile = f"{home}/.cct/config"
    with open(profile, "w") as fh:
        fh.write("CCT_DB=off\nCCT_DB_STORES=\n")
        # a lab-shaped dash: the `home` plugin, the local machine's name and org options (none ships as a default)
        fh.write("CCT_PLUGINS=home\n"
                 "CCT_DASH_HOST_META=local=linux/host-a\n"
                 "CCT_DASH_ORG_OPTIONS=Human,Demo,Org-H,Career,Org-A,Org-S,Acme,Study,MLX\n")
    os.environ.update(CCT_PROFILE=profile, CCT_DIR=f"{home}/.cct", CCT_DB_DIR=f"{home}/.cct/db",
                      CCT_DB="off", CCT_DB_STORES="", CCT_DB_PRIMARY="local", CCT_SSH_MUX="off")
    os.environ["CCT_DASH_NUDGE"] = "0"
    # The fixture's HOME is its own sandbox: every dash state path defaults under it. The sandbox defaults of the
    # test bootstrap (folders named cctdash-test-*: CCT_DASH_JOURNAL, _SENDQ, _VOICE_NOTES_DIR ...) would hide what
    # is seeded above and, inherited by a spawned fixture server, switch queue persistence and voice notes on.
    for _k, _v in list(os.environ.items()):
        if _k.startswith("CCT_DASH_") and "/cctdash-test-" in _v:
            del os.environ[_k]
    sys.path.insert(0, HERE)
    if freeze:
        time.time = lambda: NOW
    import app
    app.HOME = home
    now = NOW if freeze else time.time()
    for r in rows:
        r.setdefault("flags", [])
    app.resolve_columns(rows)
    data = {"generated": int(now), "map_dir": f"{home}/.cct", "counts": {"total": len(rows), "live": sum(r["state"] == "live" for r in rows), "dormant": sum(r["state"] != "live" for r in rows), "flagged": sum(bool(r["flags"]) for r in rows), "junk": 0, "ram_mb": sum(r.get("ram_mb") or 0 for r in rows), "remote": 1}, "rows": rows}
    app.collect = lambda: data
    app.CACHE["data"], app.CACHE["t"] = data, now + 10**9
    live = [r["name"] for r in rows if r["state"] == "live" and not r.get("remote")]
    app.tmux_sessions = lambda: {n: 1 for n in live}
    app.STATE.update({n: {"state": "working" if i % 2 else "idle", "sub": "", "detail": "", "text": "", "engine": "claude", "pane_idle_s": 5 + i} for i, n in enumerate(live)})
    app._capture = lambda n: f"fixture screen for {n}\n> "
    app.live_tail = lambda n, e: None
    app.own_addrs = lambda: {"127.0.0.1"}
    app.DUP_WINDOW_S = 0
    real = app.subprocess
    def run(cmd, **kw):
        if cmd[:2] == ["cct", "draft"]:
            return types.SimpleNamespace(returncode=0, stdout="cct draft: 'x' input line is empty\n", stderr="")
        if cmd and cmd[0].endswith("gh") and "-R" in cmd and cmd[cmd.index("-R") + 1] == "acme/widgets":   # canned GitHub answer for the fleet->repo tests
            kind = cmd[1]
            out = ('[{"number":41,"title":"Ship <b>cards</b> view","url":"https://github.com/acme/widgets/pull/41","isDraft":false,"author":{"login":"ck"},"updatedAt":"2026-11-08T10:00:00Z","reviewDecision":"APPROVED"},'
                   '{"number":42,"title":"WIP evil link","url":"javascript:alert(1)","isDraft":true,"author":{"login":"x"},"updatedAt":"2026-11-08T10:00:00Z"}]') if kind == "pr" else \
                  '[{"number":7,"title":"Parser drops tokens","url":"https://github.com/acme/widgets/issues/7","author":{"login":"ck"},"updatedAt":"2026-11-07T10:00:00Z","labels":[{"name":"bug"}]}]'
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")
        if cmd and cmd[0].endswith("cct") and cmd[1:2] == ["org"] and cmd[2:3] and cmd[2] in ("add-fleet", "move-fleet", "remove-fleet"):   # the org verbs the click-assign control runs (#121), applied to the fixture's own orgs.json
            try:
                d = json.load(open(app.ORGS_FILE))
                fleet, to = (cmd[4], cmd[3]) if cmd[2] == "add-fleet" else (cmd[3], cmd[4] if len(cmd) > 4 else "")
                for o in d["orgs"]:
                    o["fleets"] = [f for f in o["fleets"] if f != fleet]
                for o in d["orgs"]:
                    if o["org"] == to:
                        o["fleets"].append(fleet)
                json.dump(d, open(app.ORGS_FILE, "w"))
            except (OSError, ValueError, KeyError, IndexError) as e:
                return types.SimpleNamespace(returncode=1, stdout="", stderr=f"fixture org verb failed: {e}")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if "send" in cmd[:4]:
            time.sleep(0.4)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return types.SimpleNamespace(returncode=1, stdout="", stderr="fixture: no external commands")
    app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=real.TimeoutExpired, Popen=real.Popen, PIPE=real.PIPE, DEVNULL=real.DEVNULL, CalledProcessError=real.CalledProcessError)
    app._remote_rows_once = lambda: []
    return app


def serve(port=0, extra=0, freeze=True):
    """Start the fixture server in a thread; returns (base_url, app, stop)."""
    import http.server, threading
    home, rows = build_home(extra)
    app = install(home, rows, freeze)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), app.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}", app, srv.shutdown


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8798); ap.add_argument("--rows", type=int, default=0); ap.add_argument("--no-freeze", action="store_true")
    a = ap.parse_args()
    before = signal.getsignal(signal.SIGTERM)   # the default, or coverage's handler: it still runs, so the process ends as it did
    def stop_on(signum, _frame):   # tests terminate() the server, which skips atexit
        _drop_homes()
        signal.signal(signum, before)
        signal.raise_signal(signum)
    signal.signal(signal.SIGTERM, stop_on)
    base, _, _ = serve(a.port, a.rows, not a.no_freeze)
    print(f"cct-dash FIXTURE on {base} (frozen clock {NOW}); Ctrl-C to stop", flush=True)
    while True:   # short naps: a SIGTERM that lands just before a sleep, or on another thread, wakes nothing; the handler runs when this one does
        time.sleep(0.1)
