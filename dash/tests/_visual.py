"""Helpers of the VISUAL BASELINE harness (tests/visual_baseline.py): everything that needs no browser, so test_visual_helpers.py covers every line.

Pixel compare with a stdlib-only PNG codec (the dash test interpreters have no Pillow), the failure images (expected / actual / diff), the font
pin (a host font change must not shift pixels) and the manifest of the environment the baseline was taken in.

THRESHOLD: MAX_DIFF_PIXELS = 0 and a per-channel tolerance of 2 levels of 255 (invisible; see CHANNEL_TOL): ANY pixel that differs by more is a failure that a human looks at (USER 12-23: "threshold ~0,
any diff = human look"). Do not raise either number to make a PR green: an intended UX change is out of scope for the lanes this guards."""
import hashlib
import json
import os
import re
import tempfile
import struct
import subprocess
import zlib

MAX_DIFF_PIXELS = 0     # more differing pixels than this fails
CHANNEL_TOL = 2         # a channel may differ by at most this many levels (of 255) before the pixel counts as different: Chromium's software raster put a +-1/2 level dither on rounded-corner edges of phone-width pages from run to run (measured, 112 shots x 7 runs; nothing larger ever moved without a real change)
SIG = b"\x89PNG\r\n\x1a\n"


def _chunks(data):
    if data[:8] != SIG:
        raise ValueError("not a PNG")
    pos = 8
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        yield kind, data[pos + 8:pos + 8 + n]
        pos += 12 + n


def _unfilter(raw, w, h, bpp):
    """Undo the PNG row filters; returns the h rows of w*bpp bytes."""
    stride, rows, prev = w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        ft, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                line[i] = (line[i] + (((line[i - bpp] if i >= bpp else 0) + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a, b, c = (line[i - bpp] if i >= bpp else 0), prev[i], (prev[i - bpp] if i >= bpp else 0)
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    return rows


def decode(data):
    """An 8-bit RGB / RGBA PNG (what a Chromium screenshot is) -> (width, height, rows of RGB bytes)."""
    idat, w, h, ctype = [], 0, 0, 0
    for kind, body in _chunks(data):
        if kind == b"IHDR":
            w, h, depth, ctype, _c, _f, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 6) or interlace:
                raise ValueError("only 8-bit non-interlaced RGB/RGBA PNG")
        elif kind == b"IDAT":
            idat.append(body)
    bpp = 3 if ctype == 2 else 4
    rows = _unfilter(zlib.decompress(b"".join(idat)), w, h, bpp)
    if bpp == 4:
        rows = [bytearray(b for i, b in enumerate(r) if i % 4 != 3) for r in rows]
    return w, h, rows


def encode(w, h, rows):
    """RGB rows -> PNG bytes (filter 0, so the output is the same bytes on every host)."""
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    raw = b"".join(b"\0" + bytes(r) for r in rows)
    return SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def compare(expected, actual):
    """Compare two PNG byte strings. Returns {"same": bool, "px": differing pixels, "bbox": (x0, y0, x1, y1) | None, "size": ((w, h), (w, h)), "diff": PNG bytes | None}.
    Identical bytes are the fast path; different bytes are decoded, because two encoders can write one picture as two byte strings."""
    if expected == actual:
        return {"same": True, "px": 0, "bbox": None, "size": None, "diff": None}
    (w1, h1, r1), (w2, h2, r2) = decode(expected), decode(actual)
    if (w1, h1) != (w2, h2):
        return {"same": False, "px": max(w1 * h1, w2 * h2), "bbox": None, "size": ((w1, h1), (w2, h2)), "diff": None}
    px, x0, y0, x1, y1, out = 0, w1, h1, -1, -1, []
    for y in range(h1):
        a, b, row = r1[y], r2[y], bytearray()
        for x in range(w1):
            i = x * 3
            if abs(a[i] - b[i]) > CHANNEL_TOL or abs(a[i + 1] - b[i + 1]) > CHANNEL_TOL or abs(a[i + 2] - b[i + 2]) > CHANNEL_TOL:
                px += 1
                x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
                row += b"\xff\x00\x00"
            else:
                row += bytes((a[i] // 3, a[i + 1] // 3, a[i + 2] // 3))   # the unchanged picture, dimmed, so the red marks stand out
        out.append(row)
    return {"same": px <= MAX_DIFF_PIXELS, "px": px, "bbox": (x0, y0, x1, y1) if px else None, "size": None, "diff": encode(w1, h1, out) if px else None}


def write_failure(outdir, name, expected, actual, res):
    """Write <name>.expected.png / .actual.png (/ .diff.png) under outdir; returns the diff path (or the actual one when no diff picture exists)."""
    os.makedirs(os.path.dirname(os.path.join(outdir, name)), exist_ok=True)
    base = os.path.join(outdir, name)
    for suffix, blob in (("expected", expected), ("actual", actual), ("diff", res["diff"])):
        if blob is not None:
            with open(f"{base}.{suffix}.png", "wb") as f:
                f.write(blob)
    return f"{base}.diff.png" if res["diff"] is not None else f"{base}.actual.png"


def describe(res):
    """One readable line about a failed compare."""
    if res["size"]:
        return f"size changed {res['size'][0][0]}x{res['size'][0][1]} -> {res['size'][1][0]}x{res['size'][1][1]}"
    x0, y0, x1, y1 = res["bbox"]
    return f"{res['px']} px differ, inside x {x0}-{x1} y {y0}-{y1}"


# ---- fonts: every generic stack the dash serves is replaced by the bundled JetBrains Mono, so the host's fonts cannot move a pixel
_GENERIC = re.compile(r"(?<![\w-])(ui-monospace|SFMono-Regular|Menlo|Consolas|monospace|system-ui|sans-serif|serif)(?![\w-])")
_DECL = re.compile(r"(font(?:-family)?\s*:)([^;}\n]*)")


def pin_fonts(text):
    """Rewrite every `font:` / `font-family:` declaration of served CSS so its host-dependent generic families read JetBrains Mono (bundled, served at /fonts/). Unquoted on purpose: the declaration may sit inside a JS string of either quote kind."""
    return _DECL.sub(lambda m: m.group(1) + _GENERIC.sub("JetBrains Mono", m.group(2)), text)


_HOME = re.compile(r"/home/[^/\s\"'\\<>]+/")
_CHECKOUT = re.compile(r"/home/[^/\s\"'\\<>]+/Agent/cct/(?:cct-prod|cct-clean|wt/[^/\s\"'\\<>]+)/")


def _fixture_home():
    """The fixture's temp HOME under /tmp or under this run's TMPDIR (as set and resolved)."""
    tmp = tempfile.gettempdir()
    roots = sorted({"/tmp", tmp.rstrip("/"), os.path.realpath(tmp)}, key=len, reverse=True)
    return re.compile("(?:%s)/cctdash-fixture-[A-Za-z0-9_]+" % "|".join(map(re.escape, roots)))


def scrub_paths(text, repo_root, hostname=""):
    """Host-independent text for a served payload: this checkout's path (any worktree, any user) -> /repo/, other home folders -> /home/user/, the fixture's random temp HOME -> /tmp/fixture, this machine's hostname -> host-a."""
    if hostname:
        text = re.sub(r"(?<![\w-])" + re.escape(hostname) + r"(?![\w-])", "host-a", text)
    text = text.replace(repo_root.rstrip("/") + "/", "/repo/")
    return _fixture_home().sub("/tmp/fixture", _HOME.sub("/home/user/", _CHECKOUT.sub("/repo/", text)))


def host_fingerprint(fc_match="fc-match"):
    """What of the host can still move pixels after the font pin: the font file the host picks for emoji (not bundled), as name + sha256. 'none' without fontconfig."""
    try:
        path = subprocess.run([fc_match, "-f", "%{file}", "emoji"], capture_output=True, text=True, timeout=10, check=True).stdout.strip()
        with open(path, "rb") as f:
            return {"emoji_font": os.path.basename(path), "sha256": hashlib.sha256(f.read()).hexdigest()}
    except (OSError, subprocess.SubprocessError):
        return {"emoji_font": "none", "sha256": ""}


def twin(name):
    """The dark twin of a light shot's name ('phone-light/x' -> 'phone-dark/x'), '' for any other name."""
    head, _, rest = name.partition("/")
    return head[:-len("-light")] + "-dark/" + rest if head.endswith("-light") else ""


def dedupe(base, shots):
    """Repo size: a light shot byte-identical to its dark twin is stored once. Deletes the light file and returns the names dropped."""
    gone = []
    for name in sorted(shots):
        t = twin(name)
        if t and shots.get(t) == shots[name] and os.path.exists(os.path.join(base, name + ".png")):
            os.unlink(os.path.join(base, name + ".png"))
            gone.append(name)
    return gone


def read_baseline(base, name, shots):
    """The baseline PNG bytes of a shot (its dark twin's file when the light copy was deduped), or None when there is none."""
    for n in (name, twin(name)):
        path = os.path.join(base, n + ".png") if n else ""
        if path and os.path.exists(path) and (n == name or shots.get(n) == shots.get(name)):
            with open(path, "rb") as f:
                return f.read()
    return None


def load_manifest(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_manifest(path, env, shots):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"env": env, "shots": shots}, f, indent=1, sort_keys=True)
        f.write("\n")


def drift(old_env, new_env):
    """The environment keys that differ between the baseline's manifest and this run (empty list = the same environment)."""
    return [f"{k}: baseline {old_env.get(k)!r}, now {new_env.get(k)!r}" for k in sorted(set(old_env) | set(new_env)) if old_env.get(k) != new_env.get(k)]
