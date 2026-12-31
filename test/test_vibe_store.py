"""vibe session store: where cct finds a vibe agent's session and proves a send ran.

test/fixtures/vibe-store/<id>/ is made up in the format of Vibe 3.2.3's session dir
(measured 2026-12-12): `meta.json`, the first `journal` record (the `turn/start` command that
carries the text cct typed) and the checkpointed `chunks/` message list (with `createdAt`, ms).
"""

import json
import pathlib
import shutil
from types import SimpleNamespace

SID = "22222222-3333-4444-5555-666666666666"
TEXT = "SLOW store probe"
CREATED = 1797030638.602  # the chunk's createdAt, seconds
FIX = pathlib.Path(__file__).parent / "fixtures" / "vibe-store" / SID


def _home(tmp_path, *, journal=True, chunks=True):
    """A $HOME whose ~/.vibe holds a copy of the sample session dir."""
    d = tmp_path / ".vibe" / "logs" / "session" / "unified" / SID
    shutil.copytree(FIX, d)
    if not journal:
        shutil.rmtree(d / "journal")
    if not chunks:
        shutil.rmtree(d / "chunks")
    return SimpleNamespace(env={}, home=str(tmp_path))


def test_vst_01_the_store_dir_is_found_by_the_pinned_id(tmp_path):
    from cct import transcripts

    cfg = _home(tmp_path)
    assert transcripts.vibe_store(cfg, SID).endswith(f"unified/{SID}/meta.json")
    assert transcripts.vibe_store(cfg, "no-such-id") is None
    assert transcripts.has_store("vibe")
    assert transcripts.locate(cfg, {"uuid": SID, "engine": "vibe"}) == transcripts.vibe_store(
        cfg, SID
    )
    assert transcripts.locate(cfg, {"uuid": SID, "engine": "pi"}) is None  # no store: unchanged
    # VIBE_HOME moves the whole store
    moved = SimpleNamespace(env={"VIBE_HOME": str(tmp_path / "elsewhere")}, home=str(tmp_path))
    assert transcripts.vibe_store(moved, SID) is None


def test_vst_02_a_send_ran_when_the_journal_or_the_checkpoint_holds_it(tmp_path):
    from cct import transcripts

    both = transcripts.vibe_store(_home(tmp_path / "a"), SID)
    assert transcripts.payload_ran(both, TEXT, CREATED - 5)
    assert transcripts.payload_ran(both, TEXT + "\n", 0)  # recorded trimmed
    assert not transcripts.payload_ran(both, "another message", CREATED - 5)
    # journal only (the instant vibe takes the turn, before any checkpoint)
    jonly = transcripts.vibe_store(_home(tmp_path / "b", chunks=False), SID)
    assert transcripts.payload_ran(jonly, TEXT, 0)
    # chunks only (the journal rotated away): the createdAt clock scopes it
    conly = transcripts.vibe_store(_home(tmp_path / "c", journal=False), SID)
    assert transcripts.payload_ran(conly, TEXT, CREATED - 5)
    assert not transcripts.payload_ran(conly, TEXT, CREATED + 5)  # an older identical message


def test_vst_03_an_old_journal_is_not_this_send_and_junk_never_raises(tmp_path):
    from cct import transcripts

    cfg = _home(tmp_path, chunks=False)
    meta = transcripts.vibe_store(cfg, SID)
    journal = pathlib.Path(meta).parent / "journal" / "0000000000000001.jsonl"
    assert not transcripts.payload_ran(meta, TEXT, journal.stat().st_mtime + 60)
    # a journal line that is not JSON, one without params, and a chunk that is not a list
    journal.write_text(
        '{"type": "projection_delta"}\n'
        "turn/start not json\n" + json.dumps({"payload": {"method": "turn/start"}}) + "\n"
    )
    chunk = pathlib.Path(meta).parent / "chunks" / "x.json"
    chunk.parent.mkdir()
    chunk.write_text("[1]")
    other = chunk.parent / "y.json"
    other.write_text(json.dumps([{"role": "assistant", "content": [{"text": TEXT}]}, "x"]))
    assert not transcripts.payload_ran(meta, TEXT, 0)


def test_vst_04_a_claude_style_transcript_is_still_read_as_before(tmp_path):
    from cct import transcripts

    jf = tmp_path / "t.jsonl"
    jf.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n")
    assert transcripts.payload_ran(str(jf), "hello there")
    assert not transcripts.payload_ran(str(jf), "something else")


CTX_SID = "33333333-4444-5555-6666-777777777777"  # one completed turn


def _ctx_store(tmp_path):
    d = tmp_path / ".vibe" / "logs" / "session" / "unified" / CTX_SID
    shutil.copytree(FIX.parent / CTX_SID, d)
    return SimpleNamespace(env={}, home=str(tmp_path)), str(d / "meta.json")


def test_vst_05_the_context_is_the_prompt_the_provider_counted_last_turn(tmp_path):
    from cct import fleet, transcripts

    cfg, meta = _ctx_store(tmp_path)
    assert transcripts.context_tokens(meta) == 100  # inputTokens of the completed turn
    want = {"context_tokens": 100}
    assert fleet._context_field(cfg, {"uuid": CTX_SID, "engine": "vibe"}) == want
    assert fleet._context_field(cfg, {"uuid": CTX_SID, "engine": "pi"}) == {}
    other = pathlib.Path(meta).parent / "t.jsonl"
    other.write_text("{}\n")
    assert transcripts.context_tokens(str(other)) is None  # a claude-style file: the old reader
    # a store with no checkpoint yet, or a broken one: unknown, never zero
    cur = pathlib.Path(meta).parent / "CURRENT"
    cur.write_text('{"generation": "0000000000000000"}')
    assert transcripts.context_tokens(meta) is None
    cur.write_text("not json")
    assert transcripts.context_tokens(meta) is None


ALLOW_SID = "44444444-5555-6666-7777-888888888888"  # an approval registered, then resolved
DENY_SID = "55555555-6666-7777-8888-999999999999"


def _journal(tmp_path, sid, lines=None):
    d = tmp_path / ".vibe" / "logs" / "session" / "unified" / sid
    shutil.copytree(FIX.parent / sid, d)
    jf = d / "journal" / "0000000000000001.jsonl"
    if lines is not None:
        jf.write_text("\n".join(lines) + "\n")
    return str(d / "meta.json"), jf


def test_vst_06_an_approval_is_open_until_the_journal_resolves_it(tmp_path):
    from cct import transcripts

    meta, jf = _journal(tmp_path, ALLOW_SID)
    registered, resolved = jf.read_text().splitlines()
    app, done = transcripts.vibe_callbacks(meta)
    assert app is None and done == {"approval-call_9-3089852b": "approve"}  # closed
    jf.write_text(registered + "\n")
    app, done = transcripts.vibe_callbacks(meta)
    assert done == {}
    assert (app["id"], app["tool"], app["command"]) == (
        "approval-call_9-3089852b",
        "file_system.bash",
        "touch cct-probe.txt",
    )
    assert app["choices"] == [
        "approve",
        "approve_for_session",
        "approve_permanently",
        "deny",
        "cancel_turn",
    ]
    dmeta, _ = _journal(tmp_path / "d", DENY_SID)
    assert transcripts.vibe_callbacks(dmeta)[1] == {"approval-call_13-c4e5e554": "deny"}


def test_vst_07_junk_and_foreign_records_never_open_an_approval(tmp_path):
    from cct import transcripts

    other = json.dumps(
        {"type": "callback_registered", "payload": {"kind": "question", "callback_id": "q"}}
    )
    torn = json.dumps({"type": "callback_registered", "payload": {"kind": "approval"}})
    meta, jf = _journal(tmp_path, ALLOW_SID, ["callback_ not json", other, torn, "[1]"])
    assert transcripts.vibe_callbacks(meta) == (None, {})
    (jf.parent / "0000000000000002.jsonl").mkdir()  # unreadable as a file: skipped, not raised
    assert transcripts.vibe_callbacks(meta) == (None, {})
    jf.unlink()
    assert transcripts.vibe_callbacks(meta) == (None, {})  # no journal at all
