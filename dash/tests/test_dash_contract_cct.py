"""Contract test: the dash reads the engine's PUBLISHED surfaces (contracts/) exactly as production does.

Owner: cct-dashboard-dev. Fast, no network, no tmux: the ssh call behind the remote bridge is replaced by
the golden fixtures. Red here after an engine change = the fixture moved; adapt THIS app, never the engine.
"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "contracts"))
import gzip   # the remote helper's answers travel gzipped (the plain form is gone, D15)
import app
from check import check, load_fixture

fails = 0
def ok(label, got, want):
    global fails
    good = got == want
    fails += not good
    print(("ok   " if good else "FAIL ") + label, "" if good else f"-> {got!r} expected {want!r}")

# ── top-row: the remote bridge parses `cct top --json` rows of another host ─────────────────────
rows = load_fixture("top-row")
check(rows, "top-row")   # the fixture itself conforms (so a red below is the dash, not the fixture)
import json
def run(cmd, **kw):
    return types.SimpleNamespace(returncode=0, stdout=gzip.compress(json.dumps(rows).encode()), stderr="")
app.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
app._remote_hosts = lambda: ["host-b"]
out = {r["name"]: r for r in app._remote_rows_once()}
ok("every live/dormant row of the host becomes a host:name row", sorted(out), ["host-b:demo-app-codex-analyst", "host-b:demo-board-master", "host-b:demo-master"])
ok("kind live -> state live, dormant -> dormant", (out["host-b:demo-master"]["state"], out["host-b:demo-app-codex-analyst"]["state"]), ("live", "dormant"))
ok("top's pane verdict maps to the dash badge (cooking -> working)", out["host-b:demo-board-master"]["remote_state"], "working")
ok("rss_kb -> ram_mb only when known (absent, not None, when null)", (out["host-b:demo-master"].get("ram_mb"), "ram_mb" in out["host-b:demo-app-codex-analyst"]), (180, False))
ok("fleet / engine / account / cwd / tags ride through", tuple(out["host-b:demo-master"][k] for k in ("fleet", "engine", "account", "cwd", "tags")), ("demo-app", "claude", "b", "/home/user/Agent/demo-app", ["master"]))
ok("last_activity_epoch is the row's msg_ts", out["host-b:demo-master"]["msg_ts"], 1793912345.5)
ok("every remote row is marked remote", all(r["remote"] for r in out.values()), True)

# ── status-record: a remote host's record matches its host:name row by session_name ───────────────
rec = load_fixture("status-record")
check(rec, "status-record")
dv = app.declared_for("demo-dash", None, [rec], None)
ok("a remote record matches by session_name and keeps state/reason/waiting_on", (dv["src"], dv["state"], dv["waiting_on"], "Q:" in dv["reason"]), ("status-file", "waiting", "human", True))
task = load_fixture("status-record-task")
check(task, "status-record-task".split("-task")[0])
dv2 = app.declared_for("cct-architect", task["identifier"], [task], None)
ok("a record keyed by mapping uuid matches by identifier and carries the task", (dv2["state"], dv2["task"]), ("working", "RC2 gate"))

# ── fleet-report: the file key is a legal fleet name and the report has the v1 required keys ──────
rep = load_fixture("fleet-report")
check(rep, "fleet-report")
ok("the fleet tag is a legal report file stem", bool(app.FLEET_NAME_RE.fullmatch(rep["fleet"])), True)
ok("the dash clamps report states to its own enum", all(r["state"] in app.REPORT_STATES for r in rep["roadmap"]), True)

# ── send-exit-codes: the dash's rc verdicts agree with the engine's ladder ─────────────────────────
codes = {c["rc"]: c for c in load_fixture("send-exit-codes")["codes"]}
ok("rc 5 is never retried and rc 3 is the retryable class", (codes[5]["retry"], codes[3]["retry"]), (False, True))
ok("the dash knows every rc a SEND can return (rc 7 is `cct verify chain`'s, #59; rc 8 is held-by-inbound-gate, #129)", sorted(c for c, v in codes.items() if v.get("family", "send") == "send"), [0, 1, 2, 3, 4, 5, 6, 8, 9, 11, 12])
ok("rc 8 (held by the target's inbound gate, #129) is never retried and the dash labels it NOT delivered / held", (codes[8]["retry"], app.SEND_LABELS[8][0], app._REASONS[8], 8 in app.VERIFY_GRACE_S), (False, "bad", "held", True))

# ── inbox-item: the engine's typed items (#61) become Inbox cards; artifacts are the card's files ─────────
import tempfile
item = load_fixture("inbox-item")
check(item, "inbox-item")
d = tempfile.mkdtemp()
with open(os.path.join(d, item["id"] + ".json"), "w") as fh:
    json.dump(item, fh)
with open(os.path.join(d, "x.json"), "w") as fh:
    json.dump(load_fixture("inbox-item-answered"), fh)
os.environ["CCT_HOST"] = "contract-test-host"   # the fixture poster (host host-a) is a REMOTE agent from here, on any machine
ti = app.typed_items(1_800_000_000.0, d)
ok("an open item is one card keyed by its engine id; a closed one is not", sorted(ti), ["item:" + item["id"]])
card = ti["item:" + item["id"]]
ok("the card carries kind, poster (host:name, a remote poster), fleet, text and the artifacts as files", (card["kind"], card["name"], card["fleet"], card["text"], card["files"]), (item["kind"], item["host"] + ":" + item["from"], item["fleet"], item["text"], item["artifacts"]))
ok("every item kind the contract allows is one the dash orders", all(k in app._ITEM_KINDS for k in ("q", "review", "hard", "fyi")), True)

print("ALL OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
