#!/usr/bin/env python3
"""Dash review D20: collect() ran `glob("~/.codex/sessions/**/rollout-*-<id>.jsonl", recursive=True)` for EVERY live codex row: a walk of the whole sessions tree per row and pass, although
open_rollouts() on the line above had just read that very path from the process's fd link. Also: the transcript index collect() builds was thrown away while the chat path rebuilt its own
copy within the same 10 s, and box_stuck_map() was called twice per live row. Now:
 * a live codex row takes its rollout path from the fd link (ROLLOUT_PATH); the 60 s index (codex_rollout) and then the walk are fallbacks, so the model is found exactly as before
 * the fresh index of a collect() is also the cached one
 * box_stuck_map() is read once per pass.
The number printed is recursive walks of the codex tree and their time per collect(). Run with DASH_DIR=<another checkout>/dash for the 'before'."""
import _bootstrap  # isolate the host profile/DB before importing the app
import glob, json, os, sys, tempfile, time
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
NEW = hasattr(app, "_rollout_glob")
bad = 0
def check(label, ok, extra=""):
    global bad
    if not NEW: return
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])
tmp = tempfile.mkdtemp(); home = os.path.join(tmp, "home"); os.environ["HOME"] = home
maps = os.path.join(tmp, "maps"); os.makedirs(os.path.join(maps, "ids")); app.MAP_DIR = maps
NCODEX, OLD = 6, 3000   # live codex agents; old rollout files in the tree (a year of use)
def uid(k): return f"{k:08d}-0000-4000-8000-000000000000"
tree = os.path.join(home, ".codex", "sessions")
for k in range(OLD):
    d = os.path.join(tree, "2026", f"{k % 12 + 1:02d}", f"{k % 28 + 1:02d}"); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, f"rollout-2026-01-01T00-00-00-{uid(100000 + k)}.jsonl"), "w").write("{}\n")
PATHS = {}
for k in range(NCODEX):
    d = os.path.join(tree, "2026", "12", "06"); os.makedirs(d, exist_ok=True)
    PATHS[uid(k)] = os.path.join(d, f"rollout-2026-12-06T10-00-00-{uid(k)}.jsonl")
    open(PATHS[uid(k)], "w").write(json.dumps({"type": "turn_context", "payload": {"model": f"gpt-model-{k}"}}) + "\n")
    json.dump({"engine": "codex", "cwd": "/tmp", "uuid": uid(k), "fleet": "f"}, open(os.path.join(maps, f"cx{k}.json"), "w"))
json.dump({"engine": "claude", "cwd": "/tmp", "uuid": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "fleet": "f"}, open(os.path.join(maps, "cl.json"), "w"))
names = [f"cx{k}" for k in range(NCODEX)] + ["cl"]
app.tmux_sessions = lambda: {n: {"pid": 1000 + i, "size": "80x24", "acct": "a", "activity": 0, "attached": False, "dead": False, "wactivity": 0} for i, n in enumerate(names)}
app.ram_by_pid = lambda: ((lambda pid: (10, 1)), {})
app.proc_info = lambda pid: {"argv_uuid": None, "cfg": None, "tok": None, "engine": None}
app.resolve_org = lambda row: ("org", "", "")
app._remote_rows_once = lambda *a, **k: []
MODE = {"fd": True}
def fake_open_rollouts(pid, kids):
    u = uid(pid - 1000)
    if pid - 1000 >= NCODEX: return []
    if MODE["fd"]: app.ROLLOUT_PATH[u] = PATHS[u]
    return [u]
app.open_rollouts = fake_open_rollouts
W = {"n": 0, "s": 0.0}; real_glob = glob.glob
def counted(pat, *a, **k):
    if k.get("recursive") and ".codex" in pat:
        t = time.perf_counter(); r = real_glob(pat, *a, **k); W["n"] += 1; W["s"] += time.perf_counter() - t; return r
    return real_glob(pat, *a, **k)
app.glob.glob = counted
BS = {"n": 0, "v": {"cx1": 4}}
def bsm(now=None): BS["n"] += 1; return BS["v"]
app.box_stuck_map = bsm
def run():
    W.update(n=0, s=0.0); BS["n"] = 0; t = time.perf_counter(); rows = {r["name"]: r for r in app.collect()["rows"]}; return rows, time.perf_counter() - t
app._CXI.update(t=time.time(), v={})   # the 60 s index is warm and does not know today's files: the worst case for the fallbacks
rows, dt = run(); rows, dt = run()
print(f"     {'after' if NEW else 'BEFORE (other code)'}: one collect(), {NCODEX} live codex agents, {OLD + NCODEX} rollout files in the tree: {W['n']} walks of the tree, {W['s'] * 1000:.1f} ms in them (collect {dt * 1000:.1f} ms)")
check("no walk of the codex tree: the path comes from the fd link open_rollouts just read", W["n"] == 0, W)
check("every live codex row has its model from its own rollout, and its live uuid", all(rows[f"cx{k}"].get("model") == f"gpt-model-{k}" and rows[f"cx{k}"]["live_uuid"] == uid(k) for k in range(NCODEX)), {n: r.get("model") for n, r in rows.items()})
check("box_stuck_map is read once per pass (was twice per live row), and the flag is on the stuck agent only", BS["n"] == 1 and any("stuck" in f.lower() or "box" in f.lower() for f in rows["cx1"]["flags"]) and not any("box" in f.lower() for f in rows["cx2"]["flags"]), (BS, rows["cx1"]["flags"]))
if NEW:
    MODE["fd"] = False; app.ROLLOUT_PATH.clear(); app._CXI["t"] = 0.0; rows, dt = run()
    check("fallback 1, no fd link known: ONE walk builds the 60 s index for all rows (not one walk per row), models still right", W["n"] == 1 and all(rows[f"cx{k}"].get("model") == f"gpt-model-{k}" for k in range(NCODEX)), W)
    app._CXI.update(t=time.time(), v={}); rows, dt = run()
    check("fallback 2, neither the fd link nor a warm index knows the file: the walk per id, as before, models still right", W["n"] == NCODEX and all(rows[f"cx{k}"].get("model") == f"gpt-model-{k}" for k in range(NCODEX)), W)
    app._IDX.update(v={"stale": ["x"]}, t=0.0); MODE["fd"] = True; n = [0]; real_idx = app.transcript_index
    def cidx(): n[0] += 1; return real_idx()
    app.transcript_index = cidx; run(); a = app.transcript_index_cached()
    check("the index a collect() built is the cached one: the chat path does not build it again", n[0] == 1 and "stale" not in a and time.time() - app._IDX["t"] < 5, (n, list(a)[:3]))
print(("FAILED" if bad else "all ok") if NEW else "(no checks: other code)"); sys.exit(1 if bad else 0)
