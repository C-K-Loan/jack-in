#!/usr/bin/env python3
"""Rate-limited, metadata-only disk-usage walker for ~/Agent (stdlib only: the dashboard also ships this file's source over ssh to run it on another host).

NOT `du`: the NVMe disks run the KYBER scheduler, which ignores ionice, so the only honest way to be gentle is to limit the walk itself.
  * metadata only: os.scandir + lstat; no file is ever opened or read;
  * never follows a symlink (a MOVED/ shortcut counts as the link itself) and never crosses a mount (st_dev must equal the root's);
  * RATE-LIMITED: at most RATE entries per second on average (a short sleep after every CHUNK entries), and the process renices itself to 19 (the dash also starts it under `ionice -c3`: idle class, honoured by the HDDs' bfq scheduler);
  * DENY LIST: a root/base folder that sits on the same device as a denied mount root (env CCT_DASH_DISK_DENY, colon-separated, default every disk mounted under /mnt; every disk mounted under /media is always on it) is NOT walked:
    the row says `skipped: denied disk`. Only a path that IS a mount point counts (a plain folder on the root disk would otherwise deny everything); the walk never crosses a st_dev, so no folder below the base can be on a denied disk;
  * IO PRESSURE BACK-OFF: before the walk and every PSI_EVERY entries it reads /proc/pressure/io `some avg10`; above CCT_DASH_DISK_PSI (default 20.0) it sleeps in PSI_STEP_S steps, at most PSI_MAX_WAIT_S in all per org, then gives the org up (`skipped: io pressure`). No PSI file = no back-off;
  * hard links are counted once; sizes are st_blocks*512 (what the disk really holds).

    diskwalk.py list [--root DIR]               -> JSON list of the real directories directly under DIR (default ~/Agent)
    diskwalk.py measure NAME [--root DIR] [--rate N] [--cache FILE]  -> one JSON object for DIR/NAME: bytes, per-project bytes, entries, secs, entries/s, cpu_pct

JUNK ROLLUP: node_modules, .venv/venv, .git/objects, __pycache__, .cache, .next, target, dist, build are each ONE row (their total). A junk directory is walked at most once per
JUNK_TTL_S (a day); in between its total comes from the cache file (~/.cct/dash-disk-junk.json on the host that walks) and the walk does not descend into it. `dirs_skipped` /
`entries_skipped` say what the cache saved, so "visited with the rollup" = `dirs`, "visited without" = `dirs + dirs_skipped`.
"""
import json
import os
import re
import stat
import sys
import time

DENY_DEFAULT = "/mnt"  # every disk mounted here is denied, unless CCT_DASH_DISK_DENY lists something else
DENY_ALWAYS = "/media"  # every disk mounted here is denied, whatever CCT_DASH_DISK_DENY lists
MOUNTS_FILE = "/proc/self/mounts"
PSI_FILE = "/proc/pressure/io"
PSI_DEFAULT = 20.0
PSI_STEP_S = 30.0  # one back-off sleep
PSI_MAX_WAIT_S = 600.0  # most time one org may spend backing off before it is given up
PSI_EVERY = 5000  # entries between two pressure checks
SKIP_DENIED = "skipped: denied disk"
SKIP_PRESSURE = "skipped: io pressure"

RATE = 2000  # entries per second, on average
CHUNK = 100  # entries between two rate checks
DEDUP_MAX = 2_000_000  # hard-link bookkeeping cap (memory bound)
FILES = "(files)"  # the bytes of plain files directly inside the org folder
JUNK_NAMES = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".cache", ".next", "target", "dist", "build"})
JUNK_TTL_S = 24 * 3600
JUNK_CACHE_MAX = 20000
JUNK_TOP = 15
DEFAULT_CACHE = "~/.cct/dash-disk-junk.json"


def is_junk(name, parent):
    return name in JUNK_NAMES or (name == "objects" and os.path.basename(parent) == ".git")


def load_cache(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path, cache):
    tmp = f"{path}.tmp{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w") as fh:
            json.dump(cache, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def list_dirs(root):
    out = []
    try:
        with os.scandir(root) as it:
            for e in it:
                try:
                    if not e.name.startswith(".") and e.is_dir(follow_symlinks=False):
                        out.append(e.name)
                except OSError:
                    pass
    except OSError:
        pass
    return sorted(out)


class Pressure(Exception):
    """The io pressure stayed above the limit for the whole back-off budget: this org is given up."""


def mounts_below(roots, path=MOUNTS_FILE):
    """The mount points at or below `roots`. An autofs trigger is left out (a stat would mount it); so is everything when the file cannot be read (no /proc)."""
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            rows = [line.split() for line in fh]
    except OSError:
        return []
    found = [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), r[1]) for r in rows if len(r) > 2 and r[2] != "autofs"]
    return [p for p in found if any(p == r or p.startswith(r + "/") for r in roots)]


def deny_devs(spec=None, stat_fn=os.stat, ismount=os.path.ismount, below=mounts_below):
    """The st_dev of every denied mount root, resolved ONCE per run; a missing path, or one that is not a mount point, is ignored.
    A disk FOUND under /media or /mnt that is the root disk itself (a bind mount) does not count: it would deny every folder there is."""
    def dev(p):
        try:
            return stat_fn(p).st_dev
        except OSError:
            return None
    auto = {dev(p) for p in below([DENY_ALWAYS] if spec is not None else [DENY_ALWAYS, DENY_DEFAULT])} - {dev("/")}
    named = {dev(p) for p in (spec or "").split(":") if p and ismount(p)}
    return frozenset((auto | named) - {None})


def psi_avg10(path=PSI_FILE):
    """`some avg10` of the io pressure file as a float, or None when the file is missing or unreadable (no PSI = no back-off)."""
    try:
        with open(path) as fh:
            for line in fh:
                if line.startswith("some "):
                    return float(dict(f.split("=", 1) for f in line.split()[1:])["avg10"])
    except (OSError, ValueError, KeyError):
        pass
    return None


def psi_gate(limit=PSI_DEFAULT, read=psi_avg10, sleep=time.sleep, step=PSI_STEP_S, max_wait=PSI_MAX_WAIT_S):
    """Returns wait() -> (ok, slept_seconds): sleeps in `step`s while the pressure is above `limit`; ok=False once `max_wait` seconds were slept in all (the org is given up)."""
    waited = [0.0]

    def wait():
        slept = 0.0
        while True:
            v = read()
            if v is None or v <= limit:
                return True, slept
            if waited[0] >= max_wait:
                return False, slept
            sleep(step)
            waited[0] += step
            slept += step

    return wait


def measure(root, name, rate=RATE, sleep=time.sleep, clock=time.monotonic, cache_path=None, now=time.time, deny=frozenset(), gate=None):
    """Walk root/name; returns the result dict. `sleep`/`clock`/`now` are injectable for tests; cache_path=None = no junk cache (every junk folder is walked).
    `deny` = st_devs not to walk (a base on one returns {"name", "skipped"}); `gate` = psi_gate()'s wait(): None = no back-off."""
    base = os.path.join(root, name)
    t0, c0 = clock(), time.process_time()
    st0 = os.lstat(base)
    dev = st0.st_dev
    if dev in deny:
        return {"name": name, "skipped": SKIP_DENIED}
    shift = [0.0]  # back-off time: taken out of the pace, or the walk would race to "catch up" after it

    def pressure():
        ok, slept = gate() if gate else (True, 0.0)
        shift[0] += slept
        return ok

    if not pressure():
        return {"name": name, "skipped": SKIP_PRESSURE}
    cache = load_cache(cache_path) if cache_path else {}
    fresh_at = now()
    c = {"total": st0.st_blocks * 512, "entries": 0, "files": 0, "dirs": 0, "links": 0, "errors": 0, "mounts": 0, "dirs_skipped": 0, "entries_skipped": 0}
    projects, junk, touched, seen = {}, [], set(), set()

    def walk(start, proj0, acc):
        """Iterative walk of one subtree. acc (a dict) collects the subtree's own bytes/entries/dirs when it is a junk folder being measured; None = the main walk."""
        stack = [(start, proj0, acc is not None)]
        while stack:
            path, proj, in_junk = stack.pop()
            try:
                it = os.scandir(path)
            except OSError:
                c["errors"] += 1
                continue
            with it:
                while True:
                    try:
                        e = next(it)
                    except StopIteration:
                        break
                    except OSError:
                        c["errors"] += 1
                        break
                    c["entries"] += 1
                    if acc is not None:
                        acc["entries"] += 1
                    if c["entries"] % PSI_EVERY == 0 and not pressure():
                        raise Pressure
                    if c["entries"] % CHUNK == 0 and rate:
                        ahead = c["entries"] / rate - (clock() - t0 - shift[0])
                        if ahead > 0:
                            sleep(ahead)
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        c["errors"] += 1
                        continue
                    size = st.st_blocks * 512
                    p = proj if proj is not None else (e.name if stat.S_ISDIR(st.st_mode) else FILES)
                    if stat.S_ISLNK(st.st_mode):
                        c["links"] += 1
                    elif stat.S_ISDIR(st.st_mode):
                        if st.st_dev != dev:
                            c["mounts"] += 1  # another filesystem: neither descended into nor counted
                            continue
                        if not in_junk and is_junk(e.name, path):
                            junk_row(e.path, p, size)
                            continue
                        c["dirs"] += 1
                        if acc is not None:
                            acc["dirs"] += 1
                        stack.append((e.path, p, in_junk))
                    else:
                        c["files"] += 1
                        if st.st_nlink > 1 and len(seen) < DEDUP_MAX:
                            key = (st.st_dev, st.st_ino)
                            if key in seen:
                                continue
                            seen.add(key)
                    c["total"] += size
                    projects[p] = projects.get(p, 0) + size
                    if acc is not None:
                        acc["bytes"] += size

    def junk_row(path, proj, own):
        """One junk folder = ONE row: its cached total when younger than JUNK_TTL_S (no descent), else walk it once and remember the total."""
        touched.add(path)
        hit = cache.get(path)
        if isinstance(hit, dict) and isinstance(hit.get("bytes"), int) and 0 <= fresh_at - hit.get("at", 0) < JUNK_TTL_S:
            total, cached = hit["bytes"], True
            c["dirs_skipped"] += int(hit.get("dirs", 0)) + 1
            c["entries_skipped"] += int(hit.get("entries", 0))
        else:
            acc = {"bytes": own, "entries": 0, "dirs": 0}
            c["dirs"] += 1
            walk(path, proj, acc)
            total, cached = acc["bytes"], False
            cache[path] = {"bytes": total, "entries": acc["entries"], "dirs": acc["dirs"], "at": int(fresh_at)}
        c["total"] += total if cached else own  # a walked folder's children were added as they were met
        projects[proj] = projects.get(proj, 0) + (total if cached else own)
        junk.append({"p": os.path.relpath(path, base), "bytes": total, "cached": cached})

    try:
        walk(base, None, None)
    except Pressure:
        return {"name": name, "skipped": SKIP_PRESSURE}
    if cache_path:
        pre = base + os.sep
        for k in [k for k in cache if k.startswith(pre) and k not in touched]:
            del cache[k]  # a junk folder that is gone (or no longer junk) drops out
        if len(cache) > JUNK_CACHE_MAX:
            for k in sorted(cache, key=lambda k: cache[k].get("at", 0))[: len(cache) - JUNK_CACHE_MAX]:
                del cache[k]
        save_cache(cache_path, cache)
    secs = max(clock() - t0 - shift[0], 1e-9)
    cpu = time.process_time() - c0
    junk.sort(key=lambda j: -j["bytes"])
    return {
        "name": name, "bytes": c["total"], "projects": projects, "entries": c["entries"], "files": c["files"], "dirs": c["dirs"], "links": c["links"],
        "errors": c["errors"], "mounts": c["mounts"], "secs": round(secs, 3), "eps": round(c["entries"] / secs, 1), "cpu_pct": round(100 * cpu / secs, 2),
        "rate": rate, "at": int(time.time()), "dirs_skipped": c["dirs_skipped"], "entries_skipped": c["entries_skipped"],
        "junk": {"bytes": sum(j["bytes"] for j in junk), "count": len(junk), "top": junk[:JUNK_TOP]},
    }


def main(argv):
    args = list(argv)
    root = os.path.expanduser("~/Agent")
    rate = RATE
    cache = os.path.expanduser(DEFAULT_CACHE)
    for flag in ("--root", "--rate", "--cache"):
        if flag in args:
            i = args.index(flag)
            val = args[i + 1]
            del args[i : i + 2]
            if flag == "--root":
                root = os.path.expanduser(val)
            elif flag == "--cache":
                cache = os.path.expanduser(val)
            else:
                rate = int(val)
    try:
        os.nice(19)
    except OSError:
        pass
    if args[:1] == ["list"]:
        print(json.dumps(list_dirs(root)))
        return 0
    if len(args) == 2 and args[0] == "measure" and "/" not in args[1] and args[1] not in ("", ".", ".."):
        try:
            try:
                limit = float(os.environ.get("CCT_DASH_DISK_PSI", PSI_DEFAULT))
            except ValueError:
                limit = PSI_DEFAULT
            deny = deny_devs(os.environ.get("CCT_DASH_DISK_DENY"))
            print(json.dumps(measure(root, args[1], rate, cache_path=cache, deny=deny, gate=psi_gate(limit))))
        except OSError as e:
            print(json.dumps({"name": args[1], "error": type(e).__name__}))
            return 1
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
