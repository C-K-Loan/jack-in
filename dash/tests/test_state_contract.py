#!/usr/bin/env python3
"""The shape of /api/state is a contract with the page: app.wire_trim leaves out what index.html never reads and the copies of an agent's reason text, and the page (restoreState) puts `text`
back. Wire part: every value the page reads is the same from the trimmed body as from the full one, and state_payload() (inbox, apiv1: the phone) keeps everything. Browser part (Chromium,
fixture server): the page rendered from the trimmed body is the page rendered from the full one: cells, tooltips, fleet reports, search. Run: python3 tests/test_state_contract.py"""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import json, os, sys, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fixture

bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {str(got)[:300]}" + ("" if ok else f"  expected {str(want)[:300]}"))

base, app, stop = fixture.serve(extra=8)
rows = {r["name"]: r for r in app.CACHE["data"]["rows"]}

def status(name, state, reason, task=""):
    with open(f"{app.HOME}/.claude/agent-status/{name}.json", "w") as fh:
        json.dump({"session_name": name, "identifier": rows[name]["mapping_uuid"], "state": state, "reason": reason, "task": task, "updated_at": fixture.ISO(120)}, fh)

status("filler-000", "blocked", "HARD: kumquat broke | continuing: the mango docs | Q: which papaya? --on human", "")
status("filler-001", "blocked", "SOFT: waiting for guava", "a task beside the reason")
status("filler-002", "blocked", "only a blocker, no prefix")
status("filler-003", "working", "no task, one line of reason")
status("filler-004", "working", "reason with a segment | REVIEW: look at durian file:/home/user/alpha/plan.md", "lychee task")
status("filler-005", "some-odd-state", "a state the page does not know")
status("filler-006", "working", "")
status("filler-007", "idle", "first part | second part | Q: a feijoa question?")
os.makedirs(f"{app.HOME}/.claude/agent-summaries", exist_ok=True)
with open(f"{app.HOME}/.claude/agent-summaries/filler-003.json", "w") as fh:
    json.dump({"summary": "a summary of filler three", "model": "x/small", "updated_at": fixture.ISO(30)}, fh)
app.RING.append({"ts": fixture.ISO(5), "name": "filler-000", "old": "idle", "new": "working", "text": ""})

real_trim = app.wire_trim

def use(trim):
    app.wire_trim = trim
    app._SBODY["e"], app._SP["v"] = (None, None), None
    return urllib.request.urlopen(base + "/api/state", timeout=60).read()

full_body, body = use(lambda st: st), use(real_trim)
full, cut = json.loads(full_body), json.loads(body)
check("the trimmed body is smaller", len(body) < len(full_body), True)
check("the top-level keys are the same but the transition log", sorted(set(full) - set(cut)), ["ring"])
check("untouched sections are identical", [k for k in cut if k not in ("declared", "summaries", "fleet_reports", "inbox") and cut[k] != full[k]], [])

def page_reads(entry):
    """What index.html takes from one declared entry, after its restoreState."""
    d = dict(entry)
    d.setdefault("text", d.get("task") or d.get("reason") or "")
    out = {k: d.get(k) for k in ("src", "badge", "needs_human", "waiting_on", "stale", "overdue", "open_q", "text", "task", "reason", "updated_at", "updated_ts", "age_t", "working_on")}
    out["raw_state"] = None if d.get("badge") else d.get("raw_state")
    if d.get("badge") == "blocked":
        p = d.get("parsed") or {}
        out["blocked"] = (p.get("kind") or "", p.get("continuing") or "", p.get("blocker") or d.get("reason") or "")
    return out

check("every value the page reads from a declared entry is the same", [n for n in full["declared"] if page_reads(cut["declared"].get(n, {})) != page_reads(full["declared"][n])], [])
check("the same agents are declared, summarised and reported", [sorted(cut[k]) == sorted(full[k]) for k in ("declared", "summaries", "fleet_reports")], [True] * 3)
check("a summary keeps what the page reads", [(n, k) for n, s in full["summaries"].items() for k in ("summary", "updated_at", "model") if cut["summaries"][n].get(k) != s.get(k)], [])
check("a report row keeps everything but a ref that repeats its item", [(f, k) for f, r in full["fleet_reports"].items() for k in ("roadmap", "needs_human", "lanes")
                                                                      if [{**x, "ref": x.get("ref", x.get("item"))} for x in cut["fleet_reports"][f][k]] != [{**x, "ref": x.get("ref", x.get("item"))} for x in r[k]]], [])
d = cut["declared"]
check("the copies of the reason are gone", (d["filler-003"].get("text"), d["filler-003"].get("parsed"), d["filler-002"]["parsed"]), (None, None, {}))
kept = app.state_payload()["declared"]["filler-000"]
check("state_payload() (inbox, apiv1) keeps every field after a trimmed answer", (kept["parsed"]["qs"], bool(kept["text"]), bool(kept["uuid"])), (["which papaya?"], True, True))

odd = real_trim({"declared": {"reg": {"src": "registry", "state": "", "text": "role words", "reason": "", "task": ""}},
                 "fleet_reports": {"f": {"roadmap": [{"item": "a long item", "ref": "a long"}]}}})
check("a registry entry keeps its role text, and a ref that is not its item stays", (odd["declared"]["reg"]["text"], odd["fleet_reports"]["f"]["roadmap"][0]["ref"]), ("role words", "a long"))

COLLECT = """()=>{const out={};
 out.rows=rows.map(r=>[r.name,agentCell(r),workCell(r),workTip(r),summaryCell(r),summaryTip(r),stateCell(r),sname(r),String(needs(r)),lastActT(r)].join(" ~ "));
 out.fleets=[...new Set(rows.map(r=>r.fleet||""))].sort().map(f=>fleetReport(fleetStats(f,rows.filter(r=>(r.fleet||"")===f))));
 out.search=["kumquat","mango","papaya","guava","durian","lychee","feijoa","odd-state","blocked"].map(w=>{$("q").value=w;render();return w+":"+[...document.querySelectorAll("#tb tr.row")].length});
 $("q").value="";render();return out}"""

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip browser part: no playwright")
else:
    def rendered(browser, trim):
        app.wire_trim = trim
        app._SBODY["e"], app._SP["v"] = (None, None), None
        pg = browser.new_page(viewport={"width": 1500, "height": 900})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.clock.set_fixed_time(fixture.NOW * 1000)
        pg.goto(base + "/")
        pg.wait_for_function("document.querySelectorAll('#tb tr.row').length>0 && Object.keys(DECL).length>0 && Object.keys(FREP).length>0", timeout=30000)
        out = pg.evaluate(COLLECT)
        pg.close()
        return out, errors

    with sync_playwright() as p:
        b = p.chromium.launch()
        (a, ea), (c, ec) = rendered(b, lambda st: st), rendered(b, real_trim)
        b.close()
    check("no page errors", ea + ec, [])
    check("the test sees the rows it is about: searches by reason words find rows", [s for s in a["search"] if s.endswith(":0")], [])
    check("and a Blocked list with its parsed parts", any("continuing: the mango docs" in h for h in a["fleets"]), True)
    for k in a:
        check(f"the page renders the same {k}", [(x, y) for x, y in zip(a[k], c[k], strict=False) if x != y][:1] + [len(a[k]) - len(c[k])], [0])

app.wire_trim = real_trim
stop()
print(f"{bad} failure(s)")
sys.exit(1 if bad else 0)
