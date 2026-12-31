#!/usr/bin/env python3
"""The `kanban` plugin (plugins/kanban): opt-in Board tab over the cct task rows. Columns by status; two automatic moves, display only (the assigned agent is working -> In progress;
a PR the task names is MERGED -> Done); a drag writes through `cct task status`, for the owner's own devices only. Without CCT_PLUGINS=kanban nothing of it loads or shows.
Fixtures only: fake gh on PATH, fake `_cct`, a throwaway task dir; the real home, tasks and agent statuses are never read."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, json, os, sys, tempfile, threading, http.server, time
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp()
os.environ["CCT_DASH_TASKS"] = os.path.join(TMP, "tasks")
os.environ["CCT_PLUGINS"] = "kanban"
FAKEBIN = os.path.join(TMP, "bin"); os.makedirs(FAKEBIN)
GHLOG = os.path.join(TMP, "gh.log")
open(os.path.join(FAKEBIN, "gh"), "w").write(f'#!/bin/sh\necho "$@" >> {GHLOG}\ncase "$3" in 7) echo MERGED;; 8) echo OPEN;; 9) exit 1;; esac\n')
os.chmod(os.path.join(FAKEBIN, "gh"), 0o755)
import app
os.environ["PATH"] = FAKEBIN + os.pathsep + os.environ["PATH"]   # after the import: the app puts ~/.local/bin (the real gh) in front
import _t
from srv import repos
check = _t.checker("gw", width=100, cut=300)
K = app.PLUGINS.modules["kanban"]


def task(n, status, **kw):
    t = {"id": f"proj-{n}", "project": "proj", "num": n, "title": f"task {n}", "status": status, "priority": "medium", "assigned_to": "", "updated_at": f"2026-12-0{n}T00:00:00Z", "ref": "", "history": []}
    t.update(kw)
    return t


os.makedirs(app.TASK_DIR)
rows = [task(1, "todo", assigned_to="bot-a"), task(2, "todo", assigned_to="bot-b"), task(3, "in_progress", title="ship PR #7"), task(4, "review", ref="github:pull/8"),
        task(5, "blocked", title="see #12"), task(6, "claimed", assigned_to="bot-a"), task(7, "done"), task(8, "archived"), task(9, "todo", title="PR #9 broke")]
rows += [task(i % 9 + 1, "done", id=f"proj-{100 + i}", num=100 + i, updated_at=f"2026-11-{i % 28 + 1:02d}T00:00:00Z") for i in range(30)]
json.dump({"v": 1, "project": "proj", "next": 200, "tasks": rows}, open(os.path.join(app.TASK_DIR, "proj.json"), "w"))
repos.load_fleet_repos = lambda: {"proj": ["acme/widgets"]}
app.load_fleet_repos = repos.load_fleet_repos
app.load_status_files = lambda: [{"session_name": "bot-a", "state": "working"}, {"session_name": "bot-b", "state": "idle"}, {"state": "working"}]

# ---- pure
check("pr_numbers: only an explicit PR/pull reference, deduped; a bare #N is not one", (K.pr_numbers({"title": "PR #7 and pull/7", "ref": "github:pull/8", "note": "see #12, PR 9"}), K.pr_numbers({"title": "see #12"})), ([7, 8, 9], []))
check("place: status column when nothing automatic applies", K.place({"status": "review", "assigned": ""}, set(), []), ("review", ""))
check("place: an unknown or archived status has no column", (K.place({"status": "archived"}, set(), []), K.place({"status": "x"}, set(), [])), (("", ""), ("", "")))
check("place: todo/claimed + assigned agent working -> In progress", (K.place({"status": "todo", "assigned": "a"}, {"a"}, []), K.place({"status": "claimed", "assigned": "a"}, {"a"}, [])), (("in_progress", "a started work"),) * 2)
check("place: not for blocked/review, an idle or unassigned agent", (K.place({"status": "blocked", "assigned": "a"}, {"a"}, [])[0], K.place({"status": "todo", "assigned": "b"}, {"a"}, [])[0], K.place({"status": "todo", "assigned": ""}, {"a"}, [])[0]), ("blocked", "todo", "todo"))
check("place: a merged PR wins over everything, but a done card stays", (K.place({"status": "todo", "assigned": "a"}, {"a"}, [7]), K.place({"status": "done", "assigned": ""}, set(), [7])), (("done", "PR #7 merged"), ("done", "")))
check("working agents: only state working, no empty names", K._working(app), {"bot-a"})
check("gh state: MERGED / OPEN, a failing gh or a missing gh binary says ''", (K._gh_state("acme/widgets", 7), K._gh_state("acme/widgets", 8), K._gh_state("acme/widgets", 9)), ("MERGED", "OPEN", ""))
real_path = os.environ["PATH"]; os.environ["PATH"] = os.path.join(TMP, "nothing")
check("... gh not installed -> ''", K._gh_state("acme/widgets", 7), "")
os.environ["PATH"] = real_path

# ---- routes
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def req(method, path, body=None, peer=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h = {}
    if method == "POST":
        h = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}", "X-Dash": app.DASH_TOKEN}
    if peer:
        h["X-Cct-Peer"] = peer
    c.request(method, path, body=body, headers=h)
    r = c.getresponse(); b = r.read(); c.close()
    return r.status, b


K._PR["cache"].clear()
st, b = req("GET", "/api/kanban")
j = json.loads(b)
check("first read answers at once with nothing known about PRs (gh runs in the background)", (st, j["total"] > 0, [c["key"] for c in j["columns"]]), (200, True, list(K.COLUMNS)))
K._PR["thread"].join(20)
j = json.loads(req("GET", "/api/kanban")[1])
cols = {c["key"]: c for c in j["columns"]}
ids = lambda k: [c["id"] for c in cols[k]["cards"]]
check("todo: the working agent's card moved up, the idle agent's and the failing-PR lookup (#9) stay", ids("todo"), ["proj-2", "proj-9"])
check("in progress: proj-1 (bot-a working), proj-6 (claimed, bot-a), proj-3's PR #7 is merged so it left", ids("in_progress"), ["proj-1", "proj-6"])
check("done: proj-3 (PR #7 merged) is in; the 30 old done rows are cut to 25 newest-first", (ids("done").count("proj-3"), len(ids("done")), "proj-8" in ids("done")), (1, 25, False))
check("cards carry why they moved; review keeps its open PR; blocked keeps its bare #12", ([c["auto"] for c in cols["in_progress"]["cards"]], ids("review"), ids("blocked")), (["bot-a started work", "bot-a started work"], ["proj-4"], ["proj-5"]))
check("an archived task has no column", any("proj-8" in ids(k) for k in cols), False)
check("can_move: this test connects from loopback = the owner", j["can_move"], True)
calls = len(open(GHLOG).read().splitlines())
req("GET", "/api/kanban")
check("a second read inside the TTL asks gh nothing", len(open(GHLOG).read().splitlines()), calls)
K._PR["cache"][("acme/widgets", 7)] = (0.0, "MERGED")   # stale entry: refreshed in the background, the old answer used meanwhile
req("GET", "/api/kanban"); K._PR["thread"].join(20)
check("a stale entry is refreshed in the background", K._PR["cache"][("acme/widgets", 7)][0] > 1.0, True)
repos.load_fleet_repos = lambda: {}
app.load_fleet_repos = repos.load_fleet_repos
j2 = {c["key"]: c for c in json.loads(req("GET", "/api/kanban")[1])["columns"]}
check("an unmapped project (no repo): no PR lookups, cards stay by status", [c["id"] for c in j2["in_progress"]["cards"]], ["proj-1", "proj-3", "proj-6"])
K._PR["busy"] = True
K._pr_states({("acme/widgets", 99)})
check("one refresh at a time: while one runs, nothing new starts", K._PR["busy"], True)
K._PR["busy"] = False

# ---- move
cct = []
class R:
    def __init__(self, rc, out="", err=""): self.returncode, self.stdout, self.stderr = rc, out, err
app._cct = lambda args, timeout: (cct.append(args), R(0))[1]
mv = lambda body: req("POST", "/api/kanban/move", json.dumps(body))
st, b = mv({"id": "proj-2", "status": "review"})
check("a drag runs `cct task status <id> <word>`, without a note (it would replace the one naming the PR), and answers ok", (st, json.loads(b), cct), (200, {"ok": True, "id": "proj-2", "status": "review"}, [["task", "status", "proj-2", "review"]]))
check("a bad id, a bad status, or no body is a 400 and runs nothing", (mv({"id": "x y", "status": "done"})[0], mv({"id": "proj-2", "status": "archived"})[0], mv({"id": 5, "status": "done"})[0], len(cct)), (400, 400, 400, 1))
check("no body at all -> 400", K.move(app, type("H", (), {"client_address": ("127.0.0.1", 1), "headers": {}})(), None)[0], 400)
app._cct = lambda args, timeout: R(1, "", "cct task: no task proj-77\n")
check("cct failing -> 502 with its message", (lambda r: (r[0], json.loads(r[1])["error"]))(mv({"id": "proj-77", "status": "done"})), (502, "cct task: no task proj-77"))
app._cct = lambda args, timeout: R(1)
check("... and a generic message when it said nothing", json.loads(mv({"id": "proj-77", "status": "done"})[1])["error"], "cct task status failed")
foreign = type("H", (), {"client_address": ("203.0.113.9", 1), "headers": {}})()
app.tailnet_owner_ok = lambda ip: False
# behind the front (loopback socket, X-Cct-Peer names the client): judged in every check mode
app._cct = lambda args, timeout: (cct.append(args), R(0))[1]
for mode in ("", "log", "enforce", "off"):
    os.environ["CCT_DASH_PEER_CHECK"] = mode
    n = len(cct)
    st_, _ = req("POST", "/api/kanban/move", json.dumps({"id": "proj-2", "status": "done"}), peer="203.0.113.9")
    check(f"mode {mode or 'unset'}: a non-owner behind the front cannot move a card (nothing runs)", (st_, len(cct) == n), (403, True))
    if mode != "enforce":   # enforce refuses the whole request before the plugin
        check(f"mode {mode or 'unset'}: ... the board says view-only for them", json.loads(req("GET", "/api/kanban", peer="203.0.113.9")[1])["can_move"], False)
    check(f"mode {mode or 'unset'}: the owner behind the front (header names this machine) can move", req("POST", "/api/kanban/move", json.dumps({"id": "proj-2", "status": "done"}), peer="127.0.0.1")[0], 200)
    check(f"mode {mode or 'unset'}: a junk header is not an owner", req("POST", "/api/kanban/move", json.dumps({"id": "proj-2", "status": "done"}), peer="not-an-ip")[0], 403)
os.environ["CCT_DASH_PEER_CHECK"] = ""
check("a header from a non-loopback socket is ignored: the socket address is judged", app.peer_is_owner(type("H", (), {"headers": {"X-Cct-Peer": "127.0.0.1"}, "client_address": ("203.0.113.9", 1)})()), False)
check("owner only: another device cannot move a card, and the board says view-only", (K.move(app, foreign, {"id": "proj-2", "status": "done"})[0], K.board(app, foreign)[1]["can_move"]), (403, False))
app.tailnet_owner_ok = lambda ip: True
check("... the owner's own tailnet device can", K.board(app, foreign)[1]["can_move"], True)

# ---- failures, timeouts and the two token sources
SECRET = "tok-FIXTURE-s3cret-value"
TOKLOG = os.path.join(TMP, "tok.log")
open(os.path.join(FAKEBIN, "gh"), "w").write(f"""#!/bin/sh
echo "$@" >> {GHLOG}
if [ "$GH_TOKEN" = "{SECRET}" ]; then echo yes >> {TOKLOG}; else echo no >> {TOKLOG}; fi
echo "gh: $GH_TOKEN" >&2
case "$3" in 7) echo MERGED;; 8) echo "$GH_TOKEN";; 9) sleep 30; echo MERGED;; esac
""")
tokfile = os.path.join(TMP, "token")
open(tokfile, "w").write(SECRET + "\n")
os.chmod(tokfile, 0o600)
out_path = os.path.join(TMP, "captured")


def captured(fn):
    """fn() with fd 1 and 2 (ours and every child's) going to a file -> (result, what was written)."""
    sys.stdout.flush(); sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    with open(out_path, "w") as f:
        os.dup2(f.fileno(), 1); os.dup2(f.fileno(), 2)
        try:
            res = fn()
        finally:
            sys.stdout.flush(); sys.stderr.flush()
            os.dup2(saved[0], 1); os.dup2(saved[1], 2); os.close(saved[0]); os.close(saved[1])
    return res, open(out_path).read()


def lines(path):
    return open(path).read().split() if os.path.exists(path) else []


def batch(wanted):
    """One refresh of `wanted` with a clean cache -> (states by PR number, output, what gh saw of the token)."""
    K._PR["cache"].clear()
    if os.path.exists(TOKLOG):
        os.remove(TOKLOG)
    _, out = captured(lambda: K._pr_refresh(wanted))
    return {k[1]: v[1] for k, v in K._PR["cache"].items()}, out, lines(TOKLOG)


W = [("acme/widgets", 7), ("acme/widgets", 8)]
os.environ.pop("GH_TOKEN", None)
states, out, seen = batch(W)
check("no token key: gh runs with its own login (no GH_TOKEN added)", (states, seen), ({7: "MERGED", 8: ""}, ["no", "no"]))
os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_FILE"] = tokfile
states, out, seen = batch(W)
check("token file (0600, ours): gh gets it in GH_TOKEN; output that is not a PR state is dropped", (states, seen), ({7: "MERGED", 8: ""}, ["yes", "yes"]))
check("... the token is in no output and not in the dash's own environment", (SECRET in out, SECRET in repr(K._PR), "GH_TOKEN" in os.environ), (False, False, False))
for mode in (0o640, 0o644, 0o400):
    os.chmod(tokfile, mode)
    states, out, seen = batch(W)
    check(f"token file mode {mode:o}: refused with one line naming the file, never its content; gh is not run", (states, seen, out.count("\n"), tokfile in out, SECRET in out), ({7: "", 8: ""}, [], 1, True, False))
os.chmod(tokfile, 0o600)
real_uid = os.getuid
os.getuid = lambda: real_uid() + 1
check("token file of another user: refused", K._file_token(tokfile), ("", "must be a regular file owned by the dash user with mode 0600"))
os.getuid = real_uid
check("a missing file and a directory are refused", (K._file_token(os.path.join(TMP, "absent")), K._file_token(TMP)[0]), (("", "cannot be opened"), ""))
for content in ("", "two words", "x" * 5000):
    open(tokfile, "w").write(content)
    check(f"token file holding {len(content)} odd characters: no usable token", K._file_token(tokfile), ("", "holds no usable token"))
open(tokfile, "w").write(SECRET)
del os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_FILE"]

tokcmd = os.path.join(TMP, "secret tool")
open(tokcmd, "w").write(f'#!/bin/sh\necho "$@" >&2\necho "{SECRET}" >&2\n[ "$2" = ok ] && echo "{SECRET}" && exit 0\n[ "$2" = fail ] && echo "{SECRET}" && exit 3\nsleep 30\n')
os.chmod(tokcmd, 0o755)
os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_CMD"] = f"'{tokcmd}' get ok"
states, out, seen = batch(W)
check("token command (argv split like a shell line, quoted path ok): gh gets its stdout, its stderr is dropped", (states[7], seen, SECRET in out), ("MERGED", ["yes", "yes"], False))
for bad_cmd in (f"'{tokcmd}' get fail", "no-such-binary-kanban", "'unbalanced", "   "):
    os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_CMD"] = bad_cmd
    states, out, seen = batch(W)
    check(f"token command {bad_cmd[-20:]!r} gives nothing: one line, no secret, gh not run", (states, seen, SECRET in out), ({7: "", 8: ""} if bad_cmd.strip() else {7: "MERGED", 8: ""}, [] if bad_cmd.strip() else ["no", "no"], False))
K.TOKEN_TIMEOUT_S, K.PR_TIMEOUT_S = 0.5, 0.5
os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_CMD"] = f"'{tokcmd}' get hang"
t0 = time.monotonic()
states, out, seen = batch(W)
check("a hanging token command is cut off (its whole group), gh not run", (states, seen, time.monotonic() - t0 < 10, SECRET in out), ({7: "", 8: ""}, [], True, False))
del os.environ["CCT_PLUGIN_KANBAN_GH_TOKEN_CMD"]
t0 = time.monotonic()
states, out, seen = batch([("acme/widgets", 9)])
check("a hanging gh is cut off and stored as failed", (states, time.monotonic() - t0 < 10), ({9: ""}, True))
repos.load_fleet_repos = lambda: {"proj": ["acme/widgets"]}
app.load_fleet_repos = repos.load_fleet_repos
asked = len(lines(GHLOG))
(st, body), out = captured(lambda: req("GET", "/api/kanban"))
if K._PR["thread"]:
    K._PR["thread"].join(20)
(st, body), out2 = captured(lambda: req("GET", "/api/kanban"))
cards = {c["id"]: c for col in json.loads(body)["columns"] for c in col["cards"]}
check("the card of a failed lookup says PR status unavailable; a card without a PR does not", (cards["proj-9"]["pr_unavailable"], cards["proj-1"]["pr_unavailable"]), (True, False))
after = len(lines(GHLOG))
req("GET", "/api/kanban"); req("GET", "/api/kanban")
check("failures are cached for the TTL: further polls ask gh nothing", (len(lines(GHLOG)), K._PR["busy"]), (after, False))
check("no reply or output carries the token", SECRET.encode() in body or SECRET in out + out2, False)
kept = [os.path.join(d, f) for d, _, fs in os.walk(os.environ["CCT_DIR"]) for f in fs]
check("nothing the dash wrote holds the token", [f for f in kept if SECRET.encode() in open(f, "rb").read()], [])
real_env = K._gh_env
K._gh_env = lambda: {}["boom"]
K._PR["busy"] = True
try:
    K._pr_refresh(W)
    got = "no error"
except KeyError:
    got = "raised"
check("a refresh that dies still releases the busy flag", (got, K._PR["busy"]), ("raised", False))
K._gh_env = real_env

# ---- opt-in: nothing without the plugin
from srv import plugins as P
none = P.load(names=[])
check("without CCT_PLUGINS=kanban: no route, no tab, no script", (none.get, none.post, none.panels, none.assets()), ({}, {}, [], {}))
raw = open(os.path.join(HERE, "index.html")).read()
check("... the page has no Board tab and no kanban id", ("kanban" in P.fill_page(raw, none, [], []), "kb-root" in P.fill_page(raw, none, [], [])), (False, False))
page = P.fill_page(raw, app.PLUGINS, [], [])
check("with it: one Board tab, its panel, one hashed script asset", ('data-t="kanban">Board</span>' in page, 'id="kb-root"' in page, [p for p in app.ASSETS if "/plugin-" in p] == [P.script_path(K._JS)]), (True, True, True))
print("all passed" if not check.bad else f"{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
