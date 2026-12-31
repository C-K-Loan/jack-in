"""Independent read-only fleet report DB reader; the dashboard never imports cct.

The profile grammar matches cct's literal KEY=VALUE grammar (no shell execution). Environment
wins over profile. OFF returns None so the caller keeps its existing file/remote path.
"""

import contextlib
import json
import os
import re
import sqlite3
import time
import urllib.parse


_LINE = re.compile(r"""^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=("[^"]*"|'[^']*'|[^#\s]*)\s*(?:#.*)?$""")
READ_STATE = {}
SCHEMA_MAX = 11


_PROFILE = {}   # profile path -> ((mtime_ns, size, inode), parsed dict): the file is parsed again only when it changed (D1: it was read from disk on every call, several times per poll)


def _profile(path):
    try:
        st = os.stat(path)
    except OSError:
        _PROFILE.pop(path, None)
        return {}
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _PROFILE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    profile = {}
    try:
        with open(path) as fh:
            for line in fh:
                m = _LINE.fullmatch(line.rstrip("\n"))
                if m:
                    value = m[2]
                    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                        value = value[1:-1]
                    profile[m[1]] = value
    except OSError:
        return {}
    _PROFILE[path] = (key, profile)
    return profile


def environment():
    """Literal profile plus environment overrides, shared by independent DB readers. The environment is read fresh every call; the profile file is parsed only when it changed."""
    env = dict(os.environ)
    home = env.get("HOME") or os.path.expanduser("~")
    return {**_profile(env.get("CCT_PROFILE") or os.path.join(home, ".cct", "config")), **env}


def config(store="fleet_reports"):
    env = environment()
    home = env.get("HOME") or os.path.expanduser("~")
    stores = env.get("CCT_DB_STORES", "orgs").replace(",", " ").split()  # cct.config.words
    if env.get("CCT_DB", "").strip().lower() != "on" or store not in stores:
        return None
    root = os.path.expanduser(os.path.expandvars(env.get("CCT_DIR", os.path.join(home, ".cct"))))
    directory = os.path.expanduser(
        os.path.expandvars(env.get("CCT_DB_DIR", os.path.join(root, "db")))
    )
    primary = env.get("CCT_DB_PRIMARY", "").strip() == "local"
    return os.path.join(directory, "primary.sqlite" if primary else "replica.sqlite"), primary


def _stat(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def stamp(store="fleet_reports"):
    """What changes whenever the store's rows can have changed: the stat of the sqlite file, of its WAL (a primary writes there first) and of replica.meta.json (a pull). None under OFF.
    No query, three stats: the cheap question 'did anything change?' that rows() and its callers key their memos on."""
    cfg = config(store)
    if cfg is None:
        return None
    path, primary = cfg
    return (path, primary, _stat(path), _stat(path + "-wal"), _stat(os.path.join(os.path.dirname(path), "replica.meta.json")))


_ROWS = {}   # history fleet (None = the current reports) -> (stamp, rows, seqs, pulled_at | None | False). One entry per fleet, replaced when the stamp moves
_ROWS_MAX = 256


def _read(history_fleet):
    """-> (rows, seqs) memoised on stamp(), or raises. D1: one state build fetched every stored version of every fleet three times, only to compare seq numbers."""
    st = stamp()
    hit = _ROWS.get(history_fleet)
    if hit and hit[0] == st:
        return hit
    path, primary = st[0], st[1]
    uri = "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro" + ("" if primary else "&immutable=1")
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if not 3 <= version <= SCHEMA_MAX:
            raise ValueError(
                f"fleet reports support schemas 3 through {SCHEMA_MAX}; database is schema {version}; upgrade cct/dash and pull"
            )
        if history_fleet is None:
            result = con.execute("SELECT body, seq FROM fleet_reports ORDER BY fleet").fetchall()
        else:
            result = _history(con, history_fleet, hit, st)
    pulled = False   # primary: no replica age
    if not primary:
        try:
            with open(os.path.join(os.path.dirname(path), "replica.meta.json")) as fh:
                pulled = float(json.load(fh)["pulled_at"])
        except (OSError, ValueError, TypeError, KeyError):
            pulled = None
    if stamp() != st:   # written while we read: answer, but do not remember (the next call reads again)
        return (st, result, tuple(r[1] for r in result), pulled)
    if len(_ROWS) >= _ROWS_MAX:
        _ROWS.clear()
    _ROWS[history_fleet] = hit = (st, result, tuple(r[1] for r in result), pulled)
    return hit


def _history(con, fleet, hit, st):
    """Every stored version of the fleet's report, oldest first. History is append-only and can be many MB, while the stamp moves on every write to ANY store: so only the seq numbers are
    asked (the index answers), and only the bodies of versions not held yet are read. Nothing new = the SAME list object, which callers' memos compare. A replaced file (a replica pull) is read in full."""
    held = hit[1] if hit and hit[0][0] == st[0] and hit[0][2] and st[2] and hit[0][2][2] == st[2][2] else []
    seqs = tuple(r[0] for r in con.execute("SELECT seq FROM fleet_report_history WHERE fleet = ? ORDER BY seq", (fleet,)))
    known = hit[2] if held else ()
    if seqs[: len(known)] != known:
        held, known = [], ()
    if held and len(seqs) == len(known):
        return held
    after = known[-1] if known else -1
    return held + con.execute("SELECT body, seq FROM fleet_report_history WHERE fleet = ? AND seq > ? ORDER BY seq", (fleet, after)).fetchall()


def rows(history_fleet=None):
    """Return authoritative bodies in seq order, or None under OFF. No network, no fallback. The list is shared with later callers (memoised until the store changes): do not change it.
    READ_STATE describes the STORE (role, newest seq, replica age), so only the no-argument call sets it; a history read only reports an error."""
    if config() is None:
        READ_STATE.clear()
        _ROWS.clear()
        return None
    try:
        st, result, _seqs, pulled = _read(history_fleet)
    except (OSError, ValueError, sqlite3.Error) as e:
        READ_STATE.clear()
        READ_STATE.update(error=str(e), path=config()[0])
        return []
    if history_fleet is None:
        READ_STATE.clear()
        READ_STATE.update(
            role="primary" if st[1] else "replica",
            seq=max((r[1] for r in result), default=0),
            replica_age_s=0 if pulled is False else None if pulled is None else max(0, time.time() - pulled),
        )
    return result


def history_key(fleet):
    """The seq numbers of every stored version of the fleet's report, as one tuple: what the callers' own memos compare. Same cost rule as rows(): no query unless the store changed."""
    if config() is None:
        return None
    try:
        return ("db", _read(fleet)[2])
    except (OSError, ValueError, sqlite3.Error):
        return ("db", ())


def task_rows():
    """Every task of the central `tasks` store as dicts (read-only, no network), or None when the tasks store is OFF (caller falls back to the JSON files)."""
    cfg = config("tasks")
    if cfg is None:
        return None
    path, primary = cfg
    try:
        uri = "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro" + ("" if primary else "&immutable=1")
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as con:
            raw = con.execute("SELECT body FROM tasks ORDER BY project, num").fetchall()
        return [d for d in (_loads(r[0]) for r in raw) if isinstance(d, dict)]
    except (OSError, ValueError, sqlite3.Error):
        return []


def _loads(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None
