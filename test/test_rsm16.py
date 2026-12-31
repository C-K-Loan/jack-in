"""RSM-16 — registry session_id drift: MAPPING is authoritative, registry
self-heals, a registry-only uuid is NEVER auto-resumed (TEST_SPEC §3)."""

import os

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix, fleet=None):
    name = iso.name(suffix)
    if fleet:
        iso.repo("flt")
    args = [name, "--detach", "--new"] + (["--fleet", fleet] if fleet else [])
    iso.run(*args, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def test_rsm16_registry_heals_from_mapping_on_register(iso):
    from cct import registry

    name = spawn(iso, "flt-dev", fleet=iso.name("flt"))
    true_uuid = iso.read_mapping(name)["uuid"]
    # corrupt the registry: session_id points at a PHANTOM uuid (crash artifact)
    phantom = "deadbeef-0000-4000-8000-000000000000"
    registry.upsert(iso.cfg, iso.name("flt"), name, fleet=iso.name("flt"), session_id=phantom)
    d = registry.load(iso.cfg, iso.name("flt"))
    assert phantom in d["agents"]
    # a register reconcile heals it to the mapping uuid, re-keyed
    iso.run_in(
        name, "register", "w", "--project", iso.name("flt"), "--fleet", iso.name("flt"), check=0
    )
    d2 = registry.load(iso.cfg, iso.name("flt"))
    entry = next(v for v in d2["agents"].values() if v["name"] == name)
    assert entry["session_id"] == true_uuid  # mapping won
    assert phantom not in d2["agents"]  # phantom key gone


def test_rsm16_restore_uses_mapping_not_registry_phantom(iso):
    from cct import registry

    name = spawn(iso, "flt-dev", fleet=iso.name("flt"))
    true_uuid = iso.read_mapping(name)["uuid"]
    phantom = "deadbeef-1111-4111-8111-111111111111"
    registry.upsert(iso.cfg, iso.name("flt"), name, fleet=iso.name("flt"), session_id=phantom)
    iso.tmux("kill-session", "-t", "=" + name)
    iso.run("restore", iso.name("flt"), check=0)
    # resumed the MAPPING uuid, never the registry phantom
    launch = wait_for(lambda: iso.launch_or_none(true_uuid, resumed=True), desc="resume true uuid")
    assert launch["sid"] == true_uuid
    # phantom was never launched
    assert not os.path.isfile(os.path.join(iso.dummy_state, f"launch-{phantom}.json"))
    # and the registry self-healed during restore
    d = registry.load(iso.cfg, iso.name("flt"))
    entry = next(v for v in d["agents"].values() if v["name"] == name)
    assert entry["session_id"] == true_uuid


def test_rsm16_registry_only_uuid_never_auto_resumed(iso):
    # a registry entry whose uuid has NO mapping must never be auto-resumed by
    # restore (adopt is the recovery path).
    from cct import registry

    iso.repo("flt")
    orphan_uuid = "abcdef00-2222-4222-8222-222222222222"
    registry.upsert(
        iso.cfg, iso.name("flt"), iso.name("ghost"), fleet=iso.name("flt"), session_id=orphan_uuid
    )
    # no mapping file for 'ghost'
    assert not os.path.isfile(iso.mapping_path(iso.name("ghost")))
    r = iso.run("restore", iso.name("flt"))
    # restore only touches MAPPED members; the registry-only ghost is ignored
    assert not os.path.isfile(os.path.join(iso.dummy_state, f"launch-{orphan_uuid}.json"))
    assert iso.name("ghost") not in iso.live_sessions()


def test_rsm16_cov_spawn_no_fleet(iso):
    # spawn() with no fleet skips the iso.repo() setup (14->16).
    name = spawn(iso, "solo")
    assert name == iso.name("solo")
