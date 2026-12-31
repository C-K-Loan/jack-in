"""srv.reports: fleet reports, the roadmap ops digest and the /state page, dash refactor slice S4.

Moved verbatim out of app.py, which re-exports every name. CACHE, _RSTAT, ICON_LINKS and kick_view still live in app.py:
app hands them over through bind() once they exist (same objects, so `app.X = ...` patches reach this module through the facade).
"""

import calendar
import glob
import hashlib
import html
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse

import reportdb
from srv.common import FLEET_NAME_RE, _json, _txt
from srv.config import HOME, HUMAN_NAME
from srv.orgs import fleet_parent, fleet_subs_view, load_hidden_cfg
from srv.profile import _profile_value

CACHE = _RSTAT = ICON_LINKS = kick_view = None  # bound by app through bind()


def bind(**names):
    """Receive the app-resident names this module reads (CACHE, _RSTAT, ICON_LINKS, kick_view)."""
    globals().update(names)


# ---------------------------------------------------------------------------
# FLEET REPORTS (the fleet report spec): ~/.cct/fleet-reports/<fleet>.json, written only by the fleet's manager. Read-only here;
# every field is clamped and typed on the way in, so the page only ever sees plain strings/lists. A missing file is a legal state.
# ---------------------------------------------------------------------------
REPORT_DIR = os.environ.get("CCT_DASH_REPORTS", f"{HOME}/.cct/fleet-reports")
REPORT_STATES = ("queued", "active", "blocked", "done")
REPORT_STALE_S = 45 * 60


def _iso(v):
    try:
        if (
            isinstance(v, str) and len(v.strip()) == 10
        ):  # a date-only stamp (older verb output): midnight UTC
            return calendar.timegm(time.strptime(v.strip(), "%Y-%m-%d"))
        return (
            calendar.timegm(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
            if isinstance(v, str)
            else None
        )
    except ValueError:
        return None


def _item_id(item):
    """cct/fleetreport.py item_id(): the same 8 hex of the row text; a test pins the two together."""
    return hashlib.sha1(item.encode("utf-8")).hexdigest()[:8]


def _item_ref(raw, cap):
    """What `cct fleet-report set --needs-check/...` must be given to name this row: the text
    itself while it survives the cap whole, else `#<id>` of the UNSHORTENED text (a shortened
    text used to be quoted into the nudge and matched nothing)."""
    raw = raw.strip() if isinstance(raw, str) else ""
    return raw if len(raw) <= cap else "#" + _item_id(raw)


DB_SKIPPED = {"n": 0}  # fleet-report rows the last fleet_reports pass could not use (not JSON, not an object, no valid fleet, not schema v1): the page says so


def db_doc(body, need_fleet=True):
    """A stored report body as a dict with a valid `fleet` name (`need_fleet=False`: the caller already knows the fleet), or None (never raises): one bad row must not take the state payload down."""
    try:
        doc = json.loads(body)
    except (ValueError, TypeError):
        return None
    if (
        isinstance(doc, dict)
        and (not need_fleet or (isinstance(doc.get("fleet"), str) and FLEET_NAME_RE.fullmatch(doc["fleet"])))
        and isinstance(doc.get("host", ""), str)  # callers pass it on as the host name: a list/dict there raised downstream
    ):
        return doc
    return None


def clean_report(d, fleet, host):
    """A schema-v1 report as a safe plain dict, or None when it is not a v1 report object."""
    if not isinstance(d, dict) or d.get("v") != 1 or isinstance(d.get("v"), bool):
        return None
    dicts = lambda k, n: [
        x for x in (d.get(k) if isinstance(d.get(k), list) else []) if isinstance(x, dict)
    ][:n]
    return {
        "fleet": fleet,
        "host": host,
        "manager": _txt(d.get("manager"), 100),
        "ts": _iso(d.get("ts")),
        "cooking": _txt(d.get("cooking"), 160),
        "roadmap": [
            {
                "item": _txt(x.get("item"), 120),
                "ref": _item_ref(x.get("item"), 120),
                "state": x.get("state") if x.get("state") in REPORT_STATES else "queued",
                "note": _txt(x.get("note"), 160),
                "eta": _txt(x.get("eta"), 40),
                "why": _txt(x.get("why"), 200),
                "task": _txt(x.get("task"), 200),
                "since": _iso(x.get("since")),
                "checked": _iso(x.get("checked")) or _iso(x.get("since")),
                "answer_type": "yn" if x.get("answer_type") == "yn" else "",
                "agent": _txt(x.get("agent"), 100),
            }
            for x in dicts("roadmap", 20)
            if _txt(x.get("item"), 1)
        ],
        "lanes": [
            {
                "lane": _txt(x.get("lane"), 80),
                "agents": [
                    _txt(a, 100)
                    for a in (x.get("agents") if isinstance(x.get("agents"), list) else [])[:12]
                    if _txt(a, 1)
                ],
                "doing": _txt(x.get("doing"), 160),
                "since": _iso(x.get("since")),
            }
            for x in dicts("lanes", 12)
            if _txt(x.get("lane"), 1) or _txt(x.get("doing"), 1)
        ],
        "needs_human": [
            {
                "item": _txt(x.get("item"), 160),
                "ref": _item_ref(x.get("item"), 160),
                "why": _txt(x.get("why"), 200),
                "recommendation": _txt(x.get("recommendation"), 200),
                "since": _iso(x.get("since")),
                "checked": _iso(x.get("checked")) or _iso(x.get("since")),
                "blocks": _txt(x.get("blocks"), 160),
                "task": _txt(x.get("task"), 200),
                "answer_type": "yn" if x.get("answer_type") == "yn" else "",
                "agent": _txt(x.get("agent"), 100),
            }
            for x in dicts("needs_human" if "needs_human" in d else "needs_human", 20)
            if _txt(x.get("item"), 1)
        ],
    }


def fleet_reports(now, remote=None):
    """{fleet: report} from this machine's report dir and the remote hosts' (newest ts wins per fleet)."""
    out = {}

    def put(rep):
        if rep and (rep["fleet"] not in out or (rep["ts"] or 0) > (out[rep["fleet"]]["ts"] or 0)):
            out[rep["fleet"]] = rep

    database_rows = reportdb.rows()
    skipped = 0
    for body, seq in database_rows or []:
        doc = db_doc(body)
        rep = clean_report(doc, doc["fleet"], doc.get("host", "")) if doc else None
        if rep:
            rep["db_seq"] = seq
            put(rep)
        else:
            skipped += 1
    DB_SKIPPED["n"] = skipped
    for path in [] if database_rows is not None else glob.glob(f"{REPORT_DIR}/*.json"):
        stem = os.path.basename(path)[:-5]
        try:
            if FLEET_NAME_RE.fullmatch(stem) and os.path.getsize(path) <= 65536:
                put(clean_report(_json(path), stem, ""))
        except OSError:
            # silence is right: a report file that vanished or cannot be read is skipped
            pass
    for h, reps in (
        {}
        if database_rows is not None
        else ((remote if remote is not None else _RSTAT.get("reports")) or {})
    ).items():
        for stem, d in reps.items():
            if FLEET_NAME_RE.fullmatch(stem):
                put(clean_report(d, stem, h))
    for rep in out.values():
        rep["age_s"] = None if rep["ts"] is None else max(0, int(now - rep["ts"]))
        rep["stale"] = rep["age_s"] is None or rep["age_s"] > REPORT_STALE_S
    return out


def raw_report(fleet, now=None, remote=None):
    """(raw_doc, host) of the report the dashboard renders for `fleet` (same newest-ts-wins pick as fleet_reports), or None. Read-only; the original JSON, unclamped."""
    best = None

    def put(doc, host):
        nonlocal best
        rep = clean_report(doc, fleet, host)
        if rep and (best is None or (rep["ts"] or 0) > (best[0] or 0)):
            best = (rep["ts"], doc, host)

    db_rows = reportdb.rows()
    for body, _seq in db_rows or []:
        doc = db_doc(body)
        if doc and doc["fleet"] == fleet:
            put(doc, doc.get("host", ""))
    path = f"{REPORT_DIR}/{fleet}.json"
    if db_rows is None and FLEET_NAME_RE.fullmatch(fleet) and os.path.isfile(path):
        try:
            if os.path.getsize(path) <= 65536:
                put(_json(path), "")
        except OSError:
            # silence is right: a report file that vanished or cannot be read is skipped
            pass
    if db_rows is None:
        for h, reps in ((remote if remote is not None else _RSTAT.get("reports")) or {}).items():
            if fleet in reps:
                put(reps[fleet], h)
    return None if best is None else (best[1], best[2])


def raw_report_page(fleet, doc, host):
    """A readable, read-only HTML view of the raw fleet report JSON (stable URL /fleet/<name>/raw; /fleet/<name>/raw.json is the bare JSON)."""
    e = html.escape
    pretty = e(json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=False))
    where = f"host {e(host)}" if host else "this machine"
    return (
        f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>raw fleet report: {e(fleet)}</title>{ICON_LINKS}'
        "<style>body{background:#0b1210;color:#cfe;font:14px/1.5 ui-monospace,monospace;margin:0;padding:16px}a{color:#4cf}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101a17;border:1px solid #234;border-radius:8px;padding:12px}.s{color:#8a9}</style>"
        f'<p><a href="/fleet/{e(urllib.parse.quote(fleet))}">&larr; back to the {e(fleet)} profile</a> &middot; <a href="/fleet/{e(urllib.parse.quote(fleet))}/raw.json">raw JSON</a></p>'
        f'<h2>Raw fleet report: {e(fleet)}</h2><p class="s">read-only; the manager\'s report as stored on {where}, which the dashboard clamps and renders. Written only by the fleet manager via <code>cct fleet-report set</code>.</p><pre>{pretty}</pre>'
    )


# ---------------------------------------------------------------------------
# MASTER STATE PAGE (/state): ONE read-only page for "what is going on": the CCT digest on top (what went live in the last 7 days,
# what is in flight, what waits on the human) and every fleet's report card below. The digest is computed in a background thread (git + gh, each with a
# timeout) and cached, so a viewer never waits on them; the fleet cards come from fleet_reports() (cheap). Nothing here writes anything.
# ---------------------------------------------------------------------------
STATE_PROD = os.environ.get("CCT_DASH_PROD", f"{HOME}/Agent/cct/cct-prod")
STATE_REPO = _profile_value("CCT_DASH_REPO")  # "" = no GitHub panels (a fresh install has no repo)
STATE_TTL_S = 60
STATE_LIVE_DAYS = 7
_OPS = {"t": 0.0, "busy": False, "live": [], "prod": "", "live_total": 0, "prs": [], "warn": []}
_OPS_LOCK = threading.Lock()
_PR_TAIL_RE = re.compile(r"\(#(\d{1,6})\)\s*$")


def _ops_live():
    """Commits of the DEPLOYED tip (cct-prod's checked-out sha) made in the last STATE_LIVE_DAYS days: what went live, newest first. (Commit date, not the moment of the deploy.)"""
    r = subprocess.run(  # noqa: PLW1510 moved verbatim; returncode is checked by the caller
        ["git", "-C", STATE_PROD, "log", f"--since={STATE_LIVE_DAYS}.days.ago", "--format=%h%x1f%cI%x1f%s", "HEAD"],
        capture_output=True, text=True, timeout=20,
    )
    if r.returncode != 0:
        raise OSError(f"git log exited {r.returncode}")
    rows = []
    for ln in r.stdout.splitlines():
        p = ln.split("\x1f", 2)
        if len(p) == 3:
            m = _PR_TAIL_RE.search(p[2])
            rows.append({"sha": p[0][:12], "at": p[1][:25], "title": p[2][:200], "pr": int(m.group(1)) if m else None})
    head = subprocess.run(["git", "-C", STATE_PROD, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()  # noqa: PLW1510 moved verbatim; returncode is checked by the caller
    return rows, head[:12]


def _ci_of(rollup):
    states = []
    for c in rollup or []:
        if not isinstance(c, dict):
            continue
        v = str(c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        states.append(v)
    if not states:
        return "none"
    if any(v in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED") for v in states):
        return "fail"
    if all(v in ("SUCCESS", "NEUTRAL", "SKIPPED") for v in states):
        return "pass"
    return "pending"


def _ops_prs():
    if not STATE_REPO:
        return []
    r = subprocess.run(  # noqa: PLW1510 moved verbatim; returncode is checked by the caller
        ["gh", "pr", "list", "--repo", STATE_REPO, "--state", "open", "--limit", "40", "--json",
         "number,title,headRefName,isDraft,updatedAt,statusCheckRollup,reviewDecision"],
        capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        raise OSError(f"gh pr list exited {r.returncode}")
    out = []
    for x in json.loads(r.stdout or "[]"):
        if isinstance(x, dict) and isinstance(x.get("number"), int):
            out.append({
                "n": x["number"], "title": str(x.get("title") or "")[:200], "branch": str(x.get("headRefName") or "")[:100],
                "draft": bool(x.get("isDraft")), "updated": str(x.get("updatedAt") or "")[:25],
                "ci": _ci_of(x.get("statusCheckRollup")), "review": str(x.get("reviewDecision") or "")[:30],
            })
    return out


def _ops_refresh():
    warn, live_ok, prs_ok = [], False, False
    live, prod, total, prs = [], "", 0, []
    try:
        rows, prod = _ops_live()
        total, live, live_ok = len(rows), rows[:40], True
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        warn.append(f"what went live: unavailable ({type(e).__name__})")
    try:
        prs, prs_ok = _ops_prs(), True
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        warn.append(f"in flight: unavailable ({type(e).__name__})")
    with _OPS_LOCK:   # a part that failed keeps its last good value
        if live_ok:
            _OPS.update(live=live, prod=prod, live_total=total)
        if prs_ok:
            _OPS.update(prs=prs)
        _OPS.update(t=time.monotonic(), busy=False, warn=warn)


def _ops_view():
    with _OPS_LOCK:
        start = not _OPS["busy"] and (not _OPS["t"] or time.monotonic() - _OPS["t"] >= STATE_TTL_S)
        if start:
            _OPS["busy"] = True
        v = {k: _OPS[k] for k in ("live", "prod", "live_total", "prs", "warn")}
        v["loading"] = not _OPS["t"]
    if start:
        threading.Thread(target=_ops_refresh, daemon=True).start()
    return v


def unreported_fleets(rows, reps):
    """Fleets that have sessions (live or dormant) but no fleet report yet -> cards marked no_report, members listed (live first), so such a fleet is never invisible."""
    by, hid = {}, load_hidden_cfg()["fleets"]
    for r in rows or []:
        f = r.get("fleet") or ""
        if f and f not in reps and not f.startswith("~") and not fleet_parent(f) and not any(f.startswith(h[:-1]) if h.endswith("*") else f == h for h in hid):
            by.setdefault(f, []).append(r)
    cards = []
    for f, ms in by.items():
        ms.sort(key=lambda r: (r.get("state") != "live", r.get("name") or ""))
        mgr = next((r["name"] for r in ms if re.search(r"-(manager|master)$", r.get("name") or "")), "")
        live = sum(1 for r in ms if r.get("state") == "live")
        cards.append({
            "fleet": f, "manager": mgr, "host": "", "cooking": "", "ts": None, "age_s": None, "stale": False,
            "counts": {s: 0 for s in REPORT_STATES}, "needs": 0, "lanes": 0, "no_report": True,
            "live": live, "dormant": len(ms) - live, "kick": kick_view().get(f),
            "members": [{"name": r.get("name") or "", "state": "live" if r.get("state") == "live" else "dormant"} for r in ms[:12]],
        })
    return cards


def master_state(now, rows=None):
    """The /api/master-state body: the cached ops digest + one card per fleet report (+ one `no_report` card per fleet that has sessions but no report) + every open `needs_human` item, oldest first."""
    reps = fleet_reports(now)
    cards, waiting = [], []
    for name in sorted(reps):
        r = reps[name]
        counts = {s: 0 for s in REPORT_STATES}
        for it in r["roadmap"]:
            counts[it["state"]] = counts.get(it["state"], 0) + 1
        cards.append({
            "fleet": name, "manager": r["manager"], "host": r["host"], "cooking": r["cooking"], "ts": r["ts"], "age_s": r["age_s"],
            "stale": r["stale"], "counts": counts, "needs": len(r["needs_human"]), "lanes": len(r["lanes"]),
        })
        for n in r["needs_human"]:
            waiting.append({"fleet": name, "item": n["item"], "why": n["why"], "since": n["since"], "blocks": n["blocks"]})
    waiting.sort(key=lambda w: (w["since"] is None, w["since"] or 0))
    cards.sort(key=lambda c: (-c["needs"], c["stale"], c["fleet"]))
    rws = (CACHE.get("data") or {}).get("rows") if rows is None else rows
    cards += sorted(unreported_fleets(rws, reps), key=lambda c: c["fleet"])
    subs = fleet_subs_view(rws)
    for c in cards:
        if c["fleet"] in subs:
            c["subs"] = subs[c["fleet"]]
    return {"now": int(now), "ops": _ops_view(), "waiting": waiting[:60], "fleets": cards}


STATE_PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>CCT state</title><!--ICONS-->
<style>
:root{--bg:#0b1210;--card:#101a17;--line:#23332e;--fg:#cfe;--mut:#7a9a90;--acc:#4cf;--ok:#4c8;--warn:#fb4;--bad:#f66;color-scheme:dark}
@media(prefers-color-scheme:light){:root{--bg:#f6faf8;--card:#fff;--line:#d3e0db;--fg:#12231d;--mut:#5b7168;--acc:#0a6fb4;--ok:#127a46;--warn:#9a6700;--bad:#b3261e;color-scheme:light}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif;margin:0;padding:12px 16px 40px;max-width:1100px;margin-inline:auto}
a{color:var(--acc)}h1{font-size:20px;margin:6px 0}h2{font-size:15px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:22px 0 8px}
.top{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.s{color:var(--mut);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:0 0 8px}
.row{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}.row b{overflow-wrap:anywhere}.grow{flex:1;min-width:0}
.pill{font-size:12px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);white-space:nowrap}.pass{color:var(--ok)}.fail{color:var(--bad)}.pending,.stale{color:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:10px}.grid .card{margin:0}
.bar{height:6px;border-radius:3px;background:var(--acc);opacity:.55;margin-top:4px}details.card summary{cursor:pointer;list-style:none}details.card summary::-webkit-details-marker{display:none}.num{font-variant-numeric:tabular-nums;white-space:nowrap}.cook{margin:4px 0;overflow-wrap:anywhere}.links{display:flex;gap:14px;margin-top:6px;font-size:14px}.warn{color:var(--warn);margin:6px 0}
@media(max-width:600px){body{padding:10px 16px 40px}.links a{padding:6px 0}}
</style>
<div class="top"><h1>CCT state</h1><span class="s" id="upd">loading…</span><a href="/">dashboard</a></div>
<div id="warn"></div>
<h2>Waiting on __HU__ <span class="s" id="nw"></span></h2><div id="waiting"></div>
<h2>In flight <span class="s">open PRs; the pill is GitHub CI (the host-b gate verdict is not readable here)</span></h2><div id="flight"></div>
<h2>Went live <span class="s" id="livel"></span></h2><div id="live"></div>
<h2>Fleets</h2><div id="fleets" class="grid"></div>
<h2 id="disk-h">Disk <span class="s" id="diskl"></span></h2><div id="disk"></div><div id="diskf"></div><h2 id="proc-h">CPU and RAM <span class="s" id="procl"></span></h2><div id="procp"></div>
<script>
const $=id=>document.getElementById(id),E=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const age=s=>s==null?"never":s<90?s+" s":s<5400?Math.round(s/60)+" min":s<172800?Math.round(s/3600)+" h":Math.round(s/86400)+" d";
const HN0="__HUMAN_NAME__",HN=HN0.startsWith("__")?"":HN0;   // CCT_HUMAN_NAME, filled in by the server ("" = neutral wording)
const REPO=__REPO__,since=ts=>ts?age(Math.max(0,Math.floor(Date.now()/1000-ts))):"";
const pr=n=>`<a href="https://github.com/${REPO}/pull/${n}" target="_blank" rel="noopener noreferrer">#${n}</a>`;
function draw(j){
  $("upd").textContent="updated "+new Date().toLocaleTimeString();
  const o=j.ops;$("warn").innerHTML=(o.warn||[]).map(w=>`<div class="warn">${E(w)}</div>`).join("");
  $("nw").textContent=j.waiting.length?"("+j.waiting.length+")":"";
  $("waiting").innerHTML=j.waiting.length?j.waiting.map(w=>`<div class="card"><div class="row"><b class="grow">${E(w.item)}</b><a href="/fleet/${encodeURIComponent(w.fleet)}">${E(w.fleet)}</a><span class="s">${w.since?"waiting "+since(w.since):""}</span></div>${w.why?`<div class="s">${E(w.why)}</div>`:""}${w.blocks?`<div class="s">blocks: ${E(w.blocks)}</div>`:""}</div>`).join(""):`<div class="s">Nothing is waiting on you.</div>`;
  $("flight").innerHTML=o.prs.length?o.prs.map(p=>`<div class="card"><div class="row"><span>${pr(p.n)}</span><span class="grow">${E(p.title)}</span><span class="pill ${E(p.ci)}">CI ${E(p.ci)}</span>${p.draft?`<span class="pill">draft</span>`:""}${p.review?`<span class="pill">${E(p.review.toLowerCase())}</span>`:""}</div><div class="s">${E(p.branch)} · updated ${E(p.updated.replace("T"," ").slice(0,16))}</div></div>`).join(""):`<div class="s">${o.loading?"loading…":"No open PRs."}</div>`;
  $("livel").textContent=o.prod?`(deployed tip ${o.prod}; ${o.live_total} commit${o.live_total===1?"":"s"} in 7 days, by commit date)`:"";
  $("live").innerHTML=o.live.length?o.live.map(c=>`<div class="card"><div class="row"><span class="s">${E(c.at.replace("T"," ").slice(5,16))}</span><span class="grow">${E(c.title)}</span>${c.pr?pr(c.pr):""}<span class="s">${E(c.sha)}</span></div></div>`).join("")+(o.live_total>o.live.length?`<div class="s">…and ${o.live_total-o.live.length} older</div>`:""):`<div class="s">${o.loading?"loading…":"Nothing in the last 7 days."}</div>`;
  $("fleets").innerHTML=j.fleets.length?j.fleets.map(f=>{const c=f.counts,u=encodeURIComponent(f.fleet);if(f.no_report)return`<div class="card"><div class="row"><b class="grow">${E(f.fleet)}</b><span class="pill stale">no report</span></div><div class="s">no fleet report filed yet &middot; ${f.live} live &middot; ${f.dormant} dormant${f.manager?" &middot; "+E(f.manager):""}</div>${f.kick?`<div class="s${f.kick.state==="undelivered"||f.kick.state==="failed"?" warn":""}">${f.kick.state==="sent"||f.kick.state==="answered"?"manager nudged "+age(Math.max(0,Math.floor(Date.now()/1000-f.kick.t)))+" ago, no report yet":f.kick.state==="pending"?"nudge sent, not confirmed yet"+(f.kick.queued?" (queued behind a draft)":""):"nudge not delivered"}</div>`:""}<div class="cook s">${f.members.map(m=>E(m.name)+(m.state==="live"?"":" (dormant)")).join(", ")}</div><div class="links"><a href="/fleet/${u}">profile</a></div></div>`;return`<div class="card"><div class="row"><b class="grow">${E(f.fleet)}</b>${f.needs?`<span class="pill fail">${f.needs} need ${HN||"you"}</span>`:""}<span class="pill ${f.stale?"stale":""}">${f.age_s==null?"no timestamp":"updated "+age(f.age_s)+" ago"}</span></div><div class="s">${E(f.manager)}${f.host?" @ "+E(f.host):""}</div><div class="cook">${f.cooking?E(f.cooking):`<span class="s">no cooking line</span>`}</div><div class="s">${c.active||0} active · ${c.blocked||0} blocked · ${c.queued||0} queued · ${c.done||0} done · ${f.lanes} lane${f.lanes===1?"":"s"}</div>${(f.subs||[]).map(u=>`<div class="s">+ sub-fleet ${E(u.fleet)}: ${u.live} live, ${u.dormant} dormant (${u.members.map(m=>E(m.name)).join(", ")})</div>`).join("")}<div class="links"><a href="/fleet/${u}">profile</a><a href="/fleet/${u}/raw">raw report</a></div></div>`}).join(""):`<div class="s">No fleet has filed a report.</div>`}
const sz=b=>b>=1e12?(b/1e12).toFixed(2)+" TB":b>=1e9?(b/1e9).toFixed(1)+" GB":b>=1e6?(b/1e6).toFixed(0)+" MB":b>=1e3?(b/1e3).toFixed(0)+" kB":b+" B";
const OPEN=new Set();
function drawDisk(d){
  const hs=Object.entries(d.hosts||{});
  $("diskl").textContent=d.orgs.length?`(${sz(d.total)} in ~/Agent over ${hs.length} host${hs.length===1?"":"s"}; read-only, nothing is deleted)`:"";
  const mx=Math.max(1,...d.orgs.map(o=>o.bytes));
  $("disk").innerHTML=(d.orgs.length?d.orgs.map(o=>`<details class="card" data-k="${E(o.folder)}" ${OPEN.has(o.folder)?"open":""}><summary><div class="row"><b class="grow">${E(o.org)}${o.org!==o.folder?` <span class="s">~/Agent/${E(o.folder)}</span>`:""}</b><span class="num">${sz(o.bytes)}</span><span class="s">${Object.entries(o.hosts).map(([h,b])=>E(h)+" "+sz(b)).join(" · ")}</span><span class="s">measured ${o.age_s==null?"?":age(o.age_s)+" ago"}</span>${Object.entries(o.skipped||{}).map(([h,r])=>`<span class="s">${E(h)}: ${E(r)}</span>`).join("")}</div><div class="bar" style="width:${Math.max(1,Math.round(100*o.bytes/mx))}%"></div></summary>${o.junk_bytes?`<div class="row s"><span class="grow">of which junk (node_modules, venvs, caches, build output, .git objects): ${o.junk_count} folders</span><span class="num">${sz(o.junk_bytes)}</span></div>${o.junk_top.map(j=>`<div class="row s"><span class="grow">&nbsp;&nbsp;${E(j.p)}${Object.keys(o.hosts).length>1?" @ "+E(j.host):""}</span><span class="num">${sz(j.bytes)}</span></div>`).join("")}`:""}${o.projects.map(p=>`<div class="row s"><span class="grow">${E(p.name)}</span><span class="num">${sz(p.bytes)}</span>${Object.keys(p.hosts).length>1?`<span>${Object.entries(p.hosts).map(([h,b])=>E(h)+" "+sz(b)).join(" · ")}</span>`:""}</div>`).join("")}</details>`).join(""):`<div class="s">No measurement yet: the first org is walked within a minute of the dashboard starting (slowly, on purpose).</div>`)
   +hs.map(([h,x])=>`<div class="s">${E(h)}: ${x.last&&x.last.eps?`${x.last.eps} entries/s (cap ${x.last.rate}), ${x.last.cpu_pct}% of a core; `:""}${x.pass&&x.pass.at?`${x.last&&x.last.dirs!=null&&x.last.dirs_skipped?`${x.last.dirs} directories visited, ${x.last.dirs+x.last.dirs_skipped} without the junk rollup; `:""}last full pass ${age(x.pass.secs)}, finished ${age(Math.max(0,d.now-x.pass.at))} ago`:"first pass still running"}</div>`).join("");
  $("diskf").innerHTML=d.fleets.some(f=>f.bytes||f.unmeasured)?`<h2>Fleet size <span class="s">(distinct project folders of its agents' working directories)</span></h2>`+d.fleets.filter(f=>f.bytes||f.unmeasured).map(f=>`<div class="card"><div class="row"><b class="grow">${E(f.fleet)}</b><span class="num">${sz(f.bytes)}</span>${f.unmeasured?`<span class="s">${f.unmeasured} not measured yet</span>`:""}</div>${f.projects.slice(0,4).map(p=>`<div class="s">${E(p.name)}${p.host?" @ "+E(p.host):""} ${sz(p.bytes)}</div>`).join("")}</div>`).join(""):""}
const bsz=b=>b>=1e9?(b/1e9).toFixed(1)+" GB":b>=1e6?(b/1e6).toFixed(0)+" MB":(b/1e3).toFixed(0)+" kB";
function spark(h){if(!h||h.length<2)return"";const m=Math.max(0.01,...h.map(x=>x[1])),w=60,t=14;return`<svg width="${w}" height="${t}" viewBox="0 0 ${w} ${t}" aria-hidden="true"><polyline fill="none" stroke="currentColor" stroke-width="1" points="${h.map((x,i)=>(i*w/(h.length-1)).toFixed(1)+","+(t-1-(t-2)*x[1]/m).toFixed(1)).join(" ")}"/></svg>`}
function drawProc(p){
  if(!p||p.at==null){$("procl").textContent="";$("procp").innerHTML=`<div class="s">No sample yet (one every minute).</div>`;return}
  $("procl").textContent=`(${p.host}, sampled ${age(p.age_s)} ago; CPU is % of one core, ${p.ncpu} cores; RAM is summed RSS, shared pages counted per process)`;
  const gb=b=>b==null?"∞":(b/1073741824).toFixed(b>=10737418240?0:1)+"G";
  const cgline=n=>{const c=p.cg&&p.cg.orgs&&p.cg.orgs[n];if(!c)return"";
    const m=`mem ${gb(c.mem)}${c.mem_high!=null?" of "+gb(c.mem_high)+" high":""}${c.mem_max!=null?" / "+gb(c.mem_max)+" max":""}`;
    const t=`${c.pids==null?"?":c.pids}${c.pids_max!=null?"/"+c.pids_max:""} pids`;
    return`<div class="s" style="${c.near?"color:var(--bad,#c0392b);font-weight:600":""}">cgroup: ${m} · ${t}${c.cpu==null?"":" · "+c.cpu.toFixed(0)+"% cpu"}${c.near?" · NEAR ITS LIMIT":""}${c.high?` · throttled ${c.high}x`:""}${c.oom_kill?` · ${c.oom_kill} OOM kill${c.oom_kill>1?"s":""}`:""}</div>`};
  const row=(n,v,hist,extra="")=>`<div class="card"><div class="row"><b class="grow">${E(n)}</b><span class="num">${v.cpu==null?"…":v.cpu.toFixed(1)+"%"}</span><span class="num">${bsz(v.rss)}</span><span class="s">${v.procs} proc</span>${spark(hist)}</div>${v.top&&v.top.length?`<div class="s">mostly: ${v.top.map(t=>E(t.comm)+" "+(t.cpu==null?"…":t.cpu.toFixed(0)+"%")+" "+bsz(t.rss)+(t.procs>1?" ×"+t.procs:"")).join(" · ")}</div>`:""}</div>${extra}</div>`;
  const os_=Object.entries(p.orgs).sort((a,b)=>(b[1].cpu||0)-(a[1].cpu||0)||b[1].rss-a[1].rss);
  const fl=Object.entries(p.fleets).sort((a,b)=>(b[1].cpu||0)-(a[1].cpu||0)||b[1].rss-a[1].rss);
  const rem=Object.entries(p.remotes||{}).map(([h,x])=>{const o=Object.entries(x.orgs||{}).sort((a,b)=>(b[1].cpu||0)-(a[1].cpu||0)||b[1].rss-a[1].rss);
    return`<h2>${E(h)} <span class="s">${x.at==null?"no sample yet (taken while this page is open, one a minute)":`sampled ${age(x.age_s)} ago, ${x.ncpu} cores`}${x.err?` &middot; last attempt failed: ${E(x.err)}`:""}</span></h2>`+o.map(([n,v])=>row(n,v,(x.hist||{})[n])).join("")}).join("");
  const hg=p.cg&&p.cg.host?`<div class="s">cct.slice (host guard): mem ${gb(p.cg.host.mem)}${p.cg.host.mem_max!=null?" / "+gb(p.cg.host.mem_max)+" max":""} · ${p.cg.host.pids==null?"?":p.cg.host.pids} pids</div>`:"";
  $("procp").innerHTML=hg+os_.map(([n,v])=>row(n,v,p.hist[n],cgline(n))).join("")+(fl.length?`<h2>By fleet <span class="s">(through each agent's tmux pane)</span></h2>`+fl.map(([n,v])=>row(n,v,null)).join(""):"")+rem}
document.addEventListener("toggle",e=>{const d=e.target;if(d.dataset&&d.dataset.k){d.open?OPEN.add(d.dataset.k):OPEN.delete(d.dataset.k)}},true);
let busy=false;async function load(){if(busy)return;busy=true;try{const r=await fetch("/api/master-state",{cache:"no-store"});draw(await r.json());const q=await fetch("/api/disk",{cache:"no-store"});{const dj=await q.json();drawDisk(dj);drawProc(dj.proc)}}catch(e){$("upd").textContent="offline: "+e}busy=false}
load();setInterval(()=>{if(!document.hidden)load()},30000);document.addEventListener("visibilitychange",()=>{if(!document.hidden)load()});
</script></html>
"""


def state_page():
    return (
        STATE_PAGE.replace("<!--ICONS-->", ICON_LINKS)
        .replace("__REPO__", json.dumps(STATE_REPO))
        .replace("__HUMAN_NAME__", json.dumps(HUMAN_NAME)[1:-1].replace("<", "\\u003c"), 1)  # CCT_HUMAN_NAME in the page's script (js-escaped), as app.py does for the main page ...
        .replace("__HU__", html.escape(HUMAN_NAME or "you"))  # ... and in its markup (html-escaped); "" = the neutral wording
    )
