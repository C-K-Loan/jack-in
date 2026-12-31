"""Independent read-only union of central bus history and the local hot tail.

No cct import, pull, queue or local-file write. Source tuples identify events;
equal bodies at different offsets remain distinct. Cache invalidates on replica
replacement, primary WAL writes and local appends.
"""

import contextlib
import json
import os
import socket
import sqlite3
import urllib.parse

import reportdb

READ_STATE = {}
_cache = {}


def _stat(path):
    try:
        s = os.stat(path)
        return s.st_ino, s.st_size, s.st_mtime_ns
    except OSError:
        return None


def _tail(path, n):
    try:
        fh = open(path, "rb")
    except OSError:
        return []
    out = []
    with fh:
        pos, carry = fh.seek(0, 2), b""
        while pos:
            start = max(0, pos - 65536)
            fh.seek(start)
            parts = (fh.read(pos - start) + carry).split(b"\n")
            carry, offset = parts[0], start + len(parts[0]) + 1
            rows = []
            for part in parts[1:]:
                rows.append((offset, part))
                offset += len(part) + 1
            for at, raw in reversed(rows):
                if raw.strip():
                    out.append((at, raw.decode("utf-8", "replace")))
                    if len(out) >= n:
                        return out
            pos = start
        if carry.strip():
            out.append((0, carry.decode("utf-8", "replace")))
    return out


def rows(hot_path, n):
    cfg = reportdb.config("bus")
    if cfg is None:
        READ_STATE.clear()
        return None
    path, primary = cfg
    env = reportdb.environment()
    host = env.get("CCT_HOST", socket.gethostname())
    hot_path = os.path.expanduser(os.path.expandvars(env.get("CCT_BUS", hot_path)))
    source = os.path.abspath(hot_path)
    key = (cfg, source, host, n, _stat(path), _stat(path + "-wal"), _stat(hot_path))
    if _cache.get("key") == key:
        READ_STATE.clear()
        READ_STATE.update(_cache["state"])
        return _cache["rows"]
    local, found = {}, {}
    for offset, body in _tail(hot_path, n):
        try:
            rec = json.loads(body)
        except ValueError:
            continue
        if isinstance(rec, dict):
            local[(host, source, offset, body)] = dict(rec, bus_host=host)
    READ_STATE.clear()
    try:
        uri = "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro"
        if not primary:
            uri += "&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if not 7 <= version <= reportdb.SCHEMA_MAX:
                raise ValueError(f"bus supports schemas 7 through {reportdb.SCHEMA_MAX}; database is schema {version}; upgrade and pull")
            result = con.execute(
                "SELECT host, source, offset, body, seq FROM bus ORDER BY seq DESC LIMIT ?", (n,)
            ).fetchall()
            for h, src, off, body, seq in result:
                found[(h, src, off, body)] = (seq, dict(json.loads(body), bus_host=h, bus_seq=seq))
            if local:
                first = min(k[2] for k in local)
                for off, body, seq in con.execute(
                    "SELECT offset, body, seq FROM bus WHERE host=? AND source=? AND offset>=?",
                    (host, source, first),
                ):
                    k = (host, source, off, body)
                    if k in local:
                        found[k] = (seq, dict(local[k], bus_seq=seq))
        READ_STATE.update(role="primary" if primary else "replica", path=path)
    except (OSError, ValueError, sqlite3.Error) as e:
        READ_STATE.update(error=str(e), path=path)
    settled = [rec for seq, rec in sorted(found.values(), key=lambda x: x[0])]
    pending = [local[k] for k in reversed(local) if k not in found]
    result = (settled + pending)[-n:]
    _cache.update(key=key, rows=result, state=dict(READ_STATE))
    return result
