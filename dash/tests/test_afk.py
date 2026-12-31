#!/usr/bin/env python3
"""AFK broadcast: who is eligible, what is sent, who may ask. Nothing real is sent. Run: python3 tests/test_afk.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import _t
import os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
check = _t.checker("gw", width=70, want_default=False)
now = 1_800_000_000
R = lambda n, **k: {"name": n, "state": "live", "fleet": "", "msg_ts": now - 60, **k}
rows = [R("a-manager", fleet="a"), R("a-dev", fleet="a"), R("b-master", msg_ts=now - 5 * 3600), R("c-lead", fleet="c", mapping_uuid="u1"), R("c-dev", fleet="c"),
        R("d-manager", state="dormant"), R("host-b2:e-manager", remote=True), R("f-manager", msg_ts=None), R("g-lead", fleet="g", mapping_uuid="u2", remote=True)]
c = app.afk_candidates(rows, {"u1", "u2"}, now)
check("eligible managers", [(x["name"], x["active"]) for x in c], [("a-manager", True), ("c-lead", True), ("host-b2:e-manager", True), ("b-master", False), ("f-manager", False)])
check("no activity info is not 'active'", [x["idle_s"] for x in c if x["name"] == "f-manager"], [None])
tmp = tempfile.mkdtemp(); app.AFK_FILE = os.path.join(tmp, "afk.json"); app.FAVS_FILE = os.path.join(tmp, "f.json"); open(app.FAVS_FILE, "w").write('{"favs": ["u1", "u2"]}')
sent = []
def fake(n, t, now_, human, park, device=None):
    sent.append((n, t, now_, human, park)); return 200, {"ok": n != "c-lead", "label": "ok" if n != "c-lead" else "boom", "rc": 0}
app.data = lambda: {"rows": rows}
check("not from a browser: refused", app.afk_api({"mode": "send", "names": ["a-manager"], "text": "x"}, False, fake)[0], 403)
check("nothing sent on preview", (app.afk_api({"mode": "preview"}, True, fake)[1]["recipients"][0]["name"], sent), ("a-manager", []))
code, res = app.afk_api({"mode": "send", "names": ["a-manager", "c-lead", "a-dev", "d-manager", "a-manager"], "text": "hello"}, True, fake)
check("only eligible names, deduped, plain human send", sorted((n, h, p, nw) for n, _, nw, h, p in sent), [("a-manager", True, False, False), ("c-lead", True, False, False)])
check("per-name results; failures not recorded as sent", (res["sent"], res["results"]["c-lead"]["ok"]), (["a-manager"], False))
check("last broadcast stored", app._json(app.AFK_FILE)["names"], ["a-manager"])
check("empty selection refused", app.afk_api({"mode": "send", "names": ["zzz"], "text": "x"}, True, fake)[0], 400)
check("text names the constraint carve-out", "token or cost constraint" in app.AFK_TEXT and "reversible" in app.AFK_TEXT, True)
print("\nall passed" if not check.bad else f"\n{check.bad} FAILED"); sys.exit(1 if check.bad else 0)
