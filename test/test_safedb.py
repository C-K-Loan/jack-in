"""A cell's opencode.db that is a fifo, a link or a folder: every reader refuses it and goes on.

Fake cells under tmp_path only; nothing here opens a real store.
"""

import io
import json
import os
import signal
import sqlite3
import subprocess
import types

import pytest

from cct import adopt, containerrunner, fleet, opencodeid, safedb
from cct.config import Config

SES = "ses_aaaaaaaaaaaaaaaaaaaaaaaaaa"
SIDES = ("", "-wal", "-shm", "-journal")


def _store(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE session (id text PRIMARY KEY, directory text, parent_id text,"
        " time_updated integer, time_archived integer, title text, slug text);"
        "CREATE TABLE message (id text PRIMARY KEY, session_id text, time_created integer,"
        " data text);"
        "CREATE TABLE part (id text PRIMARY KEY, message_id text, time_updated integer,"
        " data text);"
    )
    con.execute("INSERT INTO session VALUES (?,'/box',NULL,1,NULL,'t','s')", (SES,))
    tokens = '{"role": "assistant", "tokens": {"input": 42}}'
    con.execute("INSERT INTO message VALUES ('m1',?,1,?)", (SES, tokens))
    con.commit()
    con.close()


def _plant(db, kind, suffix, outside):
    """Replace `db + suffix` with what a boxed agent can leave there."""
    path = db + suffix
    if os.path.lexists(path):
        os.remove(path)
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "link":
        os.symlink(outside, path)
    else:
        os.mkdir(path)


@pytest.fixture
def cell(tmp_path, monkeypatch):
    """A fake cell whose store is good, plus a good store outside it for links to point at."""
    cfg = Config.from_env({"HOME": str(tmp_path / "h"), "CCT_DIR": str(tmp_path / "cct")})
    state = str(tmp_path / "cct-org-x" / "state")
    db = os.path.join(state, ".local", "share", "opencode", "opencode.db")
    outside = str(tmp_path / "outside" / "opencode.db")
    _store(db)
    _store(outside)
    monkeypatch.setattr(containerrunner, "cell_view", lambda *_a: (state, "/box"))
    m = {"engine": "opencode", "uuid": SES, "cwd": "/box", "fleet": "f1", "tmux_name": "oc"}
    return cfg, m, state, db, outside


def test_a_good_cell_store_is_read(cell):
    cfg, m, _state, db, _outside = cell
    with open(db + "-journal", "wb"):  # an empty, plain side file is no reason to refuse
        pass
    assert opencodeid.context(opencodeid.session_handle(cfg, m)) == 42
    assert fleet._context_field(cfg, m) == {"context_tokens": 42}


@pytest.mark.parametrize("suffix", SIDES)
@pytest.mark.parametrize("kind", ["fifo", "link", "folder"])
def test_every_cell_reader_refuses_a_planted_file(cell, kind, suffix):
    cfg, m, _state, db, outside = cell
    handle = opencodeid.session_handle(cfg, m)
    _plant(db, kind, suffix, outside)
    assert opencodeid.context(handle) is None
    assert opencodeid.depth(handle) == 0
    assert not opencodeid.ran(handle, "x")
    assert opencodeid.session_handle(cfg, m) is None
    assert not opencodeid.can_prove(cfg, m)
    assert opencodeid.latest_in(db, ("/box",)) == ""
    assert fleet._context_field(cfg, m) == {}


ONE = [("SELECT 1", ())]


def _serve(db, queries=ONE, limit=5.0):
    """The child's side, in this process."""
    request = {"db": db, "queries": queries, "limit": limit, "timeout": 1.0}
    request["max_bytes"] = safedb.MAX_BYTES
    sink = io.StringIO()
    safedb.serve(io.StringIO(json.dumps(request)), sink)
    return json.loads(sink.getvalue())


def _sql(db, *statements):
    con = sqlite3.connect(db)
    for statement in statements:
        con.execute(statement)
    con.commit()
    con.close()


def test_a_linked_folder_below_the_cell_state_is_refused(cell, tmp_path):
    cfg, m, _state, db, outside = cell
    folder = os.path.dirname(db)
    os.rename(folder, str(tmp_path / "aside"))
    os.symlink(os.path.dirname(outside), folder)
    assert opencodeid.session_handle(cfg, m) is None
    with pytest.raises(safedb.UnsafeStoreError, match="folder"):
        safedb.read(db, ONE)


@pytest.mark.parametrize("suffix", SIDES)
@pytest.mark.parametrize("kind", ["fifo", "link", "folder"])
def test_the_adoptable_listing_refuses_a_planted_file(cell, kind, suffix):
    cfg, _m, _state, _db, outside = cell
    db = os.path.join(cfg.opencode_dir, "opencode.db")
    _store(db)
    assert [r["uuid"] for r in adopt._opencode_adoptable(cfg)] == [SES]
    _plant(db, kind, suffix, outside)
    assert adopt._opencode_adoptable(cfg) == []


def test_the_child_answers_rows_and_refuses_a_link_swapped_in_after_the_look(cell):
    db, outside = cell[3], cell[4]
    assert _serve(db) == {"rows": [[[1]]]}
    assert "no such table" in _serve(db, [("SELECT * FROM nope", ())])["sqlite"]
    _plant(db, "link", "", outside)
    assert "refused" in _serve(db)


def test_the_child_reads_a_store_outside_a_cell_read_only_in_one_transaction(cell, monkeypatch):
    host = cell[4]
    begun = []
    look = safedb._plain_tables

    def spy(con):
        begun.append(con.in_transaction)
        look(con)

    monkeypatch.setattr(safedb, "_plain_tables", spy)
    assert _serve(host, [("SELECT id FROM session", ())]) == {"rows": [[[SES]]]}
    assert begun == [True]  # the tables checked are the tables read
    assert "readonly" in _serve(host, [("DELETE FROM session", ())])["sqlite"]


def _not_a_table(db, table, kind):
    """Replace `table` with something whose read runs the store's own SQL: a plain file still."""
    columns = "id, session_id, message_id, time_created, time_updated, directory, title, slug"
    if kind == "view":
        new = f"CREATE VIEW {table} AS SELECT 1 AS id, instr('a', 'b') AS data"
    else:
        new = f"CREATE TABLE {table} ({columns}, data AS (instr('a', 'b')))"
    _sql(db, f"DROP TABLE {table}", new)


@pytest.mark.parametrize("kind", ["view", "generated"])
@pytest.mark.parametrize("table", ["session", "message", "part"])
def test_a_table_that_runs_the_stores_own_sql_is_refused(cell, table, kind):
    db = cell[3]
    _not_a_table(db, table, kind)
    assert _serve(db) == {"refused": f"not a plain table: {table}"}


@pytest.mark.parametrize(
    ("column", "value"), [("type", "'View'"), ("rootpage", "x'30'")], ids=["type", "rootpage"]
)
def test_a_view_whose_schema_row_was_rewritten_is_still_refused(cell, column, value):
    db = cell[3]
    _not_a_table(db, "message", "view")
    _sql(
        db,
        "PRAGMA writable_schema=ON",
        f"UPDATE sqlite_master SET {column}={value} WHERE name='message'",  # noqa: S608
    )
    assert _serve(db) == {"refused": "not a plain table: message"}


def test_an_extra_virtual_table_is_refused_before_it_is_connected(cell):
    db = cell[3]
    _sql(db, "CREATE VIRTUAL TABLE zz USING fts5(x)")
    with pytest.raises(safedb.UnsafeStoreError, match="virtual table"):
        safedb.read(db, ONE)
    assert "virtual table" in _serve(db)["refused"]


def test_a_sqlite_that_cannot_list_its_tables_is_refused():
    old = types.SimpleNamespace(execute=lambda _sql: types.SimpleNamespace(fetchall=list))
    with pytest.raises(safedb.UnsafeStoreError, match="cannot tell"):
        safedb._plain_tables(old)


@pytest.mark.parametrize("kind", ["view", "generated"])
def test_the_adoptable_listing_refuses_a_session_that_is_no_table(cell, kind):
    cfg = cell[0]
    db = os.path.join(cfg.opencode_dir, "opencode.db")
    _store(db)
    _not_a_table(db, "session", kind)
    assert adopt._opencode_adoptable(cfg) == []


def test_a_query_that_never_ends_is_interrupted(cell):
    endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT max(i) FROM n"
    assert _serve(cell[3], [(endless, ())], limit=0.2) == {"sqlite": "interrupted"}


@pytest.mark.parametrize(
    ("boot", "why"),
    [("import time; time.sleep(30)", "no answer"), ("raise SystemExit(3)", "failed")],
    ids=["hangs", "dies"],
)
def test_a_child_that_hangs_or_dies_reads_as_refused(cell, monkeypatch, boot, why):
    monkeypatch.setattr(safedb, "_BOOT", boot)
    with pytest.raises(safedb.UnsafeStoreError, match=why):
        safedb.read(cell[3], ONE, limit=0.5)


def test_the_querys_own_error_reaches_the_caller(cell):
    with pytest.raises(sqlite3.DatabaseError, match="no such table"):
        safedb.read(cell[3], [("SELECT * FROM nope", ())])


def test_a_value_over_the_cap_is_refused_and_says_so(cell):
    big = f"SELECT hex(zeroblob({safedb.MAX_BYTES // 2 + 1}))"  # one value, two bytes too long
    with pytest.raises(safedb.UnsafeStoreError, match=f"over {safedb.MAX_BYTES} bytes"):
        safedb.read(cell[3], [(big, ())])


def test_the_cap_counts_every_row_of_every_query(cell, monkeypatch):
    two = ("SELECT 'aaaa' UNION ALL SELECT 'bbbb'", ())  # each row is ["aaaa"]: 8 bytes
    monkeypatch.setattr(safedb, "MAX_BYTES", 32)
    assert _serve(cell[3], [two, two]) == {"rows": [[["aaaa"], ["bbbb"]]] * 2}
    monkeypatch.setattr(safedb, "MAX_BYTES", 31)
    assert "over 31 bytes" in _serve(cell[3], [two, two])["refused"]


def test_a_message_over_the_cap_reads_as_unknown(cell, monkeypatch):
    cfg, m, _state, db, _outside = cell
    handle = opencodeid.session_handle(cfg, m)
    _sql(db, "INSERT INTO part VALUES ('p1', 'm1', 1, hex(zeroblob(5000)))")
    assert opencodeid.context(handle) == 42
    monkeypatch.setattr(safedb, "MAX_BYTES", 5000)
    assert opencodeid.context(handle) is None
    assert fleet._context_field(cfg, m) == {}


def test_a_value_that_needs_too_much_memory_fails_only_the_child(cell):
    huge = "SELECT length(hex(zeroblob(400000000)))"  # 1.2 GB in sqlite, a few bytes to answer
    with pytest.raises(safedb.UnsafeStoreError, match="too much memory"):
        safedb.read(cell[3], [(huge, ())])


def test_running_out_of_memory_is_a_refusal(monkeypatch):
    def full(_request):
        raise MemoryError

    monkeypatch.setattr(safedb, "_query", full)
    assert _serve("unused") == {"refused": "the store needs too much memory to read"}


@pytest.mark.parametrize(
    ("error", "key"), [(sqlite3.DatabaseError, "sqlite"), (OSError, "refused")]
)
def test_an_error_text_is_cut_too(monkeypatch, error, key):
    text = "malformed database schema (" + "x" * 5000  # the box chooses the name in it

    def broken(_request):
        raise error(text)

    monkeypatch.setattr(safedb, "_query", broken)
    assert _serve("unused") == {key: text[:300]}


def test_the_child_gets_only_path_and_lang(cell, monkeypatch):
    monkeypatch.setenv("CCT_FAKE_TOKEN", "fake")
    monkeypatch.setenv("LANG", "C.UTF-8")
    show = "import json, os; print(json.dumps({'rows': sorted(os.environ)}))"
    monkeypatch.setattr(safedb, "_BOOT", show)
    names = safedb.read(cell[3], ONE)
    assert "LANG" in names
    assert set(names) <= {"PATH", "LANG", "LC_CTYPE"}  # python itself may set LC_CTYPE


def test_the_child_ends_itself_when_its_caller_ignored_the_alarm_and_died():
    argv = ["sh", "-c", 'trap "" ALRM; exec "$@"', "sh", *safedb._argv(-4)]  # an alarm after 1 s
    with subprocess.Popen(argv, stdin=subprocess.PIPE) as child:  # a request that never comes
        assert child.wait(20) == -signal.SIGALRM


DEEP = "[" * 100_000


def test_one_deeply_nested_message_is_skipped_and_the_others_are_read(cell):
    cfg, m, _state, db, _outside = cell
    _sql(
        db,
        "INSERT INTO message SELECT 'm0', session_id, 0, '{\"role\": \"user\"}' FROM message",
        'INSERT INTO part VALUES (\'p0\', \'m0\', 1, \'{"type": "text", "text": "hello"}\')',
        f"INSERT INTO part VALUES ('p1', 'm0', 1, '{DEEP}')",  # noqa: S608
        f"INSERT INTO message SELECT 'm2', session_id, 2, '{DEEP}' FROM message LIMIT 1",  # noqa: S608
    )
    handle = opencodeid.session_handle(cfg, m)
    assert opencodeid._obj(DEEP) == {}
    assert opencodeid.context(handle) == 42
    assert opencodeid.ran(handle, "hello")
    assert opencodeid.depth(handle) == 0
    assert fleet._context_field(cfg, m) == {"context_tokens": 42}


def test_values_of_the_wrong_kind_never_end_a_listing(cell):
    cfg, m, _state, db, _outside = cell
    tokens = '{"input": 1e999, "cache": {"read": "x", "write": [1]}}'
    bad = f'{{"role": "assistant", "time": "x", "tokens": {tokens}}}'
    _sql(
        db,
        "INSERT INTO message SELECT 'm0', session_id, 0, '{\"role\": \"user\"}' FROM message",
        "INSERT INTO part VALUES ('p0', 'm0', 1, '{\"type\": \"text\", \"text\": [[7]]}')",
        f"INSERT INTO message SELECT 'm2', session_id, 2, '{bad}' FROM message LIMIT 1",  # noqa: S608
    )
    handle = opencodeid.session_handle(cfg, m)
    assert opencodeid.context(handle) == 42
    assert opencodeid.depth(handle) == 0
    assert not opencodeid.ran(handle, "7")  # a text that is no string was never typed
    _sql(db, "UPDATE session SET time_updated = 9e999")
    assert opencodeid.session_handle(cfg, m) is None
