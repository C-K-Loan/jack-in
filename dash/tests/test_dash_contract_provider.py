"""Contract test, dash as PROVIDER: GET /api/sessions rows keep the shape swarm-board pins (contracts/schemas/dash-sessions-row.json).
Owner: cct-dashboard-dev. Runs the REAL producer (app.collect() over a throwaway mapping dir with null-field, unreadable and remote rows) and validates every
row plus the {generated, counts, rows} envelope. Red = the dash changed a promised key: fix the producer, or bump contracts VERSION and tell
board-app-master. Fast, no tmux/network/model. Schema lookup: ../../contracts (monorepo) else ../contracts-pending (dev tree)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, urllib.request
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
C = next(p for p in (os.path.join(D, "..", "contracts"), os.path.join(D, "contracts-pending")) if os.path.isdir(p))
sys.path.insert(0, C)
from check import check, load_fixture

fails = 0
def ok(label, got, want):
    global fails
    good = got == want
    fails += not good
    print(("ok   " if good else "FAIL ") + label, "" if good else f"-> {got!r} expected {want!r}")

def conforms(rows):
    try:
        check(rows, "dash-sessions-row"); return True
    except Exception as e:
        print("     ", e); return False

ok("the golden fixture conforms (so a red below is the dash, not the fixture)", conforms(load_fixture("dash-sessions-row")), True)
# the REAL producer: collect() over a throwaway mapping dir (one normal, one with null fields, one unreadable) + an injected remote row with nulls
import tempfile
import app
md = tempfile.mkdtemp()
json.dump({"tmux_name": "good", "cwd": "/tmp/x", "uuid": "6e015ce1-9fa6-4ed9-870c-5d4b13ba89c8", "engine": "claude", "fleet": "f", "account": "a", "tags": ["master"], "role": "manager", "started_at": 1}, open(md + "/good.json", "w"))
json.dump({"tmux_name": "nulls", "cwd": None, "uuid": None, "engine": None, "fleet": None, "account": None, "cct_uuid": None}, open(md + "/nulls.json", "w"))
open(md + "/broken.json", "w").write("{not json")
# Archive moves can be interrupted after either store write. Both markers suppress rows.
json.dump({"tmux_name": "retiring", "uuid": "archived-a", "archive": {"state": "archived"}}, open(md + "/retiring.json", "w"))
json.dump({"tmux_name": "retiring-v2", "uuid": "archived-b"}, open(md + "/retiring-v2.json", "w"))
os.makedirs(md + "/ids")
json.dump({"name": "retiring-v2", "cct_uuid": "retiring-id", "archive": {"state": "archived"}}, open(md + "/ids/retiring-id.json", "w"))
os.makedirs(md + "/archive")
json.dump({"tmux_name": "archived", "archive": {"state": "archived"}}, open(md + "/archive/archived.json", "w"))
app.MAP_DIR = md
app.tmux_sessions = lambda: {}
app.ram_by_pid = lambda: ({}, {})
app.transcript_index = lambda: {}
app._REMOTE["rows"] = [{"name": "host-b:nulls", "engine": "claude", "cwd": None, "cct_uuid": None, "fleet": None, "account": None, "model": None, "remote": True, "state": "live"}]
d = app.collect()
ok("envelope: generated int, counts object, rows list", (isinstance(d["generated"], int), isinstance(d["counts"], dict), isinstance(d["rows"], list)), (True, True, True))
ok("collect() produced the normal, null-field, unreadable and remote rows", sorted(r["name"] for r in d["rows"]), ["broken", "good", "host-b:nulls", "nulls"])
ok("EVERY produced row conforms to dash-sessions-row", conforms(d["rows"]), True)
# the join swarm-board does: any of the four uuids, then acct-or-account
by = {}
for r in d["rows"]:
    for k in ("mapping_uuid", "cct_uuid", "v2_uuid", "live_uuid"):
        if r.get(k):
            by.setdefault(r[k], r)
ok("rows are joinable by uuid (at least one local row carries one)", len(by) > 0, True)
g = next(r for r in d["rows"] if r["name"] == "good")
ok("acct-or-account gives the mapping's account when no session runs; the uuid join finds the row", ((g.get("acct") or g["account"]), by.get(g["mapping_uuid"], {}).get("name")), ("a", "good"))
ok("the role `cct role` recorded reaches the row; none recorded reads as empty", [r["role"] for r in d["rows"] if r["name"] in ("good", "nulls")], ["manager", ""])
print("ALL OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
