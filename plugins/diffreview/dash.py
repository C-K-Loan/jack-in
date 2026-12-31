"""The `diffreview` plugin's dash side: an agent's worktree diff, read-only (opt-in tab "Diff").

GET /api/diff                          -> {agents}: the local agents that may be reviewed
GET /api/diff?name=<agent>[&base=head] -> {uuid, files, tree, ...}: that agent's changes since it left main, or since its last commit
There is no write route: review.js composes ONE message from the human's comments and posts it to the core /api/send.

What the agent controls is untrusted:
  * which folder: only the cwd cct recorded for the agent counts, never its transcript. `locate` finds the repo itself (no core.worktree) and
    accepts a git dir only inside the tree or as a linked worktree that the main repo confirms; nothing that touches a private agent's folder.
  * .git/config: core.fsmonitor, filter.*.clean, diff.*.textconv and friends name commands git would run as the dash user (a way out of a
    sandbox). The real repo is only asked for ref names; everything that looks at files runs in a throwaway git dir with OUR config, a copy
    of the index, and the repo's objects as an alternate. Nothing is ever written into the agent's repo.
  * sizes: one deadline for the whole request, a cap on every file copied, no waiting for a free slot (429).
  * names: hidden characters, newlines and tabs in a path or branch are shown as <U+000A>, so a name is always one line.
Files whose name says they hold a secret are listed, never read out. `app` is the dash module: known_rows is its own.
"""

import fnmatch
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import urllib.parse

import private

DEADLINE_S = 20       # for one whole request, all git commands together
SLOTS = 3             # diffs running at once; one more is a 429, nobody waits
OUT_MAX = 3_000_000   # bytes of diff read from git; the rest is cut and said so
BIG_FILE = "1m"       # a larger file is shown as binary
FILE_LINES = 3000     # diff lines sent per file
LINE_MAX = 1000       # characters per line
UNTRACKED_MAX = 300   # new files not yet added to git
REFS_MAX = 20         # main/master refs looked at
INDEX_MAX = 64 << 20  # bytes of the agent's index file copied; the other files: 1 MB
_SLOTS = threading.BoundedSemaphore(SLOTS)
# names (any part of the path, any case) that say "secret": listed, content never read out
_SECRET = (".env*", "*.env", "*.pem", "*key*", "*credential*", "*secret*", "*password*", "*passwd*", "id_*", ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass",
           "*.p12", "*.pfx", "*.jks", "*.kdbx", "*.gpg", ".ssh", ".aws", ".gnupg", ".docker", ".kube", "token", "*.token", "*_token")
_HERE = os.path.dirname(os.path.abspath(__file__))
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# control, zero-width and bidi characters: shown as <U+202E>, so code cannot look like something it is not
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff]")
_RAW = re.compile("[\ud800-\udfff]")   # bytes that are not UTF-8, as surrogateescape keeps them
_ESC = re.compile(rb"\\([0-7]{3}|.)", re.S)
_ESC_CH = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}
_MAINS = ("refs/heads/main", "refs/heads/master", "refs/remotes/*/main", "refs/remotes/*/master")


class DiffError(Exception):
    """A reason the human can read. `private`: the page must also drop what it kept of this repo."""

    def __init__(self, why, private=False):
        super().__init__(why)
        self.private = private


def _clean(s):
    """`s` for the page and for a message: hidden characters visible, undecodable bytes as U+FFFD."""
    return _HIDDEN.sub(lambda m: f"<U+{ord(m.group()):04X}>", _RAW.sub("\ufffd", s))


def _label(s):
    """A path, branch or folder for the page and for a message: always one line."""
    return _clean(s).replace("\n", "<U+000A>").replace("\t", "<U+0009>")


def _is_secret(path):
    return any(fnmatch.fnmatchcase(part, pat) for part in path.lower().split("/") for pat in _SECRET)


def _env(**more):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "none", **more}


class Git:
    """Git commands in one folder that share one deadline."""

    def __init__(self, tree, seconds):
        self.tree, self.end = tree, time.monotonic() + seconds

    def run(self, args, env):
        """(rc, stdout, cut); at most OUT_MAX bytes are read."""
        left = self.end - time.monotonic()
        if left <= 0:
            raise DiffError("the diff took too long and was stopped")
        try:
            p = subprocess.Popen(["git", *args], cwd=self.tree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise DiffError(f"git could not start: {e.strerror}") from None
        late = []
        timer = threading.Timer(left, lambda: (late.append(1), p.kill()))
        timer.start()
        try:
            out = p.stdout.read(OUT_MAX + 1)
            cut = len(out) > OUT_MAX
            if cut:
                p.kill()
            rc = p.wait()
        finally:
            timer.cancel()
            p.stdout.close()
        if late:
            raise DiffError("the diff took too long and was stopped")
        return rc, out[:OUT_MAX].decode("utf-8", "surrogateescape"), cut

    def ask(self, args, env):
        """The stripped stdout, or '' when the command failed."""
        rc, out, _ = self.run(args, env)
        return out.strip() if rc == 0 else ""


def _read(path, cap):
    """(bytes, stat) of a plain file, or (None, None) when there is none. A link, a pipe or a file over `cap` is refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        raise DiffError(f"the repo's {os.path.basename(path)} file cannot be read: {e.strerror}") from None
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            raise DiffError(f"the repo's {os.path.basename(path)} file is not a plain file or is too large")
        return fh.read(cap), st


def _pointer(path, base):
    """The real path a one-line git link file names ("gitdir: X" or "X", relative to `base`), or ''."""
    line = os.fsdecode(_read(path, 1 << 16)[0] or b"").strip().removeprefix("gitdir: ")
    return os.path.realpath(os.path.join(base, line)) if line and "\0" not in line else ""


def _links(folder):
    with os.scandir(folder) as it:
        return any(e.is_symlink() for e in it)


def locate(cwd):
    """(tree, git dir, common dir) of the repo around `cwd`, all real paths, found without asking git: its config could name another folder."""
    tree = os.path.realpath(cwd) if cwd else "/"
    while not os.path.lexists(os.path.join(tree, ".git")):
        if tree == os.path.dirname(tree):
            raise DiffError("this agent was not started in a git worktree")
        tree = os.path.dirname(tree)
    dot = os.path.join(tree, ".git")
    if os.path.isdir(dot) and not os.path.islink(dot):
        gitdir = common = dot
        real = not os.path.lexists(os.path.join(dot, "commondir"))
    else:   # a linked worktree: the main repo must name this very folder, else any .git file could point at any repo
        gitdir = _pointer(dot, tree)
        common = os.path.dirname(os.path.dirname(gitdir))
        real = (os.path.basename(os.path.dirname(gitdir)) == "worktrees" and _pointer(os.path.join(gitdir, "commondir"), gitdir) == common
                and _pointer(os.path.join(gitdir, "gitdir"), gitdir) == dot)
    objects = os.path.join(common, "objects")
    if not real or not os.path.isdir(objects):
        raise DiffError("this folder's .git does not belong to it: not shown")
    if os.path.islink(objects) or _links(objects) or os.path.lexists(os.path.join(objects, "info/alternates")) or _links(os.path.join(objects, "pack")):
        raise DiffError("this repo borrows objects from another one: not shown")
    return tree, gitdir, common


def _shadow(tmp, git, gitdir, common):
    """Fill `tmp` as a git dir over the tree's files and objects -> (its env, the real repo's env, head sha, branch)."""
    theirs = _env(GIT_DIR=gitdir)
    head = git.ask(["rev-parse", "HEAD", "--abbrev-ref", "HEAD"], theirs).split("\n")
    if len(head) != 2:
        raise DiffError("this repo has no commit yet")
    for d in ("objects/info", "refs", "info"):
        os.makedirs(os.path.join(tmp, d))
    fmt = "sha256" if len(head[0]) == 64 else "sha1"
    for name, text in (
        ("HEAD", "ref: refs/heads/none\n"),
        ("objects/info/alternates", os.path.join(common, "objects") + "\n"),
        ("config", f"[core]\n\trepositoryformatversion = 1\n\tbigFileThreshold = {BIG_FILE}\n\tquotePath = false\n[extensions]\n\tobjectFormat = {fmt}\n"),
    ):
        with open(os.path.join(tmp, name), "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(text)
    for src, name, cap in ((gitdir, "index", INDEX_MAX), (common, "shallow", 1 << 20), (common, "info/exclude", 1 << 20)):
        data, st = _read(os.path.join(src, name), cap)
        if data is not None:
            dst = os.path.join(tmp, name)
            with open(dst, "wb") as fh:
                fh.write(data)
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))   # git compares the index's own mtime with the files': a fresh one would hide edits
    ours = _env(GIT_DIR=tmp, GIT_WORK_TREE=git.tree, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return ours, theirs, head[0], head[1]


def _fork_point(git, ours, theirs, head):
    """(sha, ref name) where HEAD left the nearest main/master, local or remote; (head, '') when there is none."""
    best = None
    for ln in git.ask(["for-each-ref", f"--count={REFS_MAX}", "--format=%(objectname) %(refname)", *_MAINS], theirs).split("\n"):
        sha, _, ref = ln.partition(" ")
        ahead = git.ask(["rev-list", "--count", f"{sha}..{head}"], ours) if ref else ""
        if ahead and (best is None or int(ahead) < best[0]):
            best = (int(ahead), sha, ref)
    base = git.ask(["merge-base", best[1], head], ours) if best else ""
    return (base, best[2].split("/", 2)[2]) if base else (head, "")


def _add_untracked(tmp, git, ours):
    """Mark the new files in the COPIED index, so the diff shows them -> how many were left out."""
    _, out, _ = git.run(["ls-files", "--others", "--exclude-standard", "-z"], ours)
    names = [n for n in out.split("\0") if n and not n.endswith("/")]   # "dir/" is a nested repo
    rc = 0
    if names:
        lst = os.path.join(tmp, "new-files")
        with open(lst, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("\0".join(names[:UNTRACKED_MAX]))
        rc, _, _ = git.run(["--literal-pathspecs", "add", "--intent-to-add", "--ignore-errors", f"--pathspec-from-file={lst}", "--pathspec-file-nul"], ours)
    return len(names) if rc > 1 else max(0, len(names) - UNTRACKED_MAX)   # above 1: git gave up (a file vanished meanwhile)


_DIFF = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=dirty", "-M"]
_STATUS = {"A": "added", "D": "deleted", "R": "renamed"}


def _secrets(git, ours, since):
    """The changed files not to read out -> (page entries, raw paths). A rename counts when either of its names does."""
    rc, out, cut = git.run([*_DIFF, "--name-status", "-z", since, "--"], ours)
    if rc != 0 or cut:
        raise DiffError("the list of changed files could not be read")
    words, files, raw = iter(out.split("\0")), [], []
    for status in words:
        names = [next(words) for _ in range(2 if status[:1] == "R" else 1 if status else 0)]
        if any(_is_secret(n) for n in names):
            raw += names
            files.append({**_file(names[-1]), "old_path": _label(names[0]) if len(names) == 2 else "", "status": _STATUS.get(status[0], "modified"), "secret": True})
    return files, raw


def _name(raw):
    """A path as git's headers print it: maybe C-quoted, maybe with a trailing tab."""
    raw = raw.rstrip("\t")
    if raw[:1] == '"':
        b = _ESC.sub(lambda m: bytes([int(m[1], 8) & 255]) if len(m[1]) == 3 else _ESC_CH.get(m[1], m[1]), raw[1:-1].encode("utf-8", "surrogateescape"))
        raw = b.decode("utf-8", "replace")
    return raw


def _header(f, ln):
    """One line between `diff --git` and the first hunk."""
    if ln.startswith("new file"):
        f["status"] = "added"
    elif ln.startswith("deleted file"):
        f["status"] = "deleted"
    elif ln.startswith("rename from "):
        f["status"], f["old_path"] = "renamed", _label(_name(ln[12:]))
    elif ln.startswith("rename to "):
        f["path"] = _label(_name(ln[10:]))
    elif ln.startswith(("old mode ", "new mode ")):
        f["mode"] = (f["mode"] + " -> " + ln[9:]).removeprefix(" -> ")
    elif ln.startswith("Binary "):
        f["binary"] = True


def _file(path):
    return {"path": _label(path), "old_path": "", "status": "modified", "mode": "", "binary": False, "secret": False, "add": 0, "del": 0, "cut": 0, "hunks": []}


def parse(text):
    """`git diff` output -> the files, each with hunks of [kind, old line, new line, text]."""
    files, f, old, new, old_left, new_left, sent = [], None, 0, 0, 0, 0, 0
    for ln in text.split("\n"):
        kind = ln[:1]
        if not kind:   # the end of the output: git prints an empty context line as " "
            continue
        if old_left > 0 or new_left > 0 or (kind == "\\" and f and f["hunks"]):
            row = [kind, old if kind in " -" else 0, new if kind in " +" else 0, _clean(ln[1:LINE_MAX + 1]) + ("..." if len(ln) > LINE_MAX + 1 else "")]
            if kind in " -":
                old, old_left = old + 1, old_left - 1
            if kind in " +":
                new, new_left = new + 1, new_left - 1
            f["add"] += kind == "+"
            f["del"] += kind == "-"
            sent += 1
            if sent > FILE_LINES:
                f["cut"] += 1
            else:
                f["hunks"][-1]["lines"].append(row)
        elif ln.startswith("diff --git "):
            half = ln[11:]
            f, sent = _file(_name(half[: len(half) // 2]).removeprefix("a/")), 0   # "a/X b/X"; a rename's own lines correct it
            files.append(f)
        elif m := _HUNK.match(ln):
            old, new = int(m[1]), int(m[3])
            old_left, new_left = int(m[2] or 1), int(m[4] or 1)
            f["hunks"].append({"head": _clean(ln[:300]), "lines": []})
        else:
            _header(f, ln)
    return files


def worktree_diff(place, base):
    """What changed in the tree of `place` (from `locate`) since `base` ("main": where the branch left main; "head": the last commit), new files included."""
    tree, gitdir, common = place
    git = Git(tree, DEADLINE_S)
    with tempfile.TemporaryDirectory(prefix="cct-diff-") as tmp:
        ours, theirs, head, branch = _shadow(tmp, git, gitdir, common)
        since, ref = _fork_point(git, ours, theirs, head) if base == "main" else (head, "")
        skipped = _add_untracked(tmp, git, ours)
        hidden, raw = _secrets(git, ours, since)
        rc, out, cut = git.run([*_DIFF, "-U3", since, "--", ".", *(f":(exclude,literal){n}" for n in raw)], ours)
    if rc != 0 and not cut:
        raise DiffError("git diff failed")
    shown = [f for f in parse(out) if not _is_secret(f["path"] + "/" + f["old_path"])]   # again: a file may have changed between the two calls
    return {"tree": _label(tree), "head": head[:12], "branch": _label(branch), "since": since[:12], "ref": _label(ref), "files": hidden + shown, "cut": cut, "untracked_left_out": skipped}


def _private_fleets():
    """The private fleets. dash/private.py reads a broken list as empty; where file content is shown, a list that cannot be read stops everything."""
    try:
        with open(private.path(), encoding="utf-8") as fh:
            got = json.load(fh)["fleets"]
    except FileNotFoundError:
        return set()   # `cct org set-private` was never used on this host
    except (OSError, ValueError, KeyError, TypeError):
        got = None
    if not isinstance(got, list) or not all(isinstance(f, str) for f in got):
        raise DiffError("the list of private fleets cannot be read: no agent is shown", private=True)
    return set(got)


def _reviewable(row, secret):
    return not row.get("remote") and not row.get("junk") and str(row.get("fleet") or "") not in secret and row.get("state") in ("live", "dormant")


def _overlap(a, b):
    return os.path.commonpath([a, b]) in (a, b)


def _check_private(place, rows, secret):
    """Refuse a tree, git dir or repo that lies in, or holds, the folder of a private agent."""
    for r in rows.values():
        if str(r.get("fleet") or "") in secret and not r.get("remote") and str(r.get("cwd") or "").startswith("/"):
            folder = os.path.realpath(r["cwd"])
            if any(_overlap(p, folder) for p in place):
                raise DiffError("this folder is shared with a private agent: not shown", private=True)


def diff(app, h):
    if h.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        return 403, {"error": "only the dashboard's own page may ask for this"}
    q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query).items()}
    rows, name, base = app.known_rows(), q.get("name", ""), "head" if q.get("base") == "head" else "main"
    if not _SLOTS.acquire(blocking=False):
        return 429, {"error": "other diffs are being read: try again in a moment"}
    try:
        secret = _private_fleets()
        ok = {n: r for n, r in rows.items() if _reviewable(r, secret)}
        if not name:
            return 200, {"agents": sorted(({"name": n, "live": r["state"] == "live"} for n, r in ok.items()), key=lambda a: (not a["live"], a["name"]))}
        if name not in ok:
            return 404, {"error": "no local agent of that name to review (agents on other hosts and private fleets are not shown)", "private": True}
        place = locate(str(ok[name].get("cwd") or ""))
        _check_private(place, rows, secret)
        uid = str(ok[name].get("cct_uuid") or ok[name].get("mapping_uuid") or "")   # which agent this is: a name can be used again
        return 200, {"name": name, "uuid": uid, "base": base, **worktree_diff(place, base)}
    except DiffError as e:
        return 409, {"error": str(e), **({"private": True} if e.private else {})}
    finally:
        _SLOTS.release()


get_routes = {"/api/diff": diff}
with open(os.path.join(_HERE, "review.js"), encoding="utf-8") as _f:
    _JS = _f.read()
panel = {"path": "diff", "tab": "Diff", "script": _JS, "html": '<div id="dr-root" class="prof"></div>'}
