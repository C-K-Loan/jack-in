#!/usr/bin/env python3
"""CPU/RAM per org for REMOTE hosts: one ssh (python on stdin: procusage.py + attribution inputs) per host per pass, only while a dashboard page asked for /api/disk in the last 5 min.
The ssh is faked by running the remote command locally with sh, so the whole stdin pipeline (source + payload split, /proc read, tmux, JSON line) is real."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, json, subprocess, time, tempfile, threading, http.server, urllib.request
os.environ["CCT_DASH_PROC"] = tempfile.mkdtemp() + "/proc.json"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:98} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
calls = []
def fake_ssh(argv, input=None, capture_output=True, timeout=None):
    calls.append(argv)
    assert argv[0] == "ssh" and "-oBatchMode=yes" in argv, argv
    return subprocess.run(["sh", "-c", argv[-1]], input=input, capture_output=True, timeout=timeout)
rows = [{"name": "far:agent-a", "org": "OrgA", "fleet": "fa"}, {"name": "other:x", "org": "Z", "fleet": "z"}]
check("the remote command is python3 -c <boot>; the stdin carries procusage.py + the payload for THIS host only", True and "python3 -c" in app.proc_remote_cmd(rows, "far")[0] and b"agent-a" in app.proc_remote_cmd(rows, "far")[1] and b'"x"' not in app.proc_remote_cmd(rows, "far")[1])
t0 = 1_800_000_000
check("a pass stores the host's sample (first pass: CPU unknown)", (app.proc_remote_pass("far", rows, run=fake_ssh, now=t0), app._PROC_R["far"]["at"], app._PROC_R["far"]["err"]), (True, t0, ""))
o = app._PROC_R["far"]["orgs"]
check("it found processes (at least this python) and RSS adds up; cpu None on the first pass", (sum(v["procs"] for v in o.values()) > 0, all(v["cpu"] is None for v in o.values()), sum(v["rss"] for v in o.values()) > 0), (True, True, True))
x = 0
end = time.time() + 1.2
while time.time() < end: x += 1   # burn a little CPU so the delta is positive
time.sleep(0.3)
check("second pass: CPU % is a number for every group", (app.proc_remote_pass("far", rows, run=fake_ssh, now=t0 + 60), all(v["cpu"] is not None and v["cpu"] >= 0 for v in app._PROC_R["far"]["orgs"].values())), (True, True))
check("history and peak are kept per org", (any(len(h) == 1 for h in app._PROC_R["far"]["hist"].values()), bool(app._PROC_R["far"]["peak"])), (True, True))
check("the top-5 names list is on the 'other' group (comm names, never pids)", "top" in app._PROC_R["far"]["orgs"].get("other", {}) and all("pid" not in c for c in app._PROC_R["far"]["orgs"]["other"]["top"]))
# gating: nothing without a viewer; one ssh per host per pass with one
n = len(calls); app._PROC_VIEWED[0] = 0
check("nobody looked: NO ssh at all", (app.proc_remote_step(t0 + 120, rows, hosts=["far", "far2"], run=fake_ssh), len(calls) - n), ([], 0))
app._PROC_VIEWED[0] = t0 + 100
check("a page looked within 5 min: one ssh per host", (app.proc_remote_step(t0 + 120, rows, hosts=["far"], run=fake_ssh), len(calls) - n), (["far"], 1))
check("...and 6 min after the last look it stops again", (app.proc_remote_step(t0 + 100 + 301, rows, hosts=["far"], run=fake_ssh), len(calls) - n), ([], 1))
# failure keeps the last good sample and says why
before = app._PROC_R["far"]["at"]
bad_run = lambda argv, **k: subprocess.CompletedProcess(argv, 255, b"", b"ssh: connect to host far port 22: Connection timed out")
check("a failing ssh: no crash, last sample kept, error recorded", (app.proc_remote_pass("far", rows, run=bad_run, now=t0 + 300), app._PROC_R["far"]["at"] == before, "ssh rc 255" in app._PROC_R["far"]["err"]), (False, True, True))
junk = lambda argv, **k: subprocess.CompletedProcess(argv, 0, b"not json", b"")
check("garbage output is an error, not a crash", (app.proc_remote_pass("far", rows, run=junk, now=t0 + 300), "ValueError" in app._PROC_R["far"]["err"] or "JSON" in app._PROC_R["far"]["err"]), (False, True))
timeout_run = lambda argv, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 25))
check("a timeout is an error too", app.proc_remote_pass("far", rows, run=timeout_run, now=t0 + 300), False)
# /api/disk: marks the page as looking, and returns the remotes
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
app._PROC_VIEWED[0] = 0
j = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/disk", timeout=30).read())
check("/api/disk marks the panel as viewed and carries proc.remotes[host] with age_s", (time.time() - app._PROC_VIEWED[0] < 5, "far" in j["proc"]["remotes"], j["proc"]["remotes"]["far"]["age_s"] is not None), (True, True, True))
check("the state page draws the remote hosts under the local ones", "p.remotes" in app.STATE_PAGE and "no sample yet (taken while this page is open" in app.STATE_PAGE)
sys.exit(1 if bad else 0)
