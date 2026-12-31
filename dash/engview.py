"""Chat views of the engines whose store is not a JSONL file: goose, crush and opencode (sqlite), aider (markdown), vibe (chunks).

The dashboard's chat pipeline reads one JSONL file per session (stat token, tail read, parser).
These engines keep sessions in a database or a markdown log, so each is rendered, READ-ONLY, to a small
dash-owned JSONL VIEW under ~/.cct/dash-engview/ and that file is what the pipeline reads. The source is never
written (sqlite opens with mode=ro). The view is rebuilt when the source's (size, mtime) token changes; the
token covers sqlite's -wal file, because a WAL-mode database changes there first.

goose  ~/.local/share/goose/sessions/sessions.db   sessions(id, name) + messages(session_id, role, content_json [{"type":"text","text"}],
       metadata_json {"userVisible", "inference": {"requestedModel"}}, created_timestamp epoch s). The session is found by NAME
       (cct pins `--name <uuid>`); rows with userVisible false (the injected <turn-context>) are skipped.
crush  <cwd>/.crush/crush.db   sessions(id, updated_at) + messages(session_id, role, parts [{"type":"text","data":{"text"}}], model,
       created_at epoch s). Crush mints its own session id and cct cannot learn it, so the project's NEWEST session is shown: two crush
       agents in one cwd see the same chat.
aider  ~/.cct/aider/<id>.md   '# aider chat started at <time>' blocks; '#### <text>' lines are the user, '> ' lines are aider's own notices
       (skipped), the rest is the reply. Only the block's start time is known, so every message of a block carries it.
opencode  <XDG_DATA_HOME>/opencode/opencode.db   tables message(id, session_id, time_created ms, time_updated, data) and
       part(id, message_id, session_id, time_created ms, time_updated, data), both with a JSON `data` column (schema measured on
       opencode 1.19.6, synthetic fake-model session: dash/tests/fixtures/opencode-store-synthetic.json). message.data is
       {role: user|assistant, time:{created}, modelID, providerID, finish?, error?}; an error object is {name, data: {message}}.
       part.data is {type: text|tool|step-start|step-finish|retry|..., ...}. A tool part lives on an ASSISTANT message and
       carries call AND result in state {status: completed|error|pending, input, output, error, title}; its output is clipped
       to RESULT_CAP when written. step-start/step-finish and the other part types are not rendered. The session is found by
       its id (ses_..., the `key`).

View rows (compact JSON, one per item): {"uuid", "type": "user"|"assistant"|"tool"|"result"|"note", "timestamp" (ISO, UTC),
"model", "text"} plus, on "tool" rows, "input" (the tool arguments). "tool" is a call, "result" its output, "note" an error.
chat.parse_view reads them.
"""

import contextlib
import datetime
import glob
import hashlib
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

VIEW_DIR = "~/.cct/dash-engview"
_SEP = (",", ":")


def _iso(epoch):
    return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _clip(s, n=300):
    s = str(s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


RESULT_CAP = 2000  # tool output kept in a view row (parse_view shows its first line; the full text would bloat the view)


def _err_text(err):
    """The human text of an opencode error object - {name, data: {message}} (message-level `error`, `retry` parts)."""
    if isinstance(err, dict):
        data = err.get("data")
        return (data.get("message") if isinstance(data, dict) else None) or err.get("message") or err.get("name") or str(err)
    return str(err)


READ_LIMIT_S = 10.0  # a reader child that has not answered by then is killed: no view
MAX_BYTES = 32 << 20  # a reader child refuses to answer more than this, as JSON: no view
CHILD_MEMORY = 1 << 30  # a reader child's address space: one value in a store may be 1 GB
CHILD_ENV = ("PATH", "LANG")  # all a reader child gets of the environment: no CCT_*, no secrets
MAX_DEPTH = 50  # nesting of a store's JSON; deeper raises RecursionError here or in whoever reads the view


def _plain(path):
    """True when the db and whatever side files it has are plain files. A boxed agent may have put a fifo (the open
    hangs) or a link (the host reads another file) at any of them, so this looks BEFORE sqlite does."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            mode = os.lstat(path + suffix).st_mode
        except OSError:
            if suffix:
                continue
            return False
        if not stat.S_ISREG(mode):
            return False
    return True


def _bounded(engine, source, key):
    """READERS[engine](source, key) in a child that is killed at READ_LIMIT_S: sqlite never opens the store in this
    process. [] when the child hangs, overruns, refuses (over MAX_BYTES) or fails."""
    argv = [sys.executable, "-I", os.path.abspath(__file__), engine, source, key]
    env = {k: os.environ[k] for k in CHILD_ENV if k in os.environ}
    try:
        got = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=READ_LIMIT_S, check=True, env=env)
        return json.loads(got.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _child(argv, sink):
    """The child of `_bounded`: the rows of one reader, as JSON. Exits with an error, having written nothing, when they
    are over MAX_BYTES (measured on the answer: one long model name is repeated in every row of its message)."""
    engine, source, key = argv
    out, left = [], MAX_BYTES
    for row in READERS[engine](source, key):
        out.append(json.dumps(row))
        left -= len(out[-1])
        if left < 0:
            raise SystemExit(f"refused: over {MAX_BYTES} bytes to show: {source!r}")
    sink.write("[" + ",".join(out) + "]")


def _limits(seconds):
    """For the child: end by SIGALRM after `seconds` (a caller that died cannot kill it; an inherited "ignore" is reset),
    and at most CHILD_MEMORY, or the inherited hard limit when that is lower."""
    import resource  # the child only

    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(seconds)
    hard = resource.getrlimit(resource.RLIMIT_AS)[1]
    memory = CHILD_MEMORY if hard == resource.RLIM_INFINITY else min(CHILD_MEMORY, hard)
    with contextlib.suppress(ValueError, OSError):  # macOS refuses it: the time and answer limits still hold
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def _shallow(value, left=MAX_DEPTH):
    """True when `value` is nested at most `left` deep."""
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else None
    return inner is None or (left > 0 and all(_shallow(x, left - 1) for x in inner))


def _loads(raw):
    """The JSON value of a store's text, None when it is not JSON or nested too deep: that one row is skipped."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if _shallow(value) else None


def _plain_tables(con):
    """Raise for a virtual table anywhere, and for a view or generated column in place of a table a reader selects
    from: reading one runs the store's own SQL. Virtual tables first, from the schema's text: pragma table_list connects
    every one of them. The rest asks sqlite's PARSED schema: that text is the store's writer's to rewrite."""
    if con.execute("select 1 from sqlite_master where lower(cast(sql as text)) like '%virtual%'").fetchall():
        raise sqlite3.OperationalError("not a plain table: the store has a virtual table")
    known = con.execute("pragma table_list").fetchall()  # (schema, name, type, ...)
    if not known:  # sqlite < 3.37 has no such pragma, and then nothing here can be trusted
        raise sqlite3.OperationalError("not a plain table: this sqlite cannot tell")
    for name in ("session", "message", "part", "sessions", "messages"):
        kinds = [row[2] for row in known if row[1].lower() == name]
        if any(k != "table" for k in kinds) or (kinds and any(c[6] for c in con.execute(f"pragma table_xinfo({name})"))):  # c[6]: hidden or generated
            raise sqlite3.OperationalError(f"not a plain table: {name}")


def _ro(path):
    if not _plain(path):
        raise sqlite3.OperationalError(f"not a plain file: {path!r}")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    # a plain db can hold a query that never ends (a recursive view): sqlite stops it, or it runs on after the caller left
    end = time.monotonic() + READ_LIMIT_S
    con.set_progress_handler(lambda: time.monotonic() > end, 10000)
    try:
        con.execute("begin")  # the tables checked are the tables read
        _plain_tables(con)
    except sqlite3.Error:
        con.close()
        raise
    return contextlib.closing(con)


def _text_parts(raw, inner=False):
    """The text of a parts list ('[{"type":"text","text":..}]'; crush nests it under data): '' when there is none."""
    parts = _loads(raw)
    out = []
    for p in parts if isinstance(parts, list) else []:
        if not isinstance(p, dict) or p.get("type") != "text":
            continue
        d = p.get("data") if inner else p
        if isinstance(d, dict) and isinstance(d.get("text"), str):
            out.append(d["text"])
    return "\n".join(out).strip()


def goose_rows(db_path, name):
    """Rows of the goose session NAMED `name` ([] when the store or the session is unreadable)."""
    try:
        with _ro(db_path) as db:
            sid = db.execute("select id from sessions where name = ?", (name,)).fetchone()
            if not sid:
                return []
            rows = []
            for mid, role, content, meta, ts in db.execute(
                "select id, role, content_json, metadata_json, created_timestamp from messages where session_id = ? order by id", (sid[0],)
            ):
                m = _loads(meta or "{}")
                m = m if isinstance(m, dict) else {}
                text = _text_parts(content)
                if role not in ("user", "assistant") or not text or m.get("userVisible") is False:
                    continue
                model = ((m.get("inference") or {}).get("requestedModel") or "") if role == "assistant" else ""
                rows.append({"uuid": f"g{mid}", "type": role, "timestamp": _iso(ts), "model": model, "text": text})
            return rows
    except sqlite3.Error:
        return []


def crush_rows(db_path, _unused=""):
    """Rows of the project's newest crush session ([] when the store is unreadable or empty)."""
    try:
        with _ro(db_path) as db:
            sid = db.execute("select id from sessions order by updated_at desc limit 1").fetchone()
            if not sid:
                return []
            rows = []
            for mid, role, parts, model, ts in db.execute(
                "select id, role, parts, model, created_at from messages where session_id = ? order by created_at, rowid", (sid[0],)
            ):
                text = _text_parts(parts, inner=True)
                if role in ("user", "assistant") and text:
                    rows.append({"uuid": mid, "type": role, "timestamp": _iso(ts), "model": model or "", "text": text})
            return rows
    except sqlite3.Error:
        return []


def aider_rows(md_path, _unused=""):
    """Rows of an aider chat-history file ([] when it cannot be read)."""
    try:
        with open(md_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    rows, ts, kind, buf, model = [], "", "", [], ""

    def flush():
        text = "\n".join(buf).strip()
        if kind and text:
            rows.append({"uuid": f"a{len(rows)}", "type": kind, "timestamp": ts, "model": model if kind == "assistant" else "", "text": text})
        buf.clear()

    for ln in lines:
        if ln.startswith("# aider chat started at "):
            flush()
            kind = ""
            try:  # aider writes LOCAL time; the view is UTC like every other row
                ts = _iso(datetime.datetime.strptime(ln[24:].strip(), "%Y-%m-%d %H:%M:%S").timestamp())
            except ValueError:
                ts = ""
        elif ln.startswith("#### "):
            if kind != "user":
                flush()
                kind = "user"
            buf.append(ln[5:])
        elif ln.startswith("> "):
            if ln.startswith("> Model: "):  # the banner names the model: '> Model: openai/x with whole edit format'
                model = ln[9:].split(" with ")[0].strip()
            continue  # aider's own notice (banner, token counts, commits): not conversation
        elif ln.strip() or kind == "assistant":
            if kind != "assistant":
                flush()
                kind = "assistant"
            buf.append(ln)
    flush()
    return rows


def vibe_rows(current_path, _unused=""):
    """Rows of a vibe session dir (`current_path` is its CURRENT file; [] when the dir is unreadable).

    Vibe checkpoints a session into content-addressed `chunks/*.json`, each a list. The ones that
    carry `createdAt` (ms), `role` user|assistant and `content` [{"type":"text","text"}] are the
    messages (the other chunk shape repeats them without a clock). Tool calls are not rendered.
    """
    seen, rows = set(), []
    for cf in glob.glob(os.path.join(os.path.dirname(current_path), "chunks", "*.json")):
        try:
            with open(cf, encoding="utf-8") as fh:
                items = json.load(fh)
        except (OSError, ValueError):
            continue
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict) or it.get("role") not in ("user", "assistant"):
                continue
            text = _text_parts(json.dumps(it.get("content")))
            if not text or not it.get("createdAt") or it.get("id") in seen:
                continue
            seen.add(it.get("id"))
            rows.append({"uuid": str(it["id"]), "type": it["role"], "timestamp": _iso(it["createdAt"] / 1000), "model": "", "text": text})
    return sorted(rows, key=lambda r: r["timestamp"])


def opencode_rows(db_path, session_id):
    """View rows of one opencode session (`session_id` = ses_...; [] when the store is unreadable or holds no such session).

    message.data carries the role; part.data the content. Times are epoch MS in both tables. A user message's text parts
    become one user row; an assistant message's parts become assistant text rows and, per tool part, a "tool" row (the call)
    plus a "result" row (the output) or a "note" row (state.status == "error"). An assistant message whose data carries an
    `error` (an API error failed the whole message) adds a note row. A "retry" part is an API retry: a note row.
    """
    rows = []
    try:
        with _ro(db_path) as db:
            msgs = db.execute(
                "select id, time_created, data from message where session_id = ? order by time_created, id",
                (session_id,),
            ).fetchall()
            for mid, mtime, mdata in msgs:
                md = _loads(mdata or "")
                if not isinstance(md, dict) or md.get("role") not in ("user", "assistant"):
                    continue
                role = md["role"]
                model = ""
                if role == "assistant":
                    model = "/".join(str(x) for x in (md.get("providerID"), md.get("modelID")) if x)
                if role == "assistant" and md.get("error"):
                    rows.append(
                        {"uuid": f"{mid}:e", "type": "note", "timestamp": _iso((mtime or 0) / 1000), "model": "", "text": _clip(_err_text(md["error"]))}
                    )
                texts = []
                for pid, ptime, pdata in db.execute(
                    "select id, time_created, data from part where message_id = ? order by time_created, id", (mid,)
                ):
                    pd = _loads(pdata or "")
                    if not isinstance(pd, dict):
                        continue
                    ts = _iso(((ptime or mtime) or 0) / 1000)
                    pt = pd.get("type")
                    if pt == "text":
                        t = pd.get("text")
                        if isinstance(t, str) and t.strip():
                            if role == "user":
                                texts.append((pid, ts, t))
                            else:
                                rows.append({"uuid": pid, "type": "assistant", "timestamp": ts, "model": model, "text": t})
                    elif pt == "tool":
                        st = pd.get("state") if isinstance(pd.get("state"), dict) else {}
                        inp = st.get("input") if isinstance(st.get("input"), dict) else {}
                        rows.append(
                            {"uuid": pid, "type": "tool", "timestamp": ts, "model": "", "text": str(pd.get("tool") or "tool"), "input": inp}
                        )
                        if st.get("status") == "error":
                            rows.append({"uuid": f"{pid}:e", "type": "note", "timestamp": ts, "model": "", "text": _clip(f"{pd.get('tool') or 'tool'}: {_err_text(st.get('error')) if st.get('error') is not None else 'tool error'}")})
                        else:
                            out = st.get("output")
                            if isinstance(out, str) and out.strip():
                                rows.append({"uuid": f"{pid}:r", "type": "result", "timestamp": ts, "model": "", "text": _clip(out, RESULT_CAP)})
                    elif pt == "retry":
                        err = pd.get("error")
                        rows.append({"uuid": pid, "type": "note", "timestamp": ts, "model": "", "text": _clip(_err_text(err) if err is not None else "retry")})
                    # step-start, step-finish, snapshot, agent, file, reasoning, patch, ...: not rendered
                if texts:
                    rows.append({"uuid": texts[0][0], "type": "user", "timestamp": texts[0][1], "model": "", "text": "\n".join(t for _, _, t in texts)})
    except sqlite3.Error:
        return []
    return rows


READERS = {"goose": goose_rows, "crush": crush_rows, "aider": aider_rows, "vibe": vibe_rows, "opencode": opencode_rows}
SQLITE_ENGINES = frozenset({"goose", "crush", "opencode"})


def _token(source):
    parts = []
    for p in (source, source + "-wal"):
        try:
            st = os.stat(p)
        except OSError:
            continue
        parts.append(f"{st.st_size}:{st.st_mtime_ns}")
    return "|".join(parts)


def ensure(engine, source, key=""):
    """The view file of `source` for `engine` (rebuilt when the source moved), or None when the source has no rows."""
    tok = _token(source)
    if not tok or engine not in READERS:
        return None
    vdir = os.path.expanduser(VIEW_DIR)
    base = os.path.join(vdir, f"{engine}-{hashlib.sha1(f'{source}|{key}'.encode()).hexdigest()[:16]}")
    try:
        if os.path.exists(base + ".jsonl") and open(base + ".tok").read() == tok:
            return base + ".jsonl"
    except OSError:
        pass
    rows = _bounded(engine, source, key) if engine in SQLITE_ENGINES else READERS[engine](source, key)
    if not rows:
        return None
    os.makedirs(vdir, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=vdir, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r, separators=_SEP, ensure_ascii=False) + "\n" for r in rows)
    os.replace(tmp, base + ".jsonl")
    with open(base + ".tok", "w") as fh:
        fh.write(tok)
    return base + ".jsonl"


if __name__ == "__main__":
    _limits(int(READ_LIMIT_S) + 5)
    _child(sys.argv[1:], sys.stdout)
