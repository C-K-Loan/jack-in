"""Engine argv templates (`pin_args`, `resume_args`) and the sqlite preflight (`session_db`).

These are the capabilities goose (a subcommand and `--name`) and aider (a history file cct names)
need; the tests build a throwaway engine row so they hold whatever the engine table says.
"""

import dataclasses
import sqlite3
from types import SimpleNamespace

from cct import engines

SID = "11111111-2222-3333-4444-999999999999"
QUERY = "select 1 from sessions where name = ?"


def _eng(**kw):
    base = dataclasses.replace(
        engines.ENGINES["qwen"], session_glob="", resume_flag="", launch_env=()
    )
    return dataclasses.replace(base, **kw)


def _db(path, names):
    db = sqlite3.connect(path)
    db.execute("create table sessions (name text)")
    db.executemany("insert into sessions values (?)", [(n,) for n in names])
    db.commit()
    db.close()


def test_tpl_01_pin_args_name_the_session_on_a_fresh_launch():
    cfg = SimpleNamespace(env={}, home="/h")
    e = _eng(pin_args=("session", "--name", "{id}", "--log", "{home}/x/{id}.md"))
    assert e.launch_argv(cfg, session_id=SID, model="M") == [
        "qwen",
        "session",
        "--name",
        SID,
        "--log",
        f"/h/x/{SID}.md",
        "-m",
        "M",
    ]
    # nothing to name without an id, and the default `--session-id` is not added beside a template
    assert e.launch_argv(cfg) == ["qwen"]
    assert "--session-id" not in e.launch_argv(cfg, session_id=SID)


def test_tpl_02_resume_args_replace_the_flag_and_the_id(tmp_path):
    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    db = tmp_path / "s.db"
    _db(db, [SID])
    e = _eng(resume_args=("session", "--resume", "--name", "{id}"), session_db=("s.db", QUERY))
    assert e.resume_argv(cfg, model="M", session_id=SID, yolo=True) == [
        "qwen",
        "session",
        "--resume",
        "--name",
        SID,
        "-m",
        "M",
        "--approval-mode",
        "yolo",
    ]
    assert e.resume_argv(cfg) is None


def test_tpl_03_session_db_says_whether_the_store_holds_the_session(tmp_path):
    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = _eng(session_db=("sub/*.db", QUERY))
    assert e.session_file(cfg, SID) == ""  # no store yet
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "broken.db").write_text("not a database")
    assert e.session_file(cfg, SID) == ""  # an unreadable file is not a hit
    _db(tmp_path / "sub" / "other.db", ["someone-else"])
    assert e.session_file(cfg, SID) == ""  # a db without this id
    _db(tmp_path / "sub" / "mine.db", [SID])
    assert e.session_file(cfg, SID) == str(tmp_path / "sub" / "mine.db")
    assert e.session_file(cfg, "") == ""


def test_tpl_04_resume_by_template_needs_the_store_too(tmp_path):
    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    e = _eng(resume_args=("go", "{id}"), session_db=("none.db", QUERY))
    assert e.resume_argv(cfg, session_id=SID) is None
