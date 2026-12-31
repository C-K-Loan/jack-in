#!/usr/bin/env python3
"""srv.usage / srv.humanlog (refactor slice S3): the moved code is reached through app's re-exports, and the branches no other
dash test reaches are closed here (`make dash-cov` needs 100% line+branch for these modules)."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, subprocess, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

os.environ["CCT_PLUGINS"] = "home"   # human-last is the `home` plugin's
import app
from srv import humanlog as HL, usage as U
plug = app.PLUGINS.modules["home"]

tmp = tempfile.mkdtemp()

# --- the two modules share app's objects, so `app.X = ...` patches (facade) reach the moved code
check("re-exports are the same objects", all(getattr(app, n) is getattr(m, n) for m, ns in ((U, ["disk_pass", "proc_view", "_DISK", "_PROC", "PROC_FILE"]), (HL, ["review_remote_get", "_RREV"])) for n in ns))
check("injected names are app's own objects", all((U._cct is app._cct, U.CACHE is app.CACHE, U._remote_hosts is app._remote_hosts, HL._ssh_out is app._ssh_out)))
sentinel = lambda *a, **k: "patched"
old = app._cct
app._cct = sentinel
check("an app._cct patch reaches srv.usage", U._cct is sentinel)
app._cct = old
check("... and the restore does too", U._cct is old)
check("__file__ of srv.usage still names the dash folder (diskwalk.py / procusage.py sit next to app.py)", os.path.isfile(U._DISKWALK) and os.path.dirname(U._DISKWALK) == os.path.dirname(os.path.abspath(app.__file__)))

# --- usage: disk
app.DISK_FILE = os.path.join(tmp, "disk.json")
app.disk_load()
check("disk_load: no file = nothing loaded", app._DISK["hosts"], {})
open(app.DISK_FILE, "w").write(json.dumps({"v": 1, "hosts": {"h": {"orgs": {}}}}))
app.disk_load()
check("disk_load: a good file is taken", app._DISK["hosts"], {"h": {"orgs": {}}})
app._DISK["hosts"] = {}

ran = []
def frun(argv, **kw):
    ran.append((argv, kw.get("input")))
    return types.SimpleNamespace(returncode=ran_rc[0], stdout=ran_out[0], stderr="")
ran_rc, ran_out = [0], ['["x"]']
real_sub = app.subprocess
app.subprocess = types.SimpleNamespace(run=frun, SubprocessError=subprocess.SubprocessError)
check("_disk_call local: niced child, parsed JSON", (app._disk_call("here", ["list"], True, 5), ran[-1][0][:3], ran[-1][1]), (["x"], ["nice", "-n", "19"], None))
check("_disk_call remote: ssh with the walker source on stdin", (app._disk_call("far", ["measure", "a b"], False, 5), ran[-1][0][0], "def measure" in ran[-1][1]), (["x"], "ssh", True))
ran_rc[0] = 1
check("_disk_call: a non-zero exit is None", app._disk_call("here", ["list"], True, 5), None)
ran_rc[0], ran_out[0] = 0, "  "
check("_disk_call: empty output is None", app._disk_call("here", ["list"], True, 5), None)
def boom(argv, **kw): raise subprocess.SubprocessError("x")
app.subprocess = types.SimpleNamespace(run=boom, SubprocessError=subprocess.SubprocessError)
check("_disk_call: a subprocess error is None", app._disk_call("here", ["list"], True, 5), None)
app.subprocess = real_sub

# disk_pass: stop flag at each of its three checks, a failed measure, a row, the pause
app._disk_host_label = lambda: "me"
calls = []
def fcall_factory(on_list=None, on_measure=None, measure=None):
    def fcall(host, tail, local, timeout):
        calls.append(tail[0])
        if tail[0] == "list":
            if on_list: on_list()
            return ["alpha", "bad name!", 7]
        if on_measure: on_measure()
        return measure
    return fcall
app._DISK_STOP.set()
app._disk_call = fcall_factory()
app.disk_pass(hosts=["me"], pause=0)
check("disk_pass: a stop before the host starts ends the pass", calls, [])
app._DISK_STOP.clear()
app._disk_call = fcall_factory(on_list=app._DISK_STOP.set)
app.disk_pass(hosts=["me"], pause=0)
check("disk_pass: a stop after the list ends before the first measure", calls, ["list"])
app._DISK_STOP.clear(); calls.clear()
app._disk_call = fcall_factory(measure=None)
app.disk_pass(hosts=["me"], pause=0)
check("disk_pass: a failed measure stores no row, the pass still closes", (calls, app._DISK["hosts"]["me"]["orgs"], app._DISK["hosts"]["me"]["pass"]["orgs"]), (["list", "measure"], {}, 0))
calls.clear()
app._disk_call = fcall_factory(measure={"bytes": 5, "projects": {"p": 5}, "at": 100})
app.disk_pass(hosts=["me"], pause=0)
check("disk_pass: a measured folder is stored", (app._DISK["hosts"]["me"]["orgs"]["alpha"]["bytes"], app._DISK["hosts"]["me"]["pass"]["orgs"]), (5, 1))
calls.clear()
app._disk_call = fcall_factory(on_measure=app._DISK_STOP.set, measure={"bytes": 1})
app.disk_pass(hosts=["me"], pause=0.001)
check("disk_pass: a stop during the pause ends the pass", calls, ["list", "measure"])
app._DISK_STOP.clear()
app.DISK_PAUSE_S = 0
app._remote_hosts = lambda: []
app._disk_call = fcall_factory(measure=None)
app.disk_pass()
check("disk_pass: default hosts are this host + the remote ones, default pause", calls[-2:], ["list", "measure"])

# disk_loop: a pass that raises is printed, the loop ends on the stop flag
def bad_pass():
    app._DISK_STOP.set()
    raise RuntimeError("walk")
app.disk_pass = bad_pass
app.disk_load = lambda: None
app._DISK_STOP.clear()
app.disk_loop()
check("disk_loop: a failing pass does not end the thread early and stops on the flag", app._DISK_STOP.is_set(), True)
app._DISK_STOP.clear()

# disk_view / _disk_last odd rows
app._DISK["hosts"] = {"me": {"orgs": {"junkrow": "str", "nobytes": {"bytes": "x"}, "alpha": {"bytes": 10, "at": 5, "projects": {"p": 3, "q": "no"}}}, "pass": {}},
                      "empty": {"orgs": {"x": {"bytes": 1}}}}
v = app.disk_view(100, [{"name": "nofleet"}, {"fleet": "f", "cwd": "/elsewhere", "name": "a"}, {"fleet": "f", "cwd": "/h/Agent/alpha/p", "name": "a"}, {"fleet": "f", "cwd": "/h/Agent/alpha/p", "name": "b"}])
check("disk_view: odd rows skipped, non-int project size skipped, a cwd outside ~/Agent is not counted", ([o["folder"] for o in v["orgs"]], v["orgs"][0]["projects"], v["fleets"][0]["bytes"]), (["alpha", "x"], [{"name": "p", "bytes": 3, "hosts": {"me": 3}}], 3))
check("_disk_last: no measured row = {}", app._disk_last({"orgs": {"x": {"bytes": 1}}}), {})

# --- usage: proc
class Smp:
    def sample(self): return {}, {}
app.cg_pass = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cg"))
app.proc_pass(Smp(), [{"name": "a", "org": "", "fleet": ""}, {"name": "b", "org": "O", "fleet": "F"}], {"a": {"pid": 1}, "b": {"pid": 2}}, now=1)
check("proc_pass: an agent row without org/fleet is skipped, a cgroup failure never costs the rollup", app._PROC["at"], 1)
app._cct = lambda *a, **k: (_ for _ in ()).throw(OSError("no cct"))
app._cg_post("hello")
check("_cg_post: a failed post is swallowed", True)
app.PROC_FILE = os.path.join(tmp, "nodir", "proc.json")
app.proc_save()
check("proc_save: an unwritable file is swallowed", not os.path.exists(app.PROC_FILE))
app.PROC_FILE = os.path.join(tmp, "proc.json")
open(app.PROC_FILE, "w").write(json.dumps({"v": 1, "peak": {"o": {"cpu": 1.0, "rss": 2}, "bad": 3}}))
steps = []
def fake_pass(sampler, rows, panes, now=None):
    steps.append(1)
    if len(steps) == 1: raise RuntimeError("sample")
    app._DISK_STOP.set()
app.proc_pass = fake_pass
app.proc_save = lambda: None
app.tmux_sessions = lambda: {}
app.CACHE["data"] = None
app.PROC_EVERY_S = 0.01
app._DISK_STOP.clear()
app.proc_loop()
check("proc_loop: the stored peaks load (a non-dict is dropped), a failing sample is printed, the flag ends it", (app._PROC["peak"], len(steps)), ({"o": {"cpu": 1.0, "rss": 2}}, 2))
app._DISK_STOP.clear()
open(app.PROC_FILE, "w").write(json.dumps({"v": 1}))
steps.clear(); steps.append(1)
app.proc_loop()
check("proc_loop: a stored file without peaks changes nothing", app._PROC["peak"], {"o": {"cpu": 1.0, "rss": 2}})
app._DISK_STOP.clear()
rs = []
def fake_step(now, rows):
    rs.append(1)
    if len(rs) == 1: raise RuntimeError("remote")
    app._DISK_STOP.set()
app.proc_remote_step = fake_step
app.proc_remote_loop()
check("proc_remote_loop: a failing step is printed, the flag ends the loop", len(rs), 2)
app._DISK_STOP.clear()

# --- humanlog
check("_epoch: garbage is 0.0", (plug._epoch("nope"), plug._epoch("2026-01-01T00:00:00Z") > 0), (0.0, True))
T0 = "2026-01-01T00:00:0%dZ"
ev = plug.human_events("a", [
    {"role": "user", "id": "1", "ts": T0 % 1, "text": "   "},
    {"role": "user", "id": "2", "ts": T0 % 2, "text": "do it"},
    {"role": "assistant", "text": "  "},
    {"role": "assistant", "text": "done"},
    {"role": "user", "id": "3", "ts": T0 % 3, "text": "do it"},
    {"role": "user", "id": "4", "ts": T0 % 4, "text": "do it"},
    {"role": "assistant", "text": "again"},
])
check("human_events: empty prompt skipped, empty reply skipped, a replayed prompt after its reply only re-opens the wait", [(e["id"], e["reply"]) for e in ev], [("2", "again")])

class R:  # fake CompletedProcess
    def __init__(self, rc, out): self.returncode, self.stdout = rc, out
app._cct = lambda args, timeout: R(0, json.dumps([{"agent": "a"}]))
check("_human_log_rows local", plug._human_log_rows(app, None, "x"), [{"agent": "a"}])
app._cct = lambda args, timeout: R(0, json.dumps({"not": "a list"}))
check("_human_log_rows: a non-list is []", plug._human_log_rows(app, None, "x"), [])
app._ssh_out = lambda host, cmd, timeout=15: json.dumps([{"agent": "b"}]).encode()
check("_human_log_rows remote: one ssh", plug._human_log_rows(app, "far", "x"), [{"agent": "b"}])
app._ssh_out = lambda host, cmd, timeout=15: b"not json"
check("_human_log_rows: bad output is []", plug._human_log_rows(app, "far", "x"), [])

now = plug._epoch("2026-01-01T00:10:00Z")
rows = [{"agent": "a", "origin": "human", "ts": "2026-01-01T00:00:05Z", "fleet": "f"}, {"agent": "bad", "origin": "human", "ts": "garbage"}, {"agent": "boom", "origin": "human", "ts": "2026-01-01T00:00:06Z"}, {"agent": "gone", "origin": "human", "ts": "2026-01-01T00:00:07Z"}, {"agent": "x", "origin": "bot", "ts": "2026-01-01T00:00:08Z"}, "junk"]
def chat(nm):
    if nm == "boom": raise RuntimeError("no chat")
    if nm == "gone": return 404, {}
    return 200, {"items": [{"role": "user", "id": "9", "ts": "2026-01-01T00:00:05Z", "text": "hi"}]}
out = plug.last_build(app, now=now, hl=lambda host, since: rows, chat=chat, hosts=[])
check("last_build: only human rows with a real ts, a failing/404 chat is skipped", [(r["agent"], r["fleet"], r["text"]) for r in out["rows"]], [("a", "f", "hi")])
app._remote_hosts = lambda: []
app.chat_payload = chat
plug._human_log_rows = lambda app, host, since: []
check("last_build: defaults (chat_payload, the remote hosts) are app's", plug.last_build(app, now=now)["rows"], [])

# --- humanlog: remote review fetch edge branches
class Remote:
    def __init__(self): self.home, self.real, self.body = "/rhome", {}, b"x"
    def __call__(self, host, cmd, timeout=15):
        if cmd.startswith("printf %s"): return self.home.encode()
        if "realpath" in cmd:
            for p, v in self.real.items():
                if p in cmd: return v
            return b""
        if cmd.startswith("head -c"): return self.body
        return b""
rm = Remote()
app._ssh_out = rm
app._remote_hosts = lambda: ["host-b"]
HL._RHOME.clear(); HL._RREV.clear()
rm.home = "relative"
rec = lambda *f: {"host": "host-b", "files": list(f), "cwd": ""}
check("review_remote_get: a host whose $HOME is not absolute cannot be reached", app.review_remote_get(rec("/rhome/Agent/a.md"), 0)[3], "cannot reach host-b over ssh")
HL._RHOME.clear(); rm.home = "/rhome"
rm.real = {"/rhome/Agent/a.md": b"/rhome/Agent/a.md\n5 9\n", "/rhome/Agent/pic.png": b"/rhome/Agent/pic.png\n5 9\n", "/rhome/Agent/b.md": b"/rhome/Agent/b.md\n0 9\n"}
check("review_remote_get: relative file asked from a non-md attachment is refused", app.review_remote_get(rec("/rhome/Agent/pic.png"), 0, "x.png")[3], "relative files resolve only from an md/txt attachment")
check("review_remote_get: a relative path out of the folder is refused", app.review_remote_get(rec("/rhome/Agent/a.md"), 0, "../x.png")[3].startswith("refused"))
check("review_remote_get: a relative file of an unsupported type is refused", app.review_remote_get(rec("/rhome/Agent/a.md"), 0, "clip.mp4")[3].startswith("no remote preview"))
check("review_remote_get: the relative file must exist on the host", app.review_remote_get(rec("/rhome/Agent/a.md"), 0, "gone.png")[3], "file not found on host-b")
rm.body = b""
check("review_remote_get: an empty read of a non-empty file is an error", app.review_remote_get(rec("/rhome/Agent/a.md"), 0)[3], "could not read the file on host-b")
rm.real["/rhome/Agent/b.md"] = b"/rhome/Agent/b.md\n0 9\n"
rm.body = b""
check("review_remote_get: size 0 and an empty body is not an error", app.review_remote_get(rec("/rhome/Agent/b.md"), 0)[3], "")
HL.RREV_MAX_BYTES = 8
rm.body = b"123456"
app.review_remote_get(rec("/rhome/Agent/a.md"), 0)
rm.real["/rhome/Agent/c.md"] = b"/rhome/Agent/c.md\n6 9\n"
app.review_remote_get(rec("/rhome/Agent/c.md"), 0)
check("review_remote_get: the cache is trimmed to its byte cap, oldest first", [k[1] for k in HL._RREV], ["/rhome/Agent/c.md"])
check("review_remote_get: the first real_of miss on the unrelative path says so", app.review_remote_get(rec("/rhome/Agent/none.md"), 0)[3], "file not found on host-b")

print("all passed" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
