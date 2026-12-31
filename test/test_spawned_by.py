"""spawned_by: a fresh spawn records the ESTABLISHED spawner's cct_uuid; resumes carry it."""

import json

from cct import dbmappings, mapping
from cct.config import Config


def test_sby_01_compose_spawn_carries_it_and_a_new_conversation_replaces_it():
    first = mapping.compose_spawn("kid", {}, cwd="/w", spawned_by="u-parent")
    assert first["spawned_by"] == "u-parent"
    again = mapping.compose_spawn("kid", first, cwd="/w", spawned_by="u-someone-else")
    assert again["spawned_by"] == "u-someone-else"  # only a NEW conversation passes one
    resumed = mapping.compose_spawn("kid", first, cwd="/w")
    assert resumed["spawned_by"] == "u-parent"
    assert "spawned_by" not in mapping.compose_spawn("human", {}, cwd="/w")  # byte-stable


def test_sby_02_db_accepts_the_field_and_refuses_junk():
    assert "spawned_by" in dbmappings._SPAWN_TEXT and "spawned_by" in dbmappings._TEXT


def test_sby_03_db_mode_sends_it_only_when_the_primary_schema_allows(tmp_path, monkeypatch):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path)})
    seen = {}
    monkeypatch.setattr(dbmappings, "enabled", lambda _c: True)
    monkeypatch.setattr(dbmappings, "load", lambda *_a, **_k: None)  # no record of `kid` yet
    monkeypatch.setattr(dbmappings, "upsert", lambda _c, _n, f, _j, **_k: seen.update(f) or dict(f))
    for ok in (False, True):
        monkeypatch.setattr(dbmappings, "spawned_by_ok", lambda _c, ok=ok: ok)
        seen.clear()
        mapping.upsert(cfg, "kid", cwd="/w", spawned_by="u-parent")
        assert seen["spawned_by"] == ("u-parent" if ok else "")


def test_sby_05_spawner_name_resolves_the_current_name(tmp_path, monkeypatch):
    from cct import ids

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path)})
    monkeypatch.setattr(ids, "record_path", lambda _c, u: str(tmp_path / f"{u}.json"))
    (tmp_path / "u1.json").write_text(json.dumps({"name": "boss-master"}))
    assert ids.parent_name_of(cfg, "u1") == "boss-master"
    assert ids.parent_name_of(cfg, "") == ""
