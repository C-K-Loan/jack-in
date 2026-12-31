"""QDP (M18 wave 2.3): queue depth in `cct peek` and `cct ls --json`, read-only and bounded."""

import json
import os
import time

import pytest
from conftest import wait_for

from cct import fleet, peek, transcripts


def _op(op, content=None, ts="2026-11-21T10:00:00.000Z"):
    rec = {"type": "queue-operation", "operation": op, "timestamp": ts, "sessionId": "s"}
    if content is not None:
        rec["content"] = content
    return json.dumps(rec) + "\n"


def _file(tmp_path, *lines, age=0.0):
    p = tmp_path / "t.jsonl"
    p.write_text("".join(lines))
    if age:
        old = time.time() - age
        os.utime(p, (old, old))
    return str(p)


def test_qdp_01_depth_is_enqueues_minus_dequeues_and_removes(tmp_path):
    jf = _file(tmp_path, _op("enqueue", "a"), _op("enqueue", "b"), _op("enqueue", "c"))
    assert transcripts.queue_depth(jf) == 3
    jf = _file(
        tmp_path,
        _op("enqueue", "a"),
        _op("enqueue", "b"),
        _op("enqueue", "c"),
        _op("dequeue", "a"),
        _op("remove", "c"),
    )
    assert transcripts.queue_depth(jf) == 1  # only b is left


def test_qdp_02_a_record_without_text_takes_the_oldest_and_extra_removes_never_go_negative(
    tmp_path,
):
    jf = _file(tmp_path, _op("enqueue", "a"), _op("enqueue", "b"), _op("dequeue"))
    assert transcripts.queue_depth(jf) == 1
    assert transcripts.queue_depth(_file(tmp_path, _op("remove", "zz"), _op("dequeue"))) == 0


def test_qdp_03_unreadable_or_stale_or_noise(tmp_path):
    assert transcripts.queue_depth(None) is None
    assert transcripts.queue_depth(str(tmp_path / "missing.jsonl")) is None
    # an unmatched enqueue in a file untouched for hours is a crash, not a queue
    stale = _file(tmp_path, _op("enqueue", "a"), age=7200)
    assert transcripts.queue_depth(stale) == 0
    assert transcripts.queue_depth(stale, max_age=10**9) == 1
    # corrupt lines and other record types are skipped
    noisy = _file(
        tmp_path,
        '{"garbled": "queue-operation" \n',  # carries the needle, is not JSON
        '{"type": "user", "note": "queue-operation"}\n',  # needle, wrong type
        _op("enqueue", "a"),
    )
    assert transcripts.queue_depth(noisy) == 1


def test_qdp_04_only_the_tail_is_read_and_a_cut_first_line_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "_DEPTH_TAIL", 400)
    filler = "".join(_op("enqueue", f"old{i}") for i in range(50))  # far before the tail
    jf = _file(tmp_path, filler, _op("enqueue", "x"), _op("enqueue", "y"))
    # the enqueues before the tail are not seen; the cut first line is not parsed as a record
    assert transcripts.queue_depth(jf) <= 4
    assert transcripts.queue_depth(jf) >= 2


def test_qdp_05_ls_field_only_when_positive_and_only_for_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: str(tmp_path / "t.jsonl"))
    _file(tmp_path, _op("enqueue", "a"), _op("enqueue", "b"))
    assert fleet._queued_field(None, {"engine": "claude"}) == {"queued": 2}
    assert fleet._queued_field(None, {}) == {"queued": 2}
    assert fleet._queued_field(None, {"engine": "codex"}) == {}
    _file(tmp_path, _op("enqueue", "a"), _op("dequeue", "a"))
    assert fleet._queued_field(None, {"engine": "claude"}) == {}


def test_qdp_06_peek_helper_is_none_for_engines_with_no_detectable_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: str(tmp_path / "t.jsonl"))
    _file(tmp_path, _op("enqueue", "a"))
    assert peek.queued_depth(None, {}, "claude") == 1
    assert peek.queued_depth(None, {}, "crush") is None
    # codex: the `↳` rows of the pending block on the pane; consumed rows and none count 0
    pane = "• Messages to be submitted after next tool call\n  ↳ [from a] one\n  ↳ [from b] two\n"
    assert peek.queued_depth(None, {}, "codex", pane) == 2
    assert peek.queued_depth(None, {}, "codex", "› [from a] consumed\n") == 0


@pytest.mark.integration
def test_qdp_07_peek_and_ls_json_show_a_queued_count_for_a_live_pane(iso):
    name = iso.name("qdp")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    tp = iso.transcript_path(iso.agent_root, uuid)
    wait_for(lambda: os.path.exists(tp), desc="transcript")
    with open(tp, "a") as fh:
        fh.write(_op("enqueue", "first"))
        fh.write(_op("enqueue", "second"))
    out = json.loads(iso.run("peek", name, "--json", check=0).stdout)
    assert out["queued"] == 2
    assert "2 message(s) queued" in iso.run("peek", name, check=0).stdout
    live = json.loads(iso.run("ls", "--json", check=0).stdout)["live"]
    assert [r["queued"] for r in live if r["name"] == name] == [2]
    with open(tp, "a") as fh:
        fh.write(_op("dequeue", "first"))
        fh.write(_op("dequeue", "second"))
    out = json.loads(iso.run("peek", name, "--json", check=0).stdout)
    assert out["queued"] == 0
    assert (
        "queued"
        not in [
            r
            for r in json.loads(iso.run("ls", "--json", check=0).stdout)["live"]
            if r["name"] == name
        ][0]
    )
