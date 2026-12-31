"""registry.upsert keeps every field of the same agent when the row key changes (name <-> sid)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from cct import lifecycle, registry

SID = "11111111-1111-4111-8111-111111111111"
RICH = {
    "fleet": "flt",
    "engine": "codex",
    "model": "m1",
    "cwd": "/w",
    "working_on": "task A",
    "role": "master",
    "tags": ["t1"],
}


def _rows(iso, repo):
    iso.repo(repo)
    return json.load(open(registry.path(iso.cfg, iso.name(repo), "flt")))["agents"]


def _up(iso, repo, name, **kw):
    kw.setdefault("fleet", "flt")
    return registry.upsert(iso.cfg, iso.name(repo), iso.name(name), **kw)


def test_name_row_then_session_id_keeps_every_field(iso):
    iso.repo("rp")
    _up(iso, "rp", "codex-x", **RICH)
    row = _up(iso, "rp", "codex-x", session_id=SID)
    assert {f: row[f] for f in RICH} == RICH
    assert row["session_id"] == SID
    assert list(_rows(iso, "rp")) == [SID]


def test_session_id_row_then_name_keeps_every_field(iso):
    iso.repo("rp2")
    _up(iso, "rp2", "codex-y", session_id=SID, **RICH)
    row = _up(iso, "rp2", "codex-y")
    assert {f: row[f] for f in RICH} == RICH
    assert row["session_id"] == SID
    assert list(_rows(iso, "rp2")) == [iso.name("codex-y")]


def test_non_empty_new_values_still_win_across_a_key_change(iso):
    iso.repo("rp3")
    _up(iso, "rp3", "codex-z", **RICH)
    row = _up(iso, "rp3", "codex-z", session_id=SID, role="dev", cwd="/v", working_on="B")
    assert (row["role"], row["cwd"], row["working_on"]) == ("dev", "/v", "B")
    assert row["engine"] == "codex" and row["tags"] == ["t1"]


def test_every_row_field_is_listed_as_carried_or_derived(iso):
    iso.repo("rp4")
    row = _up(iso, "rp4", "codex-w", session_id=SID, project="p", model_default="d", **RICH)
    unlisted = set(row) - set(registry.CARRIED) - set(registry.DERIVED)
    assert not unlisted, f"list new registry field(s) in CARRIED or DERIVED: {sorted(unlisted)}"
    assert not set(registry.CARRIED) & set(registry.DERIVED)
    assert set(registry.CARRIED) <= set(row)


@pytest.mark.parametrize(
    ("name", "engine", "new_sid"),
    [("claude-n", "claude", "22222222-2222-4222-8222-222222222222"), ("codex-n", "codex", "")],
)
@pytest.mark.parametrize("old_sid", [SID, ""])
def test_a_new_conversation_inherits_no_conversation_field(iso, name, engine, new_sid, old_sid):
    iso.repo("rpn")
    _up(iso, "rpn", name, session_id=old_sid, **{**RICH, "engine": engine})
    row = _up(iso, "rpn", name, session_id=new_sid, engine=engine, cwd="/new", fresh=True)
    assert (row["session_id"], row["working_on"]) == (new_sid, "")
    assert (row["role"], row["model"], row["tags"]) == ("master", "m1", ["t1"])
    assert list(_rows(iso, "rpn")) == [new_sid or iso.name(name)]


def test_conversation_fields_are_carried_fields():
    assert set(registry.CONVERSATION) <= set(registry.CARRIED)


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_preregister_of_a_new_launch_drops_the_old_conversation(iso, engine):
    iso.repo("rpl")
    repo, name = iso.name("rpl"), iso.name(f"{engine}-l")
    registry.upsert(
        iso.cfg, repo, name, fleet="flt", session_id=SID, working_on="OLD TASK", role="master"
    )
    sid = "" if engine == "codex" else "22222222-2222-4222-8222-222222222222"
    lifecycle._preregister(
        iso.cfg,
        SimpleNamespace(name=name, mode="fresh"),
        SimpleNamespace(fleet="flt", project=repo),
        SimpleNamespace(name=engine),
        "m1",
        "/new",
        "flt",
        sid,
    )
    [row] = json.load(open(registry.path(iso.cfg, repo, "flt")))["agents"].values()
    assert (row["session_id"], row["working_on"], row["role"]) == (sid, "", "master")
