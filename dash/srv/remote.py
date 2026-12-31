"""srv.remote: host pull and fan-out, remote rows and status files, and the viewer cadence, dash refactor slice S5.

Moved verbatim out of app.py, which re-exports every name. remote_loop (it needs the VIEW stamps) stays in app.py.
"""

import concurrent.futures
import gzip
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time

import errlog as dasherr
import sshmux
import statusdb

from srv import machines as srv_machines
from srv.common import FLEET_NAME_RE
from srv.config import HOME
from srv.orgs import DEFAULT_ORG, resolve_org
from srv.profile import _profile_value

# ── remote fleets (pre-federation bridge) ────────────────────────────────────
# Rows from other machines, polled via `ssh <alias> "cct top --json"` for each alias in
# ~/.cct/hosts. Read-only like the rest of the dash; a host that does not answer becomes one
# "unreachable" row. Every row (local too) carries loc = "<os>/<machine>".
HOSTS_FILE = os.environ.get("CCT_DASH_HOSTS", f"{HOME}/.cct/hosts")


def _pairs(raw):
    """`a=b,c=d` -> {"a": "b", "c": "d"}; anything without both halves is dropped."""
    return {k.strip(): v.strip() for k, sep, v in (p.partition("=") for p in raw.split(",")) if sep and k.strip() and v.strip()}


def _host_meta(raw):
    """`CCT_DASH_HOST_META` (`alias=os/machine,...`) -> {alias: (os, machine)}. `local` is this machine; unset, it names
    itself (its OS and hostname). No host is shipped as a default."""
    osname = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    out = {"local": (osname, socket.gethostname())}
    for alias, val in _pairs(raw).items():
        o, sep, mach = val.partition("/")
        if sep and o and mach:
            out[alias] = (o, mach)
    return out


HOST_META = _host_meta(_profile_value("CCT_DASH_HOST_META"))
# the host spelling CLI users write -> the one the rows carry (`CCT_DASH_HOST_ALIASES`, `alias=rows-name,...`)
HOST_NAME_ALIAS = _pairs(_profile_value("CCT_DASH_HOST_ALIASES"))
LOCAL_LOC = "/".join(HOST_META["local"])
REMOTE_POLL_S = 30.0
# `cct db pull` ships and installs the whole replica (measured on host-a: 7.5 s, 541 MB RSS, 263 MB written, plus
# the same VACUUM on the primary), and the replica only feeds reports/status/small stores, never the remote rows
# (those come from `ssh host cct top --json` every REMOTE_POLL_S). So the rows keep their 30 s cadence and the
# pull runs at most every PULL_POLL_S (= remotels.PULL_MAX_AGE): 4x fewer pulls while the dash is watched.
PULL_POLL_S = 120.0
_REMOTE: dict = {"rows": [], "t": 0.0, "pull_t": 0.0, "host_t": {}}   # host_t: host alias -> when ITS rows were last read (the cycle sets all, a send-time probe sets one)


# D2: the cycle used to be ONE thread doing everything in a row: `cct db pull` (up to 90 s), then one ssh per host for the rows, then a second ssh per host for the status files, and only
# then the stamp for all hosts together. One slow host or a slow pull made EVERY host look stale (the send refusals of #660). Now the pull runs beside the cycle in its own thread, the
# hosts are asked side by side (REMOTE_FANOUT at a time), and each host's rows and stamp are published the moment that host answered.
REMOTE_FANOUT = 8
_REMOTE_LOCK = threading.Lock()   # the short read-modify-write of _REMOTE["rows"] / host_t and of _RSTAT (never held across an ssh)
_SSH_LOCK = threading.Lock()      # the SSH_BYTES counters, now added to from several threads
_PULL: dict = {"th": None, "n": 0}


def _pull_due(now):
    return now - _REMOTE["pull_t"] >= PULL_POLL_S


def _pull_run():
    try:  # its own guard: a slow or failing pull must never touch the row cycle
        if _profile_value("CCT_DB_PRIMARY") == "local":   # this host IS the primary: there is nothing to pull, and `cct db pull` refuses with rc 1 (an hourly error row)
            return
        pr = subprocess.run([shutil.which("cct") or "cct", "db", "pull"], capture_output=True, text=True, timeout=90)  # noqa: PLW1510  rc is read on the next line
        if pr.returncode != 0:   # the replica silently stops following the primary otherwise
            dasherr.record("dash", "cct db pull failed", f"rc {pr.returncode}: {(pr.stderr or pr.stdout or '').strip()[-300:]}", throttle_s=3600)
    except Exception:  # timeout, no cct, anything: the pull is best effort and tries again at its next turn
        pass
    finally:
        _PULL["n"] += 1


def _pull_start():
    """`cct db pull` in its own thread, one at a time. -> True when one was started (False: the previous one is still running)."""
    th = _PULL["th"]
    if th is not None and th.is_alive():
        return False
    th = _PULL["th"] = threading.Thread(target=_pull_run, daemon=True, name="db-pull")
    th.start()
    return True


def _fan_out(hosts, fn):
    """fn(host) for every host, REMOTE_FANOUT side by side. -> {host: result} in the hosts' order; a host whose fn raised is left out."""
    hosts = list(hosts)
    if len(hosts) <= 1:
        out = {}
        for h in hosts:
            try:
                out[h] = fn(h)
            except Exception as e:
                dasherr.record_exception("dash", e, where="remote host call failed", throttle_s=3600, key=str(h))
        return out
    done = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(hosts), REMOTE_FANOUT), thread_name_prefix="remote-host") as ex:
        futs = {ex.submit(fn, h): h for h in hosts}
        for f in concurrent.futures.as_completed(futs):
            try:
                done[futs[f]] = f.result()
            except Exception as e:
                dasherr.record_exception("dash", e, where="remote host call failed", throttle_s=3600, key=str(futs[f]))
    return {h: done[h] for h in hosts if h in done}


def _publish_host_rows(h, rows, now=None):
    """One host answered (rows, or its 'unreachable' row): the dash shows it and stamps it now, without waiting for the other hosts."""
    with _REMOTE_LOCK:
        _REMOTE["rows"] = [r for r in _REMOTE["rows"] if not r["name"].startswith(h + ":")] + rows
        _REMOTE["host_t"] = {**_REMOTE["host_t"], h: time.time() if now is None else now}


def _asleep_rows(h):
    """The last rows this host reported, kept while it does not answer: marked asleep (never 'live', so nothing counts them as running or types into them). A send to one is held by cct
    (rc 9 QUEUED, delivered in order when the host is back), and the 'wake' button calls the host's wake hook. A host never heard from keeps nothing."""
    with _REMOTE_LOCK:
        old = [r for r in _REMOTE["rows"] if r["name"].startswith(h + ":") and "(unreachable)" not in r["name"]]
    return [
        {**r, "asleep": True, "state": "dormant", "remote_state": "asleep", "was_live": bool(r.get("was_live") or r.get("state") == "live"),
         "flags": [f for f in (r.get("flags") or []) if not str(f).startswith("host asleep")] + [f"host asleep: {h} does not answer; a message is held until it wakes"]}
        for r in old
    ]


def _host_loc(alias):
    o, mach = HOST_META.get(alias, ("?", alias))
    return f"{o}/{mach}"


def _remote_hosts():
    """The ssh aliases in the hosts file, each once: the first word of a line (`label=...` may follow; `#` starts a comment anywhere), as cct/remote.py _host_entries reads it."""
    try:
        with open(HOSTS_FILE) as fh:
            return list(dict.fromkeys(w[0] for ln in fh if (w := ln.partition("#")[0].split())))
    except OSError:
        return []


# M22: the ssh refresh used to move ~222 KB per poll uncompressed (top 64 KB + status files 14 KB + fleet reports 144 KB), ~590 MB/day, nearly all of it the same bytes again. The remote side now runs a
# tiny python3 helper (cct itself starts through python3, so it is there): `cct top --json` comes back gzipped, or as one byte "=" when it is byte-identical to the body we hold (digest
# in argv); the status/report files come back as a handshake of per-file tokens (mtime+size) we already know, so only changed files travel, gzipped, and "=" when nothing changed at all.
SSH_BYTES = {
    "top": 0,
    "stat": 0,
    "up": 0,
    "calls": 0,
}  # what the refresh moved on stdout / stdin since start (read by the tests and the number in the PR)
_RTOP: dict = {}  # host -> {"md5": digest of the last full body, "data": its parsed rows}
_RFILES: dict = {}  # host -> {key: (token, text)} of the status / report files we hold
_TOP_SCRIPT = (
    "import sys,subprocess,hashlib,gzip\n"
    "r=subprocess.run(['cct','top','--json'],capture_output=True)\n"
    "if r.returncode:sys.exit(r.returncode)\n"
    "b=r.stdout\n"
    "sys.stdout.buffer.write(b'=' if hashlib.md5(b).hexdigest()==sys.argv[1] else gzip.compress(b,6))\n"
)
_STAT_CORE = (
    "import sys,os,json,gzip,time,stat\n"
    "known=json.loads(gzip.decompress(sys.stdin.buffer.read()) or b'{}')\n"
    "h=os.path.expanduser('~');now=time.time();tok={};new={}\n"
    "for tag,d,age,cap in (('a',h+'/.claude/agent-status',259200,0),('b',h+'/.cct/status',259200,0),('r',h+'/.cct/fleet-reports',0,65536)):\n"
    " try:names=os.listdir(d)\n"
    " except OSError:continue\n"
    " for n in names:\n"
    "  if not n.endswith('.json'):continue\n"
    "  p=d+'/'+n\n"
    "  try:st=os.stat(p)\n"
    "  except OSError:continue\n"
    "  if not stat.S_ISREG(st.st_mode) or (age and now-st.st_mtime>age):continue\n"
    "  k=tag+'/'+n;t='%x-%x'%(st.st_mtime_ns,st.st_size)\n"
    "  tok[k]=t\n"
    "  if known.get(k)!=t:\n"
    "   try:\n"
    "    with open(p,'rb') as f:new[k]=[t,(f.read(cap) if cap else f.read()).decode('utf-8','replace')]\n"
    "   except OSError:tok.pop(k,None)\n"
    "s=b'=' if tok==known else gzip.compress(json.dumps({'keys':sorted(tok),'new':new}).encode(),6)\n"
)
_STAT_SCRIPT = _STAT_CORE + "sys.stdout.buffer.write(s)\n"
# D2 (the rest): the full round asked every host TWICE (one ssh for `cct top --json`, a second for the status files). One call now does both: the same two answers, the first
# behind a 4-byte length. `cct top` failing over there is b'!' in its place, and the status files still come (as they did over their own ssh).
_BOTH_SCRIPT = (
    "import subprocess,hashlib\n"
    + _STAT_CORE
    + "r=subprocess.run(['cct','top','--json'],capture_output=True)\n"
    "t=b'!' if r.returncode else (b'=' if hashlib.md5(r.stdout).hexdigest()==sys.argv[1] else gzip.compress(r.stdout,6))\n"
    "sys.stdout.buffer.write(len(t).to_bytes(4,'big')+t+s)\n"
)


def _unpack(out):
    """ssh stdout -> bytes of the body (it travels gzipped), or b'=' for 'unchanged'. Anything else is not an answer of the helper (ValueError: the host counts as not answering).
    D15: there was a second, plain wire format for a host without python3. No such host can exist: a host is polled because it runs `cct`, and cct itself starts through python3."""
    out = out or b""
    if out == b"=":
        return out
    if not isinstance(out, bytes) or out[:2] != b"\x1f\x8b":
        raise ValueError("not a helper answer")
    try:
        return gzip.decompress(out)
    except (OSError, EOFError) as e:  # a cut-off or damaged answer
        raise ValueError(str(e)) from None


def _top_data(h, out):
    with _SSH_LOCK:
        SSH_BYTES["top"] += len(out or b"")
        SSH_BYTES["calls"] += 1
    body = _unpack(out)
    if body == b"=" and h in _RTOP:
        return _RTOP[h]["data"]
    data = json.loads(body)
    _RTOP[h] = {
        "md5": hashlib.md5(body).hexdigest(),
        "data": data,
    }  # a gzip body is the very bytes the remote hashed
    return data


def _remote_rows_host(h):
    """The rows of ONE host: one ssh. A host that does not answer gives its one 'unreachable' row."""
    rows = []  # noqa: F841  moved verbatim (AST-equal), dead since before S5
    try:
        r = sshmux.run(  # M20: over the host's live connection when there is one (no handshake per poll)
            h,
            f"python3 -c {shlex.quote(_TOP_SCRIPT)} {(_RTOP.get(h) or {}).get('md5', '-')}",
            subprocess.run,
            capture_output=True,
            timeout=25,
        )
        data = _top_data(h, r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        data = None
    return _rows_of(h, data)


def _rows_of(h, data):
    """`cct top --json` of host h (None: it did not answer) -> the dash's rows."""
    rows = []
    if not isinstance(data, list):
        rows.extend(_asleep_rows(h))   # the host's agents stay in the list (greyed, 'asleep'): a sleeping machine is not an error and its chats keep their place
        rows.append(
            {
                "name": f"{h}: (unreachable)",
                "asleep": True,
                "engine": "",
                "cwd": "",
                "fleet": "",
                "account": "",
                "tags": [],
                "model": "",
                "state": "dormant",
                "flags": ["host did not answer `cct top --json` over ssh"],
                "loc": _host_loc(h),
                "remote": True,
                "junk": False,
                "org": DEFAULT_ORG,
                "org_source": "",
                "org_detail": "",
            }
        )
        return rows
    for t in data:
        if not isinstance(t, dict) or t.get("kind") not in ("live", "dormant"):
            continue
        row = {
            "name": f"{h}:{t.get('name', '')}",
            "engine": t.get("engine") or "",
            "cwd": t.get("cwd") or "",
            "fleet": t.get("fleet") or "",
            "account": t.get("account") or "",
            "tags": t.get("tags") or [],
            "model": "",
            "state": "live" if t.get("kind") == "live" else "dormant",
            # top's pane verdict, pre-mapped to this dash's badge names (cooking = working;
            # idle_bg = idle prompt with a background task, still deliverable)
            "remote_state": {"cooking": "working", "idle_bg": "idle", "wedged": "blocked"}.get(
                t.get("state"), t.get("state")
            )
            if t.get("kind") == "live"
            else "",
            "age_str": t.get("age") or "",
            "msg_ts": t["last_activity_epoch"]
            if isinstance(t.get("last_activity_epoch"), (int, float))
            else None,
            "flags": (
                [
                    f"WARN WEDGED: idle modal with old pending inbound; inspect with cct peek {h}:{t.get('name', '')} --full"
                ]
                if t.get("state") == "wedged"
                else []
            )
            + list(t.get("warnings") or []),
            "loc": _host_loc(h),
            "remote": True,
            "junk": False,
        }
        if t.get("rss_kb"):  # key only when known: counts sums r.get("ram_mb", 0)
            row["ram_mb"] = round(t["rss_kb"] / 1024)
        try:
            row["org"], row["org_source"], row["org_detail"] = resolve_org(row)
        except Exception:
            row["org"], row["org_source"], row["org_detail"] = DEFAULT_ORG, "", ""
        rows.append(row)
    return rows


def _remote_rows_once(only=None):
    """Rows of every configured host (or just `only`, for a send-time probe). The hosts are asked side by side; in the full round each host's rows and stamp are published as it answers."""
    if only:
        return _remote_rows_host(only)

    both = _ROUND["both"]  # only the poll loop's own round asks for both in one call; a direct call (a probe, a test) reads the rows alone, as always
    _STAT_READY.clear()

    def one(h):
        rows = _remote_both_host(h) if both else _remote_rows_host(h)  # both: ONE ssh for the rows and the status files; the status half waits in _STAT_READY
        _publish_host_rows(h, rows)
        if both and not any("(unreachable)" in r["name"] for r in rows):
            srv_machines.collect(h)  # the Machines tab's load/memory sample: one short command on the live connection, in this same round and never per page load
        return rows

    got = _fan_out(_remote_hosts(), one)
    return [r for h in got for r in got[h]]


_RSTAT: dict = {
    "t": 0.0,
    "hosts": {},
    "ok": set(),
    "reports": {},
}  # host -> [agent-status records], and the hosts that answered last round
def _parse_status_files(files):
    """{key: (token, text)} of one host's files ('a/x.json' and 'b/x.json' status records, 'r/<fleet>.json' fleet reports) -> (records, {fleet: report})."""
    recs, reports = [], {}
    for key in sorted(files):
        tag, _, fname = key.partition("/")
        try:
            d = json.loads(files[key][1])
        except ValueError:
            continue
        if tag in ("a", "b"):
            if isinstance(d, dict):
                recs.append(d)
        elif tag == "r" and fname.endswith(".json") and FLEET_NAME_RE.fullmatch(fname[:-5]):
            reports[fname[:-5]] = d
    return recs, reports


def _remote_status_host(h):
    """The agent-status records and fleet reports of ONE host: one ssh. -> (records, reports), or None when the host did not answer usably."""
    held = _RFILES.get(h) or {}
    known = gzip.compress(json.dumps({k: v[0] for k, v in held.items()}, separators=(",", ":")).encode(), 6)
    try:
        r = sshmux.run(h, f"python3 -c {shlex.quote(_STAT_SCRIPT)}", subprocess.run, input=known, capture_output=True, timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout if isinstance(r.stdout, bytes) else (r.stdout or "").encode()
    if r.returncode != 0:
        return None
    return _status_of(h, out, held, len(known))


def _status_of(h, out, held, up):
    """The status helper's answer for host h -> (records, reports), or None when it is not a usable answer. `held`: the files we named in the request."""
    with _SSH_LOCK:
        SSH_BYTES["stat"] += len(out)
        SSH_BYTES["up"] += up
    try:
        if out == b"=":  # "the files there are exactly the ones you named". Also true on the FIRST read of a host that has none (we named none): that used to count as 'no answer', so
            files = held  # such a host (the mac, checked 2026-12-06) was never in the round's ok set
            _RFILES.setdefault(h, held)
        elif out[:2] == b"\x1f\x8b":
            d = json.loads(gzip.decompress(out))
            files = {k: held[k] for k in d.get("keys") or [] if k in held}
            files.update({k: (v[0], v[1]) for k, v in (d.get("new") or {}).items()})
            _RFILES[h] = files
        else:
            return None
    except (ValueError, OSError, EOFError):
        return None
    return _parse_status_files(files)


_ROUND: dict = {"both": False}  # True only while remote_loop runs its round (see _remote_rows_once)
_STAT_READY: dict = {}  # host -> the status half of this round's combined call, already parsed ((records, reports) or None); filled by _remote_rows_once, taken by _remote_status_once


def _remote_both_host(h):
    """ONE ssh for host h: `cct top --json` and the status files (see _BOTH_SCRIPT). -> the rows; the status half is left in _STAT_READY[h]. A host that does not answer gives its
    'unreachable' row and no status entry at all, so the status round asks it once more by itself, exactly as before."""
    held = _RFILES.get(h) or {}
    known = gzip.compress(json.dumps({k: v[0] for k, v in held.items()}, separators=(",", ":")).encode(), 6)
    data = None
    try:
        r = sshmux.run(h, f"python3 -c {shlex.quote(_BOTH_SCRIPT)} {(_RTOP.get(h) or {}).get('md5', '-')}", subprocess.run, input=known, capture_output=True, timeout=25)
        out = r.stdout if isinstance(r.stdout, bytes) else b""
        if r.returncode == 0 and len(out) >= 4:
            n = int.from_bytes(out[:4], "big")
            top, stat_out = out[4 : 4 + n], out[4 + n :]
            if len(top) == n and stat_out:
                _STAT_READY[h] = _status_of(h, stat_out, held, len(known))
                try:
                    data = _top_data(h, top) if top != b"!" else None
                except ValueError:
                    data = None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        data = None
    return _rows_of(h, data)


def _remote_status_host_or_ready(h):
    if h in _STAT_READY:  # this round's combined call already brought it: no second ssh
        return _STAT_READY.pop(h)
    return _remote_status_host(h)


def _remote_status_once():
    """Read-only: the agent-status records of each remote host, over the same ssh the `cct top --json` poll uses. Only files whose token (mtime+size) changed travel (see _STAT_SCRIPT).
    The hosts are asked side by side; a host that answered is in the result, one that did not is left out (as before)."""
    got = {h: v for h, v in _fan_out(_remote_hosts(), _remote_status_host_or_ready).items() if v is not None}
    hosts, reports, ok = {h: v[0] for h, v in got.items()}, {h: v[1] for h, v in got.items()}, set(got)
    database = statusdb.rows()
    if database is not None:
        for h in _remote_hosts():
            location = HOST_META.get(h, ("?", h))
            labels = {h, location[1]} | {
                alias for alias, loc in HOST_META.items() if loc == location
            }
            hosts[h] = [
                r for owner, recs in database.items() if owner.split(".")[0] in labels for r in recs
            ]
    return {"t": time.time(), "hosts": hosts, "ok": ok, "reports": reports}


REMOTE_WATCH_S = 45  # a visible tab polls every <= 15 s and a hidden one not at all: with no poll for this long nobody is looking, so the ~600 KB ssh refresh stops (was 5 min)
# M22: a tab that is visible but untouched (a desktop left open) used to keep the full cadence for ever. The page reports the seconds since the user last did anything (X-Viewer-Idle) and slows its own
# poll in steps; the ssh refresh follows: (idle >= s) -> (remote refresh every, a poll counts as "watched" for) seconds. The most recently active viewer decides (two tabs: one in use = full cadence).
IDLE_STEPS = ((900, 300.0, 200.0), (120, 120.0, 90.0), (0, REMOTE_POLL_S, REMOTE_WATCH_S))
_IDLE_SEEN: list = []  # (server time, idle seconds the page reported) of the last few requests


def note_viewer(idle, now=None):
    now = time.time() if now is None else now
    _IDLE_SEEN[:] = [(t, i) for t, i in _IDLE_SEEN if now - t < 400][-20:] + [(now, idle)]


def viewer_idle(now=None):
    """Seconds since anybody last touched the page: the smallest of what the recent requests reported, each aged by the time since it was reported. 0 with no report (old page, curl)."""
    now = time.time() if now is None else now
    return min((i + (now - t) for t, i in _IDLE_SEEN), default=0.0)


def remote_cadence(now=None):
    """(refresh every, watched for) seconds for the current viewer idleness."""
    idle = viewer_idle(now)
    return next((ev, wa) for lo, ev, wa in IDLE_STEPS if idle >= lo)
