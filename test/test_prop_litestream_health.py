"""Bug-class properties: the Litestream alert judges activity, the unit and the journal (#1155).

Before #1172 "the newest replica file is older than 120 s" was the whole rule. Litestream only
writes when the primary changed, so every idle stretch of the DB raised a HARD finding and an
alert: 56 false alerts in 6 days.

The real `db.litestream_health` and `dbalerts.litestream` run here on a temp dir holding real
files with generated mtimes (replica files, the primary, its -wal with or without frames), a
generated answer from the unit (active, down, no systemctl) and a generated journal:

  H1  an idle DB never alerts, however old its replica: unit not down, no error line, and no
      write to the primary more than the limit after the newest replica file. A reader's empty
      -wal is not a write, whatever its age.
  H2  the verdict is exactly: an error line in the journal, or a replica over the limit together
      with a unit that is down or a primary written more than the limit after it. The age it
      reports is the newest replica file's.
  H3  over any run of such states the operator hears once when an incident starts and once when
      it ends, and nothing in between
"""

import contextlib
import itertools
import os
import subprocess
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbalerts
from cct.config import Config

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=150)
SEQUENCES = settings(derandomize=True, database=None, deadline=None, max_examples=40)

NOW = 1_800_000_000.0
LIMIT = int(db.LITESTREAM_STALE_S)
AROUND_LIMIT = st.sampled_from([0, LIMIT - 1, LIMIT, LIMIT + 1])
AGE = st.one_of(AROUND_LIMIT, st.integers(0, 600_000))
# Seconds the primary (or its -wal) was written AFTER the newest replica file; negative: before.
LAG = st.one_of(AROUND_LIMIT, st.integers(-600_000, 600_000))
QUIET_LAG = st.one_of(AROUND_LIMIT.filter(lambda lag: lag <= LIMIT), st.integers(-600_000, LIMIT))
WAL = st.one_of(st.none(), st.tuples(st.booleans(), LAG))  # (holds frames, lag)
UNIT = st.sampled_from(["active", "down", "no systemctl"])
ERROR = st.sampled_from(
    ['level=ERROR msg="sync error" db=primary.sqlite', "time=x level=ERROR " + "e" * 300]
)
CHATTER = st.sampled_from(["level=INFO msg=replicating", "level=WARN msg=slow", "", "ERROR"])
JOURNAL = st.one_of(st.none(), st.lists(st.one_of(ERROR, CHATTER), max_size=5))
CLEAN_JOURNAL = st.one_of(st.none(), st.lists(CHATTER, max_size=5))
STATE = st.fixed_dictionaries(
    {
        "ages": st.lists(AGE, min_size=1, max_size=3),
        "primary": st.one_of(st.none(), LAG),
        "wal": WAL,
        "unit": UNIT,
        "journal": JOURNAL,
    }
)
IDLE = st.fixed_dictionaries(
    {
        "ages": st.lists(AGE, min_size=1, max_size=3),
        "primary": st.one_of(st.none(), QUIET_LAG),
        "wal": st.one_of(
            st.none(), st.tuples(st.just(False), LAG), st.tuples(st.just(True), QUIET_LAG)
        ),
        "unit": st.sampled_from(["active", "no systemctl"]),
        "journal": CLEAN_JOURNAL,
    }
)

_dirs = itertools.count()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("litestream")


def _cfg(home):
    root = home / f"d{next(_dirs)}"
    cfg = Config.from_env(
        {
            "HOME": str(root),
            "CCT_DIR": str(root / "cct"),
            "CCT_HOST": "boxa",
            "CCT_DB_LITESTREAM_DIR": str(root / "replica"),
        }
    )
    os.makedirs(os.path.join(cfg.db_litestream_dir, "generations"))
    os.makedirs(cfg.db_dir)
    return cfg


def _file(path, mtime, size=1):
    with open(path, "wb") as fh:
        fh.write(b"x" * size)
    os.utime(path, (mtime, mtime))


def _lay_out(cfg, state):
    """Put `state` on disk -> when the newest replica file was written."""
    generations = os.path.join(cfg.db_litestream_dir, "generations")
    earlier = [os.path.join(generations, f) for f in os.listdir(generations)]
    for path in [*earlier, db.primary_path(cfg), db.primary_path(cfg) + "-wal"]:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    newest = NOW - min(state["ages"])
    for i, age in enumerate(state["ages"]):
        _file(os.path.join(generations, f"{i:08d}.ltx"), NOW - age)
    for lag in [state["primary"]][: state["primary"] is not None]:
        _file(db.primary_path(cfg), newest + lag)
    for frames, lag in [state["wal"]][: state["wal"] is not None]:
        _file(db.primary_path(cfg) + "-wal", newest + lag, size=8 * frames)
    return newest


def _systemctl(unit):
    def run(*args):
        if unit == "no systemctl":
            raise FileNotFoundError("systemctl")
        return subprocess.CompletedProcess(args, 3 * (unit == "down"), "", "")

    return run


def _journalctl(journal):
    def run(*args):
        if journal is None:
            raise FileNotFoundError("journalctl")
        return subprocess.CompletedProcess(args, 0, "\n".join(journal) + "\n", "")

    return run


def _health(cfg, state):
    with (
        patch.object(db, "_now", lambda _cfg: NOW),
        patch.object(db, "_systemctl", _systemctl(state["unit"])),
        patch.object(db, "_journalctl", _journalctl(state["journal"])),
    ):
        return db.litestream_health(cfg)


def _unhealthy(state):
    """The stated rule, from the generated facts alone."""
    writes = [lag for lag in [state["primary"]] if lag is not None]
    writes += [lag for frames, lag in [state["wal"] or (False, 0)] if frames]
    behind = any(lag > LIMIT for lag in writes)
    old = min(state["ages"]) > LIMIT
    logged = any("level=ERROR" in line for line in state["journal"] or [])
    return logged or (old and (state["unit"] == "down" or behind))


@BUGPROP
@given(IDLE)
@example(
    {"ages": [86_400], "primary": -30, "wal": (False, 86_000), "unit": "active", "journal": []}
).via("#1155: an idle day, and a reader's empty -wal an hour ago")
@example(
    {"ages": [LIMIT + 1], "primary": LIMIT, "wal": (True, LIMIT), "unit": "active", "journal": None}
)
@example({"ages": [600_000], "primary": None, "wal": None, "unit": "no systemctl", "journal": []})
def test_h1_an_idle_db_never_alerts_however_old_its_replica(home, state):
    cfg = _cfg(home)
    _lay_out(cfg, state)

    age, why = _health(cfg, state)

    assert (age, why) == (float(min(state["ages"])), "")
    assert dbalerts.litestream(cfg, age, db.LITESTREAM_STALE_S, why) == ""


@BUGPROP
@given(STATE)
@example({"ages": [LIMIT + 1], "primary": LIMIT + 1, "wal": None, "unit": "active", "journal": []})
@example({"ages": [LIMIT], "primary": 9_000, "wal": None, "unit": "down", "journal": []})
@example({"ages": [LIMIT + 1], "primary": None, "wal": None, "unit": "down", "journal": None})
@example({"ages": [0], "primary": 0, "wal": None, "unit": "active", "journal": ["level=ERROR x"]})
@example({"ages": [9_000], "primary": 0, "wal": (True, 500), "unit": "active", "journal": []})
def test_h2_the_verdict_follows_from_journal_unit_and_activity(home, state):
    cfg = _cfg(home)
    _lay_out(cfg, state)

    age, why = _health(cfg, state)

    assert age == float(min(state["ages"]))  # the NEWEST replica file is the replica's age
    assert bool(why) == _unhealthy(state)
    errors = [line for line in state["journal"] or [] if "level=ERROR" in line]
    assert all(errors[-1][:160] in why for _newest in errors[-1:])  # the reason names the line


@SEQUENCES
@given(st.lists(st.one_of(STATE, IDLE), min_size=1, max_size=8))
def test_h3_one_alert_when_an_incident_starts_one_line_when_it_ends(home, states):
    cfg = _cfg(home)
    said, was_unhealthy = [], False
    expected = []
    for state in states:
        _lay_out(cfg, state)
        age, why = _health(cfg, state)
        said.append(dbalerts.litestream(cfg, age, db.LITESTREAM_STALE_S, why))
        now_unhealthy = _unhealthy(state)
        expected.append(
            {(False, True): "alert", (True, False): "recovered"}.get(
                (was_unhealthy, now_unhealthy), ""
            )
        )
        was_unhealthy = now_unhealthy

    assert said == expected
