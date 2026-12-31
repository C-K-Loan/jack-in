"""WO-5: the picker roster (`cct top`) loads every mapping in ONE read, not twice per row."""

import traceback
import uuid

import pytest

from cct import mapping, picker
from cct.resolve import World


def test_tpb_01_build_rows_loads_the_mappings_once_not_per_row(iso, monkeypatch):
    for i in range(30):
        iso.write_mapping(iso.name(f"row{i}"), uuid=str(uuid.uuid4()))
    cfg = iso.cfg
    per_name = []
    real = mapping.load_listing

    def spy(c, n, *a, **k):
        stack = traceback.extract_stack()
        # the batch itself reads per name in file mode (inside a `<dictcomp>` frame before py3.12)
        batch = any(f.name == "load_all_listing" for f in stack)
        per_name.extend([] if batch else [stack[-2].name])
        return real(c, n, *a, **k)

    monkeypatch.setattr(mapping, "load_listing", spy)
    batches = []
    real_all = mapping.load_all_listing
    monkeypatch.setattr(
        mapping, "load_all_listing", lambda *a, **k: batches.append(1) or real_all(*a, **k)
    )
    rows = picker.build_rows(cfg, World(cfg), include_unmanaged=False)
    assert len([r for r in rows if r.kind in ("dormant", "broken")]) >= 30
    assert batches == [1]  # one batch read for the whole roster
    assert per_name == []  # and no per-row load at all


def test_tpb_02_a_name_missing_from_the_batch_still_gets_its_own_load(iso, monkeypatch):
    name = iso.name("late")
    iso.write_mapping(name, uuid=str(uuid.uuid4()))
    cfg = iso.cfg
    monkeypatch.setattr(mapping, "load_all_listing", lambda *a, **k: {})  # the batch missed it
    rows = picker.build_rows(cfg, World(cfg), include_unmanaged=False)
    row = next(r for r in rows if r.name == name)
    assert row.uuid and row.kind in ("dormant", "broken")  # filled from the per-name fallback


def test_tpb_04_inside_one_roster_build_a_row_takes_its_mapping_from_the_batch(iso, monkeypatch):
    import dataclasses

    a, b = iso.name("rowa"), iso.name("rowb")
    for n in (a, b):
        iso.write_mapping(n, uuid=str(uuid.uuid4()))
    cfg = iso.cfg
    loads, real = [], mapping.load
    monkeypatch.setattr(mapping, "load", lambda c, n, **k: (loads.append(n), real(c, n, **k))[1])
    plain = mapping.load_listing(cfg, a)
    assert loads == [a]  # outside a build: one load per ask, as always
    with mapping.listing_once(cfg):
        assert mapping.load_listing(cfg, a) == plain and loads == [a, a]  # no batch read yet
        batch = mapping.load_all_listing(cfg)
        del loads[:]
        assert mapping.load_listing(cfg, a) is batch[a] and loads == []  # from the batch
        mapping.load_all_listing(cfg, archived=True)  # the archived half never replaces it
        assert mapping.load_listing(cfg, b) is batch[b] and loads == []
        assert mapping.load_listing(cfg, iso.name("absent")) is None  # not in the batch: asked
        batch[b] = {}  # a degraded record (newer cct) keeps its real load and its skip line
        assert mapping.load_listing(cfg, b) == real(cfg, b)
        other = dataclasses.replace(cfg)
        assert mapping.load_listing(other, a) == plain  # another cfg is never served
        assert loads == [iso.name("absent"), b, a]
        with mapping.listing_once(cfg):  # a nested build starts with nothing remembered
            assert mapping.load_listing(cfg, a) == plain and loads[-1] == a and len(loads) == 4
        assert mapping.load_listing(cfg, a) is batch[a] and len(loads) == 4  # outer one is back
    assert mapping.load_listing(cfg, a) == plain and len(loads) == 5  # and gone after the build


def test_tpb_05_a_top_snapshot_is_one_such_build(iso, monkeypatch):
    from cct import top

    cfg = iso.cfg
    monkeypatch.setattr(top, "_snapshot", lambda c, w, **k: [mapping._ONCE.held[0] is c])
    assert top.snapshot(cfg, World(cfg)) == [True]
    assert mapping._ONCE.held is None  # nothing outlives the snapshot


@pytest.mark.parametrize("change", ["renamed", "restarted", "unchanged"])
def test_tpb_06_a_name_that_changed_hands_is_judged_again_on_the_next_tick(
    iso, monkeypatch, change
):
    from cct import monitor, top

    name, cfg = iso.name("handed"), iso.cfg
    iso.write_mapping(name, uuid="u-old", started_at=100)
    judged = []

    def rows(c, w, **k):
        batch = mapping.load_all_listing(c)  # the roster's batch read
        return [picker.SessionRow(name=name, kind="live", uuid=batch[name]["uuid"])]

    def classify(c, w, n):
        judged.append(mapping.load_listing(c, n)["uuid"])
        return "idle" if len(judged) == 1 else "usage_capped"

    monkeypatch.setattr(top.picker, "build_rows", rows)
    monkeypatch.setattr(top, "_pane_facts", lambda w: {name: (0, "quiet")})
    monkeypatch.setattr(top, "_framed", lambda w: w)
    monkeypatch.setattr(top.inbound, "detect", lambda *a, **k: {})
    monkeypatch.setattr(monitor, "classify", classify)
    memo, world = {}, World(cfg)

    def tick():
        [row] = top.snapshot(cfg, world, memo=memo)
        return row["state"]

    assert tick() == "idle" and judged == ["u-old"]
    if change == "renamed":  # the name now belongs to another conversation
        iso.write_mapping(name, uuid="u-new", started_at=100)
    elif change == "restarted":  # the same conversation, a new run
        iso.write_mapping(name, uuid="u-old", started_at=200)
    if change == "unchanged":
        assert tick() == "idle" and len(judged) == 1  # the remembered state still serves
    else:
        assert tick() == "usage_capped" and len(judged) == 2  # its own state, not the old one
        assert tick() == "usage_capped" and len(judged) == 2  # and that one is remembered
