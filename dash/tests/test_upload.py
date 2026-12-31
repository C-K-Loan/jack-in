"""save_upload: only real images (by magic bytes), only for local known sessions, size-capped, private files, old ones pruned."""
import _bootstrap  # isolate the host profile/DB before importing the app
import base64, os, stat, sys, tempfile, time, zlib, struct
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

def png(w=4, h=4):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    ck = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ck(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ck(b"IDAT", zlib.compress(raw)) + ck(b"IEND", b"")
b64 = lambda b: base64.b64encode(b).decode()

app.UPLOAD_DIR = os.path.join(tempfile.mkdtemp(), "up")
app.known_rows = lambda: {"alpha": {}}
P = png()
code, res = app.save_upload("alpha", b64(P))
check("a PNG for a known local session is stored", (code, res.get("type")), (200, "png"))
check("  ... byte for byte", open(res["path"], "rb").read(), P)
check("  ... file is private (0600), folder is private (0700)", (stat.S_IMODE(os.stat(res["path"]).st_mode), stat.S_IMODE(os.stat(app.UPLOAD_DIR).st_mode)), (0o600, 0o700))
check("  ... path is inside the upload folder", os.path.dirname(res["path"]), app.UPLOAD_DIR)
check("JPEG bytes -> jpg", app.save_upload("alpha", b64(b"\xff\xd8\xff\xe0" + b"x" * 20))[1].get("type"), "jpg")
check("GIF bytes -> gif", app.save_upload("alpha", b64(b"GIF89a" + b"x" * 20))[1].get("type"), "gif")
check("WebP bytes -> webp", app.save_upload("alpha", b64(b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"x" * 8))[1].get("type"), "webp")
check("text pretending to be an image is refused", app.save_upload("alpha", b64(b"<script>alert(1)</script>"))[0], 415)
check("SVG (can carry script) is refused", app.save_upload("alpha", b64(b"<svg xmlns='http://www.w3.org/2000/svg'/>"))[0], 415)
check("invalid base64 is refused", app.save_upload("alpha", "!!!not base64!!!")[0], 400)
check("empty data is refused", app.save_upload("alpha", "")[0], 400)
check("the cap is 25 MB (phone photos are resized in the browser first)", app.UPLOAD_MAX, 25 * 1048576)
check("an over-size image is refused", app.save_upload("alpha", "A" * (app.UPLOAD_MAX * 4 // 3 + 100))[0], 413)
# remote: the file is copied to the host, the returned path is the REMOTE one
calls = []
class R:
    def __init__(s, rc=0, out="", err=""): s.returncode, s.stdout, s.stderr = rc, out, err
def fake_run(argv, **kw):
    calls.append(argv)
    return R(0, "/home/x/.cct/dash-uploads\n") if argv[0] == "ssh" else R(0)
app._remote_hosts = lambda: ["host-c"]
real_run = app.subprocess.run; app.subprocess.run = fake_run
code, res = app.save_upload("host-c:alpha", b64(P))
check("a remote session (host:name): 200 + remote path", (code, res["path"].startswith("/home/x/.cct/dash-uploads/")), (200, True))
check("  ... scp'd to that host", calls[-1][0] == "scp" and calls[-1][-1].startswith("host-c:/home/x/.cct/dash-uploads/"), True)
check("a host not in ~/.cct/hosts is refused", app.save_upload("evil:alpha", b64(P))[0], 404)
app.subprocess.run = lambda a, **kw: R(255, "", "denied")
check("ssh prep failure -> 502", app.save_upload("host-c:alpha", b64(P))[0], 502)
def fake_scp_fail(a, **kw): return R(0, "/r\n") if a[0] == "ssh" else R(1, "", "boom")
app.subprocess.run = fake_scp_fail
check("scp failure -> 502", app.save_upload("host-c:alpha", b64(P))[1].get("error", "").startswith("scp to host-c failed"), True)
def fake_timeout(a, **kw): raise app.subprocess.TimeoutExpired(a, 1)
app.subprocess.run = fake_timeout
check("timeout -> 502", app.save_upload("host-c:alpha", b64(P))[0], 502)
app.subprocess.run = real_run
check("an unknown session is refused", app.save_upload("nobody", b64(P))[0], 404)
check("a path-like session name is refused", app.save_upload("../etc", b64(P))[0], 404)
old = os.path.join(app.UPLOAD_DIR, "20200101-000000-deadbeef.png"); open(old, "wb").write(P); os.utime(old, (1, 1))
keep = os.path.join(app.UPLOAD_DIR, "notes.txt"); open(keep, "w").write("mine"); os.utime(keep, (1, 1))
app.save_upload("alpha", b64(P))
check("an old upload is kept: the chat that shows it still needs it", os.path.exists(old), True)
check("a foreign old file in the folder is NOT touched", os.path.exists(keep), True)
print("all passed" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
