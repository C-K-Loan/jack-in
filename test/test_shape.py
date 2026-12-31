"""SHP — the dummy engine's transcript records, in the shapes the readers consume.

This is the dummy half of LIVE-06 (test_live.py). `DUMMY_SHAPES` is the contract both engines
must meet: the keys the dummy ALWAYS writes for every record type a reader consumes. SHP-01
proves the dummy meets it (cheap, always on); LIVE-06 proves the REAL claude still does (opt-in,
spends a turn). The day claude renames `customTitle` or drops `content` from a queue record, the
dummy keeps passing every other suite and LIVE-06 goes red -- which is the point: mock drift
becomes a red test instead of a silent lie.
"""

from __future__ import annotations

import json
import os

import pytest
from conftest import wait_for

from cct import transcripts as T

pytestmark = pytest.mark.integration

READER_TYPES = ("user", "assistant", "queue-operation", "custom-title")
# the keys every record of that type MUST carry (what the readers key on), per engine
DUMMY_SHAPES: dict[str, dict[str, set[str]]] = {
    "user": {"keys": {"type", "message"}, "message_keys": {"role", "content"}},
    "assistant": {"keys": {"type", "message"}, "message_keys": {"role", "content"}},
    "queue-operation": {"keys": {"type", "operation", "timestamp"}, "message_keys": set()},
    "custom-title": {"keys": {"type", "customTitle"}, "message_keys": set()},
}


def record_shapes(jf: str) -> dict[str, dict[str, set[str]]]:
    """Per record type: the keys EVERY record carries, the keys every `message` carries, and
    the `operation` values seen. Corrupt lines are skipped as every reader skips them."""
    out: dict[str, dict[str, set[str]]] = {}
    with open(jf, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:  # pragma: no cover  # defensive-unreachable (corrupt line)
                continue
            if not isinstance(rec, dict) or rec.get("type") not in READER_TYPES:
                continue
            t = str(rec["type"])
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            cur = out.get(t)
            if cur is None:
                out[t] = {"keys": set(rec), "message_keys": set(msg), "ops": set()}
            else:
                cur["keys"] &= set(rec)
                cur["message_keys"] &= set(msg)
            if t == "queue-operation" and rec.get("operation"):
                out[t]["ops"].add(str(rec["operation"]))
    return out


def assert_meets(shapes: dict[str, dict[str, set[str]]], who: str) -> None:
    for t, want in DUMMY_SHAPES.items():
        assert t in shapes, f"{who} wrote no {t} record"
        missing = want["keys"] - shapes[t]["keys"]
        assert not missing, f"{who}'s {t} records lack {sorted(missing)}"
        mk = want["message_keys"] - shapes[t]["message_keys"]
        assert not mk, f"{who}'s {t} message lacks {sorted(mk)}"


def test_shp_01_the_dummy_writes_every_record_type_in_the_documented_shape(iso):
    name = iso.name("shape")
    # busy right after boot (a long turn), queue records on: the send lands mid-turn and is
    # queued, then replayed -- so user, assistant, queue-operation and the titler's custom-title
    # all appear in one session
    iso.run(
        name,
        "--detach",
        "--new",
        env={"BUSY_SECONDS": "6", "DUMMY_NARROW_FOOTER": "1", "DUMMY_QUEUE_OPS": "1"},
        check=0,
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    r = iso.run(
        "send",
        "--",
        name,
        "say PONG6",
        env={"CCT_SEND_SETTLE_TIMEOUT": "20", "CCT_SEND_TOTAL_TIMEOUT": "40"},
        check=None,
        timeout=60,
    )
    assert r.returncode in (0, 5), r.stderr  # queued (5) or landed inside the window (0)
    m = iso.read_mapping(name)
    jf = wait_for(lambda: T.find_transcript(iso.cfg, m["uuid"]), desc="transcript")
    wait_for(lambda: T.payload_ran(jf, "say PONG6"), desc="the queued payload ran", timeout=30)
    wait_for(lambda: "custom-title" in open(jf, encoding="utf-8").read(), desc="titled")
    shapes = record_shapes(jf)
    assert_meets(shapes, "the dummy")
    assert "enqueue" in shapes["queue-operation"]["ops"], shapes["queue-operation"]
    assert os.path.basename(jf).endswith(".jsonl")
