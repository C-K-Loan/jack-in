"""Independent status replica reader, including this host's durable queue overlay."""

import contextlib
import glob
import json
import os
import socket
import sqlite3
import urllib.parse

import reportdb

READ_STATE = {}


def local_hosts():
    label = reportdb.environment().get("CCT_HOST") or socket.gethostname()
    return {label, label.split(".")[0], socket.gethostname(), socket.gethostname().split(".")[0]}


def marker_dir():
    """The directory every status write renames its marker into (cct/dbstatus.py _publish), or None when the agent_status store is off."""
    cfg = reportdb.config("agent_status")
    return os.path.join(os.path.dirname(cfg[0]), "agent-status-local") if cfg else None


def _overlay(path, found, con=None):
    for p in glob.glob(os.path.join(os.path.dirname(path), "agent-status-local", "*.json")):
        try:
            with open(p) as fh:
                marker = json.load(fh)
            op = marker["op"]
            if con is not None and con.execute("SELECT 1 FROM ops WHERE op_id=?", (op.get("op_id", ""),)).fetchone():
                continue
            key = (op["host"], op["args"]["ident"])
            body = {} if op["op"] == "drop" else json.loads(op["args"]["body"])
            name = body.get("session_name") or op["args"].get("session_name")
            # The same agent is the same id, the same engine session, or a row keyed by its bare name; a shared name alone is not (cct/dbstatus.py _MINE).
            session = body.get("identifier") or marker.get("identifier")
            found = {k: r for k, r in found.items()
                     if k[0] != key[0] or not (k[1] in (key[1], name) or (session != name and r.get("identifier") == session))}
            if body:
                found[key] = body
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue

    return found


def rows():
    """Host -> records. OFF returns None; errors never fall back to stale status mirrors."""
    cfg = reportdb.config("agent_status")
    if cfg is None:
        READ_STATE.clear()
        return None
    path, primary = cfg
    found = {}
    try:
        uri = "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro" + ("" if primary else "&immutable=1")
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if not 5 <= version <= reportdb.SCHEMA_MAX:
                raise ValueError(f"agent status supports schemas 5 through {reportdb.SCHEMA_MAX}; database is schema {version}; upgrade cct/dash and pull")
            for ident, host, body, deleted in con.execute("SELECT ident, writer_host, body, deleted FROM agent_status ORDER BY seq"):
                if not deleted:
                    found[(host, ident)] = json.loads(body)
            found = _overlay(path, found, con)
        READ_STATE.clear()
    except (OSError, ValueError, sqlite3.Error) as e:
        READ_STATE.update(error=str(e), path=path)
        found.clear()
        found = _overlay(path, found)
    hosts = {}
    for (host, _ident), body in found.items():
        hosts.setdefault(host, []).append(body)
    return hosts


_HIST = {"key": None, "file": None, "val": None, "last": None}


def _ts(body, writer_t):
    t = body.get("updated_at") if isinstance(body, dict) else None
    if isinstance(t, str):
        try:
            import calendar
            import time as _t
            return calendar.timegm(_t.strptime(t[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            pass
    return writer_t if isinstance(writer_t, (int, float)) else None


def history():
    """{session_name: [(ts, state, text)] oldest first} of every status line kept in the DB op log (the 30-minute `cct agent-status` updates), consecutive repeats folded.
    None when the agent_status store is OFF (nothing to read); {} when the log cannot be read. Read-only, memoized on the newest op."""
    cfg = reportdb.config("agent_status")
    if cfg is None:
        return None
    path, primary = cfg
    try:
        uri = "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro" + ("" if primary else "&immutable=1")
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
            top = con.execute("SELECT MAX(seq) FROM ops WHERE store='agent_status'").fetchone()[0]
            if _HIST["key"] == (path, top):
                return _HIST["val"]
            # The op log only grows: read the ops after the newest one held. A replaced file (a replica pull, another inode) or a lower top is read in full.
            file = (path, os.stat(path).st_ino)
            since = _HIST["key"][1] if _HIST["file"] == file and _HIST["key"] else None
            if since is None or top is None or top < since:
                since, out, last = -1, {}, {}
            else:
                out, last = dict(_HIST["val"]), dict(_HIST["last"])
            grown = set()   # names whose list is already a copy: a list a caller holds is never changed under it
            for writer_t, args in con.execute("SELECT writer_t, args FROM ops WHERE seq > ? AND store='agent_status' AND op='set' AND outcome='applied' ORDER BY seq", (since,)):
                try:
                    body = json.loads(json.loads(args)["body"])
                except (ValueError, KeyError, TypeError):
                    continue
                name, t = body.get("session_name"), _ts(body, writer_t)
                if not isinstance(name, str) or t is None:
                    continue
                text = str(body.get("reason") or body.get("cooking") or "").strip()
                key = (body.get("state"), text)
                if last.get(name) == key:
                    continue
                last[name] = key
                if name not in grown:
                    out[name] = list(out.get(name, ()))
                    grown.add(name)
                out[name].append((t, body.get("state") or "", text))
        _HIST.update(key=(path, top), file=file, val=out, last=last)
        return out
    except (OSError, ValueError, sqlite3.Error):
        return {}
