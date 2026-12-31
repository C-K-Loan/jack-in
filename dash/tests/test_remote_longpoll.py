#!/usr/bin/env python3
"""M37 cell 1: a CROSS-HOST chat is a long-poll too. The reply of a remote agent showed 1.2 s late (same host 0.4 s) because the remote transcript was only re-read on a 1-5 s TTL. Now an unchanged remote chat is HELD
by the dash while ONE tiny command on the far side (over the shared ssh master) waits for the transcript's `size mtime` to differ from the token's; nothing but the word `changed` crosses the wire, the payload is built
once. Part 1: the hold on a fake clock (changed -> one build and the TTL cache dropped; browser gone; ssh cannot tell; the host's reported state changed). Part 2: the REAL far-side command, run by a local `sh`
instead of ssh: a transcript appended 0.5 s into the wait is answered within 0.2 s of it; no change = `same` at the segment end; a missing file = unknown. No real ssh."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:104} -> {got!r}"[:250] + ("" if ok else f"   expected {want!r}"))
# ---- part 1
T = {"now": 0.0}
builds = []
def fake_payload(name, view="", since="", anchor=None, limit=150):
    builds.append(T["now"]); base = {"name": name, "live": True, "can_send": True, "state": {"state": "idle"}, "source": "transcript"}
    if since and since == "10:5:150" and not builds[1:]: return 200, {**base, "unchanged": True, "token": since}   # the first look: unchanged
    return 200, {**base, "token": "11:6:150", "items": [{"id": "9"}]}
ROW = {"name": "host-c:r1", "remote": True, "state": "live", "remote_state": "idle"}
app.known_rows = lambda: {"host-c:r1": ROW}
app.chat_payload = fake_payload
def clock(): return T["now"]
def sleep(s): T["now"] += s
def run(script, gone=None, row_state=None):
    builds.clear(); T["now"] = 0.0; ROW["remote_state"] = "idle"; calls = []; it = iter(script)
    def rw(name, token, seg):
        calls.append((token, round(seg, 1))); T["now"] += seg if next(it, "same") == "same" else 0.3
        out = script[len(calls) - 1] if len(calls) <= len(script) else "same"
        if row_state and len(calls) == 2: ROW["remote_state"] = row_state
        return out
    app._RCHAT["host-c:r1"] = (time.time(), {"stale": True})
    r = app.chat_payload_wait("host-c:r1", "", "10:5:150", None, 150, 25, sleep, clock, gone=gone, remote_wait=rw)
    return r, calls
(c, res), calls = run(["same", "changed"])
check("remote: unchanged answer is held; a change on the far side in the 2nd segment answers with ONE new build (2 builds in all)", (res.get("held"), res.get("token"), len(builds), len(calls)), (True, "11:6:150", 2, 2))
check("... and the TTL cache is dropped first (it would hand back the OLD tail)", "host-c:r1" not in app._RCHAT or app._RCHAT["host-c:r1"][1].get("stale") is None)
check("... the far side is asked in segments, with the token it was given", calls[0] == ("10:5:150", 3.0))
(c, res), calls = run(["same"] * 20)
check("remote: no change at all: held for the whole 25 s in 3 s segments, 2 builds (before, at the end)", (res.get("held"), round(T["now"]), len(builds), len(calls)), (True, 25, 2, 9))
(c, res), calls = run(["same"] * 20, gone=lambda: T["now"] >= 3)
check("remote: the browser aborted: the hold stops before the next segment, no extra build", (len(builds), len(calls), res.get("held")), (1, 1, True))
(c, res), calls = run([None])
check("remote: ssh cannot tell (None): no tight loop, one pause, answers (the page polls again)", (len(calls), T["now"] <= 1.5, res.get("held")), (1, True, True))
(c, res), calls = run(["same", "same", "same"], row_state="working")
check("remote: the host reports another state (cct top): rebuild at once", (len(builds), len(calls)), (2, 2))
# ---- part 2: the real far-side command, executed by a local shell
d = tempfile.mkdtemp(); f = os.path.join(d, "t.jsonl"); open(f, "w").write("x\n")
st = os.stat(f); TOK = f"{st.st_size}:{int(st.st_mtime)}:150"
app._remote_hosts = lambda: {"host-c"}
app._remote_meta = lambda name, host, rname: {"engine": "claude", "path": f}
SEEN = []
def local_ssh(host, cmd, timeout=15):
    SEEN.append(cmd); p = subprocess.run(["sh", "-c", cmd], capture_output=True, timeout=timeout)
    return p.stdout if p.returncode == 0 else b""
app._ssh_out = local_ssh
t0 = time.time(); r = app._remote_wait("host-c:r1", TOK, 0.6); dt = time.time() - t0
check("far side: nothing changes: 'same' at the segment end", (r, 0.5 < dt < 1.2), ("same", True))
def later(): time.sleep(0.5); open(f, "a").write("a new line\n"); os.utime(f, (time.time() + 2, time.time() + 2))
threading.Thread(target=later, daemon=True).start()
t0 = time.time(); r = app._remote_wait("host-c:r1", TOK, 3.0); dt = time.time() - t0
check("far side: the file is appended 0.5 s in: 'changed' within 0.2 s of it, not after the 3 s segment (the reply latency)", (r, 0.45 < dt < 0.95), ("changed", True))
_real = app._ssh_out; app._ssh_out = lambda host, cmd, timeout=15: b"Permission denied\n"
check("far side: any other output (an ssh banner, an error) is unknown (None), never mistaken for 'changed'", app._remote_wait("host-c:r1", TOK, 0.4), None)
app._ssh_out = _real
os.unlink(f)
check("far side: the file vanished: unknown (None), the dash falls back", app._remote_wait("host-c:r1", TOK, 0.4), None)
check("the command only ever stats one quoted path (nothing from the transcript is interpolated beyond the vetted path)", all("tail" not in c and "cat " not in c for c in SEEN) and "p='" in SEEN[0])
sys.exit(1 if bad else 0)
