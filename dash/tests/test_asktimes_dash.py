#!/usr/bin/env python3
"""The dash's half of cct/asktimes.py: an ask is `sent` when it is in the body of a page's /api/state poll (never for a curl, a hidden
row or a write that failed), and `answered` by the human on a yes/no, a reply or an archive of a needs row. No browser."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import http.client, http.server, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DIR"] = tempfile.mkdtemp(prefix="asktimes-")
import app

bad = 0


def check(label, ok, extra=""):
    global bad
    ok = bool(ok)
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:400])


log, cfg = app._asktimes()
for key in ("q-open", "q-gone", "q-curl"):
    log.raised(cfg, key, "q", ("web-a",), "web")
log.raised(cfg, log.need_key("web", "sign it"), "needs", ("web-a",), "web")
log.raised(cfg, log.need_key("web", "hidden"), "needs", ("web-a",), "web")


def sent(key):
    return log.fold(cfg)[key][-1]["sent"] is not None


payload = {
    "generated": 1.0,
    "inbox": {"items": [{"item_id": "q-open", "status": "open"}, {"item_id": "q-gone", "status": "gone"}, {"status": "open"}]},
    "fleet_reports": {"web": {"needs_human": [{"item": "sign it"}], "needs_archived": [{"item": "hidden"}]}},
}
app.state_payload = lambda: dict(payload)
app.note_viewer = lambda *a, **k: None
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def get(**h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/api/state", headers=h)
    r = c.getresponse()
    r.read()
    c.close()
    return r.status


PAGE = {"User-Agent": "Mozilla/5.0", "X-Viewer-Idle": "3"}
check("a curl poll is served and logs nothing", get() == 200 and not sent("q-open"))
check("a browser UA without the page's header logs nothing", get(**{"User-Agent": "Mozilla/5.0"}) == 200 and not sent("q-open"))
def until(ok, secs=10.0):
    """The dash writes the `sent` mark AFTER the body went out, so the client may read the log first: wait for it."""
    end = time.monotonic() + secs
    while not ok() and time.monotonic() < end:
        time.sleep(0.05)
    return ok()


check("the page's poll marks what is in the body as sent", get(**PAGE) == 200 and until(lambda: sent("q-open") and sent(log.need_key("web", "sign it"))))
check("an item not open, and an archived row, are not sent", not sent("q-gone") and not sent(log.need_key("web", "hidden")))
size = os.path.getsize(log.path(cfg))
check("the next poll writes nothing", get(**PAGE) == 200 and os.path.getsize(log.path(cfg)) == size)

# a write that fails is not a send
payload["inbox"] = {"items": [{"item_id": "q-curl", "status": "open"}]}
real_emit = app.H._emit
failed = threading.Event()


def broken(self, code, ctype, body, *a, **k):
    if ctype == "application/json":
        failed.set()
        raise BrokenPipeError("the page went away")
    return real_emit(self, code, ctype, body, *a, **k)


app.H._emit = broken
srv.handle_error = lambda *a: None
try:
    get(**PAGE)
except (http.client.HTTPException, OSError):
    pass
failed.wait(10)
srv.shutdown()
app.H._emit = real_emit
srv.server_close()
check("a failed write is logged as not sent", not sent("q-curl") and '"ok": false' in open(log.path(cfg)).read())

# yes/no and reply on a needs row are the human's answer; more-context is not
app.fleet_reports = lambda now: {"web": {"needs_human": [{"item": "sign it", "answer_type": "yn"}], "roadmap": [], "lanes": []}}
app._row_owner = lambda *a: ("web-a", "")
app.send_message = lambda *a, **k: (200, {"ok": True})
req = {"fleet": "web", "kind": "needs", "item": "sign it", "action": "context"}
app.report_item_action(req, True)
key = log.need_key("web", "sign it")
check("asking for more context answers nothing", log.fold(cfg)[key][-1]["answered"] is None)
app.report_item_action(dict(req, action="yn", answer="yes"), False)
check("a yes from no browser is not the human's", log.fold(cfg)[key][-1]["answered"] is None)
app.report_item_action(dict(req, action="reply", answer="do it"), True)
check("a reply is", log.fold(cfg)[key][-1]["by"] == "human")

# no cct beside the dash: the page is served and nothing is logged
real = app._asktimes
app._asktimes = lambda: None
app._need_answered("web", "hidden")
check("without the module nothing is tried", app._asks_tried(PAGE, payload) is None)
app._asktimes = real
app._asks_sent(None, True)
from cct.config import Config  # noqa: E402

real_from = Config.from_env
Config.from_env = lambda _env: (_ for _ in ()).throw(ValueError("broken"))
check("a broken config is no log, not an error", app._asktimes() is None)
Config.from_env = real_from

# the archive click, through the real POST route
posted = []
app.set_needs_archive = lambda mode, items: (200, {"ok": True})
app._need_answered = lambda f, i: posted.append((f, i))
app.H._guard = lambda self, post: (True, "")
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def archive(mode, **h):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = json.dumps({"mode": mode, "items": [{"fleet": "web", "item": "a"}, "junk"]})
    c.request("POST", "/api/needs-archive", body, {"Content-Type": "application/json", **h})
    r = c.getresponse()
    r.read()
    c.close()
    return r.status


HUMAN = {"User-Agent": "Mozilla/5.0", "Origin": f"http://127.0.0.1:{port}"}
check("an archive from a page is the human closing the row", archive("archive", **HUMAN) == 200 and posted == [("web", "a")], posted)
check("a curl archive or an un-archive is not", archive("archive") == 200 and archive("unarchive", **HUMAN) == 200 and len(posted) == 1, posted)
srv.shutdown()
sys.exit(1 if bad else 0)
