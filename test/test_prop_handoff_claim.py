"""Bug-class property: a delivery whose reported path is not the payload, or that writes over
something that was already there (#1344).

`cct handoff` copies a file or a folder into `<root>/<org>/<fleet>/<date>-<name>` and reports
that path to the human. The first live handoff reported a path that was a FOLDER with the file
inside it: the claim (the atomic "this name is mine") was a mkdir for both shapes. The fix
states the rule: the claim matches the payload and is exclusive, any name that exists (a
dangling link too) walks the `-2`, `-3` suffixes, and a copy that fails drops only the empty
claim it made itself.

Generated: a run of deliveries into one fleet folder through the real `handoff._deliver` (the
leg where the target is this host): files and folders under two names, something planted at the
next free name before a delivery (a file, an empty file, a folder, a link, a dangling link),
and sources that cannot be read, so the copy fails for real.

  H1  nothing is written over: whatever was in the folder before a delivery, planted or
      delivered, is there unchanged after it, whether it worked or failed
  H2  the reported path is the payload: a file for a file, with its bytes, a folder for a
      folder, with its tree; and it is the first free name of the suffix walk
  H3  a failed copy leaves the folder exactly as it was (no empty stub at the reported path)
"""

import os
import tempfile
from types import SimpleNamespace
from unittest import mock

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import handoff
from cct.errors import CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=120)

BASES = ["2026-12-21-report.md", "2026-12-21-proj"]
PLANTS = ["", "file", "empty", "dir", "dangling", "link"]
DELIVERY = st.tuples(
    st.sampled_from(BASES),
    st.booleans(),  # a folder (else a file)
    st.sampled_from(PLANTS),  # what sits at the next free name first
    st.booleans(),  # the source cannot be read: the copy fails
)


def _look(top):
    """The folder as data: {path from top: what is there}."""
    seen = {}
    for folder, dirs, files in os.walk(top):
        for name in [*dirs, *files]:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, top)
            kind = "link" if os.path.islink(path) else "dir" if os.path.isdir(path) else "file"
            seen[rel] = (
                kind,
                {"link": os.readlink, "dir": lambda p: "", "file": _read}[kind](path),
            )
    return seen


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _free(folder, base):
    """The first name of the suffix walk nothing sits at."""
    walk = [base, *(f"{base}-{i}" for i in range(2, 99))]
    return next(leaf for leaf in walk if not os.path.lexists(os.path.join(folder, leaf)))


def _plant(folder, leaf, what):
    """Put something of someone else's at `folder/leaf`."""
    path = os.path.join(folder, leaf)
    makers = {
        "": lambda: None,
        "file": lambda: _write(path, b"someone else's bytes"),
        "empty": lambda: _write(path, b""),
        "dir": lambda: os.makedirs(os.path.join(path, "inner")),
        "dangling": lambda: os.symlink(os.path.join(folder, "nowhere"), path),
        "link": lambda: os.symlink(os.path.join(folder, "kept.txt"), path),
    }
    makers[what]()


def _write(path, body):
    with open(path, "wb") as fh:
        fh.write(body)


def _source(tmp, n, is_dir, unreadable):
    """A payload of its own: a file, or a folder with a file and a link in it."""
    src = os.path.join(tmp, f"src-{n}")
    if is_dir:
        os.makedirs(os.path.join(src, "sub"))
        _write(os.path.join(src, "sub", "data.txt"), f"tree {n}".encode())
        os.symlink("sub/data.txt", os.path.join(src, "a-link"))
    else:
        _write(src, f"file {n}".encode())
    os.chmod(src, 0 if unreadable else 0o755)
    return src


@BUGPROP
@given(st.lists(DELIVERY, min_size=1, max_size=6))
@example([(BASES[0], False, "", False)])  # the first live handoff: one file
@example(
    [
        (BASES[0], False, "dangling", False),
        (BASES[0], True, "empty", False),
        (BASES[0], False, "file", True),
        (BASES[0], True, "dir", True),
        (BASES[1], True, "link", False),
        (BASES[0], False, "", False),
    ]
)
def test_h1_h2_h3_a_delivery_is_its_payload_and_writes_over_nothing(deliveries):
    with (
        tempfile.TemporaryDirectory(prefix="ho-") as tmp,
        mock.patch.object(handoff.remote, "self_labels", return_value={"here"}),
    ):
        root = os.path.join(tmp, "root")
        folder = os.path.join(root, "misc", "fl")
        os.makedirs(folder)
        _write(os.path.join(folder, "kept.txt"), b"kept")
        sources = []
        try:
            for n, (base, is_dir, plant, unreadable) in enumerate(deliveries):
                _plant(folder, _free(folder, base), plant)
                want = os.path.join(folder, _free(folder, base))
                before = _look(folder)
                src = _source(tmp, n, is_dir, unreadable)
                sources.append(src)
                p = {"src": src, "root": root, "org": "misc", "fleet": "fl", "base": base}
                try:
                    dest = handoff._deliver(SimpleNamespace(), "here", p)
                except CctError:
                    dest = ""
                after = _look(folder)
                case = (deliveries, n)
                assert {k: after.get(k) for k in before} == before, case  # H1
                assert bool(dest) != unreadable and dest in ("", want), (case, dest)
                new = {k: v for k, v in after.items() if k not in before}
                leaf = os.path.basename(want)
                tree = {
                    leaf: ("dir", ""),
                    f"{leaf}/sub": ("dir", ""),
                    f"{leaf}/sub/data.txt": ("file", f"tree {n}".encode()),
                    f"{leaf}/a-link": ("link", "sub/data.txt"),
                }
                one = {leaf: ("file", f"file {n}".encode())}
                assert new == ({} if unreadable else tree if is_dir else one), (case, new)  # H2 H3
        finally:
            for path in [root, *sources]:
                os.chmod(path, 0o755)
