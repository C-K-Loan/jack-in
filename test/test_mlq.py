"""MLQ: per-name mapping loops read the whole mapping set ONCE (Fable perf finding 8).

`load_listing` per name is one SQLite open per name in DB mode (542 opens, ~0.25 s a call on user).
Each loop below must take `load_all_listing` instead; `load_listing` is made to blow up so a
regression to the per-name read fails loudly.
"""

import types

import pytest

from cct import broadcast, mapping, rename, workerid


class _Boom(AssertionError):
    pass


def _guard(monkeypatch, listing):
    calls = []

    def one(cfg, name, *a, **k):
        raise _Boom(f"per-name load_listing({name!r})")

    def batch(cfg, *a, **k):
        calls.append(1)
        return listing

    monkeypatch.setattr(mapping, "load_listing", one)
    monkeypatch.setattr(mapping, "load_all_listing", batch)
    del NAMES_ASKED[:]
    monkeypatch.setattr(
        mapping, "all_names", lambda cfg, **k: NAMES_ASKED.append(1) or sorted(listing)
    )
    return calls


NAMES_ASKED: list[int] = []  # `all_names` calls since the last `_guard`: a second table read


LISTING = {
    "a": {"fleet": "f1", "uuid": "u-a", "cwd": "/w/a", "account": "x"},
    "b": {"fleet": "f2", "uuid": "", "cwd": "/w/b"},
    "c": {"fleet": "f1", "uuid": "u-c"},
}


def test_mlq_01_broadcast_selection_reads_the_listing_once(monkeypatch):
    calls = _guard(monkeypatch, LISTING)
    world = types.SimpleNamespace(tmux=types.SimpleNamespace(list_session_names=lambda: ["a"]))
    monkeypatch.setattr(broadcast, "_self", lambda cfg, w: "me")
    live, dormant = broadcast._resolve_targets(None, world, fleet="f1")
    assert live == ["a"] and dormant == ["c"]
    assert len(calls) == 1 and NAMES_ASKED == []  # the names come from the listing


def test_mlq_02_rename_fleet_members_and_retag_read_the_listing_once(monkeypatch):
    calls = _guard(monkeypatch, LISTING)
    monkeypatch.setattr(rename.registry, "all_paths", lambda cfg: [])
    assert rename._fleet_members(None, "f1") == ["a", "c"]
    assert len(calls) == 1
    sets = []
    monkeypatch.setattr(mapping, "set_fields", lambda cfg, n, **kw: sets.append((n, kw)))
    monkeypatch.setattr(rename, "_rewrite_registries", lambda cfg, edit: None)
    rename._retag_fleet(None, "f1", "g")
    assert sets == [("a", {"fleet": "g"}), ("c", {"fleet": "g"})]
    # ONE listing read each; the retag loop alone asks for the names again, AFTER the registries
    assert len(calls) == 2 and NAMES_ASKED == [1]


def test_mlq_02b_a_member_archived_during_the_registry_rewrite_is_not_retagged(monkeypatch):
    _guard(monkeypatch, LISTING)
    names = sorted(LISTING)
    monkeypatch.setattr(mapping, "all_names", lambda cfg, **k: list(names))
    sets = []
    monkeypatch.setattr(mapping, "set_fields", lambda cfg, n, **kw: sets.append((n, kw)))
    # "c" leaves the active names (archived or renamed) while the registries are rewritten
    monkeypatch.setattr(rename, "_rewrite_registries", lambda cfg, edit: names.remove("c"))
    rename._retag_fleet(None, "f1", "g")
    assert sets == [("a", {"fleet": "g"})]  # the listing still held "c": it is skipped


def test_mlq_03_workerid_engine_ancestor_reads_the_listing_once(monkeypatch, tmp_path):
    calls = _guard(monkeypatch, LISTING)
    seen = []
    monkeypatch.setattr(workerid, "_attests", lambda cfg, w, n, m, chain: seen.append(n) or False)
    import cct.lifecycle as lc

    monkeypatch.setattr(lc, "_ps_parents", lambda: {1: (0, "")})
    monkeypatch.setattr(workerid, "store_vouches", lambda cfg: True)
    cfg = types.SimpleNamespace(pty_dir=str(tmp_path))
    assert workerid.engine_ancestor(cfg, None) == ""
    assert seen == ["a", "b", "c"] and len(calls) == 1


def test_mlq_04_resume_cwd_universe_reads_the_listing_once(monkeypatch, tmp_path):
    calls = _guard(monkeypatch, LISTING)
    from cct import transcripts

    (tmp_path / "w" / "a").mkdir(parents=True)
    listing = {"a": {"cwd": str(tmp_path / "w" / "a")}, "b": {"cwd": str(tmp_path / "w" / "b")}}
    monkeypatch.setattr(mapping, "load_all_listing", lambda cfg, **k: calls.append(1) or listing)
    cfg = types.SimpleNamespace(agent_root=str(tmp_path / "none"), home=str(tmp_path / "none"))
    from cct import orgs

    monkeypatch.setattr(orgs, "folders", lambda cfg: [])
    pdir = transcripts.encode(str(tmp_path / "w" / "a"))
    got = transcripts.derive_resume_cwd(cfg, f"/x/{pdir}/u.jsonl", None)
    assert got == str(tmp_path / "w" / "a") and len(calls) == 1 and NAMES_ASKED == []


def test_mlq_05_switch_fleet_reads_the_listing_once_for_members_and_accounts(monkeypatch):
    import io

    from cct import accounts, lifecycle, monitor

    calls = _guard(monkeypatch, LISTING)
    monkeypatch.setattr(accounts, "set_fleet", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "classify", lambda cfg, w, n: "idle")
    moved = []
    monkeypatch.setattr(lifecycle, "switch", lambda cfg, w, n, acct: moved.append((n, acct)))
    world = types.SimpleNamespace(has_live=lambda n: True)
    out = io.StringIO()
    # "a" is already on account x (skipped); "c" has no account -> moved
    assert lifecycle.switch_fleet(None, world, "f1", "x", out=out) == 0
    assert moved == [("c", "x")] and "1 moved, 1 skipped" in out.getvalue()
    assert len(calls) == 1 and NAMES_ASKED == []  # members come from the listing's keys


def test_mlq_06_broadcast_wake_filters_dormant_by_uuid_from_one_read(monkeypatch):
    import io

    from cct import resolve

    calls = _guard(monkeypatch, LISTING)
    monkeypatch.setattr(broadcast, "_resolve_targets", lambda *a, **k: (["live1"], ["a", "b"]))
    monkeypatch.setattr(resolve, "World", lambda cfg: None)
    sent = []
    monkeypatch.setattr(broadcast, "send", lambda cfg, w, n, msg, **k: sent.append(n) or 0)
    cfg = types.SimpleNamespace(broadcast_workers=1)
    assert broadcast.broadcast(cfg, None, "hi", wake=True, out=io.StringIO()) == 0
    assert sent == ["live1", "a"]  # "b" has no uuid recorded: not woken
    assert len(calls) == 1


def test_mlq_07_the_tripwire_itself_fires_on_a_per_name_read(monkeypatch):
    """The guard other tests lean on must actually blow up (else they could never go red)."""
    _guard(monkeypatch, LISTING)
    with pytest.raises(_Boom, match="per-name load_listing"):
        mapping.load_listing(None, "a")
    assert mapping.all_names(None) == ["a", "b", "c"] and NAMES_ASKED == [1]  # and it counts
