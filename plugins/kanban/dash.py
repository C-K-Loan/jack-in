"""The `kanban` plugin's dash side: a board over the existing `cct task` rows (opt-in tab "Board").

GET /api/kanban  -> the columns, each card placed by its task status, then moved by two automatic rules (display only, nothing is written):
  * the assigned agent is `working` (its agent-status) and the task is still todo/claimed  -> In progress;
  * the task names a PR (`PR #N`, `pull/N`) whose state is MERGED (asked of gh, cached, in a background thread) -> Done.
A lookup that fails or takes over PR_TIMEOUT_S is cached like an answer and the card says "PR status unavailable".
gh's token: its own login, or (optional) CCT_PLUGIN_KANBAN_GH_TOKEN_FILE / CCT_PLUGIN_KANBAN_GH_TOKEN_CMD; a token from those
goes only into the gh child's GH_TOKEN, lives for one lookup batch, and is never logged, answered or written.
POST /api/kanban/move {id, status} -> `cct task status` (the one writer), only for the owner's own devices.
`app` is the dash module: tasks_view, load_status_files, load_fleet_repos, peer_is_owner (the owner check; it reads X-Cct-Peer behind the front) and _cct are its own.
"""

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

from srv.profile import _profile_value

COLUMNS = ("todo", "claimed", "in_progress", "blocked", "review", "done")
TITLES = {"todo": "To do", "claimed": "Claimed", "in_progress": "In progress", "blocked": "Blocked", "review": "Review", "done": "Done"}
DONE_SHOWN = 25   # the Done column keeps its newest cards only
PR_TTL_S = 120.0
PR_LOOKUPS = 12   # PR states asked of gh per refresh
PR_TIMEOUT_S = 5
TOKEN_TIMEOUT_S = 5
TOKEN_MAX = 4096
_PR_NUM = re.compile(r"(?:\bPR\s*#?|\bpulls?\s*[#/]\s*|/pull/)(\d{1,6})\b", re.I)
_ID = re.compile(r"[A-Za-z0-9._-]{1,60}-\d{1,6}")
_PR = {"cache": {}, "busy": False, "thread": None}
_LOCK = threading.Lock()
_HERE = os.path.dirname(os.path.abspath(__file__))


def pr_numbers(task):
    """The PR numbers a task names in its title, ref or latest note (an explicit `PR #N`/`pull/N`; a bare #N may be an issue and is not one)."""
    text = " ".join([task.get("title") or "", task.get("ref") or "", task.get("note") or ""])
    return list(dict.fromkeys(int(n) for n in _PR_NUM.findall(text)))[:4]


def _run(argv, timeout, env=None):
    """stdout of argv (no shell), or None when it cannot start, fails or outlives `timeout` (its whole process group is then killed,
    so a helper it started cannot hold the pipe open past the limit). Its stderr is discarded: it could carry a secret."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    except (OSError, ValueError):
        return None
    try:
        out = p.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)   # our own child: start_new_session made it the group leader, and it is not reaped yet
        p.communicate()
        return None
    return out.decode("utf-8", "replace") if p.returncode == 0 else None


def _clean_token(text):
    """The token in `text`, or '' when it is empty or not one plain printable word."""
    tok = (text or "").strip()
    return tok if tok and len(tok) <= TOKEN_MAX and all("!" <= c <= "~" for c in tok) else ""


def _file_token(path):
    """(token, why refused). The file must be a regular file of the dash user with mode 0600; `why` never holds its content."""
    try:
        fd = os.open(os.path.expanduser(path), os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return "", "cannot be opened"
    try:
        st = os.fstat(fd)   # of the opened file, so what is checked is what is read
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            return "", "must be a regular file owned by the dash user with mode 0600"
        tok = _clean_token(os.read(fd, TOKEN_MAX + 2).decode("utf-8", "replace"))
    finally:
        os.close(fd)
    return tok, "" if tok else "holds no usable token"


def _gh_env():
    """(env for the gh child, ok). env None = gh's own login (no token key set). ok False = a key is set but gave no token."""
    path, cmd = _profile_value("CCT_PLUGIN_KANBAN_GH_TOKEN_FILE"), _profile_value("CCT_PLUGIN_KANBAN_GH_TOKEN_CMD")
    if path:
        tok, why = _file_token(path)
        if why:
            print(f"kanban: token file {path} refused: {why}", file=sys.stderr, flush=True)
    elif cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        tok = _clean_token(_run(argv, TOKEN_TIMEOUT_S)) if argv else ""
        if not tok:
            print("kanban: CCT_PLUGIN_KANBAN_GH_TOKEN_CMD gave no token (bad command, failed, timed out or odd output)", file=sys.stderr, flush=True)
    else:
        return None, True
    return (dict(os.environ, GH_TOKEN=tok), True) if tok else (None, False)


def _gh_state(repo, n, env=None):
    """`gh pr view` state of one PR (OPEN / MERGED / CLOSED), or '' when gh cannot say (nothing else it prints is passed on)."""
    out = _run([shutil.which("gh") or "gh", "pr", "view", str(n), "-R", repo, "--json", "state", "-q", ".state"], PR_TIMEOUT_S, env)
    state = (out or "").strip().upper()
    return state if state in ("OPEN", "MERGED", "CLOSED") else ""


def _pr_refresh(wanted):
    """Ask gh for the stale or unknown entries of `wanted` ((repo, n) pairs), at most PR_LOOKUPS, then store them; a failure is stored
    too, so it is asked again only after PR_TTL_S. With a token source that gives nothing, every wanted entry is stored as failed."""
    got = {}
    try:
        now = time.time()
        with _LOCK:
            todo = [k for k in wanted if now - _PR["cache"].get(k, (0.0, ""))[0] >= PR_TTL_S]
        env, ok = _gh_env()
        for k in todo[:PR_LOOKUPS] if ok else todo:
            state = _gh_state(*k, env=env) if ok else ""
            got[k] = (time.time(), state)
    finally:
        with _LOCK:
            _PR["cache"].update(got)
            _PR["busy"] = False


def _pr_states(wanted):
    """{(repo, n): state} from the cache; a background thread fills what is missing, so a poll never waits on gh."""
    now = time.time()
    with _LOCK:
        have = {k: v[1] for k, v in _PR["cache"].items() if k in wanted}
        stale = any(now - _PR["cache"].get(k, (0.0, ""))[0] >= PR_TTL_S for k in wanted)
        start = stale and not _PR["busy"]
        if start:
            _PR["busy"] = True
    if start:
        _PR["thread"] = threading.Thread(target=_pr_refresh, args=(sorted(wanted),), daemon=True)
        _PR["thread"].start()
    return have


def place(task, working, merged):
    """-> (column, why): the task's own status, then the automatic moves. `why` is '' when the card sits where its status says."""
    col = task["status"] if task["status"] in COLUMNS else ""
    if not col:
        return "", ""
    if col != "done" and merged:
        return "done", "PR #%d merged" % merged[0]
    if col in ("todo", "claimed") and task.get("assigned") and task["assigned"] in working:
        return "in_progress", "%s started work" % task["assigned"]
    return col, ""


def _working(app):
    return {str(d.get("session_name") or "") for d in app.load_status_files() if str(d.get("state") or "").lower() == "working"} - {""}


def board(app, h):
    view, repos, working = app.tasks_view(), app.load_fleet_repos(), _working(app)
    tasks = [t for t in view["tasks"] if t["status"] in COLUMNS]
    wanted = {}
    for t in tasks:
        repo = (repos.get(t["project"]) or [""])[0]
        if repo and t["status"] != "done":
            for n in pr_numbers(t):
                wanted[(repo, n)] = t["id"]
    states = _pr_states(set(wanted))
    cols = {c: [] for c in COLUMNS}
    for t in tasks:
        repo = (repos.get(t["project"]) or [""])[0]
        merged = [n for n in pr_numbers(t) if states.get((repo, n)) == "MERGED"] if repo else []
        col, why = place(t, working, merged)
        unavailable = bool(repo) and t["status"] != "done" and not merged and any(states.get((repo, n)) == "" for n in pr_numbers(t))
        cols[col].append({k: t[k] for k in ("id", "project", "title", "priority", "assigned", "updated")} | {"status": t["status"], "auto": why, "pr_unavailable": unavailable})
    cols["done"] = sorted(cols["done"], key=lambda c: c["updated"], reverse=True)[:DONE_SHOWN]
    return 200, {"columns": [{"key": c, "title": TITLES[c], "cards": cols[c]} for c in COLUMNS], "can_move": app.peer_is_owner(h), "total": len(tasks)}


def move(app, h, body):
    if not app.peer_is_owner(h):
        return 403, {"ok": False, "error": "only the owner's own devices may move a card"}
    tid, status = (body or {}).get("id"), (body or {}).get("status")
    if not (isinstance(tid, str) and _ID.fullmatch(tid)) or status not in COLUMNS:
        return 400, {"ok": False, "error": "need a task id and one of: " + ", ".join(COLUMNS)}
    r = app._cct(["task", "status", tid, status], 30)   # no note: the board reads a task's PR from its latest one, which a note here would replace
    if r.returncode != 0:
        return 502, {"ok": False, "error": (r.stderr or r.stdout).strip()[:300] or "cct task status failed"}
    return 200, {"ok": True, "id": tid, "status": status}


get_routes = {"/api/kanban": board}
post_routes = {"/api/kanban/move": move}
with open(os.path.join(_HERE, "board.js"), encoding="utf-8") as _f:
    _JS = _f.read()
panel = {"path": "kanban", "tab": "Board", "script": _JS, "html": '<div id="kb-root" class="prof"><h2 style="margin:0 0 6px;color:var(--acc)">Task board</h2><div id="kb-msg" class="sub">loading...</div><div id="kb-cols"></div></div>'}
