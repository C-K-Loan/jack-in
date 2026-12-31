"""N3 (fable-proptests): the outbox/dbq/inbox readers opened their file as strict UTF-8, so ONE torn
multi-byte character (a crash mid-append of an umlaut/emoji; the writers use ensure_ascii=False)
raised UnicodeDecodeError out of the loop (the handler caught OSError only) and wedged
inflight()/rows() and the send path. A torn line is skipped, the rest is read."""

import json
import os
import types

import pytest

from cct import dbq, inbox, outbox

GOOD1 = {
    "op": "open",
    "id": "a1",
    "t": 1.0,
    "ts": "2026-12-08T10:00:00Z",
    "from": "x",
    "text": "größe ✓",
}
GOOD2 = dict(GOOD1, id="a2", text="after")
TORN = dict(GOOD1, text="ä😀")


def _line(row):
    return json.dumps(row, ensure_ascii=False).encode() + b"\n"


CUTS = [len(_line(TORN)) - 1 - n for n in (2, 3, 5, 8, 20)] + [60, 61, 62, 63, 64]


def _write(path, torn):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(_line(GOOD1))
        fh.write(_line(TORN)[:torn])  # cut inside a multi-byte character, no newline
        fh.write(b"\n" + _line(GOOD2))


@pytest.mark.parametrize("cut", CUTS)
def test_readers_skip_a_torn_multibyte_line(tmp_path, cut):
    cfg = types.SimpleNamespace(
        outbox_dir=str(tmp_path / "ob"),
        db_queue_dir=str(tmp_path / "dq"),
        inbox_dir=str(tmp_path / "in"),
    )
    _write(outbox.path(cfg, "t"), cut)
    _write(dbq.path(cfg, "s"), cut)
    _write(inbox.path(cfg, "t"), cut)
    for rows in (outbox._rows(cfg, "t"), dbq._rows(cfg, "s"), inbox.rows(cfg, "t")):
        ids = [r.get("id") for r in rows]
        assert "a1" in ids and "a2" in ids, rows
