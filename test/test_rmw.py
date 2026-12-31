"""RMW section — every read-modify-write holds the lock its writer holds (review B13, #21).

`cct tag` read the tag list, edited a copy and wrote it back outside any lock; the rename
helpers rewrote repo registries without `locked(reg)` while `registry.upsert` locks; the
rename target was checked before the lock and never again; the relay-rate marker and the yolo
state were plain writes. Each is pinned the same way: the test HOLDS the lock and proves the
writer WAITS (an absence wait, bounded), then releases and proves the write landed.
"""

import io
import os
import threading
import time

import pytest

from cct import mapping as mapping_mod
from cct import registry, rename, tags
from cct.errors import CctError
from cct.jsonio import locked
from cct.resolve import World

HOLD = 1.0  # an ABSENCE wait: "the writer has NOT written while the lock is held"


def _blocked_until_released(lock_path, action, *, result_check):
    """Run `action` in a thread while `lock_path` is held; it must not finish under the
    lock and must finish (and pass `result_check`) once released."""
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex, locked(lock_path):
        fut = ex.submit(action)
        time.sleep(HOLD)
        assert not fut.done(), "the writer did not wait for the lock"
    result_check(fut.result(timeout=20))  # a raise inside `action` surfaces here, as itself


# ── RMW-01 cct tag merges under the mapping lock ───────────────────────────
def test_rmw_01_tag_ops_apply_to_the_record_as_it_is_under_the_lock(iso):
    name = iso.name("tagged")
    iso.write_mapping(name, uuid="u1", tags=["keep"])
    mf = mapping_mod.path(iso.cfg, name)
    _blocked_until_released(
        mf,
        lambda: tags.tag(iso.cfg, World(iso.cfg), name, ["+a"], out=io.StringIO()),
        result_check=lambda rc: rc == 0,
    )
    assert iso.read_mapping(name)["tags"] == ["keep", "a"]
    # concurrent +b / -keep from two threads: both land, nothing is lost
    ts = [
        threading.Thread(
            target=tags.tag,
            args=(iso.cfg, World(iso.cfg), name, [op]),
            kwargs={"out": io.StringIO()},
        )
        for op in ("+b", "-keep")
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert iso.read_mapping(name)["tags"] == ["a", "b"]
    # a bad op refuses BEFORE the lock and changes nothing; the notes still print
    with pytest.raises(CctError, match="must be \\+tag or -tag"):
        tags.tag(iso.cfg, World(iso.cfg), name, ["+c", "nope"], out=io.StringIO())
    assert iso.read_mapping(name)["tags"] == ["a", "b"]


# ── RMW-02 the rename helpers hold the registry lock upsert holds ──────────
def test_rmw_02_registry_rewrites_wait_for_the_registry_lock(iso):
    repo = iso.repo("rmw")
    old, new = iso.name("before"), iso.name("after")
    registry.upsert(iso.cfg, repo, old, session_id="s1", fleet="fleet-a")
    reg = registry.path(iso.cfg, repo)
    _blocked_until_released(
        reg, lambda: rename._sync_registries(iso.cfg, old, new), result_check=lambda r: r is None
    )
    d = registry.load(iso.cfg, repo)
    assert {e["name"] for e in d["agents"].values()} == {new}
    _blocked_until_released(
        reg,
        lambda: rename._retag_fleet(iso.cfg, "fleet-a", "fleet-b"),
        result_check=lambda r: r is None,
    )
    assert {e["fleet"] for e in registry.load(iso.cfg, repo)["agents"].values()} == {"fleet-b"}
    # a repo dir with no registry file is skipped without creating one (the lock would)
    os.makedirs(os.path.join(iso.agent_root, "empty-repo"), exist_ok=True)
    rename._sync_registries(iso.cfg, old, new)
    assert not os.path.exists(registry.path(iso.cfg, "empty-repo"))


# ── RMW-03 the rename target is re-checked under the lock ──────────────────
def test_rmw_03_a_target_that_appears_after_the_precheck_is_refused_not_clobbered(iso, monkeypatch):
    old, new = iso.name("mover"), iso.name("taken")
    iso.write_mapping(old, uuid="u-old")
    # the pre-check passes (as it would have a moment earlier) ...
    monkeypatch.setattr(mapping_mod, "exists", lambda cfg, n: n != new)
    # ... but by the time the lock is taken, `new` is a real mapping (a spawn won the race)
    iso.write_mapping(new, uuid="u-taken")
    with pytest.raises(CctError, match="appeared while renaming"):
        rename.rename_session(iso.cfg, World(iso.cfg), old, new, send_tui=False)
    assert iso.read_mapping(new)["uuid"] == "u-taken"  # never clobbered
    assert iso.read_mapping(old)["uuid"] == "u-old"  # and the source is untouched


# ── RMW-04 the yolo state (the relay-rate marker went with the relay, #61) ────
def test_rmw_04_yolo_is_written_atomically(iso, human_caller):
    # yolo: written beside and replaced, so a reader never sees the truncated file
    from cct import cli, lifecycle

    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    p = lifecycle.yolo_state_path(iso.cfg)
    assert open(p).read() == "forever\n"
    assert [f for f in os.listdir(os.path.dirname(p)) if f.startswith("yolo.")] == []  # no tmp
    assert lifecycle.yolo_forever(iso.cfg)
