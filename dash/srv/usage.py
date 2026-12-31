"""srv.usage: the rolling disk walk and the per-org CPU/RAM sampler (local and remote), dash refactor slice S3.

Moved verbatim out of app.py, which re-exports every name. `_cct` and `CACHE` stay owned by app.py: app injects the very
objects here (see the `srv.usage` block in app.py), so an `app.X = ...` patch reaches this module through the facade.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

import errlog as dasherr

from srv.common import _json
from srv.config import HOME
from srv.orgs import AGENT_ROOT, ORGS_FILE
from srv.remote import _remote_hosts
from srv.transcripts import tmux_sessions

# __file__ of the moved code must keep resolving the dash/ folder (diskwalk.py, procusage.py sit next to app.py).
__file__ = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")

# Owned by app.py and injected by it (identity, so the facade forwards patches); None until app.py has run that far.
_cct = None
CACHE = None


# ---------------------------------------------------------------------------
# DISK USAGE per org / project / fleet: a slow ROLLING background walk of ~/Agent on every host, one host and one org at a time, forever.
# The walker is dash/diskwalk.py: metadata only (scandir + lstat), no symlink followed, no mount crossed, RATE-LIMITED (about DISK_RATE entries/s) and reniced:
# NOT `du`: the NVMe disks run KYBER, which ignores ionice, so the pace limit is the real brake there. The child ALSO runs under `ionice -c3` (idle class; the HDDs run bfq, which honours it), skips
# a base folder on a denied disk (CCT_DASH_DISK_DENY, default the media/backup/bulk mounts: 'skipped: denied disk') and backs off while /proc/pressure/io is high (CCT_DASH_DISK_PSI, default 20:
# 'skipped: io pressure' after 10 min). Every org row carries its own `at` (measured at). Read-only; nothing is deleted.
# ---------------------------------------------------------------------------
DISK_FILE = os.environ.get("CCT_DASH_DISK", f"{HOME}/.cct/dash-disk.json")
DISK_RATE = int(os.environ.get("CCT_DASH_DISK_RATE", "2000"))  # entries per second, on average
DISK_PAUSE_S = float(os.environ.get("CCT_DASH_DISK_PAUSE", "20"))  # between two orgs
DISK_NAP_S = float(os.environ.get("CCT_DASH_DISK_NAP", "60"))  # between two full passes
DISK_ORG_TIMEOUT_S = 6 * 3600
_DISK = {"hosts": {}}  # host -> {"orgs": {folder: {bytes, projects, files, entries, secs, eps, cpu_pct, at, rate}}, "pass": {at, secs}}
_DISK_LOCK = threading.Lock()
_DISK_STOP = threading.Event()
_DISKWALK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "diskwalk.py")
_DISK_FOLDER_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_DISK_CWD_RE = re.compile(r"/Agent/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)")


def disk_load():
    d = _json(DISK_FILE) if os.path.isfile(DISK_FILE) else None
    if isinstance(d, dict) and isinstance(d.get("hosts"), dict):
        with _DISK_LOCK:
            _DISK["hosts"] = d["hosts"]


def disk_save():
    with _DISK_LOCK:
        blob = json.dumps({"v": 1, "hosts": _DISK["hosts"]})
    tmp = f"{DISK_FILE}.tmp{os.getpid()}"
    try:
        with open(tmp, "w") as fh:
            fh.write(blob)
        os.replace(tmp, DISK_FILE)
    except OSError as e:
        dasherr.record_exception("dash", e, where="disk cache write failed", throttle_s=3600)


def _disk_host_label():
    import socket

    return os.environ.get("CCT_HOST") or socket.gethostname().split(".")[0]


def _disk_remote_cmd(tail):
    """The remote walker command: nice 19 plus `ionice -c3` where ionice exists (run through sh, whatever the login shell is); the script source arrives on stdin."""
    script = 'IO=; command -v ionice >/dev/null 2>&1 && IO="ionice -c3"; exec nice -n 19 $IO python3 - ' + " ".join(shlex.quote(a) for a in tail)
    return "sh -c " + shlex.quote(script)


def _disk_call(host, tail, local, timeout):
    """Run diskwalk.py on `host` (this machine: a niced child; another: ssh, the script source on stdin) -> parsed JSON or None."""
    try:
        if local:
            argv, inp = ["nice", "-n", "19", *(["ionice", "-c3"] if shutil.which("ionice") else []), sys.executable, _DISKWALK, *tail], None
        else:
            with open(_DISKWALK) as fh:
                inp = fh.read()
            argv = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "-oControlMaster=no", host, _disk_remote_cmd(tail)]
        r = subprocess.run(argv, input=inp, capture_output=True, text=True, timeout=timeout)  # noqa: PLW1510  (moved verbatim; tests' fake run() may not take check=)
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def disk_pass(hosts=None, pause=None):
    """ONE rolling pass: for each host in turn (never two at once), for each folder under its ~/Agent, oldest measurement first, walk it, store it, pause."""
    pause = DISK_PAUSE_S if pause is None else pause
    me = _disk_host_label()
    for host in hosts if hosts is not None else [me, *_remote_hosts()]:
        if _DISK_STOP.is_set():
            return
        local = host == me
        t0 = time.time()
        names = _disk_call(host, ["list"], local, 60)
        if not isinstance(names, list):
            continue
        names = [n for n in names if isinstance(n, str) and _DISK_FOLDER_RE.fullmatch(n)]
        with _DISK_LOCK:
            have = _DISK["hosts"].get(host, {}).get("orgs", {})
            names.sort(key=lambda n: (max(have.get(n, {}).get("at") or 0, have.get(n, {}).get("skipped_at") or 0), n))  # a skipped org goes to the back of the line too
        done = 0
        for n in names:
            if _DISK_STOP.is_set():
                return
            m = _disk_call(host, ["measure", n, "--rate", str(DISK_RATE)], local, DISK_ORG_TIMEOUT_S)
            if isinstance(m, dict) and isinstance(m.get("skipped"), str):
                with _DISK_LOCK:  # denied disk / io pressure: keep the last figure (if any) and say why it is not fresh
                    h = _DISK["hosts"].setdefault(host, {"orgs": {}, "pass": {}})
                    old = h["orgs"].get(n)
                    h["orgs"][n] = {**(old if isinstance(old, dict) else {}), "skipped": m["skipped"][:60], "skipped_at": int(time.time())}
                disk_save()
            elif isinstance(m, dict) and isinstance(m.get("bytes"), int):
                row = {k: m.get(k) for k in ("bytes", "projects", "files", "entries", "secs", "eps", "cpu_pct", "rate", "at", "errors", "mounts", "links", "dirs", "dirs_skipped", "entries_skipped", "junk")}
                with _DISK_LOCK:
                    h = _DISK["hosts"].setdefault(host, {"orgs": {}, "pass": {}})
                    h["orgs"][n] = row
                disk_save()
                done += 1
            if pause and _DISK_STOP.wait(pause):
                return
        with _DISK_LOCK:
            h = _DISK["hosts"].setdefault(host, {"orgs": {}, "pass": {}})
            h["orgs"] = {k: v for k, v in h["orgs"].items() if k in names}  # a folder that is gone drops out
            h["pass"] = {"at": int(time.time()), "secs": int(time.time() - t0), "orgs": done}
        disk_save()


def disk_loop():
    disk_load()
    while not _DISK_STOP.is_set():
        try:
            disk_pass()
        except Exception as e:  # the walker must never take the dashboard down
            print(f"disk walk: {type(e).__name__}: {e}", flush=True)
        _DISK_STOP.wait(DISK_NAP_S)


def _disk_folder_orgs():
    """folder -> org name from orgs.json (the folder key); a folder not listed keeps its own name."""
    d = _json(ORGS_FILE) if os.path.isfile(ORGS_FILE) else None
    out = {}
    for o in (d.get("orgs") if isinstance(d, dict) else None) or []:
        if isinstance(o, dict) and isinstance(o.get("folder"), str) and isinstance(o.get("org"), str):
            out[o["folder"]] = o["org"]
    return out


def disk_view(now, rows=None):
    """Orgs ranked by total size across hosts (projects inside), each host's pass numbers, and each fleet's size through its agents' cwd. Every figure carries its age."""
    with _DISK_LOCK:
        hosts = json.loads(json.dumps(_DISK["hosts"]))
    names = _disk_folder_orgs()
    orgs = {}
    for host, hd in hosts.items():
        for folder, r in (hd.get("orgs") or {}).items():
            sk = r.get("skipped") if isinstance(r, dict) else None
            if not isinstance(r, dict) or not (isinstance(r.get("bytes"), int) or isinstance(sk, str)):
                continue
            o = orgs.setdefault(folder, {"folder": folder, "org": names.get(folder, folder), "bytes": 0, "hosts": {}, "at": None, "projects": {}, "junk_bytes": 0, "junk_count": 0, "junk_top": [], "skipped": {}})
            if isinstance(sk, str):
                o["skipped"][host] = sk
            if not isinstance(r.get("bytes"), int):
                continue
            o["bytes"] += r["bytes"]
            o["hosts"][host] = r["bytes"]
            at = r.get("at")
            if isinstance(at, int) and (o["at"] is None or at < o["at"]):
                o["at"] = at  # the OLDEST host figure: the row is only as fresh as its stalest part
            jk = r.get("junk") if isinstance(r.get("junk"), dict) else {}
            o["junk_bytes"] += jk.get("bytes") if isinstance(jk.get("bytes"), int) else 0
            o["junk_count"] += jk.get("count") if isinstance(jk.get("count"), int) else 0
            o["junk_top"] += [{"host": host, "p": str(j.get("p"))[:200], "bytes": j["bytes"]} for j in (jk.get("top") or [])[:15] if isinstance(j, dict) and isinstance(j.get("bytes"), int)]
            for p, b in (r.get("projects") or {}).items():
                if isinstance(b, int):
                    pr = o["projects"].setdefault(p, {"name": p, "bytes": 0, "hosts": {}})
                    pr["bytes"] += b
                    pr["hosts"][host] = b
    out = []
    for o in sorted(orgs.values(), key=lambda x: -x["bytes"]):
        o["age_s"] = None if o["at"] is None else max(0, int(now - o["at"]))
        o["projects"] = sorted(o["projects"].values(), key=lambda x: -x["bytes"])[:40]
        o["junk_top"] = sorted(o["junk_top"], key=lambda x: -x["bytes"])[:8]
        out.append(o)
    fleets = {}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("fleet"):
            continue
        m = _DISK_CWD_RE.search(str(r.get("cwd") or ""))
        host = str(r["name"]).split(":", 1)[0] if r.get("remote") and ":" in str(r.get("name")) else _disk_host_label()
        f = fleets.setdefault(r["fleet"], {"fleet": r["fleet"], "bytes": 0, "projects": [], "unmeasured": 0, "_seen": set()})
        if not m:
            continue
        key = (host, m.group(1), m.group(2))
        if key in f["_seen"]:
            continue
        f["_seen"].add(key)
        b = ((hosts.get(host, {}).get("orgs") or {}).get(m.group(1)) or {}).get("projects", {}).get(m.group(2))
        if isinstance(b, int):
            f["bytes"] += b
            f["projects"].append({"name": f"{m.group(1)}/{m.group(2)}", "host": host, "bytes": b})
        else:
            f["unmeasured"] += 1
    fl = []
    for f in fleets.values():
        f.pop("_seen")
        f["projects"].sort(key=lambda x: -x["bytes"])
        fl.append(f)
    fl.sort(key=lambda x: (-x["bytes"], x["fleet"]))
    stats = {h: {"pass": hd.get("pass") or {}, "last": _disk_last(hd)} for h, hd in hosts.items()}
    return {"now": int(now), "orgs": out, "fleets": fl[:80], "hosts": stats, "total": sum(o["bytes"] for o in out)}


def _disk_last(hd):
    """The most recent walk's speed numbers on this host: entries/s, CPU %, the configured rate."""
    rs = [r for r in (hd.get("orgs") or {}).values() if isinstance(r, dict) and r.get("at")]
    if not rs:
        return {}
    r = max(rs, key=lambda x: x["at"])
    last = {k: r.get(k) for k in ("eps", "cpu_pct", "rate", "entries", "secs")}
    rows = [x for x in (hd.get("orgs") or {}).values() if isinstance(x, dict)]
    last["dirs"] = sum(x["dirs"] for x in rows if isinstance(x.get("dirs"), int))  # directories visited with the junk rollup
    last["dirs_skipped"] = sum(x["dirs_skipped"] for x in rows if isinstance(x.get("dirs_skipped"), int))  # ...and what the rollup saved (without it: dirs + dirs_skipped)
    return last


# ---------------------------------------------------------------------------
# CPU + RAM per org and per fleet (disk-panel step 2): dash/procusage.py reads /proc every PROC_EVERY_S on THIS host only (remote hosts: a follow-up). An org is found by
# the process's cwd under ~/Agent/<folder>, else by its tmux pane's agent (agents cd to /tmp), else its parent's; a fleet by the pane's agent. CCT_DASH_PROC_SAMPLE=0 disables.
# ---------------------------------------------------------------------------
PROC_EVERY_S = float(os.environ.get("CCT_DASH_PROC_EVERY", "60"))
PROC_KEEP = 60  # samples kept per org: one hour
PROC_FILE = os.environ.get("CCT_DASH_PROC", f"{HOME}/.cct/dash-proc.json")
_PROC = {"at": None, "ncpu": os.cpu_count() or 1, "orgs": {}, "fleets": {}, "hist": {}, "peak": {}, "secs": None, "cg": {}}
_PROC_LOCK = threading.Lock()


def proc_pass(sampler, rows, panes, now=None):
    """One sample -> stored in _PROC. rows: the agent rows (name, org, fleet); panes: tmux session -> {pid}. Pure apart from /proc and the store."""
    import procusage

    t0 = time.monotonic()
    snap, per = sampler.sample()
    by_name = {r.get("name"): r for r in rows or [] if isinstance(r, dict)}
    pane_org, pane_fleet = {}, {}
    for n, s in (panes or {}).items():
        r, pid = by_name.get(n), s.get("pid")
        if r and pid:
            if r.get("org"):
                pane_org[pid] = r["org"]
            if r.get("fleet"):
                pane_fleet[pid] = r["fleet"]
    orgs = procusage.rollup(per, procusage.attribute(snap, AGENT_ROOT, _disk_folder_orgs(), pane_org), snap)
    fleets = procusage.rollup(per, procusage.attribute(snap, "\x00nowhere", {}, pane_fleet))
    fleets.pop(procusage.OTHER, None); fleets.pop(procusage.SHARED, None)
    stamp = int(now if now is not None else time.time())
    try:
        cg_pass(set(_disk_folder_orgs().values()) | set(orgs), time.monotonic())
    except Exception as e:  # cgroup data is additive: never let it cost the /proc rollup
        print(f"cgroup usage: {type(e).__name__}: {e}", flush=True)
    with _PROC_LOCK:
        _PROC.update(at=stamp, orgs=orgs, fleets=fleets, secs=round(time.monotonic() - t0, 3))
        for o, v in orgs.items():
            if v["cpu"] is None:
                continue
            h = _PROC["hist"].setdefault(o, [])
            h.append([stamp, v["cpu"], v["rss"]])
            del h[:-PROC_KEEP]
            pk = _PROC["peak"].setdefault(o, {"cpu": 0.0, "rss": 0})
            pk["cpu"], pk["rss"] = max(pk["cpu"], v["cpu"]), max(pk["rss"], v["rss"])


# CGROUP USAGE (cct/runner.py puts every agent in cct-<org>.slice): the slice's own memory.current / pids.current / cpu.stat, exact where the /proc rollup above is an RSS sum. Additive:
# `proc.cg` = {host, orgs: {org: {mem, mem_high, mem_max, pids, pids_max, cpu, near, oom_kill, high, max}}}, empty when no slice exists (flag off). A memory.events oom_kill increase posts ONE inbox item.
_CG = {"prev": None, "t": None}


def _cg_post(text):
    """One typed FYI inbox item; never raises (a failed post is just not shown)."""
    try:
        _cct(["inbox", "post", "--fyi", text], 15)
    except (OSError, subprocess.SubprocessError) as e:
        dasherr.record_exception("dash", e, where="inbox fyi post failed", throttle_s=3600)


def cg_pass(org_names, now, snap=None, post=None):
    import cgroupusage

    snap = cgroupusage.snapshot(sorted(org_names)) if snap is None else snap
    prev, t0 = _CG["prev"], _CG["t"]
    dt = None if t0 is None else now - t0
    orgs = {}
    for o, cur in snap["orgs"].items():
        before = (prev or {}).get(o)
        orgs[o] = {**cur, "cpu": cgroupusage.cpu_pct(before, cur, dt), "near": cgroupusage.near_limit(cur)}
    for o, n in cgroupusage.new_oom_kills(prev, snap["orgs"]).items():
        (post or _cg_post)(f"{o}: the kernel OOM-killed {n} process group(s) in its cgroup (memory.max {orgs[o]['mem_max']} bytes, now {orgs[o]['mem']}). The agent scope was stopped, siblings untouched. See `cct org limits {o}`.")
    _CG["prev"], _CG["t"] = snap["orgs"], now
    with _PROC_LOCK:
        _PROC["cg"] = {"host": snap["host"], "orgs": orgs}


def proc_save():
    with _PROC_LOCK:
        blob = json.dumps({"v": 1, "peak": _PROC["peak"]})
    tmp = f"{PROC_FILE}.tmp{os.getpid()}"
    try:
        with open(tmp, "w") as fh:
            fh.write(blob)
        os.replace(tmp, PROC_FILE)
    except OSError as e:
        dasherr.record_exception("dash", e, where="proc cache write failed", throttle_s=3600)


def proc_loop():
    import procusage

    d = _json(PROC_FILE) if os.path.isfile(PROC_FILE) else None
    if isinstance(d, dict) and isinstance(d.get("peak"), dict):
        with _PROC_LOCK:
            _PROC["peak"] = {k: v for k, v in d["peak"].items() if isinstance(v, dict)}
    sampler = procusage.Sampler()
    while not _DISK_STOP.is_set():
        try:
            proc_pass(sampler, (CACHE.get("data") or {}).get("rows"), tmux_sessions())
            proc_save()
        except Exception as e:  # a sampler failure must never take the dashboard down
            print(f"proc sample: {type(e).__name__}: {e}", flush=True)
        _DISK_STOP.wait(PROC_EVERY_S)


def disk_orgs_slim(now):
    """/api/disk?part=orgs: per org only folder, name, bytes, per-host bytes and the oldest pass time `at` (the page works the age out from it). No age_s, no projects, no junk lists, no process view."""
    return {"orgs": [{k: o[k] for k in ("folder", "org", "bytes", "hosts", "at")} for o in disk_view(now)["orgs"]]}


def proc_view(now):
    with _PROC_LOCK:
        d = json.loads(json.dumps(_PROC))
        d["remotes"] = json.loads(json.dumps(_PROC_R))
    d["now"] = int(now)
    d["age_s"] = None if d["at"] is None else max(0, int(now - d["at"]))
    d["host"] = _disk_host_label()
    for v in d["remotes"].values():
        v["age_s"] = None if v.get("at") is None else max(0, int(now - v["at"]))
    return d


# REMOTE HOSTS (host-b...): ONE ssh per host per PROC_EVERY_S, only while a dashboard page asked for /api/disk in the last PROC_REMOTE_VIEW_S (nobody looking = no ssh at all). The ssh carries
# dash/procusage.py's source + the attribution inputs on stdin and prints one compact JSON line; CPU % is a delta between two such samples, computed here (per host Sampler, remote uptime as the clock).
PROC_REMOTE_VIEW_S = 300
_PROC_VIEWED = [0.0]  # when /api/disk was last requested
_PROC_R: dict = {}  # host -> {at, ncpu, orgs, fleets, hist, peak, secs, bytes, err}
_PROC_SAMPLERS: dict = {}
_PROC_DRIVER = r"""
import json, os, subprocess
P = json.loads(PAYLOAD)
snap = snapshot()
panes = {}
try:
    r = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}\t#{pane_pid}"], capture_output=True, text=True, timeout=5)
    for ln in r.stdout.splitlines():
        a = ln.split("\t")
        if len(a) == 2 and a[1].isdigit():
            panes[a[0]] = int(a[1])
except Exception:
    # silence is right: no tmux server: no pane pids, org lookup falls back to the rows
    pass
po = {pid: P["rows"][n]["org"] for n, pid in panes.items() if n in P["rows"] and P["rows"][n].get("org")}
pf = {pid: P["rows"][n]["fleet"] for n, pid in panes.items() if n in P["rows"] and P["rows"][n].get("fleet")}
wo = attribute(snap, os.path.expanduser("~/Agent"), P["folder_org"], po)
wf = attribute(snap, "\x00nowhere", {}, pf)
print(json.dumps({"up": float(open("/proc/uptime").read().split()[0]), "clk": CLK, "ncpu": os.cpu_count() or 1,
                  "p": [[pid, r["start"], r["ticks"], r["rss"], wo[pid], "" if wf[pid] in (OTHER, "shared") else wf[pid], r["comm"]] for pid, r in snap.items()]}, separators=(",", ":")))
"""


def proc_remote_cmd(rows, host):
    """-> (ssh remote command, stdin bytes). The python is `exec`ed from stdin: procusage.py's source, a marker line, then the JSON payload."""
    pre = host + ":"
    mine = {
        r["name"][len(pre):]: {"org": r.get("org") or "", "fleet": r.get("fleet") or ""}
        for r in rows or []
        if isinstance(r, dict) and (r.get("name") or "").startswith(pre)
    }
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "procusage.py")).read()
    payload = json.dumps({"rows": mine, "folder_org": _disk_folder_orgs()}, separators=(",", ":"))
    blob = (src + "\n" + _PROC_DRIVER + "\n#@@PAYLOAD\n" + payload).encode()
    boot = "import sys;c,j=sys.stdin.read().split('\\n#@@PAYLOAD\\n',1);exec(compile(c,'procusage','exec'),{'__name__':'procusage','PAYLOAD':j})"
    return f"python3 -c {shlex.quote(boot)}", blob


def proc_remote_pass(host, rows, run=None, now=None):
    """One remote sample for `host` -> stored in _PROC_R[host]; a failure keeps the last good sample and records `err`. Returns True when a sample was stored."""
    import procusage

    run = run or subprocess.run
    cmd, blob = proc_remote_cmd(rows, host)
    t0 = time.monotonic()
    try:
        r = run(["ssh", "-oBatchMode=yes", "-oConnectTimeout=3", "-oControlMaster=no", host, cmd], input=blob, capture_output=True, timeout=25)
        out = r.stdout if isinstance(r.stdout, bytes) else (r.stdout or "").encode()
        if r.returncode != 0:
            raise ValueError(f"ssh rc {r.returncode}: {(r.stderr or b'')[-120:]!r}")
        d = json.loads(out)
        snap = {int(x[0]): {"start": int(x[1]), "ticks": int(x[2]), "rss": int(x[3]), "comm": str(x[6])} for x in d["p"]}
        who_o = {int(x[0]): str(x[4]) for x in d["p"]}
        who_f = {int(x[0]): str(x[5]) for x in d["p"] if x[5]}
        clk = int(d.get("clk") or 100)
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.TimeoutExpired) as e:
        with _PROC_LOCK:
            _PROC_R.setdefault(host, {"at": None, "orgs": {}, "fleets": {}, "hist": {}, "peak": {}, "ncpu": 1})["err"] = f"{type(e).__name__}: {str(e)[:160]}"
        return False
    smp = _PROC_SAMPLERS.setdefault(host, procusage.Sampler())
    per = smp.feed(snap, float(d["up"]), clk)
    orgs = procusage.rollup(per, who_o, snap)
    fleets = procusage.rollup(per, {p: f for p, f in who_f.items()})
    fleets.pop(procusage.OTHER, None); fleets.pop(procusage.SHARED, None)
    stamp = int(now if now is not None else time.time())
    with _PROC_LOCK:
        h = _PROC_R.setdefault(host, {"at": None, "orgs": {}, "fleets": {}, "hist": {}, "peak": {}, "ncpu": 1})
        h.update(at=stamp, ncpu=int(d.get("ncpu") or 1), orgs=orgs, fleets=fleets, secs=round(time.monotonic() - t0, 3), bytes=len(out), err="")
        for o, v in orgs.items():
            if v["cpu"] is None:
                continue
            hh = h["hist"].setdefault(o, [])
            hh.append([stamp, v["cpu"], v["rss"]])
            del hh[:-PROC_KEEP]
            pk = h["peak"].setdefault(o, {"cpu": 0.0, "rss": 0})
            pk["cpu"], pk["rss"] = max(pk["cpu"], v["cpu"]), max(pk["rss"], v["rss"])
    return True


def proc_remote_step(now, rows, hosts=None, run=None):
    """One loop pass: nothing at all unless a page looked in the last PROC_REMOTE_VIEW_S; then one ssh per host. Returns the hosts sampled."""
    if now - _PROC_VIEWED[0] > PROC_REMOTE_VIEW_S:
        return []
    return [h for h in (hosts if hosts is not None else _remote_hosts()) if proc_remote_pass(h, rows, run=run, now=now)]


def proc_remote_loop():
    while not _DISK_STOP.is_set():
        try:
            proc_remote_step(time.time(), (CACHE.get("data") or {}).get("rows"))
        except Exception as e:
            print(f"proc remote: {type(e).__name__}: {e}", flush=True)
        _DISK_STOP.wait(PROC_EVERY_S)

