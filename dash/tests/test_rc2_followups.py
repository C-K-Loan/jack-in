"""RC2 follow-ups (dash owner review): (1) the build id changes with the per-boot token, so a tab opened before a restart reloads instead of
POSTing a dead token; (2) a write invalidates the memoised /api/state, so the reload right after an answer does not show the answered item open;
(3) an inbox item's review root is its mapping row's cwd. Fixture instance, no real cct."""
import _bootstrap  # isolate the host profile/DB before importing the app
import hashlib, json, os, re, sys, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fixture
base, app, stop = fixture.serve()
fails = 0
def check(label, got, want):
    global fails
    ok = got == want; fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")
try:
    check("BUILD covers the token (a restart changes it even when index.html is unchanged)", app.BUILD, hashlib.sha1((app._HTML_RAW + app.DASH_TOKEN).encode()).hexdigest()[:10])
    html = urllib.request.urlopen(base + "/").read().decode()
    tok = re.search(r'DASH_TOKEN="([0-9a-f]+)"', html).group(1)
    st = lambda: json.load(urllib.request.urlopen(base + "/api/state"))
    s = st()
    open_ids = [i["id"] for i in s["inbox"]["items"] if i["status"] == "open"]
    check("fixture has open inbox items", bool(open_ids), True)
    r = urllib.request.Request(base + "/api/answer", json.dumps({"mode": "mark", "ids": [open_ids[0]]}).encode(), {"Content-Type": "application/json", "X-Dash": tok, "Origin": base})
    check("mark accepted", json.load(urllib.request.urlopen(r)).get("ok"), True)
    check("the very next /api/state (inside the memo window) no longer lists it open", any(i["id"] == open_ids[0] and i["status"] == "open" for i in st()["inbox"]["items"]), False)
    app.CACHE["data"] = {"rows": [{"name": "cwdagent", "cwd": "/srv/proj/x"}, {"name": "r:x", "cwd": "/etc", "remote": True}]}
    check("review root cwd comes from the mapping row; remote/unknown give ''", (app._row_cwd("cwdagent"), app._row_cwd("r:x"), app._row_cwd("nope")), ("/srv/proj/x", "", ""))
finally:
    stop()
print("ALL OK" if not fails else f"{fails} FAILED"); sys.exit(1 if fails else 0)
