#!/usr/bin/env python3
"""M20: every ssh the dash ran to another host was a fresh connection (17 of 20 KB per poll were handshake, about 70 MB a day). Now the polls go through one connection master per host
(sshmux.py, the rules of cct/remote.py):
 * no master alive: the call is exactly the line the dash always used; after it succeeded a master is started ON ITS OWN (detached, no inherited pipes), never by the polling call
 * a master alive: the call reuses it (ControlMaster=no + ControlPath=<socket>), no new master
 * clean reconnect: a call over the master that fails as a connection (255) tells the master to exit and runs once more on a fresh connection; the caller sees only the second result
 * a socket nobody listens on is removed; a bad host name is never multiplexed; switched off = the old line, nothing started
 * the remote poll and the remote chat read of app.py go through it, host and command still the last two words.
No real ssh runs here: the runner and Popen are fakes, the 'master' is a real unix socket this test listens on."""
import _bootstrap  # isolate the host profile/DB before importing the app
import gzip, json, os, socket, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, sshmux
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
CALLS, POPEN, RC = [], [], [0]
CHECK = [1]   # what `-O check` answers: 1 = the master is dead (the default for the reconnect tests), 0 = it is alive
def runner(argv, **kw):
    CALLS.append((list(argv), dict(kw)))
    if "-O" in argv:
        return subprocess.CompletedProcess(argv, (CHECK[0] if "check" in argv else 0), b"", b"")
    return subprocess.CompletedProcess(argv, RC.pop(0) if len(RC) > 1 else RC[0], b"out", b"")
class FakePopen:
    def __init__(self, argv, **kw): POPEN.append((list(argv), kw))
    def poll(self): return None
sshmux.subprocess.Popen = FakePopen
sshmux.subprocess.run = runner   # only sshmux's own `-O exit` goes through this name
OLD = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "-oControlMaster=no", "peer", "echo hi"]
def reset(): CALLS.clear(); POPEN.clear(); RC[:] = [0]; CHECK[0] = 1; sshmux._masters.clear()
def listen(path):
    if os.path.exists(path): os.unlink(path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.bind(path); s.listen(8); return s

# ---- off (how every other test runs)
check("tests run with the switch off", os.environ.get("CCT_SSH_MUX") == "off" and not sshmux.enabled(), os.environ.get("CCT_SSH_MUX"))
reset(); r = sshmux.run("peer", "echo hi", runner, capture_output=True, timeout=25)
check("off: the very line the dash always used, the caller's own arguments, nothing started", [c[0] for c in CALLS] == [OLD] and CALLS[0][1] == {"capture_output": True, "timeout": 25} and POPEN == [] and r.stdout == b"out", CALLS)

# ---- on
os.environ["CCT_SSH_MUX"] = "on"
sock = sshmux.sock_path("peer")
check("the socket is private (0700 directory of ours), short enough for a unix socket, and one per host", sock and os.stat(os.path.dirname(sock)).st_mode & 0o777 == 0o700 and len(sock) < 100 and sshmux.sock_path("other") != sock and sshmux.sock_path("peer") == sock, sock)
import hashlib
check("... the SAME path rule as cct/remote.py (cm-<sha1('ssh <host>')[:16]> under <cct dir>/ssh), so the dash and cct share one master", sock == os.path.join(os.environ["CCT_DIR"], "ssh", "cm-" + hashlib.sha1(b"ssh peer").hexdigest()[:16]), sock)
reset(); r = sshmux.run("peer", "echo hi", runner, capture_output=True, timeout=25)
check("no master alive: the call is the old line (the polling call never creates a master itself)", [c[0] for c in CALLS] == [OLD], CALLS)
m = POPEN[0] if POPEN else ([], {})
check("... and after it succeeded ONE master is started on its own: detached, no pipes of the caller, keepalive 1 s x 2, exits after 10 idle minutes",
      len(POPEN) == 1 and m[0] == ["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "-oServerAliveInterval=1", "-oServerAliveCountMax=2", "-oControlMaster=yes", "-oControlPersist=10m", f"-oControlPath={sock}", "peer", "true"]
      and m[1] == {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "start_new_session": True}, POPEN)
reset(); RC[:] = [255]; sshmux.run("peer", "echo hi", runner)
check("a call that could not connect starts no master", POPEN == [] and len(CALLS) == 1, (POPEN, CALLS))
reset(); RC[:] = [3]; sshmux.run("peer", "echo hi", runner)
check("a call whose remote command failed (not a connection problem) starts none either, and is not retried", POPEN == [] and len(CALLS) == 1, (POPEN, CALLS))
srv = listen(sock)
reset(); r = sshmux.run("peer", "echo hi", runner, capture_output=True, timeout=25)
REUSE = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "-oControlMaster=no", f"-oControlPath={sock}", "peer", "echo hi"]
check("a master alive: the call reuses it (ControlMaster=no + its socket), host and command still the last two words, no second master", [c[0] for c in CALLS] == [REUSE] and POPEN == [], CALLS)
reset(); RC[:] = [1]; r = sshmux.run("peer", "false", runner)
check("over the master, a failing remote command is simply its result (no retry, the master stays)", len(CALLS) == 1 and r.returncode == 1 and os.path.exists(sock), CALLS)
# clean reconnect
reset(); RC[:] = [255, 0]; n0 = sshmux.STATS["reconnects"]; r = sshmux.run("peer", "echo hi", runner, capture_output=True, timeout=25)
lines = [c[0] for c in CALLS]
check("CLEAN RECONNECT: 255 over the master -> the master is told to exit, the call runs ONCE more on a fresh connection, the caller gets that result",
      lines == [REUSE, ["ssh", "-oBatchMode=yes", f"-oControlPath={sock}", "-O", "check", "peer"], ["ssh", "-oBatchMode=yes", f"-oControlPath={sock}", "-O", "exit", "peer"], OLD] and r.returncode == 0 and sshmux.STATS["reconnects"] == n0 + 1, lines)
srv.close()
# F08: a 255 that is only THIS call's failure (the master still answers -O check) must not close the master under everyone else's sessions
reset(); RC[:] = [255, 0]; CHECK[0] = 0; srv = listen(sock); r = sshmux.run("peer", "echo hi", runner, capture_output=True)
lines = [c[0] for c in CALLS]
check("a 255 while the master still answers `-O check`: NO `-O exit` (other sessions live on it); this call is retried once on a fresh connection and the socket stays",
      not any("exit" in l for l in lines) and lines[-1] == OLD and r.returncode == 0 and os.path.exists(sock), lines)
srv.close(); sshmux.live(sock)
reset(); RC[:] = [0]; sshmux.run("peer", "echo hi", runner)
check("... the dead master's socket file (nobody listens) is removed and a new master is started after the next good call", not os.path.exists(sock) and [c[0] for c in CALLS] == [OLD] and len(POPEN) == 1, (os.path.exists(sock), CALLS))
reset(); RC[:] = [255, 255]; srv = listen(sock); r = sshmux.run("peer", "echo hi", runner)
check("the host is really down: one retry, then the failure goes to the caller (never a loop)", r.returncode == 255 and len([c for c in CALLS if "-O" not in c[0]]) == 2 and POPEN == [], CALLS)
srv.close(); sshmux.live(sock)
for badhost in ("-oProxyCommand=x", "a b", ""):
    reset(); sshmux.run(badhost, "echo hi", runner)
    check(f"a host name like {badhost!r} is never multiplexed and never gets a master", not any("ControlPath" in w for w in CALLS[0][0]) and POPEN == [], CALLS)
def boom(argv, **kw): raise subprocess.TimeoutExpired(argv, 25)
try: sshmux.run("peer", "echo hi", boom); raised = False
except subprocess.TimeoutExpired: raised = True
check("the runner's own errors (timeout) reach the caller as before", raised, "")

# ---- app.py goes through it
srv = listen(sock); seen = []
def app_run(argv, **kw):
    seen.append((list(argv), kw))
    body = gzip.compress(json.dumps([{"kind": "live", "name": "x", "engine": "claude", "state": "idle"}]).encode()) if "input" not in kw else b"="
    return subprocess.CompletedProcess(argv, 0, body if "top" in argv[-1] or "input" in kw else b"chat", b"")
app.subprocess.run = app_run; app.resolve_org = lambda row: ("org", "", ""); app._RTOP.clear(); app._RFILES.clear()
rows = app._remote_rows_host("peer"); st = app._remote_status_host("peer"); out = app._ssh_out("peer", "cat x")
check("the host poll (rows, status files) and the remote chat read all reuse the live connection", len(seen) == 3 and all(f"-oControlPath={sock}" in a and a[-2] == "peer" for a, _ in seen) and rows[0]["name"] == "peer:x" and st == ([], {}) and out == b"chat", seen)
check("... with the same input, capture and timeouts as before", [sorted(k) for _, k in seen] == [["capture_output", "timeout"], ["capture_output", "input", "timeout"], ["capture_output", "timeout"]] and [k["timeout"] for _, k in seen] == [25, 25, 15], [k for _, k in seen])
srv.close(); os.environ["CCT_SSH_MUX"] = "off"
print("FAILED" if bad else "all ok"); 
# ---- F09: after `-O exit` the dropped master gets up to DROP_WAIT_S to remove its OWN socket before it is re-armed
import threading, time
reset(); srv = listen(sock)
def late_exit(argv, **kw):
    CALLS.append((list(argv), kw))
    if "exit" in argv: threading.Timer(0.3, lambda: (srv.close(), os.path.exists(sock) and os.unlink(sock))).start()
    return subprocess.CompletedProcess(argv, 1 if "check" in argv else 0, b"", b"")
sshmux.subprocess.run = late_exit; t0 = time.monotonic(); dropped = sshmux.drop("peer", sock); dt = time.monotonic() - t0
check("drop waits for the old master to take its own socket away (it did, after 0.3 s) and does not unlink it itself first", dropped and 0.25 < dt < 0.9 and not os.path.exists(sock), (dropped, round(dt, 2)))
srv2 = listen(sock); sshmux.subprocess.run = runner; sshmux.DROP_WAIT_S = 0.2; t0 = time.monotonic(); sshmux.drop("peer", sock); dt = time.monotonic() - t0
check("a master that never removes it: the wait is bounded (DROP_WAIT_S), then the stale socket is cleaned up", dt < 0.6, round(dt, 2)); srv2.close(); sshmux.live(sock); sshmux.DROP_WAIT_S = 1.0
# ---- F07: started by systemd, the master goes into its OWN scope (not the dash service's cgroup, which dies with every dash restart)
os.environ["CCT_SSH_MUX"] = "on"; sshmux.live(sock)
os.environ.pop("INVOCATION_ID", None); reset(); sshmux.ensure("peer")
check("not under systemd: the master is the plain ssh line", POPEN and POPEN[0][0][0] == "ssh", POPEN)
os.environ["INVOCATION_ID"] = "abc"; sshmux.shutil.which = lambda n: "/usr/bin/systemd-run" if n == "systemd-run" else None; reset(); sshmux.ensure("peer")
check("under systemd (INVOCATION_ID): systemd-run --user --scope --collect around the same ssh master line", POPEN and POPEN[0][0][:5] == ["systemd-run", "--user", "--scope", "--collect", "-q"] and POPEN[0][0][5] == "ssh" and "-oControlMaster=yes" in POPEN[0][0], POPEN)
sshmux.shutil.which = lambda n: None; reset(); sshmux.ensure("peer")
check("... without systemd-run it falls back to the plain ssh line", POPEN and POPEN[0][0][0] == "ssh", POPEN)
os.environ.pop("INVOCATION_ID", None)
check("the close-only-a-dead-master rule is the ONE file cct uses (cct/sshlink.py), not a copy", os.path.realpath(sshmux._link.__file__) == os.path.realpath(os.path.join(os.path.dirname(sshmux.__file__), "..", "cct", "sshlink.py")), sshmux._link.__file__)
# ---- F20: parity with cct/remote.py (the dash never imports cct in app code; this TEST pins the copy against the original)
try:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from cct import remote as cr
except Exception as e:
    print("skip parity: cct not importable here:", e); cr = None
if cr:
    cfg = type("C", (), {"cct_dir": os.environ.get("CCT_DIR") or os.path.expanduser("~/.cct"), "env": {}})()
    check("parity: the dash's socket path == cct/remote.py's for the same host", all(sshmux.sock_path(h) == cr._mux_path(cfg, h) for h in ("peer", "host-c", "host-a")), (sshmux.sock_path("peer"), cr._mux_path(cfg, "peer")))
    check("parity: persist, keepalive, path cap, drop wait", (sshmux.PERSIST, sshmux.ALIVE_S, sshmux.PATH_MAX, sshmux.DROP_WAIT_S) == (cr._MUX_PERSIST, cr._MUX_ALIVE, cr._MUX_PATH_MAX, cr._MUX_DROP_WAIT), (cr._MUX_PERSIST, cr._MUX_ALIVE, cr._MUX_PATH_MAX, cr._MUX_DROP_WAIT))
sys.exit(1 if bad else 0)
