"""srv.orgs: orgs.json, hidden items, the org-assign store and org resolution, dash refactor slice S2.

Moved out of app.py, which re-exports every name. Orgs come from ONE source, ~/.cct/orgs.json (`load_orgs`): no org list, seed file or
external projects table is built in; with no file the dash shows the neutral default org.
"""

import json
import os
import re
import shutil
import subprocess

from srv.common import _ANS_LOCK, FLEET_NAME_RE, _json, _txt
from srv.config import HOME

DEFAULT_ORG = "default"  # the org of a row nothing places (also the only org when no orgs.json exists)


AGENT_ROOT = f"{HOME}/Agent"


ORGS_FILE = os.environ.get(
    "CCT_DASH_ORGS", f"{HOME}/.cct/orgs.json"
)  # {"v":1,"orgs":[{"org","mission","fleets":[...]}]}: two writers (architect, the human by hand)


_ORGS_C = {"sig": None, "v": []}


def load_orgs():
    """The org registry as safe plain data, [] when missing or unreadable. Unknown/odd entries are skipped, never an error; a fleet belongs to the first org naming it.
    Cached on the file's (inode, mtime, size): resolve_org asks once per row."""
    try:
        st = os.stat(ORGS_FILE)
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if sig is not None and _ORGS_C["sig"] == sig:
        return _ORGS_C["v"]
    d = _json(ORGS_FILE) if sig is not None else None
    out, seen = [], set()
    for o in ((d.get("orgs") if isinstance(d, dict) and d.get("v") == 1 else None) or [])[:50]:
        if not isinstance(o, dict) or not _txt(o.get("org"), 1):
            continue
        fl = []
        for f in (o.get("fleets") if isinstance(o.get("fleets"), list) else [])[:60]:
            if (
                isinstance(f, str)
                and (
                    f == ""
                    or FLEET_NAME_RE.fullmatch(f.rstrip("*"))
                    and f.count("*") <= 1
                    and "*" not in f[:-1]
                )
                and f not in seen
            ):
                seen.add(f)
                fl.append(f)
        pre = [
            _txt(x, 60)
            for x in (o.get("agent_prefixes") if isinstance(o.get("agent_prefixes"), list) else [])[
                :40
            ]
            if _txt(x, 1)
        ]  # fleet-less sessions whose name starts with one of these group under this org
        fp = {}  # sub-fleet -> parent fleet (same org): {"fleet_parents": {"<sub>": "<parent>"}}; a bad entry is skipped
        for k, v in (o.get("fleet_parents") if isinstance(o.get("fleet_parents"), dict) else {}).items():
            if isinstance(k, str) and isinstance(v, str) and k != v and k in fl and v in fl and len(fp) < 60:
                fp[k] = v
        out.append(
            {
                "org": _txt(o.get("org"), 60),
                "mission": _txt(o.get("mission"), 200),
                "fleets": fl,
                "agent_prefixes": pre,
                "fleet_parents": fp,
                "folder": _txt(o.get("folder"), 60),
            }
        )
    _ORGS_C["sig"], _ORGS_C["v"] = sig, out
    return out


def fleet_org(fleet):
    """The org orgs.json places `fleet` in, or "": an exact entry anywhere beats a `prefix*` entry; within each kind the first org naming it wins."""
    f = str(fleet or "").strip().lower()
    orgs = load_orgs()
    for o in orgs:
        if any(e.lower() == f for e in o["fleets"]):
            return o["org"]
    for o in orgs:
        if any(e.endswith("*") and f.startswith(e[:-1].lower()) for e in o["fleets"]):
            return o["org"]
    return ""


def require_fleet_on():
    """The dash half of CCT_REQUIRE_FLEET (core flag, shipped OFF): `cct set-fleet` and the sub-fleet data exist only where the core side is on."""
    return os.environ.get("CCT_REQUIRE_FLEET", "0") == "1"


def fleet_parent(fleet):
    """The parent fleet of a SUB-fleet (test/bench agents live in one; the parent's manager files the ONE report), else "". Reads orgs.json `fleet_parents`; one hop only (a parent that is
    itself a sub-fleet is not followed); "" while CCT_REQUIRE_FLEET is off."""
    if not require_fleet_on() or not fleet:
        return ""
    for o in load_orgs():
        p = o.get("fleet_parents", {}).get(fleet)
        if p and p not in o.get("fleet_parents", {}):
            return p
    return ""


def fleet_subs_view(rows):
    """{parent fleet: [{fleet, live, dormant, members[<=12]}]} for every sub-fleet that has sessions: the parent's report page shows them in one section."""
    out = {}
    by = {}
    for r in rows or []:
        f = r.get("fleet") or ""
        if f and fleet_parent(f):
            by.setdefault(f, []).append(r)
    for f, ms in sorted(by.items()):
        ms.sort(key=lambda r: (r.get("state") != "live", r.get("name") or ""))
        live = sum(1 for r in ms if r.get("state") == "live")
        out.setdefault(fleet_parent(f), []).append({"fleet": f, "live": live, "dormant": len(ms) - live, "members": [{"name": r.get("name") or "", "state": "live" if r.get("state") == "live" else "dormant"} for r in ms[:12]]})
    return out


ORGLESS = "@orgless"  # org value of the click-assign control meaning "in no org"


def set_org_assign(fleet, org):
    """Move ANY fleet to an existing org, or out of every org (org == ORGLESS), by click (#121). The dash never writes orgs.json or any overlay: this runs the
    engine's own verbs (`cct org add-fleet | move-fleet | remove-fleet`), which validate, enforce one-org-per-fleet and own the DB/file write. The change shows on the
    next state poll (load_orgs re-reads on mtime). Only a fleet LISTED by name has a current org here; one covered by a `prefix*` entry is added explicitly."""
    if not (
        isinstance(fleet, str) and FLEET_NAME_RE.fullmatch(fleet) and isinstance(org, str) and org
    ):
        return 400, {"ok": False, "error": "bad request"}
    orgs = load_orgs()
    if org != ORGLESS and org not in {o["org"] for o in orgs}:
        return 400, {
            "ok": False,
            "error": "unknown org (orgs are defined in ~/.cct/orgs.json; `cct org add` makes one)",
        }
    cur = next((o["org"] for o in orgs if fleet in o["fleets"]), "")
    if org == (cur or ORGLESS):
        return 200, {"ok": True, "unchanged": True}
    argv = (
        ["org", "remove-fleet", fleet]
        if org == ORGLESS
        else ["org", "move-fleet", fleet, org]
        if cur
        else ["org", "add-fleet", org, fleet]
    )
    try:
        r = subprocess.run(  # noqa: PLW1510  (moved verbatim; tests' fake run() may not take check=)
            [shutil.which("cct") or "cct", *argv], capture_output=True, text=True, timeout=40
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 503, {"ok": False, "error": f"could not run cct: {e}"}
    if r.returncode:
        return 409, {
            "ok": False,
            "error": ((r.stderr or r.stdout).strip().splitlines() or ["cct org failed"])[-1][:300],
        }
    _ORGS_C["sig"] = None  # re-read now: two writes inside one filesystem tick can look unchanged
    return 200, {"ok": True}


HIDDEN_FILE = os.environ.get(
    "CCT_DASH_HIDDEN", f"{HOME}/.cct/dash-hidden.json"
)  # CLICK-hides (dash-side): {"v":1,"hidden":["agent:<id>","fleet:<name>","org:<name>"]}; UI-only, nothing in cct changes
HIDDEN_KEY_RE = re.compile(r"(agent|fleet|org):[^\s\x00]{1,200}")
HIDDEN_MAX = 2000


def load_hidden():
    d = _json(HIDDEN_FILE) if os.path.isfile(HIDDEN_FILE) else None
    return [
        k
        for k in (
            d.get("hidden")
            if isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("hidden"), list)
            else []
        )
        if isinstance(k, str) and HIDDEN_KEY_RE.fullmatch(k)
    ][:HIDDEN_MAX]


def set_hidden(mode, key):
    """hide/unhide one agent, fleet or org by click. Cosmetic only; the orgs.json hidden block is a separate, architect-owned source."""
    if (
        mode not in ("hide", "unhide")
        or not isinstance(key, str)
        or not HIDDEN_KEY_RE.fullmatch(key)
    ):
        return 400, {"ok": False, "error": "bad request"}
    with _ANS_LOCK:
        cur = load_hidden()
        if mode == "hide" and key not in cur:
            if len(cur) >= HIDDEN_MAX:
                return 409, {"ok": False, "error": "too many hidden items"}
            cur.append(key)
        elif mode == "unhide":
            cur = [k for k in cur if k != key]
        os.makedirs(os.path.dirname(HIDDEN_FILE) or ".", mode=0o700, exist_ok=True)
        tmp = f"{HIDDEN_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"v": 1, "hidden": cur}, fh)
        os.replace(tmp, HIDDEN_FILE)
    return 200, {"ok": True, "hidden": cur}


def load_hidden_cfg():
    """The top-level "hidden" block of orgs.json (spec s9): {"fleets": [...], "agent_prefixes": [...]}, read-only config with ONE writer (the architect).
    Fleet entries are EXACT names; a trailing * makes one an explicit prefix glob (architect ruling). Agent entries match session-name prefixes. Odd entries are skipped."""
    d = _json(ORGS_FILE) if os.path.isfile(ORGS_FILE) else None
    h = (
        d.get("hidden")
        if isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("hidden"), dict)
        else {}
    )
    pick = lambda k: [
        x.strip()[:100]
        for x in (h.get(k) if isinstance(h.get(k), list) else [])[:200]
        if isinstance(x, str) and x.strip()
    ]
    return {"fleets": pick("fleets"), "agent_prefixes": pick("agent_prefixes")}


def canon_org(v):
    """The orgs.json spelling of org name `v` (case-insensitive), or None."""
    key = str(v or "").strip().lower()
    return next((o["org"] for o in load_orgs() if o["org"].lower() == key), None)


def folder_org(cwd):
    """The org whose orgs.json `folder` contains `cwd` (`<root>/<folder>/...`), or None."""
    cwd = str(cwd or "")
    for o in load_orgs():
        fo = o.get("folder") or ""
        if fo and cwd.startswith(f"{AGENT_ROOT}/{fo}/"):
            return o["org"]
    return None


def resolve_org(row):
    """-> (org, source, detail): tag `org:<name>` > the org folder the cwd sits in > the org orgs.json places the fleet in > DEFAULT_ORG.
    Never invents a value outside the orgs.json org names (plus the default)."""
    ignored = ""
    for t in row.get("tags") or []:
        if str(t).lower().startswith("org:"):
            o = canon_org(str(t)[4:])
            if o:
                return o, "tag", f"explicit tag {t}"
            ignored = f" (ignored invalid tag {t})"
    o = folder_org(row.get("cwd"))
    if o:
        return o, "folder", f"cwd in the {o} folder (orgs.json)"
    fleet = str(row.get("fleet") or "").strip()
    if fleet:
        org = fleet_org(fleet)
        if org:
            return org, "fleet", f"fleet {fleet} -> {org} (orgs.json)"
    return DEFAULT_ORG, "default", f"no tag, folder or fleet match; default {DEFAULT_ORG}{ignored}"
