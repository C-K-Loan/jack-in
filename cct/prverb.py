"""`cct pr open|ready|status` over gh for this worktree's branch, and the PR cell of task rows.

PRs open as DRAFTS with their body read from a file. A repo whose Makefile has a `prepush:` target
keeps its rule: the body must carry that run's `prepush: GREEN <head sha>` line. Merging is not
offered here (the merge gate merges).

`<cct_dir>/pr-links.json` holds which task has which PR and the last state gh gave for it. A task is
linked by `cct pr open|status --task <id>`, or by a `ref` naming the PR (`github:owner/repo#N` or
its URL). Task rows refresh stale states in parallel, at most LOOKUPS per listing, each cut off
after LOOKUP_S; a failed lookup is remembered as long as an answer, so a broken gh is not hammered.
It keeps the last state and that state's stamp `at`, and marks the row `stale` with the reason.

gh uses its own login, or the token of CCT_GH_TOKEN_FILE (owner-only mode) /
CCT_GH_TOKEN_CMD. That token goes only into the gh child's GH_TOKEN and is never logged, stored or
echoed.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from . import gitsafe, privdirs
from .errors import failed, usage
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config

__all__ = ["annotate", "open_pr", "ready", "status"]

LOOKUP_S = 5.0  # one state lookup, and the token command
WRITE_S = 60.0  # gh pr create / edit / ready
TTL_S = 120.0
LOOKUPS = 12
TOKEN_MAX = 4096
_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", re.ASCII)
_REF_RE = re.compile(r"github:([\w.-]+/[\w.-]+)#(\d+)", re.ASCII)
_KEY_RE = re.compile(r"[\w.-]+/[\w.-]+#\d+", re.ASCII)
# GitHub token shapes and URL userinfo: a gh error line is stored and shown
_SECRET_RE = re.compile(r"gh[a-z]_\w+|github_pat_\w+|(?<=://)[^/\s]+(?=@)", re.ASCII)


def _run(
    argv: list[str], timeout: float, env: dict[str, str] | None = None
) -> tuple[bool, str, str]:
    """(ok, stdout, stderr) of argv, no shell; past `timeout` its whole process group is killed."""
    try:
        p = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except (OSError, ValueError) as e:
        return False, "", f"cannot run {argv[0]}: {type(e).__name__}"
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # our own child and the leader of its own group, not reaped yet
        os.killpg(p.pid, signal.SIGKILL)
        # a grandchild that left the group may keep the pipes open: do not wait for it
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.communicate(timeout=1.0)
        return False, "", f"{argv[0]} gave no answer within {timeout:g} s"
    return p.returncode == 0, out, err


def _file_token(path: str) -> str:
    """The token in a regular owner-only file of this user, else ''."""
    try:
        fd = os.open(os.path.expanduser(path), os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)  # of the opened file: what is checked is what is read
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return ""
        if stat.S_IMODE(st.st_mode) & 0o077:
            return ""
        return os.read(fd, TOKEN_MAX + 2).decode("utf-8", "replace")
    finally:
        os.close(fd)


def _token(cfg: Config) -> str | None:
    """The configured token; None = no source set (gh's own login); '' = the source gave none."""
    path, cmd = cfg.env.get("CCT_GH_TOKEN_FILE"), cfg.env.get("CCT_GH_TOKEN_CMD")
    if path:
        raw = _file_token(path)
    elif cmd:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = []
        ok, out, _ = _run(argv, LOOKUP_S) if argv else (False, "", "")
        raw = out if ok else ""
    else:
        return None
    tok = raw.strip()
    return tok if len(tok) <= TOKEN_MAX and all("!" <= c <= "~" for c in tok) else ""


class _Gh:
    """One verb's gh: the command, and the child env carrying the token if one is configured."""

    def __init__(self, cfg: Config) -> None:
        self.argv = shlex.split(cfg.env.get("CCT_GH") or "gh")
        self.token = _token(cfg)
        self.env = {"GH_TOKEN": self.token} if self.token else {}

    def run(self, args: list[str], timeout: float) -> tuple[bool, str, str]:
        if self.token == "":
            return False, "", "CCT_GH_TOKEN_FILE / CCT_GH_TOKEN_CMD gave no usable token"
        # gh starts git itself (`git status`, `git log`): keep the repo's config out of those too
        with gitsafe.shadow(os.getcwd()) as repo:
            env = {**(repo or {**gitsafe.clean_env(), "GIT_DIR": os.devnull}), **self.env}
            ok, out, err = _run([*self.argv, *args], timeout, env)
        if self.token:
            err = err.replace(self.token, "***")
        return ok, out, err

    def must(self, args: list[str], timeout: float = WRITE_S) -> str:
        ok, out, err = self.run(args, timeout)
        if not ok:
            raise failed(f"cct pr: gh pr {args[1]} failed: {err.strip()[:500]}")
        return out

    def view(
        self, target: list[str], timeout: float = LOOKUP_S
    ) -> tuple[dict[str, Any] | None, str]:
        """`gh pr view` of one PR as (cache row, ''), or (None, why gh cannot say)."""
        ok, out, err = self.run(
            ["pr", "view", *target, "--json", "number,state,isDraft,url,title"], timeout
        )
        if not ok:
            lines = err.strip().splitlines()
            return None, _SECRET_RE.sub("***", lines[0])[:160] if lines else "gh failed"
        row = _row(out)
        return row, "" if row else "gh gave an answer cct cannot read"


def _row(out: str) -> dict[str, Any] | None:
    try:
        d = json.loads(out)
        url = str(d["url"])
        state = str(d["state"]).upper()
        number = int(d["number"])
    except (ValueError, KeyError, TypeError):
        return None
    if not _URL_RE.fullmatch(url) or state not in ("OPEN", "MERGED", "CLOSED"):
        return None
    word = "draft" if state == "OPEN" and d.get("isDraft") else state.lower()
    return {"number": number, "state": word, "url": url, "title": str(d.get("title") or "")}


def _key(url: str) -> str:
    m = _URL_RE.fullmatch(url)
    return f"{m.group(1)}#{m.group(2)}" if m else ""


# ── the link and state store ────────────────────────────────────────────────
def _path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "pr-links.json")


def _load(cfg: Config) -> dict[str, dict[str, Any]]:
    d = read_json(_path(cfg))
    d = d if isinstance(d, dict) else {}
    return {k: dict(d[k]) if isinstance(d.get(k), dict) else {} for k in ("links", "prs")}


def _store(cfg: Config, prs: dict[str, dict[str, Any]], task: str = "", key: str = "") -> None:
    privdirs.makedirs(cfg.cct_dir)
    with locked(_path(cfg)):
        # the task links cannot be rebuilt: never write over a file that could not be read
        try:
            with open(_path(cfg), encoding="utf-8") as fh:
                json.load(fh)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            print(f"cct pr: {_path(cfg)} not updated: {type(e).__name__}", file=sys.stderr)
            return
        d = _load(cfg)
        d["prs"].update(prs)
        if task:
            d["links"][task] = key
        write_json_atomic(_path(cfg), d, indent=2)


def _remember(cfg: Config, row: dict[str, Any], task: str) -> None:
    key = _key(row["url"])
    _store(cfg, {key: {**row, "at": time.time()}}, task, key)


# ── git facts of the current worktree ───────────────────────────────────────
def _git(*args: str) -> str:
    with gitsafe.shadow(os.getcwd()) as env:
        ok, out, _ = _run(["git", *args], LOOKUP_S, env) if env else (False, "", "")
    return out.strip() if ok else ""


def _branch(branch: str) -> str:
    b = branch or _git("symbolic-ref", "--quiet", "--short", "HEAD")
    if not b or b.startswith("-"):
        raise usage("cct pr: no branch here (detached HEAD or not a repo): name one")
    return b


def _check_prepush(branch: str, body: str) -> None:
    """Refuse a body without the prepush line of the branch head, in a repo that has prepush."""
    root = _git("rev-parse", "--show-toplevel")
    try:
        with open(os.path.join(root, "Makefile"), encoding="utf-8", errors="replace") as fh:
            makefile = fh.read()
    except OSError:
        return
    if not root or not re.search(r"^prepush[ \t]*:", makefile, re.MULTILINE):
        return
    sha = _git("rev-parse", "--verify", f"{branch}^{{commit}}")
    if not sha or f"prepush: GREEN {sha}" not in body:
        raise usage(
            f"cct pr: the body lacks `prepush: GREEN {sha or '<head sha>'}`: run `make prepush` "
            "and put its last line in the body file"
        )


def _read_body(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            body = fh.read()
    except OSError as e:
        raise usage(f"cct pr: cannot read the body file {path}: {e.strerror}") from None
    if not body.strip():
        raise usage(f"cct pr: the body file {path} is empty")
    return body


# ── verbs ───────────────────────────────────────────────────────────────────
def open_pr(
    cfg: Config,
    branch: str = "",
    *,
    body_file: str,
    title: str = "",
    base: str = "",
    draft: bool = True,
    task: str = "",
) -> str:
    """Create the PR of `branch` (pushed already); returns its URL."""
    b = _branch(branch)
    _check_prepush(b, _read_body(body_file))
    title = title or _git("log", "-1", "--format=%s", b, "--")
    if not title:
        raise usage(f"cct pr open: no commit on {b} to take a title from: pass --title")
    args = ["pr", "create", "--head", b, "--title", title, "--body-file", body_file]
    args += ["--draft"] if draft else []
    args += ["--base", base] if base else []
    out = _Gh(cfg).must(args)
    m = _URL_RE.search(out)
    if not m:
        print("cct pr open: gh printed no PR URL; the task is not linked", file=sys.stderr)
        return out.strip()
    state = "draft" if draft else "open"
    _remember(
        cfg, {"number": int(m.group(2)), "state": state, "url": m.group(0), "title": title}, task
    )
    return m.group(0)


def ready(cfg: Config, branch: str = "", *, body_file: str = "") -> str:
    """Mark the branch's draft ready, after updating its body when a file is given."""
    b, gh = _branch(branch), _Gh(cfg)
    if body_file:
        _check_prepush(b, _read_body(body_file))
        gh.must(["pr", "edit", b, "--body-file", body_file])
    else:
        _check_prepush(b, gh.must(["pr", "view", b, "--json", "body", "-q", ".body"], LOOKUP_S))
    gh.must(["pr", "ready", b])
    row, _why = gh.view([b])
    if row:
        _remember(cfg, row, "")
    return b


def status(cfg: Config, branch: str = "", *, task: str = "") -> dict[str, Any]:
    """The branch's PR now (number, state, url, title); --task links it to that task."""
    b = _branch(branch)
    out = _Gh(cfg).must(["pr", "view", b, "--json", "number,state,isDraft,url,title"], LOOKUP_S)
    row = _row(out)
    if not row:
        raise failed("cct pr status: gh gave an answer cct cannot read")
    _remember(cfg, row, task)
    return row


# ── task rows ───────────────────────────────────────────────────────────────
def _task_key(links: dict[str, Any], task: dict[str, Any]) -> str:
    linked = links.get(str(task.get("id")))
    if linked and _KEY_RE.fullmatch(str(linked)):
        return str(linked)
    ref = str(task.get("ref") or "")
    m = _REF_RE.fullmatch(ref) or _URL_RE.fullmatch(ref)
    return f"{m.group(1)}#{m.group(2)}" if m else ""


def _refresh(cfg: Config, prs: dict[str, Any], keys: list[str]) -> None:
    """Ask gh for the stale ones of `keys`, oldest first; a merged PR is final."""
    now = time.time()

    def asked(k: str) -> float:  # the last answer or the last failure
        row = prs.get(k, {})
        return float(max(row.get("at", 0), row.get("tried", 0)))

    stale = [k for k in keys if prs.get(k, {}).get("state") != "merged" and now - asked(k) >= TTL_S]
    stale = sorted(stale, key=asked)[:LOOKUPS]
    if not stale:
        return
    gh = _Gh(cfg)

    def ask(key: str) -> tuple[dict[str, Any] | None, str]:
        repo, number = key.split("#")
        return gh.view([number, "-R", repo])

    with ThreadPoolExecutor(max_workers=len(stale)) as pool:
        got = dict(zip(stale, pool.map(ask, stale), strict=True))
    fresh = {}
    for k, (row, why) in got.items():
        if row:
            fresh[k] = {**row, "at": time.time()}
            continue
        # a failure keeps the last known state AND its stamp, and says since when it is stale
        old, failed_at = prs.get(k, {}), time.time()
        fresh[k] = {
            **old,
            "number": int(k.split("#")[1]),
            "tried": failed_at,
            "stale": why,
            "stale_since": old.get("stale_since") or old.get("at") or failed_at,
        }
    prs.update(fresh)
    # a store that cannot be written only costs the next listing a lookup
    with contextlib.suppress(OSError):
        _store(cfg, fresh)


def annotate(cfg: Config, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows, each one that has a PR carrying `pr`: {number, state ('' = unknown), url}.

    A PR whose last lookup failed also has `stale`: "stale since <time>: <reason>".
    """
    d = _load(cfg)
    keys = [_task_key(d["links"], t) for t in tasks]
    _refresh(cfg, d["prs"], list(dict.fromkeys(k for k in keys if k)))
    out = []
    for t, k in zip(tasks, keys, strict=True):
        row = d["prs"].get(k)
        if row and "number" in row:
            pr = {"number": row["number"], "state": row.get("state", ""), "url": row.get("url", "")}
            if row.get("stale"):
                since = time.strftime("%Y-%m-%d %H:%M", time.localtime(row.get("stale_since", 0)))
                pr["stale"] = f"stale since {since}: {row['stale']}"
            t = {**t, "pr": pr}  # noqa: PLW2901 -- a copy: the stored record stays as it is
        out.append(t)
    return out
