#!/usr/bin/env python3
"""/api/prompt serves the shipped role sheet (etc/roles/cct-agent.md), else the dashboard prompt file; with neither readable it answers 200 with empty text, not an error."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, tempfile, threading
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, ok, extra=""):
    global bad
    ok = bool(ok); bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:500])
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
def get():
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20); c.request("GET", "/api/prompt"); r = c.getresponse(); b = r.read(); c.close(); return r.status, json.loads(b)
st, j = get()
check("this tree: the shipped role sheet is served", st == 200 and j["path"].endswith(os.path.join("etc", "roles", "cct-agent.md")) and j["text"].startswith("# cct cheat sheet"), (st, j))
tmp = tempfile.mkdtemp(prefix="prompt-route-")
app.SHEET_MD, app.PROMPT_MD = os.path.join(tmp, "sheet.md"), os.path.join(tmp, "prompt.md")
with open(app.SHEET_MD, "w") as f: f.write("the sheet\n")
with open(app.PROMPT_MD, "w") as f: f.write("- REPORTS rule: short\n")
st, j = get()
check("both files there: the sheet wins", st == 200 and j == {"path": app.SHEET_MD, "text": "the sheet\n"}, (st, j))
os.remove(app.SHEET_MD)
st, j = get()
check("no sheet: the prompt file is served", st == 200 and j == {"path": app.PROMPT_MD, "text": "- REPORTS rule: short\n"}, (st, j))
os.remove(app.PROMPT_MD)
st, j = get()
check("both missing: 200 with empty text", st == 200 and j == {"path": app.SHEET_MD, "text": ""}, (st, j))
os.mkdir(app.SHEET_MD)
st, j = get()
check("unreadable (a folder in its place): still 200 with empty text", st == 200 and j["text"] == "", (st, j))
srv.shutdown()
sys.exit(1 if bad else 0)
