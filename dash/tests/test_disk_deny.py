#!/usr/bin/env python3
"""Disk walker safety rails (P1, 2026-12-17: the walk hurt the media HDD's torrents): a base folder on a denied disk is not walked ('skipped: denied disk'), the deny devices are resolved once from
CCT_DASH_DISK_DENY (a missing path or a plain folder that is no mount point is ignored), the walk backs off while /proc/pressure/io `some avg10` is above CCT_DASH_DISK_PSI (bounded, then
'skipped: io pressure'; no PSI file = no back-off), and the child runs under `ionice -c3` (local and over ssh). Fake stat / clock / sleep; no real PSI, no /media."""
import _bootstrap  # noqa: F401  (isolates the host profile/DB before importing the app)
import _t
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app
import diskwalk

check = _t.checker("gw", width=100, cut=230)
root = tempfile.mkdtemp()
A = os.path.join(root, "Agent")
for rel in ("alpha/p/a.bin", "beta/p/b.bin"):
    os.makedirs(os.path.dirname(os.path.join(A, rel)), exist_ok=True)
    with open(os.path.join(A, rel), "wb") as fh:
        fh.write(b"x" * 5000)
real_dev = os.lstat(A).st_dev

# --- deny list -----------------------------------------------------------------------------------------------------------------------------------------------------------------------------
devs = {"/media/user/hdd": 91, "/mnt/data": 92, "/mnt/backup": 93, "/opt/x": 94, "/plain": 95, "/": 1, "/mnt/bind": 1, "/media": 96, "/mnt/two words": 97}
mounts = {"/media/user/hdd", "/mnt/data", "/mnt/backup", "/opt/x"}  # /plain exists but is no mount point; /mnt/nothere does not exist
table = os.path.join(root, "mounts")
with open(table, "w") as fh:
    fh.write("dev / ext4 rw 0 0\na /media/user/hdd ext4 rw 0 0\nb /mnt/data ext4 rw 0 0\nc /mnt/backup ext4 rw 0 0\nd /opt/x ext4 rw 0 0\n"
             "e /mnt/bind ext4 rw 0 0\nf /mnt/vanished ext4 rw 0 0\ng /mnt/lazy autofs rw 0 0\nh /mntx ext4 rw 0 0\ni /mnt/two\\040words ext4 rw 0 0\nshort line\n")
below = lambda roots: diskwalk.mounts_below(roots, table)


def fake_stat(p):
    if p in devs:
        return types.SimpleNamespace(st_dev=devs[p])
    raise FileNotFoundError(p)


def fake_ismount(p):
    return p in mounts or p == "/mnt/gone"  # /mnt/gone: a mount point whose stat then fails (vanished between the two calls)


check("mounts below: exact folder boundary, escapes decoded, no autofs trigger", below(["/mnt"]), ["/mnt/data", "/mnt/backup", "/mnt/bind", "/mnt/vanished", "/mnt/two words"])
check("mounts below: the folder itself may be the mount; no mount table = none", (diskwalk.mounts_below(["/opt/x"], table), diskwalk.mounts_below(["/mnt"], "/nonexistent-xyz")), (["/opt/x"], []))
check("deny: by default every disk under /mnt and /media, by st_dev; a bind mount of the root disk does not count", sorted(diskwalk.deny_devs(None, fake_stat, fake_ismount, below)), [91, 92, 93, 97])
check("deny: the env list REPLACES /mnt but the disks under /media stay denied; a missing path, a non-mount and an empty entry are ignored", sorted(diskwalk.deny_devs("/opt/x:/mnt/nothere::/plain:/mnt/gone", fake_stat, fake_ismount, below)), [91, 94])
check("deny: an empty env still denies the disks under /media", sorted(diskwalk.deny_devs("", fake_stat, fake_ismount, below)), [91])
check("deny: real paths (no fake) never raise", isinstance(diskwalk.deny_devs("/nonexistent-xyz"), frozenset), True)

r = diskwalk.measure(A, "alpha", rate=0, deny=frozenset({real_dev}))
check("base on a denied device: no walk, the org row says 'skipped: denied disk'", r, {"name": "alpha", "skipped": "skipped: denied disk"})
walked = []
real_scandir = os.scandir


def spy(p):
    walked.append(str(p))
    return real_scandir(p)


diskwalk.os.scandir = spy
try:
    diskwalk.measure(A, "alpha", rate=0, deny=frozenset({real_dev}))
finally:
    diskwalk.os.scandir = real_scandir
check("base on a denied device: not even a scandir (nothing stat-ed inside)", walked, [])
r = diskwalk.measure(A, "alpha", rate=0, deny=frozenset({real_dev + 1}))
check("another device denied: the walk runs as before", ("skipped" in r, r["files"]), (False, 1))

# a child directory on a denied device is a foreign st_dev: counted as a mount, neither entered nor counted
class Ent:
    def __init__(self, e):
        self._e = e
        self.name = e.name
        self.path = e.path

    def stat(self, follow_symlinks=False):
        st = self._e.stat(follow_symlinks=False)
        if self.name != "p":
            return st
        return types.SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev + 5, st_blocks=st.st_blocks, st_nlink=st.st_nlink, st_ino=st.st_ino)


class SD:
    def __init__(self, p):
        self._it = real_scandir(p)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._it.close()

    def __next__(self):
        return Ent(next(self._it))

    def __iter__(self):
        return self


diskwalk.os.scandir = SD
try:
    r = diskwalk.measure(A, "alpha", rate=0, deny=frozenset({real_dev + 5}))
finally:
    diskwalk.os.scandir = real_scandir
check("a folder below the base on a denied device is neither descended into nor stat-ed inside", (r["mounts"], r["files"]), (1, 0))

# --- PSI parse + back-off ------------------------------------------------------------------------------------------------------------------------------------------------------------------
psi = os.path.join(root, "io")
with open(psi, "w") as fh:
    fh.write("some avg10=46.22 avg60=50.47 avg300=57.78 total=231326336932\nfull avg10=29.88 avg60=31.70 avg300=41.30 total=169163627168\n")
check("psi: `some avg10` parsed as a float", diskwalk.psi_avg10(psi), 46.22)
check("psi: a missing file = None (no back-off)", diskwalk.psi_avg10(os.path.join(root, "nope")), None)
for label, body in (("garbage value", "some avg10=abc\n"), ("no avg10 field", "some avg60=1.0\n"), ("only a `full` line", "full avg10=9.0\n"), ("empty file", "")):
    with open(psi, "w") as fh:
        fh.write(body)
    check(f"psi: {label} = None", diskwalk.psi_avg10(psi), None)

slept = []
seq = iter([30.0, 25.0, 19.9])
wait = diskwalk.psi_gate(20.0, read=lambda: next(seq), sleep=slept.append, step=30.0, max_wait=600.0)
check("back-off: sleeps in steps while above the limit, stops once at or below it", (wait(), slept), ((True, 60.0), [30.0, 30.0]))
check("back-off: below the limit from the start = no sleep", diskwalk.psi_gate(20.0, read=lambda: 20.0, sleep=slept.append)(), (True, 0.0))
check("back-off: no PSI (None) = no sleep", diskwalk.psi_gate(20.0, read=lambda: None, sleep=slept.append)(), (True, 0.0))
slept.clear()
giveup = diskwalk.psi_gate(20.0, read=lambda: 99.0, sleep=slept.append, step=30.0, max_wait=600.0)
check("give-up: constant pressure sleeps 10 min in all, then the org is given up", (giveup(), len(slept), sum(slept)), ((False, 600.0), 20, 600.0))
check("give-up: the budget is per org (a spent gate never sleeps again)", (giveup(), len(slept)), ((False, 0.0), 20))

r = diskwalk.measure(A, "alpha", rate=0, gate=diskwalk.psi_gate(20.0, read=lambda: 99.0, sleep=lambda s: None, step=300.0, max_wait=600.0))
check("walk under constant pressure: given up before the first entry, row = 'skipped: io pressure'", r, {"name": "alpha", "skipped": "skipped: io pressure"})

# pressure that rises DURING a big walk: checked every PSI_EVERY entries, then gives the org up; the back-off time is not counted as walk time (no catch-up burst)
big = os.path.join(A, "big")
os.makedirs(big)
for i in range(diskwalk.PSI_EVERY + 50):
    open(os.path.join(big, f"f{i}"), "w").close()
reads = []
levels = iter([5.0, 30.0, 5.0, 5.0, 99.0])


def read():
    v = next(levels)
    reads.append(v)
    return v


now = [0.0]
slept = []


def fsleep(x):
    slept.append(x)
    now[0] += x


gate = diskwalk.psi_gate(20.0, read=read, sleep=fsleep, step=1000.0, max_wait=1000.0)
rb = diskwalk.measure(A, "big", rate=1000, sleep=fsleep, clock=lambda: now[0], gate=gate)
check("mid-walk: a pressure spike backs off (1000 s), the walk then continues and finishes", ("skipped" in rb, rb["entries"], reads[:3]), (False, diskwalk.PSI_EVERY + 50, [5.0, 30.0, 5.0]))
pace = [x for x in slept if x != 1000.0]
check("mid-walk: the back-off is taken out of the pace (the walk sleeps for entries/rate only, no catch-up burst)", abs(sum(pace) - (diskwalk.PSI_EVERY // 100) * 100 / 1000) < 0.5, True)
check("mid-walk: the row's secs exclude the back-off", rb["secs"] < 100, True)
levels = iter([5.0, 99.0])
now[0] = 0.0
gate = diskwalk.psi_gate(20.0, read=lambda: next(levels), sleep=fsleep, step=1000.0, max_wait=0.0)
rb = diskwalk.measure(A, "big", rate=0, sleep=fsleep, clock=lambda: now[0], gate=gate)
check("mid-walk: pressure that does not clear gives the org up at the next check", rb, {"name": "big", "skipped": "skipped: io pressure"})

# the CLI entry reads the env: a bad CCT_DASH_DISK_PSI falls back to the default, a denied base prints its skipped row
out = []
saved = {k: os.environ.get(k) for k in ("CCT_DASH_DISK_PSI", "CCT_DASH_DISK_DENY")}
real_nice = os.nice
os.nice = lambda n: 0
real_deny, real_gate = diskwalk.deny_devs, diskwalk.psi_gate
seen = {}
diskwalk.deny_devs = lambda spec=None: (seen.setdefault("deny", spec), frozenset({real_dev}))[1]
diskwalk.psi_gate = lambda limit=20.0: (seen.setdefault("limit", limit), lambda: (True, 0.0))[1]
try:
    os.environ["CCT_DASH_DISK_PSI"] = "nope"
    os.environ["CCT_DASH_DISK_DENY"] = "/x:/y"
    import io
    import contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = diskwalk.main(["measure", "alpha", "--root", A, "--cache", os.path.join(root, "c.json")])
    check("main: bad CCT_DASH_DISK_PSI = default 20.0, env deny list passed on, denied base prints its skipped row", (rc, json.loads(buf.getvalue()), seen), (0, {"name": "alpha", "skipped": "skipped: denied disk"}, {"deny": "/x:/y", "limit": 20.0}))
    seen.clear()
    os.environ["CCT_DASH_DISK_PSI"] = "7.5"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        diskwalk.main(["measure", "alpha", "--root", A])
    check("main: CCT_DASH_DISK_PSI=7.5 is the limit", seen["limit"], 7.5)
finally:
    diskwalk.deny_devs, diskwalk.psi_gate = real_deny, real_gate
    os.nice = real_nice
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

# --- ionice argv + scheduler rows ---------------------------------------------------------------------------------------------------------------------------------------------------------
ran = []


def frun(argv, **kw):
    ran.append((argv, kw.get("input")))
    return types.SimpleNamespace(returncode=0, stdout='["x"]', stderr="")


real_sub, real_which = app.subprocess, app.shutil.which
app.subprocess = types.SimpleNamespace(run=frun, SubprocessError=subprocess.SubprocessError)
try:
    app.shutil.which = lambda n: "/usr/bin/ionice"
    app._disk_call("here", ["list"], True, 30)
    app.shutil.which = lambda n: None
    app._disk_call("here", ["list"], True, 30)
    app._disk_call("far", ["measure", "a b", "--rate", "5"], False, 30)
finally:
    app.subprocess, app.shutil.which = real_sub, real_which
check("local walker: nice 19 then ionice -c3 (idle class), then python + diskwalk.py", ran[0][0][:5], ["nice", "-n", "19", "ionice", "-c3"])
check("local walker without ionice installed: nice 19 only", ran[1][0][:4], ["nice", "-n", "19", sys.executable])
remote = ran[2][0][-1]
script = shlex.split(remote)[-1]
check("ssh walker: `sh -c` (any login shell), ionice -c3 only where it exists, nice 19, args quoted, source on stdin", (shlex.split(remote)[:2], "command -v ionice" in script, 'IO="ionice -c3"' in script, script.endswith("exec nice -n 19 $IO python3 - measure 'a b' --rate 5"), "def measure" in (ran[2][1] or "")), (["sh", "-c"], True, True, True, True))
sh = subprocess.run(["sh", "-c", script.replace("exec nice -n 19 $IO python3 - ", "echo IO=[$IO] ")], capture_output=True, text=True, check=False).stdout
check("ssh walker script runs under plain sh (IO is set to the ionice words only where ionice exists)", sh.strip() in ("IO=[ionice -c3] measure a b --rate 5", "IO=[] measure a b --rate 5"), True)

# scheduler: a skipped org keeps its last figure, says why, goes to the back of the line; the view shows it
app.DISK_FILE = os.path.join(root, "disk.json")
now_s = int(time.time())
app._DISK["hosts"] = {"here": {"orgs": {"alpha": {"bytes": 4000, "at": 100, "projects": {"p": 4000}}, "beta": {"bytes": 1, "at": 200}}, "pass": {}}}
calls = []


def fake_call(host, tail, local, timeout):
    calls.append(tail)
    if tail[0] == "list":
        return ["alpha", "beta", "gamma"]
    if tail[1] == "alpha":
        return {"name": "alpha", "skipped": "skipped: io pressure"}
    if tail[1] == "gamma":
        return {"name": "gamma", "skipped": "skipped: denied disk"}
    return {"name": "beta", "bytes": 777, "projects": {"q": 777}, "at": now_s}


app._disk_call = fake_call
app._disk_host_label = lambda: "here"
app.disk_pass(hosts=["here"], pause=0)
check("scheduler: oldest first (never-measured gamma, alpha, beta)", [c[1] for c in calls if c[0] == "measure"], ["gamma", "alpha", "beta"])
orgs = app._DISK["hosts"]["here"]["orgs"]
check("scheduler: a pressure-skipped org keeps its last figure + reason + skipped_at; a never-measured denied org gets a reason-only row; a measured one is replaced whole", (orgs["alpha"]["bytes"], orgs["alpha"]["skipped"], orgs["alpha"]["at"], orgs["alpha"]["skipped_at"] >= now_s, sorted(orgs["gamma"]), "skipped" in orgs["beta"], orgs["beta"]["bytes"]), (4000, "skipped: io pressure", 100, True, ["skipped", "skipped_at"], False, 777))
calls.clear()
orgs["alpha"]["skipped_at"], orgs["gamma"]["skipped_at"], orgs["beta"]["at"] = now_s - 50, now_s - 10, now_s - 5
app.disk_pass(hosts=["here"], pause=0)
check("scheduler: a skipped org's skipped_at counts like a measurement (alpha 50 s, gamma 10 s, beta 5 s ago: alpha, gamma, beta)", [c[1] for c in calls if c[0] == "measure"], ["alpha", "gamma", "beta"])
app._DISK["hosts"]["here"]["orgs"]["alpha"]["at"] = None
app._DISK["hosts"]["here"]["orgs"]["gamma"]["skipped_at"] = None
calls.clear()
app.disk_pass(hosts=["here"], pause=0)
check("scheduler: a row with at=None / skipped_at=None sorts as never measured (no TypeError)", sorted(c[1] for c in calls if c[0] == "measure"), ["alpha", "beta", "gamma"])
v = app.disk_view(now_s + 10)
by = {o["folder"]: o for o in v["orgs"]}
check("view: a skipped org is listed with its reason per host; a reason-only org has 0 bytes; the total ignores it", (by["alpha"]["skipped"], by["alpha"]["bytes"], by["gamma"]["skipped"], by["gamma"]["bytes"], by["beta"]["skipped"], v["total"]), ({"here": "skipped: io pressure"}, 4000, {"here": "skipped: denied disk"}, 0, {}, 4777))
app._DISK["hosts"]["here"]["orgs"]["delta"] = {"bytes": "x"}
app._DISK["hosts"]["here"]["orgs"]["eps"] = "not a dict"
check("view: a row with neither bytes nor a reason, or a non-dict row, is ignored", sorted(o["folder"] for o in app.disk_view(now_s + 10)["orgs"]), ["alpha", "beta", "gamma"])
check.finish()
