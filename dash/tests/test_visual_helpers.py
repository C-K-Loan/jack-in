#!/usr/bin/env python3
"""The browser-free half of the VISUAL BASELINE harness (tests/_visual.py): PNG codec, pixel compare + failure images, the font pin, the path scrub,
the host fingerprint, the manifest, and the dark/light dedupe of the baseline folder. No Playwright, no server: runs in the plain dash leg."""
import _bootstrap  # noqa: F401  (isolate the host profile/DB)
import os, stat, struct, sys, tempfile, zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _visual as V

bad = 0


def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(extra)[:300])


def raw_png(w, h, rows, ftype, ctype=2):
    """A PNG written with PNG row filter `ftype` (0-4) on every row: the encoder side of what decode() must undo."""
    bpp = 3 if ctype == 2 else 4
    out, prev = bytearray(), bytes(w * bpp)
    for row in rows:
        r = bytes(row)
        if ctype == 6:   # rows are given as RGB: add an opaque alpha
            r = b"".join(r[i:i + 3] + b"\xff" for i in range(0, len(r), 3))
        line = bytearray()
        for i, v in enumerate(r):
            a, b, c = (r[i - bpp] if i >= bpp else 0), prev[i], (prev[i - bpp] if i >= bpp else 0)
            if ftype == 0:
                pred = 0
            elif ftype == 1:
                pred = a
            elif ftype == 2:
                pred = b
            elif ftype == 3:
                pred = (a + b) >> 1
            else:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
            line.append((v - pred) & 255)
        out += bytes([ftype]) + line
        prev = r

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return V.SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(out))) + chunk(b"IEND", b"")


W, H = 5, 4
ROWS = [bytes(v for x in range(W) for v in ((x * 40 + y * 7) % 256, (x * y * 13) % 256, (255 - x * 30 - y) % 256)) for y in range(H)]

# ---- codec: every filter type and RGBA decode to the same pixels; encode() round-trips
for ft in range(5):
    w, h, rows = V.decode(raw_png(W, H, ROWS, ft))
    check(f"decode: filter type {ft} gives the original pixels", (w, h) == (W, H) and [bytes(r) for r in rows] == ROWS)
w, h, rows = V.decode(raw_png(W, H, ROWS, 1, ctype=6))
check("decode: RGBA drops the alpha channel", [bytes(r) for r in rows] == ROWS)
w, h, rows = V.decode(V.encode(W, H, ROWS))
check("encode -> decode round-trips", [bytes(r) for r in rows] == ROWS)
check("encode is deterministic", V.encode(W, H, ROWS) == V.encode(W, H, ROWS))
for label, blob in (("not a PNG", b"nope"), ("16-bit", None), ("interlaced", None)):
    data = blob
    if data is None:
        base = bytearray(raw_png(W, H, ROWS, 0))
        base[24 if label == "16-bit" else 28] = 16 if label == "16-bit" else 1   # bit depth / interlace byte of IHDR
        data = bytes(base)
    try:
        V.decode(data)
        check(f"decode refuses {label}", False)
    except ValueError:
        check(f"decode refuses {label}", True)

# ---- compare
a = V.encode(W, H, ROWS)
res = V.compare(a, a)
check("compare: identical bytes -> same, no diff picture", res["same"] and res["px"] == 0 and res["diff"] is None and res["bbox"] is None)
res = V.compare(a, raw_png(W, H, ROWS, 4))
check("compare: other bytes, same pixels -> same", res["same"] and res["px"] == 0 and res["diff"] is None, res)
changed = [bytearray(r) for r in ROWS]
changed[2][3 * 3 + 1] = (changed[2][3 * 3 + 1] + 3) % 256     # ONE channel of ONE pixel, by 3 levels: just over the tolerance, must fail
changed[3][0] ^= 0x80
b = V.encode(W, H, changed)
res = V.compare(a, b)
check("compare: one pixel off by 3 levels fails", (not res["same"]) and res["px"] == 2 and res["bbox"] == (0, 2, 3, 3), res)
check("compare: the diff picture marks exactly those pixels red", V.decode(res["diff"])[2][2][9:12] == b"\xff\x00\x00" and V.decode(res["diff"])[2][3][0:3] == b"\xff\x00\x00")
check("compare: unchanged pixels are dimmed, not red", V.decode(res["diff"])[2][0][0:3] != b"\xff\x00\x00")
noise = [bytearray(r) for r in ROWS]
noise[1][0] = (noise[1][0] + 2) % 256 if noise[1][0] < 250 else noise[1][0] - 2     # 2 levels: inside the tolerance
res = V.compare(a, V.encode(W, H, noise))
check("compare: a 2-level difference is inside the tolerance (same, but not byte-equal)", res["same"] and res["px"] == 0, res)
res = V.compare(a, V.encode(W, H + 1, ROWS + [ROWS[0]]))
check("compare: another size fails with both sizes", (not res["same"]) and res["size"] == ((W, H), (W, H + 1)) and res["diff"] is None, res)
check("describe: pixels and box", V.describe(V.compare(a, b)) == "2 px differ, inside x 0-3 y 2-3")
check("describe: sizes", V.describe(res) == "size changed 5x4 -> 5x5")
V.MAX_DIFF_PIXELS = 5
check("compare: the limit is a number, not a constant of nature (raised: 2 px pass)", V.compare(a, b)["same"])
V.MAX_DIFF_PIXELS = 0

# ---- failure images
with tempfile.TemporaryDirectory() as out:
    res = V.compare(a, b)
    p = V.write_failure(out, "phone-dark/chat-full", a, b, res)
    names = sorted(os.listdir(os.path.join(out, "phone-dark")))
    check("write_failure: expected, actual and diff images, path of the diff returned", names == ["chat-full.actual.png", "chat-full.diff.png", "chat-full.expected.png"] and p.endswith("chat-full.diff.png"), names)
    p = V.write_failure(out, "x/size", a, b, {"diff": None})
    check("write_failure: no diff picture (size change) -> the actual image path", p.endswith("size.actual.png") and not os.path.exists(os.path.join(out, "x", "size.diff.png")), p)

# ---- fonts and paths
css = '.a{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}.b{font:13px/1.5 "JetBrains Mono",ui-monospace,monospace}.c{font:15px/1.45 system-ui,sans-serif}'
pinned = V.pin_fonts(css)
check("pin_fonts: every generic stack becomes the bundled font", pinned == '.a{font-family:JetBrains Mono,JetBrains Mono,JetBrains Mono,JetBrains Mono,JetBrains Mono}.b{font:13px/1.5 "JetBrains Mono",JetBrains Mono,JetBrains Mono}.c{font:15px/1.45 JetBrains Mono,JetBrains Mono}', pinned)
js = "x.style.cssText=\"font:700 22px monospace;letter-spacing:3px\";y='font-family:serif'"
check("pin_fonts: unquoted, so it is safe inside a JS string of either quote", V.pin_fonts(js) == "x.style.cssText=\"font:700 22px JetBrains Mono;letter-spacing:3px\";y='font-family:JetBrains Mono'", V.pin_fonts(js))
check("pin_fonts: other text and names that merely contain a generic word are left alone", V.pin_fonts("a monospace b; font-family:my-serif-font,serifx") == "a monospace b; font-family:my-serif-font,serifx")
text = "/home/bob/Agent/cct/wt/lane-x/dash/a.md /home/bob/Agent/cct/cct-prod/etc/r.md /tmp/cctdash-fixture-ab_1/.claude /home/zed/q on box-1 and box-12"
check("scrub_paths: checkout, other homes, fixture HOME, hostname", V.scrub_paths(text, "/home/bob/Agent/cct/wt/lane-x", "box-1") == "/repo/dash/a.md /repo/etc/r.md /tmp/fixture/.claude /home/user/q on host-a and box-12", V.scrub_paths(text, "/home/bob/Agent/cct/wt/lane-x", "box-1"))
_was, tempfile.tempdir = tempfile.tempdir, "/mnt/big/t"  # a run with TMPDIR off /tmp: both forms scrub
_two = V.scrub_paths("/mnt/big/t/cctdash-fixture-ab_1/.claude /tmp/cctdash-fixture-cd/x", "/r")
tempfile.tempdir = _was
check("scrub_paths: the fixture HOME under TMPDIR and under /tmp", _two == "/tmp/fixture/.claude /tmp/fixture/x", _two)
check("scrub_paths: no hostname given leaves host names alone", "box-1" in V.scrub_paths(text, "/x"))

# ---- host fingerprint: a fake fc-match, a missing one, a broken one
with tempfile.TemporaryDirectory() as d:
    font = os.path.join(d, "Emoji.ttf")
    open(font, "wb").write(b"font bytes")
    fake = os.path.join(d, "fc-match")
    open(fake, "w").write(f"#!/bin/sh\nprintf %s {font}\n")
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
    fp = V.host_fingerprint(fake)
    check("host_fingerprint: file name and sha256 of the emoji font", fp["emoji_font"] == "Emoji.ttf" and len(fp["sha256"]) == 64, fp)
    check("host_fingerprint: no fc-match -> none", V.host_fingerprint(os.path.join(d, "absent")) == {"emoji_font": "none", "sha256": ""})
    broken = os.path.join(d, "fc-broken")
    open(broken, "w").write("#!/bin/sh\nexit 3\n")
    os.chmod(broken, os.stat(broken).st_mode | stat.S_IXUSR)
    check("host_fingerprint: failing fc-match -> none", V.host_fingerprint(broken)["emoji_font"] == "none")

    # ---- manifest, drift
    mp = os.path.join(d, "MANIFEST.json")
    check("load_manifest: missing file -> {}", V.load_manifest(mp) == {})
    open(mp, "w").write("{not json")
    check("load_manifest: broken file -> {}", V.load_manifest(mp) == {})
    V.save_manifest(mp, {"chromium": "1.0"}, {"a/b": "h"})
    check("save_manifest -> load_manifest round-trips", V.load_manifest(mp) == {"env": {"chromium": "1.0"}, "shots": {"a/b": "h"}})
    check("drift: lists only what differs", V.drift({"chromium": "1", "k": 1}, {"chromium": "2", "k": 1, "n": 3}) == ["chromium: baseline '1', now '2'", "n: baseline None, now 3"])
    check("drift: nothing differs -> []", V.drift({"a": 1}, {"a": 1}) == [])

    # ---- dedupe of light shots that equal their dark twin
    base = os.path.join(d, "baseline")
    for tag in ("desktop-dark", "desktop-light"):
        os.makedirs(os.path.join(base, tag))
    for tag, name, blob in (("desktop-dark", "same", b"S"), ("desktop-light", "same", b"S"), ("desktop-dark", "other", b"D"), ("desktop-light", "other", b"L")):
        open(os.path.join(base, tag, name + ".png"), "wb").write(blob)
    shots = {"desktop-dark/same": "h1", "desktop-light/same": "h1", "desktop-dark/other": "h2", "desktop-light/other": "h3"}
    check("twin: light -> dark, anything else -> ''", V.twin("phone-light/x/y") == "phone-dark/x/y" and V.twin("phone-dark/x") == "" and V.twin("noslash") == "")
    gone = V.dedupe(base, shots)
    check("dedupe: only the identical light shot is dropped", gone == ["desktop-light/same"] and not os.path.exists(os.path.join(base, "desktop-light", "same.png")) and os.path.exists(os.path.join(base, "desktop-light", "other.png")), gone)
    check("dedupe: a second run drops nothing more", V.dedupe(base, shots) == [])
    check("read_baseline: own file", V.read_baseline(base, "desktop-light/other", shots) == b"L")
    check("read_baseline: a deduped light shot reads its dark twin", V.read_baseline(base, "desktop-light/same", shots) == b"S")
    check("read_baseline: a twin with another hash is NOT used", V.read_baseline(base, "desktop-light/same", {**shots, "desktop-light/same": "hX"}) is None)
    check("read_baseline: unknown shot -> None", V.read_baseline(base, "desktop-dark/none", shots) is None)

sys.exit(1 if bad else 0)
