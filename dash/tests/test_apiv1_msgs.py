#!/usr/bin/env python3
"""/api/v1 messages (paged) and media (A3), chat_payload stubbed. Run: python3 tests/_bootstrap.py tests/test_apiv1_msgs.py"""
import _bootstrap  # noqa: F401
import _oldnames  # noqa: F401  # made-up old names
import http.client, http.server, json, os, struct, sys, tempfile, threading, zlib
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
UP = os.path.join(TMP, "uploads"); os.makedirs(UP)
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=UP,
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_msgs
assert app.UPLOAD_DIR == UP, app.UPLOAD_DIR

def png(w, h):
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    def ch(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")
NAME = "20261208-010203-0a1b2c3d.png"
open(os.path.join(UP, NAME), "wb").write(png(37, 21))
OUTSIDE = os.path.join(TMP, "secret.png"); open(OUTSIDE, "wb").write(png(5, 5))
# a symlink inside the upload dir that points outside is not served either
os.symlink(OUTSIDE, os.path.join(UP, "20261208-010203-ffffffff.png"))

def it(i, role, text, **kw): return {"id": f"m{i:03d}", "ts": f"2026-12-08T01:{i // 60:02d}:{i % 60:02d}.000Z", "role": role, "text": text, **kw}
ITEMS = [it(i, "assistant" if i % 2 else "user", f"msg {i}") for i in range(300)]
ITEMS[290] = it(290, "peer", "hello from a peer", who="cct-master@host-a-os", human_cli=False)
ITEMS[291] = it(291, "peer", "typed on the phone", who="oldhuman@iphone-app", human_cli=True)
ITEMS[292] = it(292, "tool", "⚙ Bash  pytest -q\nsecond line")
ITEMS[293] = it(293, "tool", "↳ ok")
ITEMS[294] = it(294, "note", "harness note")
ITEMS[295] = it(295, "user", f"look [screenshot: {os.path.join(UP, NAME)}] and [screenshot: {OUTSIDE}] and [screenshot: /nonexistent/x.png]")
ITEMS[296] = it(296, "user", "dictated", voice={"clip": "clip12345", "dur": 3.4, "n": 2})
ITEMS[297] = it(297, "user", "queued one")
ITEMS[298] = it(298, "user", "queued two")
CALLS = []
def chat_payload(name, view="", since="", anchor=None, limit=150):
    CALLS.append(limit)
    if name == "nope": return 404, {"error": "unknown session"}
    lim = max(150, min(limit, 5000))
    items = ITEMS[-lim:]
    return 200, {"name": name, "items": items, "more": len(ITEMS) > lim, "queued": 2, "state": {"state": "working"}, "live_now": {"spinner": "Reading (3s)", "tail": ["a", "b"]}}
app.chat_payload = chat_payload
app.known_rows = lambda: {"c": {"name": "c"}}
class VN:
    def annotate(self, name, items): return items
    def read(self, clip, part): return (b"RIFFxxxxWAVEdata" * 10, "audio/wav") if clip == "clip12345" and part in (0, 1) else None
app.VNOTES = VN()

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def req(method, path, body=None, headers=None, raw=False):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Host": HOST, **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    r = c.getresponse(); b = r.read(); hd = dict(r.getheaders()); c.close()
    if raw: return r.status, b, hd
    try: return r.status, json.loads(b), hd
    except ValueError: return r.status, None, hd
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))
code = apiv1.new_code()["code"]
s, j, _ = req("POST", "/api/v1/pair", {"code": code, "platform": "ios", "device_name": "p"}); B = {"Authorization": "Bearer " + j["token"]}
M = lambda q="": req("GET", f"/api/v1/chats/c/messages{q}", headers=B)

check("401 without bearer", req("GET", "/api/v1/chats/c/messages")[0], 401)
check("404 for an unknown chat", req("GET", "/api/v1/chats/nope/messages", headers=B)[0], 404)
s, j, _ = M()
check("newest page: 60 messages, oldest first, has_more_before, no reset", (s, len(j["messages"]), j["messages"][-1]["id"], j["messages"][0]["id"], j["has_more_before"], j["reset"]), (200, 60, "m299", "m240", True, False))
by = {m["id"]: m for m in j["messages"]}
check("user -> the old label, sender too", (by["m250"]["role"], by["m250"]["sender"]), ("oldhuman", "oldhuman"))
check("assistant -> agent", by["m251"]["role"], "agent")
check("peer -> peer with sender", (by["m290"]["role"], by["m290"]["sender"]), ("peer", "cct-master@host-a-os"))
check("human_cli peer -> the old label with the device label", (by["m291"]["role"], by["m291"]["sender"]), ("oldhuman", "oldhuman@iphone-app"))
check("tool name parsed, one plain line", (by["m292"]["role"], by["m292"]["tool"], "\n" in by["m292"]["text"]), ("tool", "Bash", False))
check("tool result row has an empty tool name", (by["m293"]["role"], by["m293"]["tool"]), ("tool", ""))
check("note role", by["m294"]["role"], "note")
check("ts is unix seconds", isinstance(by["m250"]["ts"], float) and by["m250"]["ts"] > 1.7e9, True)
im = by["m295"].get("images") or []
check("screenshot in the upload dir -> one image with w/h from the PNG header", [(x["kind"], x["mime"], x["w"], x["h"], x["id"]) for x in im], [("image", "image/png", 37, 21, "up-" + NAME)])
check("text stays raw (still has the screenshot lines)", by["m295"]["text"].count("[screenshot:"), 3)
check("voice mapped: clip, duration, media url", (by["m296"]["voice"]["clip"], by["m296"]["voice"]["duration_s"], by["m296"]["voice"]["url"], len(by["m296"]["voice"]["parts"])), ("clip12345", 3.4, "/api/v1/media/vn-clip12345-0", 2))
check("rows the agent already answered are never pending (m299 is an agent row after them)", [i for i in ("m250", "m296", "m297", "m298") if by[i].get("pending")], [])
PI = apiv1_msgs.pending_idx
seq = [{"role": "user"}, {"role": "assistant"}, {"role": "user"}]
check("older human, agent reply, 1 new human, queued=2 -> exactly 1 pending", PI(seq, 2), {2})
check("two new humans after the reply, queued=2 -> both; queued=1 -> only the newest", (PI(seq + [{"role": "user"}], 2), PI(seq + [{"role": "user"}], 1)), ({2, 3}, {3}))
check("a tool row counts as the agent acting", PI([{"role": "user"}, {"role": "tool"}, {"role": "user"}], 5), {2})
check("queued=0 -> nothing; human peers count, other peers do not", (PI(seq, 0), PI([{"role": "peer", "human_cli": True}, {"role": "peer"}], 2)), (set(), {0}))
check("rev changes only with content", (by["m250"]["rev"] == apiv1_msgs.map_item(app, ITEMS[250])["rev"], by["m250"]["rev"] != by["m252"]["rev"]), (True, True))
check("live strip mapped", j["live"], {"working": True, "spinner": "Reading (3s)", "tail": "a\nb"})

# paging
s, j2, _ = M("?before=m240&limit=10"); check("before: the 10 older, oldest first", (j2["messages"][0]["id"], j2["messages"][-1]["id"], j2["has_more_before"], j2["reset"], "live" in j2), ("m230", "m239", True, False, False))
s, j3, _ = M("?after=m295"); check("after: only newer", [m["id"] for m in j3["messages"]], ["m296", "m297", "m298", "m299"])
s, j4, _ = M("?after=zzz"); check("unknown after -> newest page with reset", (j4["reset"], len(j4["messages"])), (True, 60))
s, j5, _ = M("?before=zzz"); check("unknown before -> newest page with reset", (j5["reset"], len(j5["messages"])), (True, 60))
s, j6, _ = M("?limit=9999"); check("limit capped at 400 (all 300 here)", (len(j6["messages"]), j6["has_more_before"]), (300, False))
s, j7, _ = M("?limit=0"); check("limit floor 1", len(j7["messages"]), 1)
check("limit not a number -> 400", M("?limit=x")[0], 400)
CALLS.clear(); s, j8, _ = M("?before=m010&limit=5")
check("before past the parsed window: one bigger read, then the page", (j8["messages"][0]["id"], j8["messages"][-1]["id"], j8["has_more_before"], max(CALLS)), ("m005", "m009", True, 5000))
s, j9, _ = M("?before=m000&limit=5"); check("before the very first message: empty, no more", (j9["messages"], j9["has_more_before"]), ([], False))

# media
IMG = "/api/v1/media/up-" + NAME
s, b, hd = req("GET", IMG, headers=B, raw=True)
check("media: 200, png bytes, immutable cache, Accept-Ranges", (s, b[:4], hd["Content-Type"], hd["Cache-Control"], hd["Accept-Ranges"]), (200, b"\x89PNG", "image/png", "private, max-age=31536000, immutable", "bytes"))
s, b2, hd = req("GET", IMG, headers={**B, "Range": "bytes=0-7"}, raw=True)
check("media Range -> 206 with Content-Range", (s, b2, hd["Content-Range"].startswith("bytes 0-7/")), (206, b"\x89PNG\r\n\x1a\n", True))
s, b3, hd = req("GET", IMG, headers={**B, "Range": "bytes=-4"}, raw=True); check("suffix range", (s, len(b3)), (206, 4))
check("unsatisfiable range -> 416", req("GET", IMG, headers={**B, "Range": "bytes=99999999-"}, raw=True)[0], 416)
check("media without bearer -> 401", req("GET", IMG, raw=True)[0], 401)
s, b, hd = req("GET", "/api/v1/media/vn-clip12345-1", headers=B, raw=True); check("voice part served", (s, hd["Content-Type"]), (200, "audio/wav"))
for label, mid in (("unknown id", "up-20261208-010203-deadbeef.png"), ("symlink out of the upload dir", "up-20261208-010203-ffffffff.png"), ("traversal", "up-..%2F..%2Fetc%2Fpasswd"),
                   ("dots", "up-....png"), ("a path as id", "%2Fetc%2Fpasswd"), ("unknown voice clip", "vn-nothere1-0"), ("voice part out of range", "vn-clip12345-9"), ("bare name", NAME)):
    check(f"media 404: {label}", req("GET", "/api/v1/media/" + mid, headers=B, raw=True)[0], 404)
check("the outside file was never served", apiv1_msgs.media_for_path(app, OUTSIDE), None)
check("sniff jpeg SOF", apiv1_msgs.sniff(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xc0\x00\x11\x08\x01\x40\x00\xf0\x03" + b"\x00" * 20), ("jpg", 240, 320))
check("sniff gif", apiv1_msgs.sniff(b"GIF89a\x10\x00\x20\x00" + b"\x00" * 10), ("gif", 16, 32))
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
