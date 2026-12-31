#!/usr/bin/env python3
"""A REVIEW file that lives on the OTHER host previews like a local one: fetched read-only over the (fake) ssh master, the local rules applied to the REMOTE path (md/txt/images, under ~/Agent, /data/Agent,
the uploads dir or the item's cwd, no credentials dirs, realpath taken there so a symlink cannot leave a root), size caps, cached by (size, mtime), relative images next to a remote md, no ssh in the inbox listing."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, re, shlex, struct, sys, tempfile, time, zlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["CCT_DASH_REVIEW_BULK_ROOT"] = "/data/Agent/"
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:92} -> {got!r}"[:230] + ("" if ok else f"   expected {want!r}"))
T = os.path.realpath(tempfile.mkdtemp())      # the "remote machine": /rhome -> T/home, /data/Agent -> T/bulk, /etc etc -> T/etc
MAP = {"/rhome": T + "/home", "/data/Agent": T + "/bulk", "/etc": T + "/etc", "/tmp": T + "/tmp"}
for v in MAP.values(): os.makedirs(v, exist_ok=True)
def w(path, data=b"x"):
    for virt, real in MAP.items():
        if path.startswith(virt + "/"):
            p = real + path[len(virt):]; os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "wb").write(data); return p
def real_of_virtual(v):
    for virt, real in MAP.items():
        if v == virt or v.startswith(virt + "/"): return real + v[len(virt):]
    return "/nonexistent" + v
def virtual(real):
    for virt, r in MAP.items():
        if real == r or real.startswith(r + "/"): return virt + real[len(r):]
    return real
CALLS = []
def fake_ssh(host, cmd, timeout=15):
    CALLS.append(cmd)
    if cmd.startswith("printf %s"): return b"/rhome"
    m = re.search(r"realpath -e -- (\S+|'[^']*') ", cmd)
    if m:
        v = shlex.split(m.group(1))[0]; r = os.path.realpath(real_of_virtual(v))
        if not os.path.exists(r): return b""
        st = os.stat(r); return (virtual(r) + "\n%d %d\n" % (st.st_size, int(st.st_mtime))).encode()
    m = re.match(r"head -c (\d+) -- (.*)$", cmd)
    if m: return open(real_of_virtual(shlex.split(m.group(2))[0]), "rb").read(int(m.group(1)))
    return b""
app._ssh_out = fake_ssh
app._remote_hosts = lambda: ["host-b"]
def png(wd, ht):
    raw = b"".join(b"\x00" + b"\x30\x80\xc0" * wd for _ in range(ht)); ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", wd, ht, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")
w("/data/Agent/research/engine/MERGE-PLAN.md", b"# plan\n\n![fig](fig.png)\n")
w("/data/Agent/research/engine/fig.png", png(8, 8))
w("/rhome/Agent/x/notes.txt", b"hello")
w("/rhome/Agent/x/.claude/memory.md", b"secret")
w("/rhome/Agent/x/clip.mp4", b"video")
w("/etc/passwd.txt", b"root")
os.makedirs(T + "/home/Agent/x", exist_ok=True)
os.symlink(T + "/etc/passwd.txt", T + "/home/Agent/x/link.txt")
w("/rhome/Agent/x/big.png", png(8, 8) + b"0" * (13 << 20))
def rec(*files, cwd=""): return {"kind": "review", "host": "host-b", "files": list(files), "cwd": cwd}
body, kind, ctype, err = app.review_remote_get(rec("/data/Agent/research/engine/MERGE-PLAN.md"), 0)
check("the USER case: a md under /data/Agent on the other host is fetched", (err, kind, body), ("", "md", b"# plan\n\n![fig](fig.png)\n"))
body, kind, ctype, err = app.review_remote_get(rec("/data/Agent/research/engine/MERGE-PLAN.md"), 0, "fig.png")
check("a relative image next to the remote md is fetched too (image/png)", (err, kind, ctype, body[:4]), ("", "image", "image/png", b"\x89PNG"))
check("a relative path out of the attachment's folder is refused", app.review_remote_get(rec("/data/Agent/research/engine/MERGE-PLAN.md"), 0, "../../x.png")[3].startswith("refused"))
CALLS.clear(); app.review_remote_get(rec("/data/Agent/research/engine/MERGE-PLAN.md"), 0)
check("a re-open of an unchanged file is one stat, no download (cached by size+mtime)", [c for c in CALLS if c.startswith("head -c")], [])
os.utime(T + "/bulk/research/engine/MERGE-PLAN.md", (1, 1)); CALLS.clear(); app.review_remote_get(rec("/data/Agent/research/engine/MERGE-PLAN.md"), 0)
check("a changed mtime downloads again", len([c for c in CALLS if c.startswith("head -c")]), 1)
check("a txt under the remote ~/Agent works", app.review_remote_get(rec("/rhome/Agent/x/notes.txt"), 0)[0], b"hello")
check("refused: a credentials dir below the root (.claude)", app.review_remote_get(rec("/rhome/Agent/x/.claude/memory.md"), 0)[3].startswith("refused"))
check("refused: a symlink that leaves the root (realpath taken on the remote)", app.review_remote_get(rec("/rhome/Agent/x/link.txt"), 0)[3].startswith("refused"))
check("refused: outside every root", app.review_remote_get(rec("/etc/passwd.txt"), 0)[3].startswith("refused"))
check("refused: a path with .. is normalised first (/rhome/Agent/../../etc)", app.review_remote_get(rec("/rhome/Agent/../../etc/passwd.txt"), 0)[3].startswith("refused"))
check("refused: video (too big to pull over ssh)", app.review_remote_get(rec("/rhome/Agent/x/clip.mp4"), 0)[3].startswith("no remote preview"))
check("an image over its cap is refused, not truncated", app.review_remote_get(rec("/rhome/Agent/x/big.png"), 0)[3].startswith("too large"))
check("a missing file says so", app.review_remote_get(rec("/rhome/Agent/x/none.md"), 0)[3].startswith("file not found"))
check("a host the dash does not reach is refused", app.review_remote_get({**rec("/rhome/Agent/x/notes.txt"), "host": "evil"}, 0)[3].startswith("the file is on evil"))
check("a bad attachment index", app.review_remote_get(rec("/rhome/Agent/x/notes.txt"), 5)[3], "no such attachment")
CALLS.clear(); fi = app.review_fileinfo(rec("/data/Agent/research/engine/MERGE-PLAN.md", "/rhome/Agent/x/clip.mp4"), 0); fi2 = app.review_fileinfo(rec("/data/Agent/research/engine/MERGE-PLAN.md", "/rhome/Agent/x/clip.mp4"), 1)
check("the inbox listing makes no ssh call and marks a remote md previewable", (CALLS, fi["ok"], fi["kind"], fi["remote"]), ([], True, "md", "host-b"))
check("... and a remote video as not previewable", fi2["ok"], False)
print("all passed" if not bad else f"{bad} FAILED"); sys.exit(1 if bad else 0)
