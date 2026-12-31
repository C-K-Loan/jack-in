"""`cct transcripts backfill-tags`: old index rows of ordinary fleets get their tag, no other row.

Fakes only: a throwaway primary, invented agents and index rows; the "transcripts" are FAKE-TEXT.
"""

import contextlib
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import as_host
from test_backupflag import NORM, PRIV, _asks, _set

from cct import (
    backupflag,
    db,
    dbarchive,
    dbq,
    errors,
    ids,
    isolation,
    journal,
    lifecycle,
    mapping,
    orgs,
    privacy,
    settings,
)
from cct import transcriptbackfill as bf
from cct import transcriptbackup as tb
from cct import transcriptpurge as tp
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import append_jsonl

T1, T2, T3 = (f"00000000-0000-0000-0000-0000000000{n}" for n in ("a1", "b2", "c3"))


@pytest.fixture
def cfg(iso, monkeypatch):
    iso.env.update(
        CCT_DB="on",
        CCT_DB_PRIMARY="local",
        CCT_DB_STORES="transcripts,orgs,mappings",
        CCT_HOST="sandbox",
        CCT_TRANSCRIPTS_DEST=str(Path(iso.state_dir) / "bulk"),
    )
    as_host(monkeypatch, os.path.join(iso.state_dir, "account"), iso.env)
    c = Config.from_env(iso.env)
    db.init(c)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: None)
    monkeypatch.setattr(ts, "low_priority", lambda c: None)
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    orgs.add_fleet(c, "Org-ops", PRIV, create_org=True)
    orgs.add_fleet(c, "Org-ops", NORM)
    privacy.reset()
    _set(c, "set-private", PRIV, "on")
    privacy.reset()
    yield c
    privacy.reset()


def _agent(cfg, name, uuid, fleet=NORM, **fields):
    """A fresh spawn, written the way a launch writes it (record, mapping, journal)."""
    fields = {"engine": "claude", "cwd": "/w", "started_at": 5, **fields}
    return mapping.upsert(cfg, name, uuid=uuid, fleet=fleet, **fields)


def _row(cfg, uuid, owner, path="", engine="claude", **change):
    path = path or f"/h/.claude/projects/-w/{uuid}.jsonl"
    rec = {
        "v": 1,
        "host": "sandbox",
        "engine": engine,
        "engine_uuid": uuid,
        "owner": owner,
        "local_path": path,
        "size": 1,
        "mtime": 1.0,
        "synced_size": 1,
        "sha256": ts.EMPTY_SHA,
        "backup_path": f"{cfg.transcripts_dest}/sandbox/{engine}/x/{uuid}.jsonl",
        "last_synced": 1.0,
        "state": "present",
        **change,
    }
    tb._publish(cfg, [rec])
    dbq.drain(cfg, tb.STORE)
    assert rec in tb.records(cfg)
    return rec


def _owners(cfg):
    return {r["local_path"]: r["owner"] for r in tb.records(cfg)}


def _owner_after(cfg, rec):
    assert bf.command(cfg, ["--apply"]) == 0
    return _owners(cfg)[rec["local_path"]]


def _ops(cfg):
    with contextlib.closing(db.open_read(cfg)) as con:
        rows = con.execute("SELECT args FROM ops WHERE store = 'transcripts' ORDER BY seq")
        return [json.loads(r[0]) for r in rows]


def test_bt_01_an_ordinary_agents_rows_are_tagged_once_and_logged(cfg, monkeypatch, capsys):
    _agent(cfg, "a", T1)
    rec = _row(cfg, T1, "a")
    sub = _row(cfg, "agent-x", "", path=f"/h/.claude/projects/-w/{T1}/subagents/agent-x.jsonl")
    done = _row(cfg, T2, f"b,fleet:{PRIV}")
    far = _row(replace(cfg, host_label="elsewhere"), T1, "a", host="elsewhere")
    assert _asks(cfg, monkeypatch, "find", T1) == privacy.EXIT_PRIVATE  # what this is for
    before, pauses, real = _ops(cfg), [], db._litestream_paused
    monkeypatch.setattr(db, "_litestream_paused", lambda c, w: pauses.append(w) or real(c, w))
    capsys.readouterr()
    assert bf.command(cfg, []) == 0
    out = capsys.readouterr().out
    assert "would tag 2 row(s)" in out and rec["local_path"] in out
    log = Path(cfg.cct_dir, bf.LOG)
    assert _ops(cfg) == before and not log.exists() and not pauses

    assert tb.command(cfg, ["backfill-tags", "--apply"]) == 0
    assert "tagged 2 row(s)" in capsys.readouterr().out and pauses == [bf.WHAT]
    rows = {(r["host"], r["local_path"]): r for r in tb.records(cfg)}
    tag = f"fleet:,fleet:{NORM}"
    assert rows["sandbox", rec["local_path"]] == {**rec, "owner": f"a,{tag}"}  # nothing else
    assert rows["sandbox", sub["local_path"]] == {**sub, "owner": tag}
    assert rows["sandbox", done["local_path"]] == done
    assert rows["elsewhere", far["local_path"]] == far  # that host does its own
    kept = [op["prev"] for op in _ops(cfg)[len(before) :]]
    assert kept == [rec, sub]  # the old values stay in the op history
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(x.get("before"), x.get("after")) for x in lines[:-1]] == [
        ("a", f"a,{tag}"),
        ("", tag),
    ]
    assert lines[-1]["result"] == "done" and lines[-1]["tagged"] == 2
    after = _ops(cfg)
    assert bf.command(cfg, ["--apply"]) == 0
    assert "tagged 0 row(s)" in capsys.readouterr().out and _ops(cfg) == after


def test_bt_02_agents_find_a_tagged_conversation_again(cfg, monkeypatch):
    _agent(cfg, "a", T1)
    _row(cfg, T1, "a,fleet:?")  # a newer backup's doubt is looked at again
    assert _asks(cfg, monkeypatch, "find", T1) == privacy.EXIT_PRIVATE
    assert bf.command(cfg, ["--apply"]) == 0
    assert _asks(cfg, monkeypatch, "find", T1) == 0


def test_bt_10_sessions_an_agent_began_itself_are_proof(cfg):
    _agent(cfg, "a", T1)
    _agent(cfg, "a", T1, resume_status="resumed")  # a plain restart
    _agent(cfg, "a", T2)  # `--new`: its next session is its own too
    _agent(cfg, "c", "", engine="codex")
    mapping.set_fields(cfg, "c", uuid=T3, journal_op="codex-id")  # codex named it later
    mapping.archive_mapping(cfg, "c", check=lambda m: None)  # retired here, never came back
    path = f"/h/.codex/sessions/2026/12/01/rollout-2026-12-01T00-00-00-{T3}.jsonl"
    recs = [_row(cfg, T1, "a"), _row(cfg, T2, "a"), _row(cfg, T3, "c", path, "codex")]
    assert bf.command(cfg, ["--apply"]) == 0
    got = _owners(cfg)
    tag = f"fleet:,fleet:{NORM}"
    assert [got[r["local_path"]] for r in recs] == [f"a,{tag}", f"a,{tag}", f"c,{tag}"]


PRIVATE = "an agent that was in a private fleet"
NO_START = "an agent without a journal from its start"
HOLE = "an agent older than a hole in the journal"


def _private_now(cfg):
    _agent(cfg, "a", T1, fleet=PRIV)
    return PRIVATE


def _private_once(cfg):
    _agent(cfg, "a", T1, fleet=PRIV)
    mapping.set_fields(cfg, "a", fleet=NORM)
    return PRIVATE


def _private_once_in_an_older_segment(cfg):
    _private_once(cfg)
    assert journal.rotate(cfg, force=True)
    return PRIVATE


def _privacy_since_turned_off(cfg):
    _private_once(cfg)
    _set(cfg, "set-private", PRIV, "off")
    privacy.reset()
    return PRIVATE


def _private_only_in_the_audit(cfg):
    _agent(cfg, "a", T1, fleet="old")
    mapping.set_fields(cfg, "a", fleet=NORM)
    row = {"verb": "set-private", "scope": "Org-ops/old"}
    append_jsonl(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), row)
    return PRIVATE


def _shared_with_a_private_agent(cfg):
    _agent(cfg, "p", T3, fleet=PRIV)
    mapping.set_fields(cfg, "p", history=[{"uuid": T1}])
    _agent(cfg, "a", T1)
    return PRIVATE


def _shared_with_a_private_agent_of_another_host(cfg):
    _agent(cfg, "a", T1)
    far = replace(cfg, host_label="elsewhere")
    body = {"engine": "claude", "uuid": T1, "fleet": PRIV, "cwd": "/w"}
    args = {"bodies": [ids.from_legacy("far", body, "id-far")], "owner": "elsewhere"}
    move = {"cct_uuid": "id-far", "name": "far", "fields": {"fleet": NORM}}
    for verb, what in (("import", args), ("fields", move)):
        got = db.apply(far, [db.make_op(far, "mappings", verb, what, writer="t@elsewhere")])[0]
        assert got["outcome"] == db.APPLIED, got
    _row(cfg, T2, "b")
    assert dbarchive.archive(cfg, days=0)["moved"] > 0  # only the ops archive still knows it
    return PRIVATE


def _known_to_the_ledger(cfg):
    _agent(cfg, "a", T1)
    append_jsonl(
        os.path.join(cfg.cct_dir, backupflag.LEDGER), {"kind": "claude", "id": T1, "fleet": "x"}
    )
    return "a session known as private"


def _resumed(cfg):
    _agent(cfg, "a", T1, resume_status="resumed")
    return NO_START


def _a_branch(cfg):
    _agent(cfg, "a", T1, forked_from=T2, is_branch=True)
    return NO_START


def _no_journal(cfg):
    _agent(cfg, "a", T1)
    os.replace(journal.journal_path(cfg), cfg.cct_dir + "/aside")
    return NO_START


def _changed_while_the_journal_was_off(cfg):
    _agent(cfg, "a", T1)
    kept = Path(journal.journal_path(cfg)).read_bytes()
    mapping.set_fields(cfg, "a", fleet="other")
    Path(journal.journal_path(cfg)).write_bytes(kept)
    return NO_START


def _a_missing_segment(cfg):
    _agent(cfg, "a", T1)
    assert journal.rotate(cfg, force=True)
    _agent(cfg, "b", T2)
    assert journal.rotate(cfg, force=True)
    os.replace(journal.segment_path(cfg, 2), cfg.cct_dir + "/aside")
    return HOLE


def _a_torn_line(cfg):
    _agent(cfg, "a", T1)
    with open(journal.journal_path(cfg), "a") as fh:
        fh.write('{"seq": 9, "op": "fle\n')
    return HOLE


def _no_fleet_for_a_time(cfg):
    _agent(cfg, "a", T1, fleet="")
    mapping.set_fields(cfg, "a", fleet=NORM)
    return "an agent that was in no fleet for a time"


def _a_fleet_name_used_twice(cfg):
    _agent(cfg, "a", T1, fleet="reused")
    settings.set_value(cfg, "fleet", "reused", backupflag.IDENT_KEY, {"gone": [9]})
    return "a fleet name used twice"


def _of_a_private_agent_by_its_owner(cfg):
    _agent(cfg, "p", T2, fleet=PRIV)
    _agent(cfg, "z", T1)
    return "the owner names another agent"


NOT_BEGUN = "a session its agent did not begin (taken over, or rolled)"
AWAY = "an agent that was moved to another host or restored from the archive"


def _a_rolled_file_taken_over(cfg):
    """`p` (private) rolled T3 -> T1, nobody recorded it; then `cct a --id T1`."""
    _agent(cfg, "p", T3, fleet=PRIV)
    _agent(cfg, "a", T2)
    _agent(cfg, "a", T1, resume_status="resumed")
    return NOT_BEGUN


def _taken_over_after_its_own_roll(cfg):
    """The same take-over looks like a roll when the agent's own old file had rolled."""
    _agent(cfg, "a", T2)
    mapping.set_fields(cfg, "a", uuid=T1, history=[{"uuid": T2}], journal_op="repoint")
    return NOT_BEGUN


def _taken_over_and_then_a_new_start(cfg):
    _agent(cfg, "a", T2, engine="codex")
    _agent(cfg, "a", T1, engine="codex", resume_status="resumed")
    _agent(cfg, "a", "", engine="codex")  # `--new`: the record keeps T1 until codex names one
    return NOT_BEGUN


def _the_newest_codex_session_of_the_box(cfg):
    _agent(cfg, "a", "", engine="codex")
    _agent(cfg, "a", "", engine="codex", resume_status="last-override")
    mapping.set_fields(cfg, "a", uuid=T1, journal_op="codex-id")
    return NOT_BEGUN


def _moved_away(cfg):
    _agent(cfg, "a", T1)
    mapping.archive_mapping(cfg, "a", moved_to="hostb", check=lambda m: None)
    return AWAY


def _moved_away_and_back(cfg):
    _moved_away(cfg)
    mapping.refuse_archived(cfg, "a", ident=T1)  # what a launch with `--id` does first
    back = mapping.comes_back(cfg, "a", T1)
    _agent(cfg, "a", T1, resume_status="resumed", allow_archived=back)
    return AWAY


def _archived_and_restored(cfg):
    _agent(cfg, "a", T1)
    mapping.archive_mapping(cfg, "a", check=lambda m: None)
    mapping.archive_mapping(cfg, "a", restore=True, check=lambda m: None)
    return AWAY


def _a_fleet_in_no_org(cfg):
    _agent(cfg, "a", T1, fleet="gone")
    mapping.set_fields(cfg, "a", fleet=NORM)
    return "a fleet that is in no org today"


def _nobodys(cfg):
    _agent(cfg, "a", T2)  # the name alone is no proof
    return "no agent's session"


@pytest.mark.parametrize(
    "past",
    [
        _private_now,
        _private_once,
        _private_once_in_an_older_segment,
        _privacy_since_turned_off,
        _private_only_in_the_audit,
        _shared_with_a_private_agent,
        _shared_with_a_private_agent_of_another_host,
        _known_to_the_ledger,
        _resumed,
        _a_branch,
        _no_journal,
        _changed_while_the_journal_was_off,
        _a_missing_segment,
        _a_torn_line,
        _no_fleet_for_a_time,
        _a_fleet_name_used_twice,
        _of_a_private_agent_by_its_owner,
        _a_rolled_file_taken_over,
        _taken_over_after_its_own_roll,
        _taken_over_and_then_a_new_start,
        _the_newest_codex_session_of_the_box,
        _moved_away,
        _moved_away_and_back,
        _archived_and_restored,
        _a_fleet_in_no_org,
        _nobodys,
    ],
)
def test_bt_03_without_proof_a_row_stays_hidden_with_the_reason(cfg, monkeypatch, capsys, past):
    why = past(cfg)
    rec = _row(cfg, T1, "a")
    assert _owner_after(cfg, rec) == "a"
    assert f"row(s): {why}\n" in capsys.readouterr().out
    if past is not _privacy_since_turned_off:
        assert _asks(cfg, monkeypatch, "find", T1) == privacy.EXIT_PRIVATE


def test_bt_04_a_child_a_shared_home_and_a_private_tag_stay(cfg, capsys):
    _agent(cfg, "a", T1)
    home = "/home/cct-org-x/state/.local/share/opencode/opencode.db"
    _row(cfg, "opencode.db@cct-org-x", "a", path=home, engine="opencode")
    _row(cfg, "child", "", path="/h/.claude/projects/-w/child.jsonl")  # known by its folder only
    _row(cfg, T1, f"a,fleet:?,fleet:{PRIV}")
    before = _owners(cfg)
    assert bf.command(cfg, ["--apply"]) == 0
    assert _owners(cfg) == before
    out = capsys.readouterr().out
    for why in ("a whole cell home", "no agent's session", "tagged with a private fleet"):
        assert f"1 row(s): {why}" in out


def test_bt_05_a_purge_after_it_removes_nothing_more_than_before(cfg, capsys, monkeypatch):
    _agent(cfg, "a", T1)
    orgs.add_fleet(cfg, "Org-ops", "other")
    _agent(cfg, "b", T2, fleet="other")
    mapping.set_fields(cfg, "b", fleet=NORM)
    _agent(cfg, "p", T3, fleet=PRIV)
    recs = [_row(cfg, T1, "a"), _row(cfg, T2, "b"), _row(cfg, T3, "p")]
    for rec in recs:
        Path(rec["backup_path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(rec["backup_path"]).write_text("FAKE-TEXT")

    # `--apply` always refuses (test_purge_off.py); this runs the code behind the refusal
    monkeypatch.setattr(tp, "_switched_off", lambda cfg, args: None)
    monkeypatch.setattr(tp.transcriptstore, "refuse_delete", lambda: None)

    def purge(fleet):
        rc = tp.command(cfg, ["--fleet", f"Org-ops/{fleet}", "--apply"])
        return rc, [os.path.exists(r["backup_path"]) for r in recs]

    before = purge(PRIV)
    assert before == (errors.EXIT_FAILED, [True] * 3)
    assert bf.command(cfg, ["--apply"]) == 0
    assert set(_owners(cfg).values()) == {
        f"a,fleet:,fleet:{NORM}",
        f"b,fleet:,fleet:{NORM},fleet:other",
        "p",
    }
    assert purge(PRIV) == before
    _set(cfg, "set-private", NORM, "on")  # even when the fleet it tagged is private later
    privacy.reset()
    capsys.readouterr()
    assert purge(NORM) == before
    assert "may also hold sessions of no known fleet" in capsys.readouterr().out


def test_bt_06_it_refuses_rather_than_guess(cfg, monkeypatch):
    _agent(cfg, "a", T1)
    rec = _row(cfg, T1, "a")
    with pytest.raises(CctError, match="backfill-tags"):
        bf.command(cfg, ["--now"])
    with (
        tp._backup_lock(cfg),
        pytest.raises(CctError, match="backfill-tags: a backup is running"),
    ):
        bf.command(cfg, ["--apply"])
    with monkeypatch.context() as m:
        m.setattr(dbq, "pending", lambda c, s: [{}])
        with pytest.raises(CctError, match="still queued"):
            bf.command(cfg, ["--apply"])
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), "a") as fh:
        fh.write("{torn\n")
    with pytest.raises(CctError, match="unreadable line"):
        bf.command(cfg, ["--apply"])
    assert _owners(cfg)[rec["local_path"]] == "a"


def test_bt_07_only_the_version_this_host_wrote_last_is_rewritten(cfg, capsys):
    _agent(cfg, "a", T1)
    rec = _row(cfg, T1, "a")
    tb.write_json_atomic(tb._checkpoint(cfg, rec), {"record": {**rec, "size": 2}})
    assert _owner_after(cfg, rec) == "a"
    assert "not the version this host wrote last" in capsys.readouterr().out


def test_bt_08_a_source_host_queues_its_rows_and_pauses_nothing(cfg, monkeypatch, capsys):
    _agent(cfg, "a", T1)
    _row(cfg, T1, "a")
    source = {**vars(db), "is_primary": lambda c: False, "_litestream_paused": None}
    monkeypatch.setattr(bf, "db", SimpleNamespace(**source))
    monkeypatch.setattr(dbq, "drain", lambda c, s: 0)  # the primary cannot be reached
    assert bf.command(cfg, ["--apply"]) == 0
    assert "1 index write(s) still queued" in capsys.readouterr().out


def test_bt_09_the_next_backup_keeps_the_tag(cfg, monkeypatch):
    _agent(cfg, "a", T1)
    path = Path(cfg.projects_dir) / "project" / f"{T1}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"FAKE-TEXT\n")

    def backup():
        assert tb.command(cfg, ["backup"]) == 0
        dbq.drain(cfg, tb.STORE)
        (rec,) = tb.records(cfg)
        return rec

    with monkeypatch.context() as m:  # a cct from before the tags
        m.setattr(backupflag, "tagged", lambda names, fleets: ",".join(names))
        m.setattr(backupflag, "still_tagged", lambda new, before, doubt: new)
        rec = backup()
    assert rec["owner"] == "a"
    assert _owner_after(cfg, rec) == f"a,fleet:,fleet:{NORM}"
    path.write_bytes(b"FAKE-TEXT\nFAKE-TEXT more\n")
    assert backup()["owner"] == f"a,fleet:,fleet:{NORM}"
    path.unlink()
    gone = backup()
    assert gone["state"] == "missing" and gone["owner"] == f"a,fleet:,fleet:{NORM}"


def test_no_row_gets_a_tag_while_the_list_of_private_fleets_is_lost(cfg):
    (Path(cfg.cct_dir) / "settings.json").unlink()
    privacy.reset()
    with pytest.raises(CctError, match="backfill-tags: refused: the settings store is missing"):
        bf.command(cfg, [])
