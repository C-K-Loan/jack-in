#!/usr/bin/env python3
"""Another local user is kept out of the dash: the client socket's uid must be the dash's own (or listed). Real loopback sockets
and a throwaway server on a free port; "another user" is faked by shifting the dash's idea of its own uid.
Run: python3 tests/_bootstrap.py tests/test_local_user.py"""
from _port import free_port
import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)
import contextlib, http.client, io, os, pwd, signal, socket, stat, subprocess, sys, tempfile, threading, time, types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
for k in ("CCT_DASH_LOCAL_CHECK", "CCT_DASH_ALLOW_UIDS"):
    os.environ.pop(k, None)
import app
import peeruid

bad = 0


def check(label, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:80} -> {got!r}" + ("" if ok else f"  expected {want!r}"))


ME = os.geteuid()
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(8)
SERVER = srv.getsockname()


def pair(client):
    client.connect(SERVER if client.family == socket.AF_INET else ("::ffff:127.0.0.1", SERVER[1]))
    conn, peer = srv.accept()
    return client, conn, peer


c, conn, peer = pair(socket.socket())
check("a real loopback client is found by netlink with this user's uid", peeruid._diag_uid(peer, SERVER), ME)
check("... and in /proc/net/tcp", peeruid._proc_uid(peer, SERVER), ME)
check("... and uid_of agrees", peeruid.uid_of(peer, SERVER), ME)
c6, conn6, peer6 = pair(socket.socket(socket.AF_INET6))
check("an IPv6 socket talking IPv4 is found by netlink", peeruid._diag_uid(peer6, SERVER), ME)
check("... and v4-mapped in /proc/net/tcp6", peeruid._proc_uid(peer6, SERVER), ME)
c6.close()
conn6.close()
check("a port pair nobody holds is unknown", peeruid.uid_of(("127.0.0.1", 1), SERVER), None)
check("a listener on the client port is not the peer", peeruid._diag_uid(SERVER, ("127.0.0.1", 1)), None)
check("an address that is not IPv4 is unknown", peeruid.uid_of(("::1", 1), SERVER), None)

real_diag = peeruid._diag_uid


def no_netlink(*_):
    raise OSError("no netlink")


peeruid._diag_uid = no_netlink
check("without netlink /proc answers", peeruid.uid_of(peer, SERVER), ME)
peeruid._diag_uid = real_diag

# a fake /proc: only a live row with an inode counts
fake = tempfile.mkdtemp()
real_proc = peeruid.PROC_NET
peeruid.PROC_NET = fake
check("no /proc/net/tcp = not available", peeruid.available(), False)
check("... and nothing is found there", peeruid._proc_uid(("127.0.0.1", 80), SERVER), None)
L, R = f"{peeruid._hex_addr(socket.inet_aton('127.0.0.1'))}:0050", f"{peeruid._hex_addr(socket.inet_aton('127.0.0.1'))}:{SERVER[1]:04X}"
row = lambda state, uid, inode: f"0: {L} {R} {state} 0:0 00:0 0 {uid} 0 {inode} 1\n"
for label, body, want in (
    ("an established row gives its uid", row("01", 33, 7), 33),
    ("TIME_WAIT (uid 0, no owner) is ignored", row("06", 0, 0), None),
    ("an orphaned socket (inode 0) is ignored", row("01", 0, 0), None),
    ("a broken row is not a match", "header only\n" + row("zz", 1, 1), None),
):
    with open(f"{fake}/tcp", "w") as f:
        f.write("sl local rem st\n" + body)
    check(label, peeruid._proc_uid(("127.0.0.1", 80), SERVER), want)
peeruid.PROC_NET = real_proc
check("this host has /proc/net/tcp", peeruid.available(), True)

name = pwd.getpwuid(ME).pw_name
check("uids and names parse, unknown names are reported", peeruid.parse_uids(f"33, {name} no-such-user-x"), ({33, ME}, ["no-such-user-x"]))
check("a label names the user", peeruid.label(ME), f"uid {ME} ({name})")
check("a uid without a passwd entry is still named", peeruid.label(4294000000), "uid 4294000000")
check("unknown is said so", peeruid.label(None), "uid unknown")

# the policy, on a real connection to the real handler
app.ts_self = lambda: None
http_srv = app.QuietServer(("127.0.0.1", 0), app.H)
threading.Thread(target=http_srv.serve_forever, daemon=True).start()
PORT = http_srv.server_address[1]


def get(path="/api/favs", headers=None):
    h = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    h.request("GET", path, headers={"Host": f"127.0.0.1:{PORT}", **(headers or {})})
    r = h.getresponse()
    body = r.read().decode("utf-8", "replace")
    h.close()
    return r.status, body


def other_user(mode=None, allow=None):
    app._PEER["seen"].clear()
    for k, v in (("CCT_DASH_LOCAL_CHECK", mode), ("CCT_DASH_ALLOW_UIDS", allow)):
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    err = io.StringIO()
    real = os.geteuid
    os.geteuid = lambda: ME + 1  # the client's socket (uid ME) now belongs to "someone else"
    try:
        with contextlib.redirect_stderr(err):
            st, body = get()
    finally:
        os.geteuid = real
    return st, body, err.getvalue()


check("the dash's own user is served", get()[0], 200)
st, body, log = other_user()
check("another local user is refused by default", st, 403)
check("... the text names the peer uid and the setting", (f"uid {ME} ({name})" in body, "CCT_DASH_ALLOW_UIDS" in body), (True, True))
check("... and so does the log line", ("refused a local connection" in log, f"uid {ME}" in log, "CCT_DASH_ALLOW_UIDS" in log), (True, True, True))
check("a listed uid is served", other_user(allow=str(ME))[0], 200)
check("a listed user name is served", other_user(allow=name)[0], 200)
st, body, log = other_user(allow="no-such-user-x")
check("an unknown name admits nobody and is logged", (st, "no-such-user-x" in log), (403, True))
st, body, log = other_user("report")
check("report mode serves and logs what it would refuse", (st, "would refuse" in log), (200, True))
check("off mode neither refuses nor logs", (lambda r: (r[0], r[2]))(other_user("off")), (200, ""))
check("a mistyped mode enforces", other_user("enforec")[0], 403)
real_uid_of = peeruid.uid_of
peeruid.uid_of = lambda *_: None
st, body, log = other_user()
check("an unknown owner is refused and says which setting lifts it", (st, "CCT_DASH_LOCAL_CHECK" in body), (403, True))
peeruid.uid_of = real_uid_of

real_geteuid = os.geteuid
os.geteuid = lambda: ME + 1
for k in ("CCT_DASH_LOCAL_CHECK", "CCT_DASH_ALLOW_UIDS"):
    os.environ.pop(k, None)
check("the /api/v1 routes are behind the same check", get("/api/v1/me", {"Authorization": "Bearer x"})[0], 403)
looks = []
peeruid.uid_of = lambda *a: looks.append(a) or ME + 1
handler = types.SimpleNamespace(client_address=("127.0.0.1", 1), connection=types.SimpleNamespace(getsockname=lambda: ("127.0.0.1", PORT)))
for _ in range(3):
    app.local_user_refusal(handler, "127.0.0.1", {"127.0.0.1"})
check("the lookup runs once per connection", len(looks), 1)
remote = types.SimpleNamespace(client_address=("100.64.0.9", 1), connection=types.SimpleNamespace(getsockname=lambda: ("100.64.0.2", PORT)))
check("a peer on another machine is left to the Tailscale check", (app.local_user_refusal(remote, "100.64.0.9", {"127.0.0.1"}), len(looks)), ("", 1))
own = types.SimpleNamespace(client_address=("100.64.0.2", 1), connection=remote.connection)
peeruid.uid_of = lambda *_: None
check("this node's own tailnet address is local too", app.local_user_refusal(own, "100.64.0.2", set()).startswith("refused:"), True)
peeruid.uid_of = real_uid_of
os.geteuid = real_geteuid
http_srv.shutdown()

def announced():
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        app.announce_local_check()
    return err.getvalue()


check("enforcing needs no startup line", (app.local_check_startup_line(), announced()), ("", ""))
os.environ["CCT_DASH_LOCAL_CHECK"] = "report"
check("report mode is announced", "only logged" in announced(), True)
os.environ["CCT_DASH_LOCAL_CHECK"] = "off"
check("off is announced", "not checked" in app.local_check_startup_line(), True)
os.environ.pop("CCT_DASH_LOCAL_CHECK")
peeruid.PROC_NET = fake + "/none"
check("without /proc one line says so", "no /proc/net/tcp" in app.local_check_startup_line(), True)
check("... and requests go on as before", app.local_user_refusal(None, "127.0.0.1", set()), "")
peeruid.PROC_NET = real_proc

# state dirs: a missing one is made 0700, an existing one keeps its mode
tmp = tempfile.mkdtemp()
real_home, app.HOME = app.HOME, tmp
os.environ["CCT_DIR"] = f"{tmp}/state"
os.mkdir(f"{tmp}/state", 0o700)
os.chmod(f"{tmp}/state", 0o775)
app.private_state_dirs()
mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
check("a new ~/.cct is 0700", mode(f"{tmp}/.cct"), 0o700)
check("an existing CCT_DIR is not touched", mode(f"{tmp}/state"), 0o775)
app.HOME = real_home

# the real boot: a throwaway server with its own HOME
boot = tempfile.mkdtemp()
P = free_port()
env = {**os.environ, "HOME": boot, "CCT_DIR": f"{boot}/.cct", "CCT_DASH_PORT": str(P), "CCT_DASH_BIND": "loopback", "CCT_DASH_LOCAL_CHECK": "report"}
with open(f"{boot}/err", "w") as err:
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "app.py")], env=env, stdout=subprocess.DEVNULL, stderr=err)
try:
    deadline = time.time() + 60
    while True:
        try:
            socket.create_connection(("127.0.0.1", P), timeout=1).close()
            break
        except OSError:
            assert time.time() < deadline, "the throwaway dash did not come up"
            time.sleep(0.5)
    PORT = P
    check("the booted dash serves its own user", get()[0], 200)
    check("... created its state dir 0700", mode(f"{boot}/.cct"), 0o700)
    with open(f"{boot}/err") as f:
        check("... and announced report mode", "CCT_DASH_LOCAL_CHECK=report" in f.read(), True)
finally:
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=30)

c.close()
conn.close()
srv.close()
print("all passed" if not bad else f"FAILED: {bad}")
sys.exit(1 if bad else 0)
