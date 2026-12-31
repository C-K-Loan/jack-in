"""S5 (G6/G8): an opencode agent's db proves a send, counts its queue and gives its context size.

Synthetic stores only, shaped like opencode 1.19.6's (measured against the loopback fake model).
"""

import json
import os
import pathlib
import sqlite3
import sys
import time
import types

import pytest
from conftest import wait_for

from cct import (
    containerrunner,
    fleet,
    mapping,
    messaging,
    opencodeid,
    outbox,
    peek,
    privacy,
    registry,
    settings,
    transcripts,
)
from cct.config import Config
from cct.errors import CctError

SES = "ses_aaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER = "ses_bbbbbbbbbbbbbbbbbbbbbbbbbb"
NOW = time.time()


def _db(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE IF NOT EXISTS session (id text PRIMARY KEY, directory text, parent_id text,"
        " time_updated integer, time_archived integer);"
        "CREATE TABLE IF NOT EXISTS message (id text PRIMARY KEY, session_id text,"
        " time_created integer, data text);"
        "CREATE TABLE IF NOT EXISTS part (id text PRIMARY KEY, message_id text,"
        " time_updated integer, data text);"
    )
    return con


def _session(path, sid, cwd, at=NOW):
    con = _db(path)
    con.execute(
        "INSERT OR REPLACE INTO session VALUES (?,?,NULL,?,NULL)", (sid, cwd, int(at * 1000))
    )
    con.commit()
    con.close()
    return path


def _msg(path, mid, data, parts=(), sid=SES, at=NOW):
    con = _db(path)
    raw = data if isinstance(data, str) else json.dumps(data)
    con.execute("INSERT INTO message VALUES (?,?,?,?)", (mid, sid, int(at * 1000), raw))
    for i, p in enumerate(parts):
        con.execute(
            "INSERT INTO part VALUES (?,?,?,?)",
            (f"{mid}-{i}", mid, int(at * 1000), json.dumps(p)),
        )
    con.commit()
    con.close()


def _user(path, mid, text, **kw):
    _msg(path, mid, {"role": "user"}, [{"type": "text", "text": text}], **kw)


def _reply(path, mid, tokens=None, done=True, extra=None, parts=(), **kw):
    data = {"role": "assistant", "time": {"completed": 1} if done else {}, **(extra or {})}
    if tokens is not None:
        inp, read, write = tokens
        data["tokens"] = {"input": inp, "output": 7, "cache": {"read": read, "write": write}}
    _msg(path, mid, data, parts, **kw)


@pytest.fixture
def box(tmp_path):
    cfg = Config.from_env({"HOME": str(tmp_path / "h"), "CCT_DIR": str(tmp_path / "cct")})
    db = str(tmp_path / "h" / ".local" / "share" / "opencode" / "opencode.db")
    cwd = str(tmp_path / "w")
    _session(db, SES, cwd)
    m = {"engine": "opencode", "uuid": SES, "cwd": cwd, "fleet": "f1", "tmux_name": "oc"}
    privacy.reset()
    yield types.SimpleNamespace(cfg=cfg, db=db, cwd=cwd, m=m)
    privacy.reset()


def _private(cfg, name="sec"):
    settings.set_value(cfg, "fleet", name, "private", {"on": True})
    privacy.reset()


def test_ocs_01_locate_gives_a_marker_stamped_with_the_sessions_last_change(box):
    jf = transcripts.locate(box.cfg, box.m)
    assert jf.endswith(SES + opencodeid.SUFFIX) and abs(os.path.getmtime(jf) - NOW) < 1
    assert transcripts.has_store("opencode")
    assert abs(transcripts.last_activity_epoch(jf) - NOW) < 1
    assert transcripts.locate(box.cfg, {**box.m, "uuid": OTHER}) is None
    assert transcripts.locate(box.cfg, {**box.m, "uuid": "not-an-id"}) is None


def test_ocs_02_a_private_or_unresolved_row_reads_nothing(box, monkeypatch):
    _private(box.cfg)
    for row in ({**box.m, "fleet": "sec"}, {"engine": "opencode", "uuid": SES}, None):
        assert not opencodeid.readable_row(box.cfg, row)
        assert transcripts.locate(box.cfg, row) is None
        assert not opencodeid.can_prove(box.cfg, row)
        assert opencodeid.session_from_prompt(box.cfg, row, "x", NOW) == ""

    def boom(*a):
        raise OSError("settings store gone")

    monkeypatch.setattr(privacy, "is_private_fleet", boom)
    assert transcripts.locate(box.cfg, box.m) is None


def test_ocs_03_a_marker_that_cannot_be_written_is_no_transcript(box):
    pathlib.Path(box.cfg.cct_dir).mkdir(parents=True, exist_ok=True)
    pathlib.Path(box.cfg.cct_dir, "cache").write_text("a file, not a dir")
    assert transcripts.locate(box.cfg, box.m) is None


def test_ocs_04_a_message_ran_once_the_model_took_it_and_is_queued_behind_a_turn(box):
    _user(box.db, "m1", "first prompt", at=NOW - 30)
    _reply(box.db, "m2", (1, 0, 0), at=NOW - 29)
    jf = transcripts.locate(box.cfg, box.m)
    assert transcripts.payload_ran(jf, "  first prompt \n", NOW - 60)
    assert not transcripts.payload_ran(jf, "first prompt", NOW - 10)  # before our window
    assert not transcripts.payload_ran(jf, "first prompt", 0.0, NOW - 40)  # after the ceiling
    _user(box.db, "m3", "slow one", at=NOW - 20)
    _reply(box.db, "m4", done=False, at=NOW - 19)
    _user(box.db, "m5", "behind it", at=NOW - 5)
    assert transcripts.payload_ran(jf, "slow one", NOW - 60)
    assert not transcripts.payload_ran(jf, "behind it", NOW - 60)
    assert [e[1:] for e in transcripts.queue_events(jf, "behind it", NOW - 60)] == [("enqueue", "")]
    assert transcripts.queue_events(jf, "behind it", 0.0, NOW - 10) == []
    assert transcripts.queue_depth(jf) == 1
    assert peek.queued_depth(box.cfg, box.m, "opencode") == 1
    assert fleet._queued_field(box.cfg, box.m) == {"queued": 1}
    assert transcripts.queue_fate(jf, "behind it", NOW - 60) == "pending"
    _reply(box.db, "m6", (2, 0, 0), at=NOW - 1)  # the next step takes it
    assert transcripts.queue_fate(jf, "behind it", NOW - 60) == "ran"
    assert transcripts.queue_depth(jf) == 0


def test_ocs_05_a_dead_turn_and_an_opencode_added_part_hold_nothing(box):
    _reply(box.db, "a1", done=False, at=NOW - 2 * 3600)  # crashed two hours ago
    _msg(
        box.db,
        "u1",
        {"role": "user"},
        [{"type": "text", "text": "the file body", "synthetic": True}, {"type": "file"}],
    )
    jf = transcripts.locate(box.cfg, box.m)
    assert transcripts.queue_depth(jf) == 0
    assert not transcripts.payload_ran(jf, "the file body")


def test_ocs_06_context_is_the_newest_replys_prompt_not_a_total(box):
    jf = transcripts.locate(box.cfg, box.m)
    assert transcripts.context_tokens(jf) is None  # no message yet
    _reply(box.db, "a1", (100, 50, 5), at=NOW - 9)
    _reply(box.db, "a2", (400, 600, 0), at=NOW - 8)
    _reply(box.db, "a3", (0, 0, 0), done=False, at=NOW - 7)  # in flight
    _reply(box.db, "a4", at=NOW - 6)  # no tokens at all
    _msg(box.db, "a5", {"role": "assistant", "tokens": {"input": 0, "cache": "?"}}, at=NOW - 5)
    _user(box.db, "u1", "next", at=NOW - 4)
    assert transcripts.context_tokens(jf) == 1000
    assert fleet._context_field(box.cfg, box.m) == {"context_tokens": 1000}


def test_ocs_07_a_compaction_newer_than_the_usage_makes_it_unknown(box):
    jf = transcripts.locate(box.cfg, box.m)
    _reply(box.db, "a1", (400, 600, 0), at=NOW - 9)
    _msg(box.db, "u1", {"role": "user"}, [{"type": "compaction"}], at=NOW - 8)
    assert transcripts.context_tokens(jf) is None
    _reply(box.db, "a2", (400, 600, 0), extra={"summary": True}, at=NOW - 7)
    assert transcripts.context_tokens(jf) is None
    _reply(box.db, "a3", (10, 0, 0), at=NOW - 6)
    assert transcripts.context_tokens(jf) == 10


def test_ocs_08_junk_and_a_vanished_store_never_raise(box, tmp_path):
    _msg(box.db, "j1", "not json")
    _msg(box.db, "j2", "[1]")
    jf = transcripts.locate(box.cfg, box.m)
    assert transcripts.context_tokens(jf) is None
    os.remove(box.db)
    pathlib.Path(box.db).write_text("not a database")
    assert transcripts.context_tokens(jf) is None
    pathlib.Path(jf).write_text("{}")
    assert transcripts.queue_depth(jf) == 0
    assert opencodeid.context(str(tmp_path / "none.ocsession")) is None


def test_ocs_09_the_footer_figure_is_read_from_the_bottom_rows_only():
    f = opencodeid.footer_tokens
    assert f("  /w/p          29.3K  ctrl+p commands    \u2022 OpenCode 1.19.6\n") == 29300
    assert f("  /w/p   7.7K (6%) \u00b7 $0.00  ctrl+p commands\n\n") == 7700
    assert f("  /w/p   812  ctrl+p commands\n") == 812
    assert f("  /w/p   1.5M  ctrl+p commands\n") == 1_500_000
    assert f("  /w/p   0  ctrl+p commands\n") is None
    assert f("29.3K  ctrl+p commands\na\nb\nc\nd\n") is None  # chat text, not the footer
    assert f("  /w/p   tab agents  ctrl+p commands\n") is None


def test_ocs_10_ls_reads_the_footer_only_when_the_store_is_out_of_reach(box):
    seen = []

    def capture(name):
        seen.append(name)
        return "  /w/p   29.3K  ctrl+p commands\n"

    world = types.SimpleNamespace(tmux=types.SimpleNamespace(capture_pane=capture))
    fresh = {**box.m, "uuid": ""}
    assert fleet._context_field(box.cfg, fresh, world, "oc") == {"context_tokens": 29300}
    assert fleet._context_field(box.cfg, fresh) == {}
    assert fleet._context_field(box.cfg, box.m, world, "oc") == {}  # a store answers: unknown
    _private(box.cfg)
    assert fleet._context_field(box.cfg, {**fresh, "fleet": "sec"}, world, "oc") == {}
    assert seen == ["oc"]  # the private pane was never captured


def test_ocs_11_the_first_prompt_names_a_fresh_agents_session_once(box):
    mapping_dir = pathlib.Path(mapping.path(box.cfg, "oc")).parent
    mapping_dir.mkdir(parents=True, exist_ok=True)
    fresh = {**box.m, "uuid": ""}
    pathlib.Path(mapping.path(box.cfg, "oc")).write_text(json.dumps(fresh))
    assert opencodeid.can_prove(box.cfg, fresh)
    assert opencodeid.session_from_prompt(box.cfg, fresh, "hello there", NOW - 5) == ""
    _session(box.db, "ses_short", box.cwd)  # not an id cct would put in argv
    _user(box.db, "u1", "hello there")
    assert opencodeid.session_from_prompt(box.cfg, fresh, "hello there\n", NOW - 5) == SES
    assert mapping.load(box.cfg, "oc")["uuid"] == SES
    assert messaging._opencode_first_prompt_file(box.cfg, fresh, "nobody said", NOW) is None
    assert messaging._opencode_first_prompt_file(box.cfg, {"engine": "claude"}, "x", NOW) is None


def test_ocs_12_two_sessions_with_the_same_prompt_name_neither(box):
    _session(box.db, OTHER, box.cwd)
    _user(box.db, "u1", "same words")
    _user(box.db, "u2", "same words", sid=OTHER)
    fresh = {**box.m, "uuid": ""}
    assert opencodeid.session_from_prompt(box.cfg, fresh, "same words", NOW - 5) == ""


def test_ocs_13_a_shared_db_is_not_searched_beside_a_private_agent(box, monkeypatch):
    fresh = {**box.m, "uuid": ""}
    _user(box.db, "u1", "hi")
    _private(box.cfg)
    others = {"p": {"engine": "opencode", "fleet": "sec", "cwd": box.cwd}}
    monkeypatch.setattr(
        mapping, "load_all_listing", lambda cfg, archived=False: {} if archived else others
    )
    assert not opencodeid.can_prove(box.cfg, fresh)
    assert opencodeid.session_from_prompt(box.cfg, fresh, "hi", NOW - 5) == ""
    others["p"]["cwd"] = "/elsewhere"
    assert opencodeid.session_from_prompt(box.cfg, fresh, "hi", NOW - 5) == SES
    others["p"]["cwd"] = box.cwd
    # the agent's own xdg db holds no neighbour: still searched, and then the ONLY one searched
    own = os.path.join(box.cfg.cct_dir, "opencode-xdg", "oc", "opencode", "opencode.db")
    _session(own, OTHER, box.cwd)
    assert opencodeid.can_prove(box.cfg, fresh)
    others["p"]["cwd"] = "/elsewhere"
    assert opencodeid.session_from_prompt(box.cfg, fresh, "hi", NOW - 5) == ""


def test_ocs_14_a_cell_reads_its_own_db_only_and_a_broken_layout_reads_none(box, monkeypatch):
    state = os.path.join(box.cfg.cct_dir, "cellstate")
    monkeypatch.setattr(containerrunner, "cell_view", lambda *a: (state, "/box"))
    assert transcripts.locate(box.cfg, box.m) is None  # the host's db is not the cell's
    assert not opencodeid.can_prove(box.cfg, box.m)
    _session(os.path.join(state, ".local", "share", "opencode", "opencode.db"), SES, "/box")
    assert transcripts.locate(box.cfg, box.m)

    def boom(*a):
        raise RuntimeError("no such org")

    monkeypatch.setattr(containerrunner, "cell_view", boom)
    assert transcripts.locate(box.cfg, box.m) is None
    assert not opencodeid.can_prove(box.cfg, box.m)
    assert not opencodeid.can_prove(box.cfg, {**box.m, "uuid": ""})


def test_ocs_15_ls_says_missing_only_when_it_could_look(box, monkeypatch):
    scan = {
        "gone": {**box.m, "uuid": OTHER},
        "fresh": {**box.m, "uuid": ""},
        "here": dict(box.m),
    }
    dormant, broken, _ = fleet.classify_dormant(box.cfg, scan, set())
    assert [d["name"] for d in dormant] == ["here"]
    assert {b["name"]: b["reason"] for b in broken} == {"gone": "missing", "fresh": "no-store"}


def test_ocs_16_the_monitor_never_calls_an_opencode_registry_id_a_phantom(box):
    pathlib.Path(mapping.path(box.cfg, "oc")).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(mapping.path(box.cfg, "oc")).write_text(json.dumps(box.m))
    index = {"oc": [(os.path.join(box.cfg.cct_dir, "reg.json"), "k", {"session_id": SES})]}
    assert registry.heal_from_mapping(box.cfg, "oc", index=index) == []


def _replayed(box, payload, *, entered=True, window="0"):
    """One stranded row through the replay's decide-and-type steps; what was typed and written."""
    cfg = Config.from_env(
        {"HOME": box.cfg.home, "CCT_DIR": box.cfg.cct_dir, "CCT_SEND_VERIFY_TIMEOUT": window}
    )
    msg_id = outbox.open_row(cfg, "oc", sender="peer", text=payload, pane_text=payload)
    if entered:
        outbox.mark_entered(cfg, "oc", msg_id)
    rows = [r for r in outbox.inflight(cfg, "oc") if r["id"] == msg_id]
    jf = transcripts.locate(cfg, box.m)
    ((row, verdict),) = outbox._plan(cfg, rows, jf, 0.01)
    typed = []
    got = outbox._replay_keys(
        cfg,
        None,
        "oc",
        "opencode",
        (row, verdict),
        (jf, box.m, None, rows),
        typed.append,
        sys.stderr,
    )
    return got, typed


def test_ocs_18_a_replay_finds_a_stored_message_and_never_types_it_again(box):
    _user(box.db, "u1", "already there", at=time.time() + 1)  # after the row
    assert _replayed(box, "already there") == (("skip", outbox.FOUND), [])


@pytest.mark.parametrize("window", ["0", "0.05"])  # closed already, or waited out by the plan
def test_ocs_19_an_entered_message_the_store_lacks_ends_blind(box, window):
    assert _replayed(box, "nowhere to be seen", window=window) == (("skip", outbox.UNKNOWN), [])


def test_ocs_20_a_stale_session_id_is_not_evidence_either(box):
    _session(box.db, OTHER, box.cwd)  # the human ran /new: the message ran over there
    _user(box.db, "u1", "ran in the new session", sid=OTHER)
    assert _replayed(box, "ran in the new session") == (("skip", outbox.UNKNOWN), [])


def test_ocs_21_a_message_never_entered_is_still_typed(box):
    assert _replayed(box, "not yet typed", entered=False) == (("typed", ""), ["not yet typed"])


def _long_prompt():
    """The shape measured through a real opencode 1.19.6: 41 lines, blanks, spaces and tabs."""
    lines = ["" if i % 7 == 3 else f"line {i}: " + "word " * 14 + "  " for i in range(40)]
    lines[5] = "\tindented with a tab\tand another"
    return "[from peer] " + "\n".join(lines) + "\nlast line"


def test_ocs_22_a_collapsed_paste_is_stored_verbatim_plus_one_space(box):
    payload = _long_prompt()
    _user(box.db, "u1", payload + " ")  # one text part; the composer adds the space after its chip
    jf = transcripts.locate(box.cfg, box.m)
    assert transcripts.payload_ran(jf, payload + "\n", NOW - 5)
    assert not transcripts.payload_ran(jf, payload.replace("\t", " "), NOW - 5)


def _box(row):
    """opencode's composer holding `row`, as captured from a real 1.19.6 pane."""
    return (
        f"  \u2503\n  \u2503  {row}\n  \u2503\n  \u2503  Build \u00b7 fake-m Fake\n  \u2579"
        + "\u2580" * 60
    )


def _verify(row, text):
    tmux = types.SimpleNamespace(capture_pane=lambda name, scrollback=None: _box(row))
    messaging._verify_input_line(tmux, "oc", "opencode", text)


def test_ocs_23_our_own_paste_chip_is_not_a_human_draft(monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(messaging.time, "monotonic", lambda: next(clock))
    payload = _long_prompt()
    _verify("[Pasted ~41 lines]", payload + "\n")  # opencode trims before it counts
    for row in (
        "[Pasted ~40 lines]",  # not our line count
        "[Pasted ~41 lines] and my words",
    ):
        with pytest.raises(CctError, match="contested input line"):
            _verify(row, payload)


def test_ocs_24_the_replay_reads_an_opencode_rows_store(box, monkeypatch):
    monkeypatch.setattr(outbox, "writer_alive", lambda pid, start="": False)  # the sender died
    outbox.open_row(box.cfg, "oc", sender="peer", text="landed", pane_text="landed")
    _user(box.db, "u1", "landed", at=time.time() + 1)
    tmux = types.SimpleNamespace(capture_pane=lambda *a, **k: "")
    world = types.SimpleNamespace(mapping=lambda name: box.m, tmux=tmux)
    typed = []
    got = outbox.replay(box.cfg, world, "oc", "opencode", deliver=typed.append, out=sys.stderr)
    assert [verdict for _id, verdict in got] == [outbox.FOUND] and typed == []


def test_ocs_25_a_claude_transcript_still_answers_queue_events_from_its_records(tmp_path):
    jf = tmp_path / "t.jsonl"
    rec = {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": "hi",
        "timestamp": "2026-12-22T10:00:00.000Z",
    }
    jf.write_text(json.dumps(rec) + "\n")
    assert [e[1] for e in transcripts.queue_events(str(jf), "hi")] == ["enqueue"]


def test_ocs_26_the_verify_loop_finds_a_fresh_agents_session_by_its_prompt(box):
    pathlib.Path(mapping.path(box.cfg, "oc")).parent.mkdir(parents=True, exist_ok=True)
    fresh = {**box.m, "uuid": ""}
    pathlib.Path(mapping.path(box.cfg, "oc")).write_text(json.dumps(fresh))
    since = time.time() - 1
    _session(box.db, SES, box.cwd, at=time.time())
    _user(box.db, "u1", "find me", at=time.time())
    obs = types.SimpleNamespace(pane_text=lambda: "", wait_tick=lambda: None)
    got, jf = messaging._verify_turn(box.cfg, None, "oc", obs, None, "find me", since, fresh)
    assert got == messaging.CONFIRMED and jf.endswith(SES + opencodeid.SUFFIX)


PANE = r'''"""A fake opencode pane: on a pasted Enter it stores the prompt in argv[1]'s db."""

import json
import os
import select
import sqlite3
import sys
import time
import tty

DB, CWD = sys.argv[1], sys.argv[2]
FOOTER = "   /w/p                29.3K  ctrl+p commands    \u2022 OpenCode 1.19.6"


def paint():
    rows = ["  \u2503", "  \u2579" + "\u2580" * 60, FOOTER]
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(rows))
    sys.stdout.flush()


fd = sys.stdin.fileno()
tty.setraw(fd)
sys.stdout.write("\x1b[?2004h")
paint()
buf = b""
while True:
    if not select.select([fd], [], [], 0.05)[0]:
        continue
    buf += os.read(fd, 65536)
    pasting = buf.rfind(b"\x1b[200~") > buf.rfind(b"\x1b[201~")
    if b"\r" in buf.split(b"\x1b[201~")[-1] and not pasting:
        text = buf.replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b"").rstrip(b"\r").decode()
        now = int(time.time() * 1000)
        con = sqlite3.connect(DB)
        sid = "ses_e2eeeeeeeeeeee"
        con.execute("INSERT INTO session VALUES (?,?,NULL,?,NULL)", (sid, CWD, now))
        con.execute("INSERT INTO message VALUES ('u',?,?,?)", (sid, now, '{"role":"user"}'))
        part = json.dumps({"type": "text", "text": text.replace("\r", "\n")})
        con.execute("INSERT INTO part VALUES ('p','u',?,?)", (now, part))
        con.commit()
        con.close()
        buf = b""
'''


def test_ocs_17_a_first_send_is_proven_from_the_store_and_records_the_session(iso):
    name = iso.name("ocstore")
    iso.write_mapping(name, engine="opencode", cwd=iso.agent_root)
    db = os.path.join(iso.env["HOME"], ".local", "share", "opencode", "opencode.db")
    assert db.startswith(iso.state_dir)
    _db(db).close()
    script = pathlib.Path(iso.cct_dir, "ocpane.py")
    script.write_text(PANE)
    iso.raw_session(name, f"{sys.executable} {script} {db} {iso.agent_root}")
    wait_for(lambda: "ctrl+p commands" in iso.pane_text(name), timeout=10)
    env = {"CCT_SEND_SETTLE_TIMEOUT": "6", "CCT_SEND_VERIFY_TIMEOUT": "6"}
    r = iso.run("send", name, "please prove this arrived", env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    with open(iso.mapping_path(name), encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["uuid"] == "ses_e2eeeeeeeeeeee", r.stderr
