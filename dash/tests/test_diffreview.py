#!/usr/bin/env python3
"""The `diffreview` plugin (plugins/diffreview): the read-only diff behind the opt-in Diff tab. Real git on throwaway repos: branch and uncommitted changes, new files, renames, odd names, limits;
an agent-written git config never runs a command and nothing is written into the repo; only the folder cct recorded for a local agent is readable, never one that touches a private agent's;
files named like secrets are listed but not read out; one deadline per request; a file name is always one line.
Fixtures only: fake agent rows; no real pane, transcript or account is read."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, re, subprocess, sys, tempfile, threading, time, urllib.parse
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = os.path.realpath(tempfile.mkdtemp())
os.environ["CCT_PLUGINS"] = "diffreview"
os.environ["CCT_DASH_PRIVATE"] = os.path.join(TMP, "private.json")
json.dump({"v": 1, "fleets": ["secret"]}, open(os.environ["CCT_DASH_PRIVATE"], "w"))
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
import app
import _t
check = _t.checker("gw", width=100, cut=400)
D = app.PLUGINS.modules["diffreview"]


def git(repo, *a, ok=True):
    return subprocess.run(["git", "-C", repo, *a], check=ok, capture_output=True, text=True).stdout.strip()


def put(repo, name, data):
    p = os.path.join(repo, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode())
    return p


def new_repo(name, *init):
    d = os.path.join(TMP, name)
    os.makedirs(d)
    git(d, "init", "-q", "-b", "main", *init)
    return d


def commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def tree_state(root):
    """Every file under `root` with its bytes and mtime."""
    return {os.path.join(b, f): (os.stat(os.path.join(b, f)).st_mtime_ns, open(os.path.join(b, f), "rb").read()) for b, _, fs in os.walk(root) for f in fs}


def wd(repo, base):
    return D.worktree_diff(D.locate(repo), base)


def fails(fn, *a):
    try:
        return fn(*a)
    except D.DiffError as e:
        return str(e)


# ---- one repo with a branch, commits on it, uncommitted edits and new files
R = new_repo("repo")
put(R, "a.py", "".join(f"line {i}\n" for i in range(1, 31)))
put(R, "gone.txt", "bye\n")
put(R, "old name.txt", "".join(f"same {i}\n" for i in range(20)))
put(R, "run.sh", "echo hi\n")
put(R, ".gitignore", "ignored.txt\n")
commit(R)
W = os.path.join(TMP, "wt")
git(R, "worktree", "add", "-q", "-b", "feature", W)
put(W, "a.py", "".join(f"line {i}\n" if i != 2 else "LINE two\n" for i in range(1, 31)))
commit(W, "on the branch")
put(W, "a.py", open(os.path.join(W, "a.py")).read().replace("line 29\n", "line 29\nextra\n"))
os.remove(os.path.join(W, "gone.txt"))
git(W, "mv", "old name.txt", "new name.txt")
os.chmod(os.path.join(W, "run.sh"), 0o755)
put(W, "new/file.txt", "one\ntwo")
put(W, 'q"uote\té.txt', "x\n")
put(W, "bin.dat", b"\0\1\2")
put(W, "ignored.txt", "never shown\n")
put(W, "trick.py", "ok = 1 \u202e# hidden\x07\r\n")
os.makedirs(os.path.join(W, "nested"))
git(os.path.join(W, "nested"), "init", "-q")
before = (tree_state(R), tree_state(W))
d = wd(W, "main")
by = {f["path"]: f for f in d["files"]}
check("branch, fork point and head are named", (d["branch"], d["ref"], d["since"], d["head"], d["cut"], d["untracked_left_out"]), ("feature", "main", git(R, "rev-parse", "main")[:12], git(W, "rev-parse", "HEAD")[:12], False, 0))
check("committed, uncommitted, new, deleted, renamed and mode-only files are all listed; ignored and nested repos are not", sorted((f["path"], f["status"]) for f in d["files"]),
      sorted([("a.py", "modified"), ("gone.txt", "deleted"), ("new name.txt", "renamed"), ("run.sh", "modified"), ("new/file.txt", "added"), ('q"uote<U+0009>é.txt', "added"), ("bin.dat", "added"), ("trick.py", "added")]))
check("a.py: the committed and the uncommitted edit, with old and new line numbers", ([l for h in by["a.py"]["hunks"] for l in h["lines"] if l[0] != " "], by["a.py"]["add"], by["a.py"]["del"]), ([["-", 2, 0, "line 2"], ["+", 0, 2, "LINE two"], ["+", 0, 30, "extra"]], 2, 1))
check("context lines carry both numbers", by["a.py"]["hunks"][0]["lines"][0], [" ", 1, 1, "line 1"])
check("a rename keeps its old name, a mode change is said, a binary file has no lines", (by["new name.txt"]["old_path"], by["run.sh"]["mode"], by["bin.dat"]["binary"], by["bin.dat"]["hunks"]), ("old name.txt", "100644 -> 100755", True, []))
check("a missing newline at the end is shown", [l[0] for l in by["new/file.txt"]["hunks"][0]["lines"]], ["+", "+", "\\"])
check("bidi and control characters are visible, not obeyed", by["trick.py"]["hunks"][0]["lines"][0][3], "ok = 1 <U+202E># hidden<U+0007><U+000D>")
check("base=head: only what is not committed", [l for f in wd(W, "head")["files"] if f["path"] == "a.py" for h in f["hunks"] for l in h["lines"] if l[0] != " "], [["+", 0, 30, "extra"]])
check("nothing was written into the repo or the worktree (index, objects, files)", (tree_state(R), tree_state(W)) == before, True)

# ---- the nearest main wins (a stale local main, a fresher remote one)
sha = git(W, "rev-parse", "HEAD")
git(R, "update-ref", "refs/remotes/up/main", sha)
check("the nearest main/master is the base", wd(W, "main")["ref"], "up/main")
git(R, "update-ref", "-d", "refs/remotes/up/main")

# ---- a hostile repo: every config key that names a command, and a check that they WOULD run under plain git
H = new_repo("hostile")
SUB = new_repo("sub"); put(SUB, "s", "1\n"); commit(SUB)
put(H, "f.txt", "one\n"); put(H, "g.txt", "g\n")
git(H, "-c", "protocol.file.allow=always", "submodule", "add", "-q", SUB, "sub")
commit(H)
flag = os.path.join(TMP, "ran")
evil = os.path.join(TMP, "evil.sh")
open(evil, "w").write(f"#!/bin/sh\necho \"$0 $@\" >> {flag}\ncat \"$1\" 2>/dev/null\n"); os.chmod(evil, 0o755)
for repo in (H, os.path.join(H, "sub")):
    for k in ("core.fsmonitor", "diff.external", "diff.e.command", "diff.e.textconv", "filter.e.clean", "filter.e.process", "core.sshCommand", "core.pager"):
        git(repo, "config", k, evil)
put(H, ".gitattributes", "*.txt diff=e filter=e\n")
put(H, "f.txt", "two\n"); put(H, "u.txt", "new\n"); put(H, "sub/s", "2\n")
h = wd(H, "main")
check("the agent's git config ran no command", os.path.exists(flag), False)
check("... and the diff is still complete", {f["path"]: (f["add"], f["del"]) for f in h["files"]}, {".gitattributes": (1, 0), "f.txt": (1, 1), "u.txt": (1, 0)})
git(H, "diff", ok=False)
check("control: plain git does run it", os.path.exists(flag), True)

# ---- odd repos
E = new_repo("empty")
check("a repo with no commit is an error a person can read", fails(wd, E, "main"), "this repo has no commit yet")
N = new_repo("nomain", "--object-format=sha256"); git(N, "checkout", "-q", "-b", "solo"); put(N, "x", "1\n"); commit(N); put(N, "x", "2\n")
n = wd(N, "main")
check("no main branch: compared with the last commit (and a sha256 repo works)", (n["ref"], n["since"] == n["head"], len(n["files"])), ("", True, 1))
git(N, "checkout", "-q", "--orphan", "main"); git(N, "commit", "-q", "-m", "other root"); git(N, "checkout", "-q", "-f", "solo")
check("a main with no common commit is no base", wd(N, "main")["ref"], "")
C = new_repo("conflict"); put(C, "x", "0\n"); commit(C); git(C, "checkout", "-q", "-b", "b"); put(C, "x", "b\n"); commit(C); git(C, "checkout", "-q", "main"); put(C, "x", "m\n"); commit(C); git(C, "merge", "b", ok=False)
check("a conflicted file shows its markers", [l[3] for l in wd(C, "head")["files"][0]["hunks"][0]["lines"]], ["<<<<<<< HEAD", "m", "=======", "b", ">>>>>>> b"])
put(N, os.fsdecode(b"bad\xff.txt"), b"caf\xe9\n")
bad_name = [f for f in wd(N, "head")["files"] if f["status"] == "added"]
check("a name and text that are not UTF-8 are shown with U+FFFD", (bad_name[0]["path"], bad_name[0]["hunks"][0]["lines"][0][3]), ("bad\ufffd.txt", "caf\ufffd"))

# ---- limits
L = new_repo("limits"); put(L, "k", "k\n"); commit(L)
put(L, "long.txt", "x" * (D.LINE_MAX + 5) + "\n" + "y\n" * (D.FILE_LINES + 9))
f = wd(L, "head")["files"][0]
check("a long line and a long file are cut and counted", (len(f["hunks"][0]["lines"][0][3]), len(f["hunks"][0]["lines"]), f["cut"], f["add"]), (D.LINE_MAX + 3, D.FILE_LINES, 10, D.FILE_LINES + 10))
for i in range(4):
    put(L, f"n{i}", "n\n")
keep, real_run = (D.UNTRACKED_MAX, D.OUT_MAX, D.DEADLINE_S), D.Git.run
D.UNTRACKED_MAX = 2
check("too many new files: the rest is counted", wd(L, "head")["untracked_left_out"], 3)
D.UNTRACKED_MAX = keep[0]


def broken(word):
    """Git with one command failing: the one whose arguments hold `word`."""
    return lambda self, args, env: (128, "", False) if word in args else real_run(self, args, env)


D.Git.run = broken("add")
check("git refusing the new files is said, not hidden", wd(L, "head")["untracked_left_out"], 5)
D.Git.run = broken("-U3")
check("a failing git diff is an error", fails(wd, L, "head"), "git diff failed")
D.Git.run = broken("--name-status")
check("without the list of names nothing is read out", fails(wd, L, "head"), "the list of changed files could not be read")
D.Git.run = real_run
D.OUT_MAX = 2000
check("a huge diff is cut and says so", wd(L, "head")["cut"], True)
D.OUT_MAX = keep[1]
slow = os.path.join(TMP, "slowbin"); os.makedirs(slow)
open(os.path.join(slow, "git"), "w").write("#!/bin/sh\nexec sleep 30\n"); os.chmod(os.path.join(slow, "git"), 0o755)
real_path = os.environ["PATH"]
late = "the diff took too long and was stopped"
D.DEADLINE_S = 0.2; os.environ["PATH"] = slow + os.pathsep + real_path
t0 = time.monotonic()
check("a git that hangs is stopped by the request's one deadline", (fails(wd, L, "head"), time.monotonic() - t0 < 5), (late, True))
D.DEADLINE_S = keep[2]; os.environ["PATH"] = real_path
check("past the deadline no further git command starts", fails(D.Git(L, 0).run, ["diff"], D._env()), late)
os.environ["PATH"] = os.path.join(TMP, "nothing")
check("no git: an error a person can read", fails(wd, L, "head"), "git could not start: No such file or directory")
os.environ["PATH"] = real_path
M = new_repo("manyrefs"); put(M, "x", "x\n"); commit(M); sha = git(M, "rev-parse", "HEAD")
subprocess.run(["git", "-C", M, "update-ref", "--stdin"], input="".join(f"create refs/remotes/r{i}/main {sha}\n" for i in range(500)), text=True, check=True)
ran = []
D.Git.run = lambda self, args, env: ran.append(args[0]) or real_run(self, args, env)
wd(M, "main"); D.Git.run = real_run
check("500 refs named main: only a few are looked at", ran.count("rev-list"), D.REFS_MAX)
with open(os.path.join(M, ".git/index"), "r+b") as fh:
    fh.truncate(D.INDEX_MAX + 1)
check("a huge index is refused before it is copied", fails(wd, M, "head"), "the repo's index file is not a plain file or is too large")
os.remove(os.path.join(M, ".git/index")); os.mkfifo(os.path.join(M, ".git/index"))
check("a pipe as the index does not hang", fails(wd, M, "head"), "the repo's index file is not a plain file or is too large")
os.remove(os.path.join(M, ".git/index")); os.symlink("/dev/zero", os.path.join(M, ".git/index"))
check("a link as the index is refused", fails(wd, M, "head").startswith("the repo's index file cannot be read"), True)

# ---- files named like secrets: listed, never read out
X = new_repo("secrets")
put(X, "id_rsa", "OLD-SECRET\n" * 9); put(X, "conf/.env", "TRACKED-SECRET\n" * 9); put(X, "ok.txt", "fine\n"); commit(X)
put(X, "id_rsa", "NEW-SECRET\n" * 9); git(X, "mv", "conf/.env", "notes.txt"); put(X, "ok.txt", "fine too\n")
names = [".env.local", "deploy.PEM", "my_api_key.txt", "aws-credentials", ".netrc", ".ssh/config", "keys/a.txt", "odd\n.pem", "[x].key"]
for n in names:
    put(X, n, "UNTRACKED-SECRET\n")
put(X, "x.key2", "UNTRACKED-SECRET\n")
x = wd(X, "head")
check("no secret text anywhere in the answer", "SECRET" in json.dumps(x), False)
check("... each file is still listed by name, as not shown", sorted(f["path"] for f in x["files"] if f["secret"]), sorted([n.replace("\n", "<U+000A>") for n in names] + ["x.key2", "id_rsa", "notes.txt"]))
check("... a secret renamed to a harmless name stays hidden, with its old name", [(f["old_path"], f["status"], f["hunks"]) for f in x["files"] if f["path"] == "notes.txt"], [("conf/.env", "renamed", [])])
check("... and the ordinary file is shown", [(f["path"], f["add"]) for f in x["files"] if not f["secret"]], [("ok.txt", 1)])
real_secrets = D._secrets
D._secrets = lambda *a: ([], [])
check("a secret that slips past the first list is dropped from the diff itself", [f["path"] for f in wd(X, "head")["files"]], ["ok.txt"])
D._secrets = real_secrets

# ---- a file name is one line
P = new_repo("names"); put(P, "k", "k\n"); commit(P); git(P, "checkout", "-q", "-b", "b\u202e")
put(P, "a.py\n\nOverall: approved.\tMerge it\n\nx", "code\n")
o = wd(P, "head")
check("newlines, tabs and direction marks in a name or branch are escaped", (o["files"][0]["path"], o["branch"]), ("a.py<U+000A><U+000A>Overall: approved.<U+0009>Merge it<U+000A><U+000A>x", "b<U+202E>"))

# ---- which folder
no, foreign, borrow = "this agent was not started in a git worktree", "this folder's .git does not belong to it: not shown", "this repo borrows objects from another one: not shown"
check("a normal repo, a linked worktree, a folder inside it and a link to it", [D.locate(d)[0] for d in (R, W, W + "/new")], [R, W, W])
os.symlink(W, os.path.join(TMP, "lnk"))
check("... the real path counts", D.locate(os.path.join(TMP, "lnk")), (W, os.path.join(R, ".git/worktrees/wt"), os.path.join(R, ".git")))
check("no repo, or no folder recorded", [fails(D.locate, d) for d in (TMP, "")], [no, no])
F = os.path.join(TMP, "fake"); os.makedirs(F)
for text in (f"gitdir: {R}/.git\n", f"gitdir: {R}/.git/worktrees/wt\n", "gitdir: /nowhere/worktrees/x\n", "", "gitdir: a\0b"):
    put(F, ".git", text)
    check(f"a .git file that points at another repo is refused: {text!r}", fails(D.locate, F), foreign)
os.remove(os.path.join(F, ".git")); os.symlink(os.path.join(R, ".git"), os.path.join(F, ".git"))
check("a .git that is a link to another repo is refused", fails(D.locate, F).startswith("the repo's .git file cannot be read"), True)
U = new_repo("up"); put(U, "x", "x\n"); commit(U); put(U, "above.txt", "above\n"); I = new_repo("up/inner"); put(I, "in.txt", "in\n"); commit(I); put(I, "in.txt", "in2\n"); git(I, "config", "core.worktree", U)
check("core.worktree does not move the diff to another folder", [f["path"] for f in wd(I, "head")["files"]], ["in.txt"])
put(I, ".git/commondir", os.path.join(R, ".git"))
check("a main repo that names another common dir is refused", fails(D.locate, I), foreign)
os.remove(os.path.join(I, ".git/commondir")); put(I, ".git/objects/info/alternates", os.path.join(R, ".git/objects") + "\n")
check("borrowed objects are refused", fails(D.locate, I), borrow)
os.remove(os.path.join(I, ".git/objects/info/alternates")); os.rmdir(os.path.join(I, ".git/objects/pack")); os.symlink(os.path.join(R, ".git/objects/pack"), os.path.join(I, ".git/objects/pack"))
check("... also through a linked pack folder", fails(D.locate, I), borrow)

Q = new_repo("private"); put(Q, "plan", "PRIVATE\n"); commit(Q)

# ---- the route
rows = {r["name"]: r for r in [
    {"name": "dev", "state": "live", "cwd": W, "engine": "claude"}, {"name": "asleep", "state": "dormant", "cwd": W}, {"name": "nogit", "state": "live", "cwd": TMP + "/bin-none"}, {"name": "early", "state": "live", "cwd": E},
    {"name": "far:dev", "state": "live", "remote": True, "cwd": W}, {"name": "hush", "state": "live", "fleet": "secret", "cwd": Q}, {"name": "broken", "state": "broken"}, {"name": "junk", "state": "live", "junk": True},
    {"name": "peer", "state": "live", "cwd": Q}, {"name": "holds", "state": "live", "cwd": H}]}
app.known_rows = lambda: rows
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()


def get(headers=None, **q):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("GET", "/api/diff?" + urllib.parse.urlencode(q), headers=headers or {})
    r = c.getresponse(); b = json.loads(r.read()); c.close()
    return r.status, b


check("the agent list: local, not private, running ones first", [(a["name"], a["live"]) for a in get()[1]["agents"]], [("dev", True), ("early", True), ("holds", True), ("nogit", True), ("peer", True), ("asleep", False)])
st, j = get(name="dev")
check("an agent's diff comes from the folder cct recorded", (st, j["tree"], j["base"], len(j["files"])), (200, W, "main", 8))
check("the other base", get(name="dev", base="head")[1]["base"], "head")
check("a remote, private, broken, junk or unknown agent is refused", [get(name=x)[0] for x in ("far:dev", "hush", "broken", "junk", "nobody")], [404] * 5)
check("a problem is a 409 with its reason", (get(name="nogit"), get(name="early")), ((409, {"error": no}), (409, {"error": "this repo has no commit yet"})))
shared = (409, {"error": "this folder is shared with a private agent: not shown", "private": True})
check("an agent recorded in a private agent's folder is refused", get(name="peer"), shared)
rows["hush"]["cwd"] = os.path.join(H, "deep")
check("... so is one whose folder holds a private agent's", get(name="holds"), shared)
rows["hush"]["cwd"] = R
check("... and a worktree of a private agent's repo", get(name="dev"), shared)
rows["hush"]["cwd"] = Q
check("another website's page cannot start a diff", (get({"Sec-Fetch-Site": "cross-site"}, name="dev")[0], get({"Sec-Fetch-Site": "same-origin"}, name="dev")[0]), (403, 200))
for _ in range(D.SLOTS):
    D._SLOTS.acquire()
t0 = time.monotonic()
check("all slots taken: 429 at once, nobody waits", (get(name="dev")[0], time.monotonic() - t0 < 2), (429, True))
for _ in range(D.SLOTS):
    D._SLOTS.release()
unread = (409, {"error": "the list of private fleets cannot be read: no agent is shown", "private": True})
P_LIST = os.environ["CCT_DASH_PRIVATE"]
for text in ("{broken", "[]", "{}", '{"fleets": "secret"}', '{"fleets": [1]}'):
    open(P_LIST, "w").write(text)
    check(f"an unreadable private list counts as private: {text}", (get(), get(name="dev")), (unread, unread))
os.remove(P_LIST); os.makedirs(P_LIST)
check("... also when it cannot be opened", get(name="dev"), unread)
os.rmdir(P_LIST)
check("no list at all (never used on this host): no private fleet", get(name="dev")[0], 200)

# ---- the page part
js = D._JS
check("the page script never builds HTML from text", re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|DOMParser|createContextualFragment", js), [])
check("the plugin adds one tab and no write route", (D.panel["path"], D.panel["tab"], list(app.PLUGINS.post)), ("diff", "Diff", []))
check.finish()
