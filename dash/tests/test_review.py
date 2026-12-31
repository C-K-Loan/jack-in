#!/usr/bin/env python3
"""REVIEW items: parsing, ordering, file guardrails. Nothing is sent. Run: python3 tests/test_review.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile, time
ROOT = tempfile.mkdtemp()  # #24 C2: previews are confined to review roots; this test's files live under one
os.environ["CCT_DASH_REVIEW_ROOTS"] = ROOT
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}" + ("" if ok else f"   expected {want!r}"))

pr = app.parse_reason("working | REVIEW: render of the new hero file:/tmp/a.png file:/tmp/notes.md | Q: ship it?")
check("REVIEW parsed with two files, text cleaned", [(r["text"], r["files"]) for r in pr["reviews"]], [("render of the new hero", ["/tmp/a.png", "/tmp/notes.md"])])
check("... and the Q next to it is still a Q, REVIEW is not part of the plain reason", (pr["qs"], pr["plain"]), (["ship it?"], "working"))
check("a URL is not a file token", app.parse_reason("REVIEW: see https://x.example/a.png file:https://x.example/b.png")["reviews"][0]["files"], [])
check("a relative path is not a file token", app.parse_reason("REVIEW: x file:rel/a.png")["reviews"][0]["files"], [])
check("REVIEW with no files is kept (text only)", app.parse_reason("REVIEW: milestone reached")["reviews"], [{"text": "milestone reached", "files": []}])

D = {"a": {"src": "status-file", "uuid": "u-a", "host": "", "fleet": "f", "task": "t", "badge": "working", "parsed": pr, "reason": "", "age_s": 5}}
live = app.live_items(D, [], 1_800_000_000)
kinds = sorted(v["kind"] for v in live.values())
check("a review and a question become items", kinds, ["q", "review"])
its = [{**v, "first_seen": 1} for v in live.values()] + [{"kind": "hard", "first_seen": 5}, {"kind": "nudge", "first_seen": 0}]
check("order: HARD, question, REVIEW, nudge", [i["kind"] for i in sorted(its, key=app.inbox_order)], ["hard", "q", "review", "nudge"])

d = tempfile.mkdtemp(dir=ROOT)
def mk(name, data=b"x"):
    p = os.path.join(d, name); open(p, "wb").write(data); return p
os.makedirs(os.path.join(d, ".ssh")); 
rec = {"kind": "review", "host": "", "files": [mk("a.md", b"# hi"), mk("b.png", b"\x89PNG"), mk("c.exe"), os.path.join(d, "gone.md"), mk("e.mp4"), "http://x/a.md", mk(".ssh/k.md"), "rel/a.md"]}
r = lambda k: app.review_file(rec, k)[4]
check("md ok", r(0), ""); check("png ok", r(1), ""); check("mp4 ok", r(4), "")
check("exe refused", r(2).startswith("no preview"), True)
check("missing file", r(3), "file not found")
check("URL refused", r(5), "not an absolute local path")
check("credentials dir refused", r(6), "refused: credentials or config directory")
check("relative path refused", r(7), "not an absolute local path")
check("index out of range", app.review_file(rec, 99)[4], "no such attachment")
check("remote host item is not read", app.review_file({**rec, "host": "host-b2"}, 0)[4].startswith("the file is on host-b2"), True)
link = os.path.join(d, "l.md"); os.symlink("/etc/passwd", link)
check("symlink to a non-allowed type resolves and is refused", app.review_file({**rec, "files": [link]}, 0)[4].startswith("no preview"), True)
# --- #24 C2: roots. An agent-chosen path outside every root is not served, whatever its type.
out = tempfile.mkdtemp()   # NOT under ROOT
open(os.path.join(out, "o.md"), "wb").write(b"# secret")
check("a file outside every review root is refused", app.review_file({**rec, "files": [os.path.join(out, "o.md")]}, 0)[4].startswith("refused: outside the review roots"), True)
check("... unless it is under the item's OWN cwd", app.review_file({**rec, "cwd": out, "files": [os.path.join(out, "o.md")]}, 0)[4], "")
link2 = os.path.join(d, "l2.md"); os.symlink(os.path.join(out, "o.md"), link2)
check("a symlink from inside a root to outside resolves and is refused", app.review_file({**rec, "files": [link2]}, 0)[4].startswith("refused: outside"), True)
for dot in (".claude", ".codex", ".config", ".cct"):
    os.makedirs(os.path.join(d, dot), exist_ok=True); p = mk(f"{dot}/mem.md")
    check(f"{dot} below a root is refused", app.review_file({**rec, "files": [p]}, 0)[4], "refused: credentials or config directory")
up = os.path.join(ROOT, ".cct", "dash-uploads"); os.makedirs(up, exist_ok=True)
app.REVIEW_ROOTS.append(up); open(os.path.join(up, "shot.png"), "wb").write(b"\x89PNG")
check("the uploads dir is a root even though .cct is in ITS path (deny applies below the root)", app.review_file({**rec, "files": [os.path.join(up, "shot.png")]}, 0)[4], "")
big = mk("big.png", b"0"); open(big, "r+b").truncate(13 << 20)
check("oversized image reported, not served", app.review_fileinfo({**rec, "files": [big]}, 0)["ok"], False)
# --- rel: files an attached md points at
import tempfile as _tf
_d = _tf.mkdtemp(dir=ROOT); os.makedirs(os.path.join(_d, "img")); _out = _tf.mkdtemp(dir=ROOT)
for _n in ("r.md", "img/a.png", "other.md"):
    open(os.path.join(_d, _n), "wb").write(b"x")
open(os.path.join(_out, "o.png"), "wb").write(b"x")
_rec = {"kind": "review", "host": "", "files": [os.path.join(_d, "r.md"), os.path.join(_d, "img/a.png")]}
check("rel image inside the md folder resolves", app.review_rel(_rec, 0, "img/a.png")[4], "")
check("rel escaping the folder is refused", app.review_rel(_rec, 0, "../" + os.path.basename(_out) + "/o.png")[4] != "", True)
check("rel absolute path outside is refused", app.review_rel(_rec, 0, os.path.join(_out, "o.png"))[4] != "", True)
check("rel %2e%2e escape is refused", app.review_rel(_rec, 0, "%2e%2e/" + os.path.basename(_out) + "/o.png")[4] != "", True)
check("rel from a non-md attachment is refused", app.review_rel(_rec, 1, "a.png")[4] != "", True)
check("rel unsafe type is refused", app.review_rel(_rec, 0, "r.py")[4] != "", True)

print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
