"""What the bus was told, `cct log` gives back (Fable lane 4, theme 27).

The bus (`messages.jsonl`) is the one record of every message between agents and the human, and
the house rule says a journal is never deleted or pruned. The real
`bus.log_message` and the real `peek.log` on one host in file mode and on a DB primary
(`CCT_DB_STORES=bus`), side by side, over generated messages, sizes and caps:

  B1  THE LOG IS EVERY MESSAGE, in the order they were logged, however often the bus rotated.
  B2  THE GENERATIONS ARE THE LOG: the numbered segments, `<bus>.1` and the bus, read in that
      order, hold exactly the messages, each once.
  B3  DB MODE SHOWS EVERY MESSAGE, queued or applied, and its local bus is never rotated.
  B4  `cct log <n> <project>` is the last n of that project's rows, in both modes.

Two former counterexamples, the last two tests:

  X38 The second rotation used to REPLACE the older generation: it now becomes a segment.
  X39 The documented backfill at the cutover to the DB store (`cct bus import --apply`) used to
      read the active file only: it now takes every generation, oldest first, exactly once.
"""

import contextlib
import io
import itertools
import json
import os
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import bus, cli, db, dbq, lifecycle, peek
from cct.config import Config

_seq = itertools.count()
ON = {"CCT_DB": "on", "CCT_DB_STORES": "bus", "CCT_DB_PRIMARY": "local"}
MESSAGE = st.tuples(st.integers(0, 120), st.sampled_from(["p", "q"]))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("bushistory")


def _env(home, cap):
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
    env |= {"CCT_TEST_MODE": "1", "CCT_PROFILE": "/nonexistent/bus-prop"}
    return env | {"CCT_BUS_MAX_BYTES": str(cap), "PATH": os.environ["PATH"]}


def _host(env):
    cfg = Config.from_env(env)
    cfg.ensure_dirs()
    if cfg.db_enabled:
        db.init(cfg)
    return cfg


@contextlib.contextmanager
def _quiet():
    """No detached queue drainer is started and nothing is printed."""
    sink = io.StringIO()
    with (
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),
        contextlib.redirect_stdout(sink),
        contextlib.redirect_stderr(sink),
    ):
        yield


def _say(cfg, text, project="p"):
    with _quiet():
        bus.log_message(cfg, "a", "b", project, "normal", "msg", text)


def _log(cfg, n=10**6, project=None):
    """`cct log <n> [project] --json`: the texts, oldest first."""
    out = io.StringIO()
    with _quiet():
        assert peek.log(cfg, None, n=n, project=project, as_json=True, out=out) == 0
    return [(r["text"], r["project"]) for r in json.loads(out.getvalue())]


def _lines(path):
    """The messages one bus file holds."""
    with open(path, encoding="utf-8") as fh:
        return [(r["text"], r["project"]) for r in map(json.loads, fh)]


@given(
    st.sampled_from([300, 700, 10**9]),
    st.lists(MESSAGE, min_size=1, max_size=12),
    st.integers(0, 12),
    st.integers(1, 6),
)
@example(300, [(90, "p"), (90, "q"), (0, "p"), (90, "p"), (90, "q"), (90, "p"), (90, "p")], 3, 2)
def test_b1_to_b4_the_log_is_what_the_bus_was_told(home, cap, messages, drain_at, last):
    env = _env(home, cap)
    file, base = _host(env), _host(_env(home, cap) | ON)
    told = []
    for n, (size, project) in enumerate(messages):
        text = f"m{n} " + "x" * size
        told.append((text, project))
        _say(file, text, project)
        _say(base, text, project)
        if n == drain_at:
            with _quiet():
                dbq.drain(base)
        assert _log(file) == told, n  # B1
        assert [m for p in bus.generations(file) for m in _lines(p)] == told, n  # B2
        assert (_log(base), bus.generations(base)) == (told, [base.bus]), n  # B3
        assert _lines(base.bus) == told, n  # B3
    for cfg, rows in ((file, told), (base, told)):
        for project in ("p", "q"):
            mine = [r for r in rows if r[1] == project]
            assert _log(cfg, last, project) == mine[-last:], (cfg.db_enabled, project)  # B4


def test_x38_a_message_the_bus_took_stays_on_disk(home):
    host = _host(_env(home, 300))
    for n in range(9):
        _say(host, f"m{n} " + "x" * 90)
    kept = b""
    for folder, _dirs, files in os.walk(host.cct_dir):
        for name in files:
            with open(os.path.join(folder, name), "rb") as fh:
                kept += fh.read()
    assert [n for n in range(9) if f'"m{n} x'.encode() not in kept] == []


def test_x39_the_cutover_to_the_db_store_shows_what_the_files_showed(home):
    env = _env(home, 300)
    host = _host(env)
    for n in range(9):
        _say(host, f"m{n} " + "x" * 90)
    before = _log(host)
    assert len(before) == 9 and len(bus.generations(host)) > 3  # segments, `.1` and the bus
    host = _host(env | ON)
    for _ in range(2):  # the second import replays: exactly once
        with _quiet():
            assert cli._dispatch(host, ["bus", "import", "--apply"]) == 0
            assert _log(host) == before  # queued, not applied yet
            dbq.drain(host)
        assert _log(host) == before
        with contextlib.closing(db.open_read(host, bootstrap=False)) as con:
            rows = [
                json.loads(r[0])["text"] for r in con.execute("SELECT body FROM bus ORDER BY seq")
            ]
        assert rows == [text for text, _project in before]
    # the store goes off, the bus rotates on, the store comes back: still each message once
    off = _host(env)
    for n in range(9, 13):
        _say(off, f"m{n} " + "x" * 90)
    before = _log(off)
    with _quiet():
        assert cli._dispatch(host, ["bus", "import", "--apply"]) == 0
        dbq.drain(host)
    assert _log(host) == before and len(before) == 13
