#!/usr/bin/env python3
"""POST /api/v1/media (A6): multipart image upload. Run: python3 tests/_bootstrap.py tests/test_apiv1_media.py"""
import _bootstrap  # noqa: F401
import base64, http.client, http.server, json, os, socket, struct, sys, tempfile, threading, zlib
TMP = tempfile.mkdtemp()  # every store path is set BEFORE the dash is imported: a dash test must never write into the live ~/.cct
UP = os.path.join(TMP, "up")
os.environ.update(CCT_DASH_DEVICES=os.path.join(TMP, "dev.json"), CCT_DASH_CHAT_PREFS=os.path.join(TMP, "prefs.json"), CCT_DASH_UPLOADS=UP, CCT_DASH_V1_SENDS=os.path.join(TMP, "v1sends.json"),
                  CCT_DASH_FAVS=os.path.join(TMP, "favs.json"), CCT_DASH_DOCK=os.path.join(TMP, "dock.json"), CCT_DASH_FAILED_SENDS=os.path.join(TMP, "failed.jsonl"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_media, apiv1_send

def png(w, h):
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    def ch(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")
JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xc0\x00\x11\x08\x01\x40\x00\xf0\x03" + b"\x00" * 40 + b"\xff\xd9"
GIF = b"GIF89a\x10\x00\x20\x00" + b"\x00" * 20
WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00\x09\x00\x00\x13\x00\x00" + b"\x00" * 8
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 32
PUSHES = []
app.known_rows = lambda: {"c": {"name": "c"}}
app._remote_hosts = lambda: ["host-a-os"]
def push(host, path): PUSHES.append((host, path)); return True, f"/home/user/.cct/dash-uploads/{os.path.basename(path)}"
app.push_upload = push
app.own_addrs(); app.ts_self()

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]; HOST = f"127.0.0.1:{PORT}"
def mp(fields):
    b = "----cctboundary1234"; out = b""
    for name, (data, fn) in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{name}"' .encode() + (f'; filename="{fn}"'.encode() if fn else b"") + b"\r\n\r\n" + data + b"\r\n"
    return out + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"
def call(method, path, body=None, headers=None, raw=False):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    c.request(method, path, body=body, headers={"Host": HOST, **(headers or {})})
    r = c.getresponse(); b = r.read(); c.close()
    if raw: return r.status, b
    try: return r.status, json.loads(b)
    except ValueError: return r.status, None
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:72} -> {got!r}" + ("" if ok else f" expected {want!r}"))
code = apiv1.new_code()["code"]
B = {"Authorization": "Bearer " + call("POST", "/api/v1/pair", json.dumps({"code": code, "platform": "ios", "device_name": "p"}).encode(), {"Content-Type": "application/json"})[1]["token"]}
def up(data, fn="x.bin", extra=None, hdr=None):
    body, ct = mp({"file": (data, fn), **(extra or {})})
    return call("POST", "/api/v1/media", body, {"Content-Type": ct, **B, **(hdr or {})})

check("401 without bearer", call("POST", "/api/v1/media", b"x", {"Content-Type": "multipart/form-data; boundary=x"})[0], 401)
P = png(37, 21)
for label, data, mime, ext in (("png", P, "image/png", "png"), ("jpeg", JPG, "image/jpeg", "jpg"), ("gif", GIF, "image/gif", "gif"), ("webp", WEBP, "image/webp", "webp")):
    s, j = up(data, f"photo.{ext}")
    check(f"{label}: 200 Media, mime from the bytes, up- id, size", (s, j["kind"], j["mime"], j["id"].startswith("up-") and j["id"].endswith("." + ext), j["size"], j["url"] == "/api/v1/media/" + j["id"]), (200, "image", mime, True, len(data), True))
    s2, b = call("GET", j["url"], headers=B, raw=True)
    check(f"{label}: the returned id serves the same bytes through GET /media/{{id}}", (s2, b == data), (200, True))
    if label == "png": check("png: w/h read from the header", (j["w"], j["h"]), (37, 21))
    if label == "jpeg": check("jpeg: w/h read from the SOF", (j["w"], j["h"]), (240, 320))
st = os.stat(os.path.join(UP, j["id"][3:])); check("stored in the upload dir, mode 0600, generated name", oct(st.st_mode & 0o777), "0o600")
s, j = up(P, "evil.exe"); check("the client's file name and claimed type never decide: png bytes named .exe are a png", (s, j["mime"]), (200, "image/png"))
s, j = up(b"MZ\x90\x00 not an image"); check("a wrong type -> 415", (s, j["error"]["code"]), (415, "unsupported_media_type"))
s, j = up(HEIC); check("HEIC -> 415 with the convert-to-JPEG message", (s, "JPEG" in j["error"]["message"]), (415, True))
nb, nct = mp({"other": (b"x", None)})
check("no file field -> 400", call("POST", "/api/v1/media", nb, {"Content-Type": nct, **B})[0], 400)
check("not multipart -> 400", call("POST", "/api/v1/media", b"{}", {"Content-Type": "application/json", **B})[0], 400)

# over the cap: refused from Content-Length alone, the body is never read
s = socket.create_connection(("127.0.0.1", PORT)); s.settimeout(5)
s.sendall(f"POST /api/v1/media HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: {B['Authorization']}\r\nContent-Type: multipart/form-data; boundary=x\r\nContent-Length: {21 * 1048576 + 70000}\r\n\r\n".encode())
resp = b""
try:
    while True:   # headers and body can arrive in separate segments: read to the close
        c = s.recv(4096)
        if not c: break
        resp += c
except socket.timeout: pass
resp = resp.decode(); s.close()
check("over 20 MB -> 413 before any body byte was sent", (resp.split(" ", 2)[1] == "413", "too_large" in resp), (True, True))
big = b"\x89PNG\r\n\x1a\n" + b"\0" * (20 * 1048576)
check("a file a little over 20 MB inside the slack -> 413", up(big)[0], 413)

# chat field: remote copy like the web path
s, j = up(P, extra={"chat": (b"host-a-os:far", None)})
check("remote chat: the file is copied to that host (push_upload), Media still local", (s, len(PUSHES), PUSHES[0][0], os.path.basename(PUSHES[0][1]) == j["id"][3:]), (200, 1, "host-a-os", True))
lines, why = apiv1_send._media_lines(app, [j["id"]], "host-a-os:far")
check("a send to that remote chat names the copy on the host, without a second copy", (lines, len(PUSHES)), ([f"[screenshot: /home/user/.cct/dash-uploads/{j['id'][3:]}]"], 1))
lines, why = apiv1_send._media_lines(app, [j["id"]], "c")
check("a send to a local chat names the local path", lines[0].startswith("[screenshot: " + os.path.realpath(UP)), True)
check("unknown host -> 404", up(P, extra={"chat": (b"nohost:x", None)})[0], 404)
check("unknown local chat -> 404", up(P, extra={"chat": (b"nope", None)})[0], 404)
check("a known local chat is accepted", up(P, extra={"chat": (b"c", None)})[0], 200)
check("a bad chat name -> 400", up(P, extra={"chat": (b"../x y", None)})[0], 400)

# the web path is unchanged
r = app.save_upload("c", base64.b64encode(P).decode())
check("the web's save_upload still stores through the same helper", (r[0], r[1]["type"], os.path.dirname(r[1]["path"]) == UP, r[1]["bytes"]), (200, "png", True, len(P)))
print("\nFAILED:", bad) if bad else print("\nall passed")
os._exit(1 if bad else 0)
