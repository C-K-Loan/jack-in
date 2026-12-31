"""Transcript stores of the engines that are neither claude nor codex. Read-only; imports nothing from cct.

One row per engine: where a session's file lives (a glob under $HOME) and how to tell its conversation rows.
The dashboard uses it for three things: the chat view, the "last message" age, and the transcript size cell.

gemini (Gemini CLI >= 0.6x, measured on 0.70.0): ~/.gemini/tmp/<project slug>/chats/session-<time>-<id8>.jsonl
  row 1  {"sessionId": <uuid>, "projectHash", "startTime", "lastUpdated", "kind"}
  rows   {"id", "timestamp", "type": user|gemini|info|error|warning, "content": str | [{"text"}], ...}
  control rows {"$set": {...}} and {"$rewindTo": <row id>}: not messages (chat.parse_gemini applies the rewind).

pi (pi coding agent, measured on 1.6.0): ~/.pi/agent/sessions/--<cwd with dashes>--/<time>_<session id>.jsonl
  row 1  {"type": "session", "version": 3, "id": <session id>, "timestamp", "cwd"}
  rows   {"type": "message", "id", "parentId", "timestamp", "message": {"role": user|assistant|toolResult|system, "content": [...]}}
         plus model_change / thinking_level_change / compaction entries. Entries form a TREE (id/parentId); chat.parse_pi follows the
         branch that ends at the newest entry. Assistant rows carry provider, model, usage and cost.

qwen (Qwen Code, measured on 0.28.4): ~/.qwen/projects/<cwd with / as ->/chats/<session id>.jsonl
  rows   {"uuid", "parentUuid", "sessionId", "timestamp", "type": user|assistant|system, "message": {"role": user|model, "parts": [{"text"}]}}
         assistant rows add "model" and "usageMetadata". `system` rows (ui_telemetry, attribution_snapshot, file_history_snapshot,
         memory_catalog_snapshot) are most of a file and are not messages.

opencode (measured on 1.19.6): <XDG_DATA_HOME>/opencode/opencode.db, a sqlite store holding EVERY session (message/part tables);
  cct may point XDG_DATA_HOME at <cct_dir>/opencode-xdg/<name> for a fleet-key agent, so that db is read when the dir exists, else the default one. The session
  id (ses_...) names the session inside the db; engview renders it to a JSONL view (opencode_rows) and `find` returns THAT file.
  The db is SHARED: the default one under $HOME holds every fleet's sessions, so the lookup is ROW_GUARDED - `find`/`path_for`
  require a real, non-empty, non-private dash `row` and fail CLOSED without one or for a private fleet (#1316).
"""

import glob
import os
import time

STORES = {
    "gemini": {
        "glob": ".gemini/tmp/*/chats/session-*-{id8}.jsonl",
        # row types that are a person or the agent speaking (the "last message" clock)
        "speaks": (b'"type":"user"', b'"type":"gemini"'),
    },
    "pi": {
        "glob": ".pi/agent/sessions/*/*_{id}.jsonl",
        "speaks": (b'"role":"user"', b'"role":"assistant"'),
    },
    "qwen": {
        "glob": ".qwen/projects/*/chats/{id}.jsonl",
        "speaks": (b'"type":"user"', b'"type":"assistant"'),
    },
}
# goose, crush, aider and vibe keep sessions in sqlite, markdown or checkpoint dirs: engview renders them to a JSONL view and `find` returns THAT file.
for _eng, _glob in (("goose", ".local/share/goose/sessions/sessions.db"), ("crush", "{cwd}/.crush/crush.db"), ("aider", ".cct/aider/{id}.md"), ("vibe", ".vibe/logs/session/unified/{id}/CURRENT")):
    STORES[_eng] = {"glob": _glob, "speaks": (b'"type":"user"', b'"type":"assistant"'), "view": True}
# opencode (S2b: wired into the dash like the other view stores): one sqlite db per XDG data dir holds EVERY session; cct may
# point XDG_DATA_HOME at <cct_dir>/opencode-xdg/<name> for a fleet-key agent, so the glob is a LIST of candidates: an
# agent that HAS such a dir is read from it only (cct/opencodeid.py `_stores`), the user's own db is for one that has none.
STORES["opencode"] = {
    "glob": (".cct/opencode-xdg/{name}/opencode/opencode.db", ".local/share/opencode/opencode.db"),
    "speaks": (b'"type":"user"', b'"type":"assistant"'),
    "view": True,
}
# engines whose store is SHARED (the default db holds every fleet's sessions, not just this agent's): the dash `row` is not an
# optional argument there - `find`/`path_for` fail CLOSED without a real, non-empty, non-private one (#1316).
ROW_GUARDED = frozenset({"opencode"})


def _store(engine):
    """The store config of `engine`."""
    return STORES.get(engine)


_PATHS: dict = {}  # (engine, uuid, cwd, name) -> (checked_at, path or None)
PATH_TTL = 30.0
MISS_TTL = 5.0  # a fresh spawn writes its file on the first message: look again soon


def _home():
    return os.environ.get("HOME") or os.path.expanduser("~")


def _private_row(row):
    """True when a dash agent row belongs to a private fleet (#1316: its store is never even opened)."""
    import private as dashprivate  # lazy: dash-side module, imports nothing from cct either

    return dashprivate.is_private_row(row)


def _find_view(engine, st, uuid, cwd, name=""):
    """The engview file of a store that is not JSONL: goose by session NAME, aider by history file, crush by the project's newest session (no id is known).
    A store with several candidate files (opencode's dbs) is tried in order: the first one whose view builds wins, but the agent's OWN {name} dir, when it exists, is the only one read."""
    import engview  # lazy: only the view engines need it

    if engine == "crush":
        source = os.path.join(cwd, ".crush", "crush.db") if cwd and os.path.isabs(cwd) else ""
        return engview.ensure(engine, source, uuid or "") if source else None
    if not uuid:
        return None
    globs = st["glob"] if isinstance(st["glob"], (list, tuple)) else (st["glob"],)
    for g in globs:
        if "{name}" in g and (not name or name in (".", "..") or name != os.path.basename(name or "") or "\\" in name):
            continue  # an empty name, '.', '..' or anything carrying a path separator must not escape the glob
        source = os.path.join(_home(), g.format(id=glob.escape(uuid), cwd=cwd, name=name))
        got = engview.ensure(engine, source, uuid or "") if os.path.isfile(source) else None
        if got or ("{name}" in g and os.path.isdir(os.path.dirname(os.path.dirname(source)))):
            return got
    return None


def find(engine, uuid, cwd="", name="", row=None):
    """The session file of `uuid` in `engine`'s store, newest match first, None when there is none (uncached).
    `name` only fills a {name} glob slot. Private fleets (#1316): a private `row` never resolves; a ROW_GUARDED store
    (opencode: one shared db holds every fleet's sessions) fails closed - a real, NON-EMPTY `row` is required, so None
    and {} resolve nothing."""
    if row is not None and _private_row(row):
        return None
    if engine in ROW_GUARDED and not row:
        return None
    st = _store(engine)
    if st and st.get("view"):
        return _find_view(engine, st, uuid, cwd, name)
    if not st or not uuid:
        return None
    pat = os.path.join(_home(), st["glob"].format(id=glob.escape(uuid), id8=uuid[:8]))
    hits = sorted(glob.glob(pat), key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    if "{id}" in st["glob"]:
        return hits[0] if hits else None
    for path in hits:  # the name carries 8 chars of the id: the first row names the whole one
        try:
            with open(path, "rb") as fh:
                if uuid.encode() in fh.readline():
                    return path
        except OSError:
            continue
    return None


def path_for(engine, uuid, now=None, cwd="", name="", row=None):
    """find(), cached: a hit for PATH_TTL, a miss for MISS_TTL (one glob per live row per tick is too many).
    An engview file is re-derived on EVERY call (a stat per source file): its content moves with the source, not with the clock.
    `row` guards private fleets (#1316) and is REQUIRED, non-empty, for ROW_GUARDED stores (fail closed): None or {} without touching the store."""
    if row is not None and _private_row(row):
        return None
    if engine in ROW_GUARDED and not row:
        return None
    now = time.time() if now is None else now
    key = (engine, uuid, cwd, name)
    hit = _PATHS.get(key)
    if not (_store(engine) or {}).get("view") and hit and now - hit[0] < (PATH_TTL if hit[1] else MISS_TTL) and (not hit[1] or os.path.exists(hit[1])):
        return hit[1]
    path = find(engine, uuid, cwd, name, row)
    if len(_PATHS) > 2000:
        _PATHS.clear()
    _PATHS[key] = (now, path)
    return path


def last_ts_line(engine, path, span=262144):
    """The newest raw row in the tail of `path` in which a person or the agent speaks, or None. The caller parses its timestamp."""
    st = _store(engine)
    if not st:
        return None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - span))
            data = fh.read()
    except OSError:
        return None
    lines = data.split(b"\n")[1 if size > span else 0 :]  # the first line of a tail read may be cut
    for line in reversed(lines):
        compact = line.replace(b'": "', b'":"')
        if b'"timestamp"' in line and any(m in compact for m in st["speaks"]):
            return line
    return None
