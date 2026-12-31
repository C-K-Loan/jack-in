#!/usr/bin/env python3
"""inbox_sync says whether the store changed without dumping it twice: its answer must equal the old one (two sorted dumps of the store) on 600 random rounds that reach every
lifecycle step, and /api/state must hold the same with a private fleet in the sandbox, whichever way the change is found. Run: python3 tests/test_inbox_sync_changed.py"""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import json, os, random, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fixture
import _check
from _check import check
home, rows = fixture.build_home(10)
app = fixture.install(home, rows)
from srv import inbox
assert os.path.realpath(inbox.ANS_FILE).startswith(os.path.realpath(tempfile.gettempdir()) + "/"), inbox.ANS_FILE   # never the real store
new_sync, seen = inbox.inbox_sync, {True: 0, False: 0}
def old_answer(store, *a, **k):
    before = json.dumps(store, sort_keys=True)
    got = new_sync(store, *a, **k)
    return got, json.dumps(store, sort_keys=True) != before
R, NOW, store, wrong = random.Random(5), 1_800_000_000, {}, []
def item(i):
    return {"name": f"a{i}", "host": R.choice(["", "", "far"]) if i % 4 == 0 else "", "uuid": f"u{i}", "kind": R.choice(["q", "review"]) if i % 5 == 0 else "q", "text": f"t{i}",
            "state": R.choice(["waiting", "waiting", "waiting", "blocked"]), "files": R.choice([["f"], ("f",)]), "age_s": R.randrange(99)}
live = {}
for n in range(600):
    NOW += R.choice([5, 5, 5, inbox.INBOX_KEEP_S // 3])
    if R.random() < 0.5:   # else the same items again: nothing may be reported
        live = {f"i{i}": item(i) for i in range(12) if R.random() < 0.7}
    for rec in store.values():   # what the human does between two rounds
        if R.random() < 0.03:
            rec.update(R.choice([{"status": "answered", "answered_at": NOW}, {"status": "snoozed", "snooze_until": NOW + 6}, {"status": "dismissed", "resolved_at": NOW}]))
    got, want = old_answer(store, live, NOW, R.random() < 0.8, R.choice([(), {"far"}]))
    seen[want] += 1
    if got is not want:
        wrong.append((n, got, want))
check("600 random rounds: the same answer as two dumps of the store", not wrong, wrong[:3])
check("... with both answers well represented", min(seen.values()) > 50, seen)
fleets = sorted({r["fleet"] for r in app.known_rows().values() if r.get("fleet")})
os.environ["CCT_DASH_PRIVATE"] = os.path.join(home, "private-fleets.json")
with open(os.environ["CCT_DASH_PRIVATE"], "w") as fh:
    json.dump({"v": 1, "fleets": fleets[:1]}, fh)
new_cwd = inbox._row_cwd
def old_cwd(name, local=None):   # the lookup before: every row, for every item
    w = next((os.path.realpath(r.get("cwd") or "/") for r in app.CACHE["data"]["rows"] if r.get("name") == name and not r.get("remote")), "")
    return w if w.count("/") >= 3 and w != inbox.HOME else ""
names = [r["name"] for r in app.CACHE["data"]["rows"]] + ["nobody"]
check("every row's project folder: the same as one search per name", [new_cwd(n, inbox._local_rows()) for n in names] == [old_cwd(n) for n in names])
def state(sync, cwd=new_cwd):
    inbox.inbox_sync, inbox._row_cwd = sync, cwd
    app._SP["t"], app._SP["v"] = 0.0, None
    st = app.timestamp_ages(app.state_payload(), 0)
    return {k: v for k, v in json.loads(json.dumps(st)).items() if k not in ("generated", "state_t")}
def shape(x):   # every value but the clocks (they move between two builds)
    if isinstance(x, dict):
        return {k: shape(v) for k, v in x.items() if not (isinstance(v, (int, float)) and not isinstance(v, bool))}
    return [shape(v) for v in x] if isinstance(x, list) else x
state(new_sync)   # the first build fills the store
a, b = state(lambda *x, **k: old_answer(*x, **k)[1], old_cwd), state(new_sync)
check("/api/state with a private fleet: the same either way", shape(a) == shape(b), [k for k in a if shape(a[k]) != shape(b.get(k))])
check("... with inbox items in it", len(b["inbox"]["items"]) > 0, len(b["inbox"]["items"]))
print("\nall passed" if not _check.bad else f"\n{_check.bad} FAILED"); sys.exit(1 if _check.bad else 0)
