"""IDV section — identity v2 store + mirror layer, #50-A (TEST_SPEC §27).

Gate fixture classes (plan): legacy-only, v2-only, mixed/drifted,
Tracker-written legacy shape, duplicate-name crash state, empty-engine_uuid
(codex/agy by design). ZERO visible behavior change: every public
mapping.* signature and return shape is frozen (legacy dict + additive
trailing cct_uuid pointer); CCT_IDV2=off must be byte-parity with pre-#50.
"""

import io
import json
import os
import time

import pytest
from conftest import wait_for

from cct import ids, mapping
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.integration


def _cfg_off(iso):
    return Config.from_env(dict(iso.env, CCT_IDV2="off"))


def _mirror_raw(iso, name):
    with open(iso.mapping_path(name), "rb") as fh:
        return fh.read()


# ── IDV-01 store round-trip: upsert mints ONE independent cct_uuid ──────────
def test_idv_01_upsert_mints_record_and_mirror(iso):
    name = iso.name("mintee")
    m = mapping.upsert(iso.cfg, name, cwd=iso.agent_root, uuid="E1", engine="claude")
    cid = m["cct_uuid"]
    # architect ruling 2026-07-27: INDEPENDENT mint — never the engine uuid
    assert cid and cid != "E1"
    rec = iso.read_id_record(cid)
    assert rec["schema"] == 2 and rec["name"] == name and rec["engine_uuid"] == "E1"
    assert rec["cct_uuid"] == cid and rec["renamed_at"] == 0
    # mirror: legacy FIELD_ORDER prefix, single line, pointer LAST
    raw = _mirror_raw(iso, name)
    assert raw.count(b"\n") == 0
    mm = json.loads(raw)
    # SLICE DERIVED FROM FIELD_ORDER, never a literal: this read `[:11]` and broke the moment
    # FIELD_ORDER gained a twelfth key (`effort`, build order F), comparing 11 mirror keys
    # against a 12-key tuple. The literal mirrored a length it did not read, which is the same
    # drift class as a test payload sized to a constant's old value -- and test_c52 already
    # spells the derived form (`list(m)[: len(MAPPING_KEYS)]`).
    assert list(mm.keys())[: len(mapping.FIELD_ORDER)] == list(mapping.FIELD_ORDER)
    assert list(mm.keys())[-1] == "cct_uuid" and mm["cct_uuid"] == cid
    # second upsert: cct_uuid STABLE, F6 stickiness intact
    m2 = mapping.upsert(iso.cfg, name, cwd=iso.agent_root, uuid="", engine="")
    assert m2["cct_uuid"] == cid and m2["uuid"] == "E1" and m2["engine"] == "claude"


# ── IDV-02 dual-read: v2-only resolves; v2 wins over a drifted mirror ───────
def test_idv_02_dual_read_v2_first(iso):
    name = iso.name("v2only")
    rec = iso.write_id_record(name, engine_uuid="EE", mirror=False)
    # v2-only (no mirror at all): load + exists + all_names all see it
    assert mapping.load(iso.cfg, name)["uuid"] == "EE"
    assert mapping.load(iso.cfg, name)["cct_uuid"] == rec["cct_uuid"]
    assert mapping.exists(iso.cfg, name) and name in mapping.all_names(iso.cfg)
    # mixed + drifted: mirror disagrees -> v2 wins (D6.2)
    iso.write_mapping(name, uuid="STALE")
    assert mapping.load(iso.cfg, name)["uuid"] == "EE"


# ── IDV-03 legacy-only + Tracker-written shapes: byte-parity fallback ─────────
def test_idv_03_legacy_fallback_untouched(iso):
    name = iso.name("gladwrit")
    # Tracker launch_session shape: partial keys + unknown extras
    legacy = {"tmux_name": name, "cwd": iso.agent_root, "uuid": "G1", "tracker_extra": 7}
    os.makedirs(os.path.dirname(iso.mapping_path(name)), exist_ok=True)
    with open(iso.mapping_path(name), "w") as fh:
        json.dump(legacy, fh)
    m = mapping.load(iso.cfg, name)
    assert m == legacy  # byte-parity read: no synthesized keys, no pointer
    # first WRITE lazy-upgrades: record minted, riders preserved, mirror keeps shape
    out = mapping.set_fields(iso.cfg, name, fleet="f1")
    assert out["tracker_extra"] == 7 and out["fleet"] == "f1"
    recs = iso.find_id_record(name)
    assert len(recs) == 1 and recs[0]["engine_uuid"] == "G1" and recs[0]["tracker_extra"] == 7
    assert list(json.loads(_mirror_raw(iso, name)).keys())[-1] == "cct_uuid"


# ── IDV-04 kill-switch: legacy-only paths, ignores v2 state entirely ────────
def test_idv_04_kill_switch_off_is_legacy_only(iso):
    off = _cfg_off(iso)
    name = iso.name("offy")
    m = mapping.upsert(off, name, cwd=iso.agent_root, uuid="E4")
    assert "cct_uuid" not in m and iso.find_id_record(name) == []
    # a v2 record present on disk is INERT when off: mirror is the store
    v2name = iso.name("offv2")
    iso.write_id_record(v2name, engine_uuid="NEW", mirror=False)
    assert mapping.load(off, v2name) is None  # no mirror + off -> not found
    assert v2name not in mapping.all_names(off)
    iso.write_mapping(v2name, uuid="OLD")
    assert mapping.load(off, v2name)["uuid"] == "OLD"  # mirror wins when off
    # set_fields under off: no record, no pointer
    out = mapping.set_fields(off, v2name, fleet="f9")
    assert "cct_uuid" not in out and len(iso.find_id_record(v2name)) == 1  # only the seeded one


# ── IDV-05 duplicate-name crash state: newest renamed_at wins, det. ties ────
def test_idv_05_duplicate_names_newest_renamed_at_wins(iso):
    name = iso.name("dupe")
    iso.write_id_record(name, cct_uuid="00-loser", engine_uuid="A", renamed_at=5, mirror=False)
    iso.write_id_record(name, cct_uuid="11-winner", engine_uuid="B", renamed_at=9, mirror=False)
    assert mapping.load(iso.cfg, name)["uuid"] == "B"
    # tie on renamed_at -> started_at; tie on both -> lexically greatest cct_uuid
    t2 = iso.name("tie")
    iso.write_id_record(
        t2, cct_uuid="aa", engine_uuid="C", renamed_at=1, started_at=1, mirror=False
    )
    iso.write_id_record(
        t2, cct_uuid="zz", engine_uuid="D", renamed_at=1, started_at=1, mirror=False
    )
    assert mapping.load(iso.cfg, t2)["uuid"] == "D"
    # garbled timestamps never crash the winner rule
    g = iso.name("garble")
    iso.write_id_record(g, cct_uuid="g1", engine_uuid="E", renamed_at="x", mirror=False)
    iso.write_id_record(g, cct_uuid="g2", engine_uuid="F", renamed_at=2, mirror=False)
    assert mapping.load(iso.cfg, g)["uuid"] == "F"


# ── IDV-06 empty engine_uuid is FIRST-CLASS (codex/agy), not broken ─────────
def test_idv_06_empty_engine_uuid_first_class(iso):
    name = iso.name("codexish")
    m = mapping.upsert(iso.cfg, name, cwd=iso.agent_root, uuid="", engine="codex")
    assert m["uuid"] == "" and m["cct_uuid"]
    rec = iso.find_id_record(name)[0]
    assert rec["engine_uuid"] == "" and rec["cct_uuid"] == m["cct_uuid"]
    assert mapping.load(iso.cfg, name)["uuid"] == ""  # view preserves emptiness


# ── IDV-07 index is CACHE ONLY: poison/corrupt/stale never wins ─────────────
def test_idv_07_index_never_authoritative(iso):
    name = iso.name("idxed")
    mapping.upsert(iso.cfg, name, cwd=iso.agent_root, uuid="E7")
    idx_p = os.path.join(iso.ids_dir(), "names.idx.json")
    assert json.load(open(idx_p))[name]  # maintained on write
    # poisoned: points at a nonexistent record -> scan fallback still right
    with open(idx_p, "w") as fh:
        json.dump({name: "bogus"}, fh)
    assert mapping.load(iso.cfg, name)["uuid"] == "E7"
    # poisoned: points at a record whose name DIFFERS -> re-verified, falls through
    other = iso.name("other")
    orec = iso.write_id_record(other, engine_uuid="E8", mirror=False)
    with open(idx_p, "w") as fh:
        json.dump({name: orec["cct_uuid"]}, fh)
    assert mapping.load(iso.cfg, name)["uuid"] == "E7"
    # corrupt index file -> scan fallback; the next WRITE replaces it wholesale
    with open(idx_p, "w") as fh:
        fh.write("{nope")
    assert mapping.load(iso.cfg, name)["uuid"] == "E7"
    mapping.set_fields(iso.cfg, name, fleet="fx")
    assert json.load(open(idx_p))[name]  # write path healed the corrupt cache
    # deleted index -> scan fallback; a READ never recreates it (read-no-mutate)
    os.unlink(idx_p)
    assert mapping.load(iso.cfg, name)["uuid"] == "E7"
    assert not os.path.exists(idx_p)
    # scan tolerance: corrupt + non-dict + nameless record files are skipped
    with open(os.path.join(iso.ids_dir(), "junk.json"), "w") as fh:
        fh.write("{nope")
    with open(os.path.join(iso.ids_dir(), "list.json"), "w") as fh:
        json.dump([1], fh)
    with open(iso.id_path("noname"), "w") as fh:
        json.dump({"schema": 2, "cct_uuid": "noname", "name": ""}, fh)
    assert mapping.load(iso.cfg, name)["uuid"] == "E7"
    # rebuild_index restores it deterministically (junk + nameless excluded)
    idx = ids.rebuild_index(iso.cfg)
    assert idx[name] and json.load(open(idx_p)) == idx
    assert "noname" not in idx.values() and "" not in idx


# ── IDV-08 uuid_owner / SPN-15 guard fires across v2-only records ───────────
def test_idv_08_uuid_owner_over_v2(iso):
    name = iso.name("owner")
    iso.write_id_record(name, engine_uuid="SHARED", mirror=False)
    assert mapping.uuid_owner(iso.cfg, "SHARED") == name
    assert mapping.uuid_owner(iso.cfg, "SHARED", exclude=name) is None
    thief = iso.name("thief")
    with pytest.raises(CctError, match="already mapped"):
        mapping.upsert(iso.cfg, thief, cwd=iso.agent_root, uuid="SHARED")
    assert not mapping.exists(iso.cfg, thief)  # refused claim leaves nothing


# ── IDV-09 rename on the store layer: one-field write + mirror move ─────────
def test_idv_09_rename_mapping_v2_and_legacy(iso):
    # v2-backed rename: same cct_uuid, renamed_at stamped, mirror moved
    a, b = iso.name("ren-a"), iso.name("ren-b")
    m0 = mapping.upsert(iso.cfg, a, cwd=iso.agent_root, uuid="R1")
    t0 = int(time.time())
    mv = mapping.rename_mapping(iso.cfg, a, b)
    assert mv["tmux_name"] == b and mv["cct_uuid"] == m0["cct_uuid"]
    assert not os.path.exists(iso.mapping_path(a))
    assert json.loads(_mirror_raw(iso, b))["cct_uuid"] == m0["cct_uuid"]
    rec = iso.read_id_record(m0["cct_uuid"])
    assert rec["name"] == b and rec["renamed_at"] >= t0
    assert mapping.load(iso.cfg, a) is None
    # legacy-only rename: lazy-upgrades on this write (a write is a write)
    c, d = iso.name("ren-c"), iso.name("ren-d")
    iso.write_mapping(c, uuid="R2")
    mv2 = mapping.rename_mapping(iso.cfg, c, d)
    assert mv2["tmux_name"] == d and iso.find_id_record(d)[0]["engine_uuid"] == "R2"
    # v2-only rename: heals the missing mirror at the new name
    e, f = iso.name("ren-e"), iso.name("ren-f")
    iso.write_id_record(e, engine_uuid="R3", mirror=False)
    mv3 = mapping.rename_mapping(iso.cfg, e, f)
    assert mv3["uuid"] == "R3" and json.loads(_mirror_raw(iso, f))["uuid"] == "R3"
    # no mapping at all -> None (live-only rename is tmux-side)
    assert mapping.rename_mapping(iso.cfg, iso.name("ghost"), iso.name("ghost2")) is None
    # degenerate same-name call: pure no-op read-back (two flocks on one lock
    # file from one process would self-deadlock — the guard is load-bearing)
    same = mapping.rename_mapping(iso.cfg, b, b)
    assert same["tmux_name"] == b and os.path.exists(iso.mapping_path(b))
    # kill-switch: the legacy move still happens, now locked; no record touched
    off = _cfg_off(iso)
    g, h = iso.name("ren-g"), iso.name("ren-h")
    iso.write_mapping(g, uuid="R4")
    mv4 = mapping.rename_mapping(off, g, h)
    assert mv4["tmux_name"] == h and "cct_uuid" not in mv4
    assert iso.find_id_record(h) == [] and not os.path.exists(iso.mapping_path(g))


# ── IDV-10 forward-refuse: schema-3 record refuses operate, degrades listing ─
def test_idv_10_forward_refuse_newer_record(iso):
    name = iso.name("fromfuture")
    iso.write_id_record(name, schema=3, engine_uuid="FF", mirror=False)
    with pytest.raises(CctError, match="schema 3"):
        mapping.load(iso.cfg, name)
    err = io.StringIO()
    assert mapping.load_listing(iso.cfg, name, out=err) is None  # degrade, not crash
    assert "newer cct" in err.getvalue()
    assert mapping.exists(iso.cfg, name)  # present-but-newer still counts as taken


# ── IDV-11 migrate-ids: dry-run default, --apply, idempotent, additive ──────
def test_idv_11_migrate_ids_cli(iso):
    good = iso.name("mig-good")
    rot = iso.name("mig-rot")
    nouuid = iso.name("mig-codex")
    u, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(good, uuid=u)
    iso.write_mapping(rot, uuid="GONE-" + u)
    iso.write_mapping(nouuid, uuid="", engine="codex")
    with open(iso.mapping_path(iso.name("mig-corrupt")), "w") as fh:
        fh.write("{nope")
    with open(iso.mapping_path(iso.name("mig-future")), "w") as fh:
        json.dump({"tmux_name": iso.name("mig-future"), "schema": 9}, fh)
    # dry-run default: reports the plan, writes NOTHING
    r = iso.run("migrate-ids", check=0)
    assert "would create" in r.stdout and "dry-run" in r.stdout
    assert "derived" in r.stdout and "minted" in r.stdout and "broken" in r.stdout
    assert "unreadable/corrupt" in r.stdout and "newer than this cct" in r.stdout
    assert not os.path.isdir(iso.ids_dir())
    # --apply: derived id where engine uuid exists, minted where empty
    r = iso.run("migrate-ids", "--apply", check=0)
    assert "3 record(s) created" in r.stdout
    assert iso.read_id_record(u)["name"] == good  # derived == engine uuid
    assert not iso.read_id_record(u).get("broken")
    assert iso.find_id_record(rot)[0]["broken"] is True
    codex_rec = iso.find_id_record(nouuid)[0]
    assert codex_rec["broken"] is True and codex_rec["engine_uuid"] == ""
    assert json.load(open(iso.mapping_path(good)))["cct_uuid"] == u  # pointer added
    # legacy files all still present (additive-only)
    for nm in (good, rot, nouuid):
        assert os.path.exists(iso.mapping_path(nm))
    # idempotent: second apply is a no-op, ids tree byte-identical
    snap = {f: open(os.path.join(iso.ids_dir(), f), "rb").read() for f in os.listdir(iso.ids_dir())}
    r = iso.run("migrate-ids", "--apply", check=0)
    assert "0 record(s) created" in r.stdout and "3 already migrated" in r.stdout
    assert snap == {
        f: open(os.path.join(iso.ids_dir(), f), "rb").read() for f in os.listdir(iso.ids_dir())
    }
    # record deleted out-of-band, mirror pointer intact -> record recreated,
    # mirror NOT rewritten (pointer already correct)
    os.unlink(iso.id_path(u))
    before = open(iso.mapping_path(good), "rb").read()
    r = iso.run("migrate-ids", "--apply", check=0)
    assert "1 record(s) created" in r.stdout
    assert iso.read_id_record(u)["name"] == good
    assert open(iso.mapping_path(good), "rb").read() == before
    # usage + kill-switch refusals
    r = iso.run("migrate-ids", "--bogus")
    assert r.returncode != 0
    r = iso.run("migrate-ids", env={"CCT_IDV2": "off"})
    assert r.returncode != 0 and "kill-switch" in r.stderr


# ── IDV-12 resolution parity: dormant resume identical across store states ──
def test_idv_12_resume_parity_across_states(iso):
    # legacy-only dormant (pre-migration session must work forever, D6.4)
    n1 = iso.name("parity-legacy")
    u1, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(n1, uuid=u1)
    iso.run(n1, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(u1, resumed=True), desc="legacy resume")
    assert launch["sid"] == u1
    assert iso.launch_or_none(u1)["sid"] == u1  # resumed-agnostic read-back
    assert iso.launch_or_none(u1, resumed=False) is None  # mismatch filter filters
    # v2+mirror (post-migration shape) dormant resume
    n2 = iso.name("parity-v2")
    u2, _ = iso.seed_transcript(iso.agent_root)
    iso.write_id_record(n2, engine_uuid=u2)
    iso.run(n2, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(u2, resumed=True), desc="v2 resume")
    assert launch["sid"] == u2
    # drifted mirror: v2 record's engine_uuid is the one resumed (v2 wins)
    n3 = iso.name("parity-drift")
    u3, _ = iso.seed_transcript(iso.agent_root)
    u3stale, _ = iso.seed_transcript(iso.agent_root)
    iso.write_id_record(n3, engine_uuid=u3)
    iso.write_mapping(n3, uuid=u3stale)
    iso.run(n3, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(u3, resumed=True), desc="drift resume")
    assert launch["sid"] == u3


# ── IDV-14 store primitives: write_record guards + riders + index upkeep ────
def test_idv_14_store_primitives(iso):
    with pytest.raises(CctError, match="cct_uuid"):
        ids.write_record(iso.cfg, {"name": "x"})
    # load_record: missing -> None, corrupt -> None, present -> checked dict
    assert ids.load_record(iso.cfg, "nope") is None
    os.makedirs(iso.ids_dir(), exist_ok=True)
    with open(iso.id_path("bad"), "w") as fh:
        fh.write("{nope")
    assert ids.load_record(iso.cfg, "bad") is None
    os.unlink(iso.id_path("bad"))
    # set_fields on an unreadable mirror (torn, or valid JSON but no object) with no record:
    # refused, never replaced by a fresh identity
    for body in ("{nope", "[1]"):
        crpt = iso.name("crpt")
        with open(iso.mapping_path(crpt), "w") as fh:
            fh.write(body)
        with pytest.raises(CctError, match="cannot be read"):
            mapping.set_fields(iso.cfg, crpt, fleet="fz")
        assert open(iso.mapping_path(crpt)).read() == body
    # a NAMELESS record write skips index entry but still lands on disk
    ids.write_record(iso.cfg, {"cct_uuid": "anon"})
    assert ids.load_record(iso.cfg, "anon")["cct_uuid"] == "anon"
    idx = json.load(open(os.path.join(iso.ids_dir(), "names.idx.json")))
    assert "anon" not in idx.values()
    os.unlink(iso.id_path("anon"))
    # riders survive from_legacy -> write -> to_legacy round trip
    legacy = {"tmux_name": "n", "uuid": "E", "is_branch": True, "parent": "p", "weird": [1]}
    rec = ids.from_legacy("n", legacy, "CID")
    written = ids.write_record(iso.cfg, rec)
    assert written["is_branch"] is True and written["weird"] == [1]
    view = ids.to_legacy(written)
    assert view["uuid"] == "E" and view["is_branch"] is True and view["weird"] == [1]
    assert list(view.keys())[-1] == "cct_uuid" and view["cct_uuid"] == "CID"
    # rename in a record re-points the index and drops the stale name entry
    rec2 = dict(written)
    rec2["name"] = "n2"
    ids.write_record(iso.cfg, rec2)
    idx = json.load(open(os.path.join(iso.ids_dir(), "names.idx.json")))
    assert idx.get("n2") == "CID" and "n" not in idx
    os.unlink(iso.id_path("CID"))  # direct-write fixture cleanup (unprefixed name)


# ── IDV-15 branch riders: parent_cct_uuid additive + F6-preserved ───────────
def test_idv_15_branch_parent_cct_uuid_rider(iso):
    n1 = iso.name("bry")
    m1 = mapping.upsert(
        iso.cfg, n1, cwd=iso.agent_root, uuid="B1", is_branch=True, parent="p", topic="t"
    )
    assert "parent_cct_uuid" not in m1  # empty -> omitted (legacy shape untouched)
    # ruling 2026-07-27: the RECORD never carries the name-based parent field
    assert "parent" not in iso.find_id_record(n1)[0]
    # F6 re-upsert: unresolvable parent ('p' has no record) -> mirror keeps the
    # LAST-KNOWN display name (fallback), record stays name-free
    m1b = mapping.upsert(iso.cfg, n1, cwd=iso.agent_root, uuid="")
    assert m1b["is_branch"] is True and "parent_cct_uuid" not in m1b
    assert m1b["parent"] == "p"  # display continuity via the raw-mirror fallback
    n2 = iso.name("bry2")
    mapping.upsert(
        iso.cfg,
        n2,
        cwd=iso.agent_root,
        uuid="B2",
        is_branch=True,
        parent="p",
        topic="t",
        parent_cct_uuid="PC-1",
    )
    rec2 = iso.find_id_record(n2)[0]
    assert rec2["parent_cct_uuid"] == "PC-1" and "parent" not in rec2
    m2b = mapping.upsert(iso.cfg, n2, cwd=iso.agent_root, uuid="")  # F6 preserves the rider
    assert m2b["parent_cct_uuid"] == "PC-1" and m2b["is_branch"] is True


# ── IDV-16 parent link: identity by id, display by name (ruling 2026-07-27) ─
def test_idv_16_parent_link_identity_by_id_display_by_name(iso):
    parent = iso.name("plink-parent")
    pcid = mapping.upsert(iso.cfg, parent, cwd=iso.agent_root, uuid="P1")["cct_uuid"]
    bname = iso.name("plink-branch")
    bm = mapping.upsert(
        iso.cfg,
        bname,
        cwd=iso.agent_root,
        uuid="B1",
        is_branch=True,
        parent=parent,
        topic="t",
        parent_cct_uuid=pcid,
    )
    rec = iso.find_id_record(bname)[0]
    assert "parent" not in rec and rec["parent_cct_uuid"] == pcid  # id ONLY on the record
    assert bm["parent"] == parent  # mirror keeps the display name
    # parent renamed -> the branch VIEW shows the parent's CURRENT name (the
    # dangling-ref staleness class #50 deletes, demonstrated)
    newp = iso.name("plink-renamed")
    mapping.rename_mapping(iso.cfg, parent, newp)
    assert mapping.load(iso.cfg, bname)["parent"] == newp
    # ...and the branch's next write heals the MIRROR to the new name too
    mapping.set_fields(iso.cfg, bname, fleet="fl")
    with open(iso.mapping_path(bname)) as fh:
        assert json.load(fh)["parent"] == newp
    # parent record DELETED out-of-band -> render degrades (view may omit the
    # display name; the next WRITE restores it from the mirror's last-known)
    os.unlink(iso.id_path(pcid))
    assert mapping.load(iso.cfg, bname).get("parent", "") in ("", newp)  # never crash
    assert mapping.set_fields(iso.cfg, bname, fleet="f3")["parent"] == newp  # fallback
    # legacy branch mapping (name link only) ENRICHES to id on first write
    p2 = iso.name("plink-p2")
    p2cid = mapping.upsert(iso.cfg, p2, cwd=iso.agent_root, uuid="P2")["cct_uuid"]
    oldb = iso.name("plink-oldbranch")
    with open(iso.mapping_path(oldb), "w") as fh:
        json.dump(
            {
                "tmux_name": oldb,
                "cwd": iso.agent_root,
                "uuid": "OB",
                "is_branch": True,
                "parent": p2,
                "topic": "z",
            },
            fh,
        )
    out = mapping.set_fields(iso.cfg, oldb, fleet="f2")
    orec = iso.find_id_record(oldb)[0]
    assert orec["parent_cct_uuid"] == p2cid and "parent" not in orec
    assert out["parent"] == p2  # display intact through the upgrade


# ── IDV-17 parent-link edge arcs: pointerless hydrate + newer-schema parent ─
def test_idv_17_parent_link_edge_arcs(iso):
    # hydrate on a dict WITHOUT the cct_uuid pointer (defensive: nothing to
    # keep last) still derives the display name
    parent = iso.name("edge-parent")
    pcid = mapping.upsert(iso.cfg, parent, cwd=iso.agent_root, uuid="EP")["cct_uuid"]
    view = mapping._hydrate_parent(iso.cfg, {"is_branch": True, "parent_cct_uuid": pcid})
    assert view["parent"] == parent and "cct_uuid" not in view
    # enrichment meets a NEWER-SCHEMA parent record: degrade (no id captured),
    # the branch's own write still succeeds — never refuse a cosmetic lookup
    fut = iso.name("edge-future")
    iso.write_id_record(fut, schema=9, mirror=False)
    oldb = iso.name("edge-oldbranch")
    with open(iso.mapping_path(oldb), "w") as fh:
        json.dump({"tmux_name": oldb, "cwd": iso.agent_root, "is_branch": True, "parent": fut}, fh)
    out = mapping.set_fields(iso.cfg, oldb, fleet="fe")
    assert out["fleet"] == "fe" and out["parent"] == fut
    assert "parent_cct_uuid" not in iso.find_id_record(oldb)[0]
