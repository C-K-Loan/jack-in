"""live_items looks up each declared row's cwd in ONE pass over the cached rows (it scanned every row once per name: rows x rows per /api/state build), with the answers of the scan."""

import _bootstrap  # noqa: F401  (isolates the host profile/DB before the app is imported)

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from srv import inbox


def scan(name):
    """The lookup as it was: the first row of that name that is not remote."""
    for r in (app.CACHE["data"] or {}).get("rows", []):
        if r.get("name") == name and not r.get("remote"):
            w = os.path.realpath(r.get("cwd") or "/")
            return w if w.count("/") >= 3 and w != app.HOME else ""
    return ""


class Rows(list):
    """Counts how often the row list is walked."""

    walks = 0

    def __iter__(self):
        Rows.walks += 1
        return super().__iter__()


root = os.path.realpath(tempfile.mkdtemp(prefix="rowcwd-"))
for d in ("a/b/one", "a/b/two", "a/b/three"):
    os.makedirs(os.path.join(root, d))
os.symlink(os.path.join(root, "a/b/one"), os.path.join(root, "link"))
P = lambda d: os.path.join(root, d)
rows = Rows([
    {"name": "dup", "cwd": P("a/b/zero"), "remote": True},  # a remote row of the same name comes first: skipped
    {"name": "dup", "cwd": P("a/b/one")},  # the first LOCAL row wins
    {"name": "dup", "cwd": P("a/b/two")},
    {"name": "host:far", "cwd": P("a/b/three"), "remote": True},  # remote only: no local root
    {"name": "linked", "cwd": P("link")},  # resolved: the symlink's target
    {"name": "nocwd"},
    {"name": "emptycwd", "cwd": ""},
    {"name": "slash", "cwd": "/"},
    {"name": "home", "cwd": app.HOME},
    {"cwd": P("a/b/three")},  # a row without a name answers no name
    {"name": "last", "cwd": P("a/b/three")},
])
app.CACHE["data"] = {"rows": rows}
NAMES = ["dup", "host:far", "linked", "nocwd", "emptycwd", "slash", "home", "last", "nobody", ""]
want = {n: scan(n) for n in NAMES}
assert want["dup"] == P("a/b/one") and want["linked"] == P("a/b/one") and want["last"] == P("a/b/three"), want
assert [want[n] for n in ("host:far", "nocwd", "emptycwd", "slash", "home", "nobody", "")] == [""] * 7, want
# one name at a time (typed items, tests): the same answers
assert {n: app._row_cwd(n) for n in NAMES} == want
# a caller's own index: the same answers, and the rows are walked once for all names
Rows.walks = 0
first = inbox._local_rows()
assert {n: inbox._row_cwd(n, first) for n in NAMES} == want and Rows.walks == 1
assert list(first) == ["dup", "linked", "nocwd", "emptycwd", "slash", "home", None, "last"] and first["dup"] is rows[1]

# live_items: every status-file row gets the scan's cwd, with ONE walk of the rows where there was one per row
declared = {n: {"src": "status-file", "parsed": {"qs": ["q for " + n]}, "uuid": "u-" + n} for n in NAMES if n}
declared["notstatus"] = {"src": "registry", "parsed": {"qs": ["never an item"]}}
Rows.walks = 0
items = app.live_items(declared, [], 1000.0)
assert Rows.walks == 1, Rows.walks
assert {i["name"]: i["cwd"] for i in items.values()} == {n: want[n] for n in NAMES if n}
# nothing collected yet (a cold dash): no rows, no roots
for empty in (None, {}, {"rows": []}):
    app.CACHE["data"] = empty
    assert app._row_cwd("dup") == "" and inbox._local_rows() == {}
    assert [i["cwd"] for i in app.live_items({"dup": declared["dup"]}, [], 1000.0).values()] == [""]
print("ok")
