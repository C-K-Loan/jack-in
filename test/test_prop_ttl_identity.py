"""W1 property test: the TTL record follows the identity, on the REAL mapping store.

Any order of spawn / rename / kill / archive / roll / id capture / monitor sweep over three names:

  T1  an agent spawned without a TTL is never warned, killed or archived by the sweep
  T2  a live agent with a TTL always has its own record under the name it has now
  T3  once every budget is spent, no agent with a TTL is still live, and every other one still is

`formal/ttl_reaper.py` proves T1 and T2 exhaustively for two names on a fake store.
"""

import contextlib
import io
import json
import os
import tempfile
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
from hypothesis import example, given
from hypothesis import strategies as st

from cct import archive, mapping, monitor, rename, ttl
from cct.config import Config

NAMES = ("a", "b", "c")
STEP = ttl.WARN_GRACE + 1

name = st.sampled_from(NAMES)
OPS = st.one_of(
    st.tuples(st.just("spawn"), name, st.sampled_from(["ttl", "ttl-codex", "real", "real-codex"])),
    st.tuples(st.just("rename"), name, name),
    st.tuples(st.sampled_from(["kill", "archive", "roll", "capture", "sweep"]), name, st.just("")),
)


class Fleet:
    """The real store and the real sweep; tmux is a set of live names."""

    def __init__(self, tmp):
        env = {
            "HOME": tmp,
            "CCT_DIR": f"{tmp}/cct",
            "CCT_PROFILE": f"{tmp}/none",
            "CCT_HOST": "box",
        }
        self.cfg, self.tmux, self.now = Config.from_env(env), self, 1000.0
        self.live, self.timed, self.touched, self.serial = (
            {},
            set(),
            [],
            0,
        )  # live: name -> cct_uuid

    def has_live(self, n):
        return n in self.live

    def mapping(self, n):
        return mapping.load(self.cfg, n)

    def kill_session(self, n):
        self.touched.append(self.live.pop(n))

    def send(self, cfg, world, n, text, **kw):
        self.touched.append(self.live[n])
        return 0

    def archive(self, cfg, world, names, **kw):
        for n in names:
            self.touched.append(self.mapping(n)["cct_uuid"])
            mapping.archive_mapping(self.cfg, n, why="ttl", check=bool)

    def new_uuid(self):
        self.serial += 1
        return f"00000000-0000-4000-8000-{self.serial:012d}"

    def can(self, op, n, arg):
        mapped = self.mapping(n) is not None
        return {
            "spawn": not mapped,
            "rename": mapped
            and self.mapping(arg) is None
            and arg not in mapping.archived_names(self.cfg),
            "kill": n in self.live,
            "archive": mapped and n not in self.live,
            "roll": mapped and bool(self.mapping(n)["uuid"]),
            "capture": mapped and not self.mapping(n)["uuid"],
            "sweep": True,
        }[op]

    def spawn(self, n, kind):
        uuid = "" if kind.endswith("codex") else self.new_uuid()
        m = mapping.upsert(
            self.cfg,
            n,
            cwd="/w",
            uuid=uuid,
            engine="claude",
            started_at=self.now,
            allow_archived=True,
        )
        self.live[n] = m["cct_uuid"]
        if kind.startswith("ttl"):
            self.timed.add(m["cct_uuid"])
            ttl.record(self.cfg, n, uuid, 100, "--ttl", now=self.now, ident=m["cct_uuid"])

    def rename(self, n, new):
        mapping.rename_mapping(self.cfg, n, new)
        rename._sweep_satellites(self.cfg, n, new)
        self.live.update({new: self.live.pop(n)} if n in self.live else {})

    def roll(self, n, _):
        old = self.mapping(n)
        hist = [*old.get("history", []), {"uuid": old["uuid"]}]
        mapping.set_fields(self.cfg, n, uuid=self.new_uuid(), history=hist)

    def capture(self, n, _):
        mapping.set_fields(self.cfg, n, uuid=self.new_uuid())

    def kill(self, n, _):
        del self.live[n]

    def do_archive(self, n, _):
        mapping.archive_mapping(self.cfg, n, why="by hand", check=bool)

    def sweep(self, _n, _arg):
        self.now += STEP
        ttl.sweep(self.cfg, self, io.StringIO(), now=self.now)


def _record_ident(cfg, n):
    with open(ttl.record_path(cfg, n), encoding="utf-8") as fh:
        return json.load(fh)["ident"]


@given(st.lists(OPS, max_size=14))
@example([("spawn", "a", "ttl-codex"), ("rename", "a", "b"), ("spawn", "a", "real-codex")])
@example([("spawn", "a", "ttl"), ("roll", "a", ""), ("sweep", "a", ""), ("rename", "a", "b")])
@example(  # a leftover record at the rename target
    [
        ("spawn", "a", "ttl"),
        ("rename", "a", "b"),
        ("rename", "b", "c"),
        ("kill", "c", ""),
        ("archive", "c", ""),
        ("spawn", "c", "real"),
        ("rename", "c", "b"),
        ("spawn", "a", "ttl"),
        ("capture", "a", ""),
    ]
)
def test_the_ttl_follows_the_identity(ops):
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        f = Fleet(tmp)
        stack.enter_context(mock.patch.object(archive, "run", f.archive))
        stack.enter_context(mock.patch("cct.messaging.send", f.send))
        stack.enter_context(mock.patch.object(monitor, "classify", return_value="idle"))
        stack.enter_context(mock.patch("os.fsync"))  # a throwaway store
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        do = {"archive": f.do_archive}
        for op, n, arg in ops:
            if f.can(op, n, arg):
                do.get(op, getattr(f, op))(n, arg)
            assert set(f.touched) <= f.timed  # T1
            for at, ident in f.live.items():  # T2
                assert ident not in f.timed or _record_ident(f.cfg, at) == ident
        real = {i for i in f.live.values() if i not in f.timed}
        for _ in range(3):
            f.sweep("", "")
        assert set(f.live.values()) == real and set(f.touched) <= f.timed  # T3
        assert not os.path.exists(os.path.join(tmp, ".claude", "settings.json"))
