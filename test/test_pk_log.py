"""PK / LOG section — peek (read-only) + log (TEST_SPEC §8)."""

import json
import os

import pytest
from test_hb import spawn

pytestmark = pytest.mark.integration


def test_pk_01_peek_is_read_only_and_no_revive(iso):
    name, uuid = spawn(iso, "peektarget")
    tp = iso.transcript_path(iso.agent_root, uuid)
    before = open(tp, "rb").read()
    r = iso.run("peek", name, check=0)
    assert "🔎" in r.stdout
    # no keystroke reached the target: transcript byte-identical
    assert open(tp, "rb").read() == before
    # dormant target: peek does NOT revive it — clear error + hint
    iso.tmux("kill-session", "-t", "=" + name)
    r2 = iso.run("peek", name)
    assert r2.returncode != 0
    assert "does NOT revive" in r2.stderr or "resume it first" in r2.stderr
    assert name not in iso.live_sessions()  # stayed dormant


def test_pk_02_peek_shows_state_lines_messages(iso):
    name, uuid = spawn(iso, "peekinfo")
    iso.run(
        "send",
        name,
        "hello there",
        env={
            "CCT_SEND_SETTLE_TIMEOUT": "8",
            "CCT_SEND_TOTAL_TIMEOUT": "12",
            "CCT_SEND_VERIFY_TIMEOUT": "3",
        },
        check=0,
    )
    r = iso.run("peek", name, "20", "--full", check=0)
    assert "idle" in r.stdout or "cooking" in r.stdout
    assert "terminal" in r.stdout
    assert "recent messages" in r.stdout
    assert "hello there" in r.stdout  # last message shown


def test_pk_03_peek_nonexistent_errors_with_hint(iso):
    r = iso.run("peek", iso.name("ghost"))
    assert r.returncode != 0
    assert "no live session" in r.stderr
    assert "cct who" in r.stderr or "resume" in r.stderr


def test_log_01_tail_filter_corrupt_tolerant(iso):
    # seed the bus directly with good + corrupt lines
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "messages.jsonl")
    with open(bus, "w") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "t1",
                    "from": "a",
                    "to": "b",
                    "project": "px",
                    "priority": "normal",
                    "kind": "send",
                    "text": "one",
                }
            )
            + "\n"
        )
        fh.write("{ THIS IS CORRUPT GARBAGE }\n")  # mid-file corruption
        fh.write(
            json.dumps(
                {
                    "ts": "t2",
                    "from": "c",
                    "to": "d",
                    "project": "py",
                    "priority": "normal",
                    "kind": "send",
                    "text": "two",
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "ts": "t3",
                    "from": "e",
                    "to": "f",
                    "project": "px",
                    "priority": "high",
                    "kind": "dm",
                    "text": "three",
                }
            )
            + "\n"
        )
    r = iso.run("log", check=0)
    assert "one" in r.stdout and "two" in r.stdout and "three" in r.stdout
    # filter by project
    r2 = iso.run("log", "px", check=0)
    assert "one" in r2.stdout and "three" in r2.stdout and "two" not in r2.stdout
    # tail N
    r3 = iso.run("log", "1", check=0)
    assert "three" in r3.stdout and "one" not in r3.stdout


def test_log_02_missing_bus_friendly_empty(iso):
    r = iso.run("log", check=0)
    assert r.returncode == 0
    assert "no messages" in r.stdout
