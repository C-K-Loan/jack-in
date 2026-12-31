"""One ssh connection per remote host, reused by the dash's polls (M20).

Every ssh the dash ran to another host was a fresh connection: key exchange and login each time (measured for the 32 s host poll: 17 of 20 KB per poll were handshake, about 70 MB a
day; 0.23-0.31 s per connection against 0.03 s over a live one). Now a poll goes through a connection MASTER when one is alive, and starts one after a poll that had to connect.

The rules are the ones `cct/remote.py` (REMOTE-FAST) already proved, copied here because the dash never imports cct:
 * the socket path is the SAME as cct's (~/.cct/ssh/cm-<sha1("ssh <host>")[:16]>), so the dash and the cct commands share one master per host
 * a master is never created BY a polling call (that master would inherit the call's capture pipes and the call would never end): it is started on its own, detached, with no
   inherited fds, AFTER a successful poll; polls only ever reuse it (ControlMaster=no + ControlPath=<live socket>)
 * the master keeps itself honest: keepalive 1 s x 2, so a dead link kills it in about 3 s; it exits by itself after 10 idle minutes
 * a socket nobody listens on is removed before use
 * CLEAN RECONNECT: when a call over the master fails as a connection (ssh's exit status 255), the master is told to exit and the same call runs once more on a fresh connection.

Switch: CCT_SSH_MUX=on|off (the CLI's own switch). The dash's tests run with it off (tests/_bootstrap.py, fixture.py): they fake ssh, and must never start a real one."""
import hashlib
import importlib.util
import os
import shutil
import subprocess

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cct", "sshlink.py")  # stdlib only, loaded by path like cct/errlog.py: one rule for both sides
_spec = importlib.util.spec_from_file_location("cct_sshlink_for_dash", _SRC)
_link = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_link)

PERSIST = "10m"
ALIVE_S = 1
DROP_WAIT_S = _link.DROP_WAIT  # how long a master told to exit gets to remove its OWN socket (VERIFY-M30)
PATH_MAX = 100  # a unix socket path is capped near 104 bytes; ssh adds a 17-character suffix while it binds
_masters: list = []
STATS = {"reused": 0, "fresh": 0, "reconnects": 0, "masters": 0}


def enabled():
    return (os.environ.get("CCT_SSH_MUX") or "on").strip().lower() not in ("off", "0", "false", "no")


def sock_path(host):
    """The private socket of `host` ('' when no directory of our own can be had: then no reuse, never a socket in a directory someone else controls)."""
    base = os.path.join(os.environ.get("CCT_DIR") or os.path.expanduser("~/.cct"), "ssh")
    tag = "cm-" + hashlib.sha1(f"ssh {host}".encode(), usedforsecurity=False).hexdigest()[:16]   # the dash always runs plain `ssh` (cct hashes its CCT_SSH command: the same for the default)
    if len(os.path.join(base, tag)) >= PATH_MAX:
        base = os.path.join("/tmp", f"cct-ssh-{os.getuid()}")
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
        if os.stat(base).st_uid != os.getuid():
            return ""
    except OSError:
        return ""
    return os.path.join(base, tag)


def live(sock):
    """True when something listens on `sock`; a socket file nobody listens on is removed."""
    return _link.live(sock)


def _ok_host(host):
    return bool(host) and not host.startswith("-") and not any(c.isspace() for c in host)


def control(host):
    """The live socket to reuse for `host` right now, or '' (off, no directory, no master)."""
    if not enabled() or not _ok_host(host):
        return ""
    sock = sock_path(host)
    return sock if sock and live(sock) else ""


def argv(host, cmd, connect=3, sock=""):
    """The ssh command line: `sock` (from control()) = over the master; '' = a fresh connection, exactly the line the dash always used. Host and command stay the last two words."""
    opts = ["-oBatchMode=yes", f"-oConnectTimeout={connect}", "-oControlMaster=no"]
    if sock:
        opts.append(f"-oControlPath={sock}")
    return ["ssh", *opts, host, cmd]


def ensure(host):
    """Start a detached master for `host` when none is alive. Never waits, never raises. Not `-fN`: N starts racing for one socket leave exactly one master (the losers run `true`
    and exit), where `-fN` losers stayed around for good (measured for cct/remote.py)."""
    _masters[:] = [p for p in _masters if p.poll() is None]  # collect the ones that ended (10 idle minutes), so none stays a zombie of this long-lived process
    if not enabled() or not _ok_host(host):
        return False
    sock = sock_path(host)
    if not sock or live(sock):
        return False
    line = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", f"-oServerAliveInterval={ALIVE_S}", "-oServerAliveCountMax=2", "-oControlMaster=yes", f"-oControlPersist={PERSIST}",
            f"-oControlPath={sock}", host, "true"]
    if os.environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
        # started by systemd (cct-dash.service, KillMode=control-group): a master forked from here would live in the dash's cgroup and die with EVERY dash restart (each deploy), taking the cct CLI's
        # in-flight hops over the shared socket with it. Its own transient scope outlives the service. (Opus F07)
        line = ["systemd-run", "--user", "--scope", "--collect", "-q", *line]
    try:
        _masters.append(subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
    except OSError:
        return False
    STATS["masters"] += 1
    return True


def drop(host, sock):
    """A call over the master failed with 255: close the master only if it no longer answers `-O check` (cct/sshlink.py, the same rule as the cct CLI). True when it was closed."""
    return _link.drop(["ssh"], host, sock, wait=DROP_WAIT_S)


def run(host, cmd, runner, connect=3, **kw):
    """runner(argv, **kw) -> a CompletedProcess-like result, over the master when one is alive. A connection failure over the master (255) is retried ONCE on a fresh connection;
    a call that connected starts a master for the next one. `runner` is the caller's subprocess.run, so a test that fakes ssh fakes this too. Exceptions of runner pass through."""
    sock = control(host)
    r = runner(argv(host, cmd, connect, sock), **kw)
    if sock and getattr(r, "returncode", 0) == 255:
        STATS["reconnects"] += 1
        drop(host, sock)
        sock = ""
        r = runner(argv(host, cmd, connect), **kw)
    STATS["reused" if sock else "fresh"] += 1
    if not sock and getattr(r, "returncode", 1) == 0:
        ensure(host)
    return r
