#!/usr/bin/env python3
"""No silent-empty cells. Part A: every row of the real collect() plus one synthetic row per reason path must resolve age/tok/model/ram or carry a
reason. Part B (needs playwright + the scratch server this test starts): the rendered Sessions table has no empty cell except flags and the kill column.
Run: python3 tests/test_cells.py   (B is skipped when playwright is missing)"""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, subprocess, tempfile, time, socket, signal
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=84, want_default=False)

def holes(r):
    out = []
    w = r.get("why") or {}
    if not (r.get("age_ts") or r.get("age_txt")) and "age" not in w: out.append("age")
    if not r.get("tx_bytes") and "tok" not in w: out.append("tok")
    if not r.get("model") and "model" not in w: out.append("model")
    if r.get("ram_mb") is None and "ram" not in w: out.append("ram")
    for c, v in w.items():
        if not (isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and x.strip() for x in v)): out.append("why." + c)
    return out

# synthetic rows: one per reason path
now = time.time()
S = lambda **k: {"name": "x", "engine": "claude", "state": "dormant", "flags": [], "loc": "linux/host-c", "junk": False, **k}
syn = [S(name="claude-ok", mapping_uuid="u", tx_bytes=10, model="m", msg_ts=now),
       S(name="claude-no-transcript", mapping_uuid="u", flags=["transcript missing"]),
       S(name="claude-never-answered", mapping_uuid="u", tx_bytes=10, tx_mtime=now),
       S(name="no-uuid", mapping_uuid="", flags=["no uuid"], junk=True),
       S(name="codex-no-uuid", engine="codex", mapping_uuid=""),
       S(name="agy", engine="agy", mapping_uuid=""), S(name="opencode", engine="opencode", mapping_uuid=""),
       S(name="dummy", engine="dummy", mapping_uuid="u"),
       S(name="empty-mapping", engine=None, mapping_uuid=""),
       S(name="started-only", mapping_uuid="u", flags=["transcript missing"], started=now - 100),
       S(name="mac:remote", remote=True, state="live", msg_ts=now, age_str="1m"),
       S(name="gpu-host: (unreachable)", remote=True, engine="", flags=["host did not answer `cct top --json` over ssh"]),
       S(name="live-no-ram", state="live", mapping_uuid="u", tx_bytes=5, model="m", msg_ts=now),
       S(name="gemini-no-file", engine="gemini", mapping_uuid="u")]
app.resolve_columns(syn)
for r in syn: check(f"synthetic {r['name']}: nothing silent", holes(r), [])
check("started-only gets an age from the mapping start", syn[9].get("age_src"), "created")
check("tx_mtime-only gets an age from the file", syn[2].get("age_src"), "file")
check("a message time wins", syn[0].get("age_src"), "message")
w = [r["why"]["tok"][0] for r in syn if "tok" in r.get("why", {})]
check("distinct reason labels exist", sorted(set(w)), sorted({"no transcript", "no uuid", "n/a (agy)", "test engine", "empty mapping", "remote: n/a", "host down", "no session file"}))
app.resolve_columns(syn)
check("idempotent", [holes(r) for r in syn], [[]] * len(syn))

# real rows, local and remote
rows = app.collect()["rows"]
bad_rows = {r["name"]: holes(r) for r in rows if holes(r)}
check(f"all {len(rows)} real rows resolve every column or say why", bad_rows, {})

# B: the rendered table
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip  B: playwright not installed"); print("\nall passed" if not check.bad else f"\n{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
d = tempfile.mkdtemp()
with socket.socket() as sk:
    sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
env = {**os.environ, "CCT_DASH_PORT": str(port), "CCT_DASH_BIND": "loopback", "CCT_DASH_FAVS": f"{d}/f.json", "CCT_DASH_UPLOADS": f"{d}/u", "CCT_DASH_ANSWERS": f"{d}/a.json",
       "CCT_DASH_STATUS_DIR": f"{d}/st", "CCT_DASH_NUDGE_LOG": f"{d}/n.jsonl", "CCT_DASH_NUDGE": "0"}
# hermetic: the fixture dash (throwaway HOME, 30 filler rows, no ssh); this used to ssh to the real fleet hosts to get its >20 rows
srv = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixture.py"), "--port", str(port), "--rows", "30"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(60):
        try: socket.create_connection(("127.0.0.1", port), 1).close(); break
        except OSError: time.sleep(1)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1900, "height": 900}); pg.goto(f"http://127.0.0.1:{port}/")
        pg.wait_for_function("document.querySelectorAll('#atab tr.row').length>20", timeout=120000)
        pg.evaluate("()=>{document.getElementById('jk').checked=true;document.getElementById('act'); render()}")
        pg.wait_for_timeout(3000)
        res = pg.evaluate("""()=>{const out=[];let n=0;document.querySelectorAll('#atab tr.row').forEach(tr=>{n++;
            [...tr.children].forEach((td,i)=>{if(i===8||i===13||i===14)return;if(!td.textContent.trim()&&!td.querySelector('svg,img,button'))out.push(tr.dataset.n+' col'+i)})});return {n,out}}""")
        check(f"rendered table: {res['n']} rows, no empty cell (org/flags/kill columns excepted)", res["out"][:15], [])
        b.close()
finally:
    srv.send_signal(signal.SIGTERM); srv.wait(10)
print("\nall passed" if not check.bad else f"\n{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
