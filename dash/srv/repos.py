"""srv.repos: the fleet -> GitHub repo mapping (open PRs and issues via gh) and the read-only task store, dash refactor slice S4.

Moved verbatim out of app.py, which re-exports every name.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time

import reportdb
import smallstores
from srv.common import FLEET_NAME_RE, _json, _txt
from srv.config import HOME


# ---------------------------------------------------------------------------
# FLEET -> GITHUB REPO MAPPING (issue #117 C). ~/.cct/fleet-repos.json {"fleet": ["owner/repo", ...]} is written by the architect/the human by hand (same pattern as
# orgs.json; the dash NEVER writes it). The fleet profile shows that fleet's OPEN PRs and issues, fetched here via `gh` (argv list, no shell), cached; a missing
# mapping or any gh failure renders nothing, never an error.
# ---------------------------------------------------------------------------
FLEET_REPOS_FILE = smallstores.file_path(
    "fleet_repos", "CCT_DASH_FLEET_REPOS", f"{HOME}/.cct/fleet-repos.json"
)
REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")
GH_TTL_S, GH_FAIL_TTL_S, GH_LIMIT, GH_MAX_REPOS, GH_TIMEOUT_S = 120, 60, 30, 5, 15
_GH_CACHE: dict = {}  # repo -> (fetched_at, result-or-None)
_GH_LOCK = threading.Lock()


def load_fleet_repos():
    """{fleet: [repo, ...]} from the mapping file; invalid names/repos are skipped, a missing/odd file is {} (never an error)."""
    d = _json(FLEET_REPOS_FILE) if os.path.isfile(FLEET_REPOS_FILE) else None
    out = {}
    if isinstance(d, dict):
        for f, repos in d.items():
            if not (isinstance(f, str) and FLEET_NAME_RE.fullmatch(f) and isinstance(repos, list)):
                continue
            ok = [r for r in repos if isinstance(r, str) and REPO_RE.fullmatch(r)][:GH_MAX_REPOS]
            if ok:
                out[f] = list(dict.fromkeys(ok))
    return out


def _gh_json(args):
    r = subprocess.run(  # noqa: PLW1510 moved verbatim; returncode is checked by the caller
        [shutil.which("gh") or "gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT_S
    )
    if r.returncode != 0:
        raise RuntimeError("gh failed")
    d = json.loads(r.stdout or "[]")
    return d if isinstance(d, list) else []


def _gh_url(u):
    return u if isinstance(u, str) and u.startswith("https://github.com/") and len(u) < 300 else ""


def gh_items(repo, now=None):
    """Open PRs + issues of one repo ({"prs":[...], "issues":[...]}) or None when gh failed. Cached GH_TTL_S (failures GH_FAIL_TTL_S, so a broken gh is not hammered)."""
    now = now or time.time()
    with _GH_LOCK:
        hit = _GH_CACHE.get(repo)
        if hit and now - hit[0] < (GH_TTL_S if hit[1] is not None else GH_FAIL_TTL_S):
            return hit[1]
    try:
        prs = _gh_json(
            [
                "pr",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--limit",
                str(GH_LIMIT),
                "--json",
                "number,title,url,isDraft,author,updatedAt,reviewDecision",
            ]
        )
        iss = _gh_json(
            [
                "issue",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--limit",
                str(GH_LIMIT),
                "--json",
                "number,title,url,author,updatedAt,labels",
            ]
        )

        def pick(x, extra=()):
            if not (
                isinstance(x, dict) and isinstance(x.get("number"), int) and _gh_url(x.get("url"))
            ):
                return None
            au = x.get("author") if isinstance(x.get("author"), dict) else {}
            o = {
                "number": x["number"],
                "title": str(x.get("title") or "")[:200],
                "url": x["url"],
                "author": str(au.get("login") or "")[:60],
                "updated": str(x.get("updatedAt") or "")[:25],
            }
            for k in extra:
                o[k] = x.get(k)
            if "labels" in x:
                o["labels"] = [
                    str(l.get("name"))[:40]
                    for l in (x.get("labels") or [])
                    if isinstance(l, dict) and l.get("name")
                ][:6]
            return o

        res = {
            "prs": [o for o in (pick(x, ("isDraft", "reviewDecision")) for x in prs) if o],
            "issues": [o for o in (pick(x) for x in iss) if o],
        }
    except Exception:
        res = None
    with _GH_LOCK:
        _GH_CACHE[repo] = (now, res)
    return res


def fleet_repos_view(fleet, now=None):
    """The mapped repos of one fleet with their open PRs/issues; repos whose gh call failed are omitted (rendered as nothing)."""
    repos = load_fleet_repos().get(fleet) or []
    out = []
    for r in repos:
        it = gh_items(r, now)
        if it is not None:
            out.append({"repo": r, "url": f"https://github.com/{r}", **it})
    return {"fleet": fleet, "mapped": bool(repos), "repos": out}


# ---------------------------------------------------------------------------
# TASK STORE (issue #65): the `cct task` store (central DB `tasks` store, else ~/.cct/tasks/<project>.json), read-only. Distinct from the roadmap-based
# "open tasks" view (managers' reports): these are the typed task rows (status, priority, assignee, ref). #NN in a title/ref/note links to GitHub when
# the task's project is mapped to a repo in fleet-repos.json (project name = fleet name); otherwise the number stays plain text.
# ---------------------------------------------------------------------------
TASK_DIR = os.environ.get("CCT_DASH_TASKS", f"{HOME}/.cct/tasks")
TASK_MAX = 3000
_PR_REF = re.compile(r"(?:(?<![\w/])#|\b(?:PR|pull|issue)s?\s*#?)(\d{1,6})\b", re.I)


def _task_file_rows():
    out = []
    for path in sorted(glob.glob(f"{TASK_DIR}/*.json")):
        d = _json(path)
        if isinstance(d, dict) and isinstance(d.get("tasks"), list):
            out.extend(t for t in d["tasks"] if isinstance(t, dict))
    return out


def tasks_view():
    """{tasks:[...], projects:{project:{repo}}} for the dash Tasks view; a missing/odd store is an empty list, never an error."""
    rows = reportdb.task_rows()
    if rows is None:
        rows = _task_file_rows()
    repos = load_fleet_repos()
    out = []
    for t in rows[:TASK_MAX]:
        proj, tid = _txt(t.get("project"), 60), _txt(t.get("id"), 80)
        if not (proj and tid):
            continue
        hist = (
            [h for h in (t.get("history") or []) if isinstance(h, dict)]
            if isinstance(t.get("history"), list)
            else []
        )
        note = next((_txt(h.get("note"), 200) for h in reversed(hist) if h.get("note")), "")
        ref = _txt(t.get("ref"), 120)
        nums = list(
            dict.fromkeys(_PR_REF.findall(" ".join([_txt(t.get("title"), 200), ref, note])))
        )[:6]
        repo = (repos.get(proj) or [""])[0]
        out.append(
            {
                "id": tid,
                "project": proj,
                "title": _txt(t.get("title"), 200),
                "status": _txt(t.get("status"), 20),
                "priority": _txt(t.get("priority"), 20),
                "assigned": _txt(t.get("assigned_to"), 80),
                "ref": ref,
                "note": note,
                "desc": _txt(t.get("description"), 400),
                "created": _txt(t.get("created_at"), 25),
                "updated": _txt(t.get("updated_at"), 25),
                "closed": _txt(t.get("closed_at"), 25),
                "links": [
                    {"n": int(n), "url": f"https://github.com/{repo}/issues/{n}"} for n in nums
                ]
                if repo
                else [],
            }
        )
    return {"tasks": out, "total": len(rows)}
