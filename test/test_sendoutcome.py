"""M24 finding 2: one durable sender-side bus row per send that did not deliver."""

from __future__ import annotations

import calendar
import json
import time

import pytest
from test_netoutbox import _link
from test_snd import send, spawn_ready

from cct import errors, sendoutcome
from cct.resolve import World


def _epoch(stamp):
    return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))


def _outcomes(iso):
    return [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send-outcome"' in ln]


def test_so_01_an_unknown_target_leaves_a_refusal_row_without_the_payload(iso):
    name = iso.name("nobody")
    r = iso.run("send", name, "SECRET-BODY-123")
    assert r.returncode == errors.EXIT_FAILED
    (row,) = _outcomes(iso)
    assert row["status"] == "refused" and row["rc"] == "3" and row["to"] == name
    assert "SECRET-BODY-123" not in json.dumps(row)  # the refusal text, never the payload
    assert float(row["wait_s"]) >= 0 and row["settled_at"].endswith("Z")


@pytest.mark.integration
def test_so_02_a_link_down_send_records_queued_then_delivered_late(iso):
    name, _uuid = spawn_ready(iso, "soq")
    env, down = _link(iso)
    down.write_text("")
    send(iso, f"peer:{name}", "late", env=env, check=errors.EXIT_QUEUED)
    (q,) = _outcomes(iso)
    assert q["status"] == "queued" and q["rc"] == "9" and q["queued_at"].endswith("Z")
    assert q["to"] == f"peer:{name}"
    iso.run("outbox", "--flush", env=env, check=0)  # still down: stays queued, nothing new
    assert len(_outcomes(iso)) == 1
    time.sleep(1.1)
    down.unlink()
    iso.run("outbox", "--flush", env=env, check=0)
    late = _outcomes(iso)[-1]
    assert late["status"] == "delivered-late" and late["rc"] == "0"
    # the two rows stamp the queue time from two clocks reads a few ms apart (the CLI's start,
    # the outbox row's `ts`), at 1 s resolution: equal only unless a second boundary falls
    # between them, so compare as times within a tolerance, never as strings
    assert abs(_epoch(late["queued_at"]) - _epoch(q["queued_at"])) <= 2
    assert float(late["wait_s"]) >= 1.0
    assert late["to"] == f"peer:{name}"


def test_so_03_record_writes_nothing_for_a_delivery_or_a_usage_error(iso):
    world = World(iso.cfg)
    for rc in (0, errors.EXIT_USAGE, errors.EXIT_UNCONFIRMED, errors.EXIT_HELD):
        sendoutcome.record(iso.cfg, world, "t", rc, "n", time.time())
    assert _outcomes(iso) == []


def test_so_04_a_bus_failure_never_changes_the_verdict(iso, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(sendoutcome, "log_message", boom)
    sendoutcome.record(iso.cfg, World(iso.cfg), "t", errors.EXIT_BLOCKED, "n", time.time())
    sendoutcome.record_late(iso.cfg, "h", {"name": "t", "ts": time.time()}, 0)


def test_so_05_a_late_refusal_and_a_row_without_origin_or_time(iso):
    sendoutcome.record_late(iso.cfg, "h", {"name": "t", "origin": "a@x", "ts": 1.0}, 3, 61.0)
    sendoutcome.record_late(iso.cfg, "h", {"name": "u"}, 0)
    a, b = _outcomes(iso)
    assert (a["status"], a["from"], a["wait_s"]) == ("refused", "a", "60.0")
    assert (b["status"], b["from"], b["wait_s"]) == ("delivered-late", "human-cli", "0.0")
