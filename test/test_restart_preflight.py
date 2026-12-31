"""RPF: preflight preserves a live host; monitor and draft share the same input sensor."""

from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeWorld, wait_for
from test_cur import load
from test_relocate import layout, session

from cct import drafts, engines, ids, lifecycle, mapping, mcp, monitor
from cct import relocate as R
from cct.errors import CctError


@pytest.mark.parametrize("verb", ["restart", "_relaunch", "switch"])
@pytest.mark.parametrize("fault", ["gone", "engine", "uuid"])
def test_rpf_01_refused_launch_leaves_real_live_host_and_mapping_untouched(iso, verb, fault):
    name = iso.name("keep-live")
    cwd = Path(iso.agent_root, "work")
    cwd.mkdir()
    iso.run(name, "--detach", "--no-pty", "--cwd", str(cwd), check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler finished")
    uuid = iso.read_mapping(name)["uuid"]
    pid = iso.dummy_launch(uuid)["pid"]
    if fault == "gone":
        cwd.rename(cwd.with_name("moved"))
    elif fault == "engine":
        mapping.set_fields(iso.cfg, name, engine="unresolvable-engine")
    else:
        mapping.set_fields(iso.cfg, name, uuid="")
    before = iso.read_mapping(name)
    canonical = Path(ids.record_path(iso.cfg, before["cct_uuid"])).read_bytes()
    listing = Path(iso.mapping_path(name)).read_bytes()
    internal = ["--cct-dir", iso.cct_dir] if verb == "_relaunch" else []
    result = iso.run(verb, *internal, name, *(["a"] if verb == "switch" else []))
    assert result.returncode == (3 if fault == "uuid" else 1)
    assert "Traceback" not in result.stderr
    if fault == "gone":
        assert str(cwd) in result.stderr
        assert "cct relocate <old> <new>" in result.stderr
        assert "--cwd <dir>" in result.stderr
    elif fault == "engine":
        assert "unknown engine 'unresolvable-engine'" in result.stderr
    else:
        assert "no recorded uuid" in result.stderr
    assert name in iso.live_sessions()
    assert iso.dummy_launch(uuid)["pid"] == pid
    assert Path(iso.mapping_path(name)).read_bytes() == listing
    assert Path(ids.record_path(iso.cfg, before["cct_uuid"])).read_bytes() == canonical


@pytest.mark.parametrize("verb", ["restart", "relaunch", "switch"])
def test_rpf_02_locked_root_refuses_before_any_host_action(iso, monkeypatch, verb):
    name = iso.name("locked")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111")
    before = Path(iso.mapping_path(name)).read_bytes()
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(world.tmux, "has_session", lambda n: True, raising=False)
    monkeypatch.setattr(lifecycle, "_is_locked_root", lambda *a: True)
    access = lifecycle.os.access
    monkeypatch.setattr(
        lifecycle.os, "access", lambda p, mode: False if p == iso.agent_root else access(p, mode)
    )
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *a, **k: pytest.fail("must not kill"))
    monkeypatch.setattr(
        world.tmux, "respawn_pane", lambda *a, **kw: pytest.fail("must not respawn"), raising=False
    )
    monkeypatch.setattr(
        lifecycle, "_spawn_detached_relauncher", lambda *a, **kw: pytest.fail("must not delegate")
    )
    with pytest.raises(CctError, match=f"cct repoint {name} <dir> --apply") as e:
        getattr(lifecycle, verb)(iso.cfg, world, name, *(["a"] if verb == "switch" else []))
    assert "write-locked" in str(e.value) and iso.agent_root in str(e.value)
    assert world.has_live(name) and Path(iso.mapping_path(name)).read_bytes() == before


@pytest.mark.parametrize("fault", ["effort", "mcp"])
def test_rpf_03_every_shared_writer_preflights_before_the_first_kill(iso, monkeypatch, fault):
    old, new = layout(iso)
    first, _, jf = session(iso, old, "a")
    # Both pass relocate's precise-id gate, but the second cannot construct resume argv.
    fields = {"effort": "high"} if fault == "effort" else {"engine": "codex", "mcp": True}
    second, _, sj = session(iso, old, "b", **fields)
    # every id-precise engine takes --mcp now; stand in one that cannot
    codex = replace(engines.ENGINES["codex"], supports_mcp_overrides=False)
    monkeypatch.setitem(engines.ENGINES, "codex", codex)
    # without a current codex binary, --mcp is dropped with a warning before the refusal is reached
    monkeypatch.setattr(mcp, "_codex_takes_overrides", lambda *a: True)
    world = FakeWorld(iso.cfg, live=[first, second])
    before = {n: Path(iso.mapping_path(n)).read_bytes() for n in (first, second)}
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(R, "_kill_and_wait", lambda *a: pytest.fail("must not kill any member"))
    with pytest.raises(CctError, match=r"--effort|--mcp"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert jf.exists() and sj.exists() and world.live == {first, second}
    assert all(Path(iso.mapping_path(n)).read_bytes() == before[n] for n in before)
    assert not Path(iso.cct_dir, "relocate.jsonl").exists()


@pytest.mark.parametrize("key", ["suggestion", "realdraft", "empty"])
def test_rpf_04_real_captured_panes_agree_for_draft_monitor_and_conversion(iso, monkeypatch, key):
    # Existing capture fixture includes its real host/time/cursor provenance. No synthetic hint
    # wording or dim-only heuristic: the same real draft is the negative control.
    esc, plain, cursor = load(key)
    name = iso.name("captured")
    iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111")
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(world.tmux, "has_session", lambda n: True, raising=False)
    monkeypatch.setattr(world.tmux, "has_human_client", lambda n: False, raising=False)
    monkeypatch.setattr(world.tmux, "pane_dead", lambda n: False, raising=False)
    monkeypatch.setattr(world.tmux, "capture_pane", lambda n, **kw: plain, raising=False)
    monkeypatch.setattr(world.tmux, "capture_pane_esc", lambda n: esc, raising=False)
    monkeypatch.setattr(world.tmux, "cursor", lambda n: cursor, raising=False)
    state, _ = drafts.classify(world, name, "claude")
    classified = monitor.classify(iso.cfg, world, name)
    if key == "empty":
        # The real empty capture is still mid-turn: the busy marker must keep precedence.
        assert state == drafts.EMPTY and classified == "cooking"
        with pytest.raises(CctError, match="cooking"):
            lifecycle._refuse_unready_conversion(iso.cfg, world, name, True)
    elif key == "realdraft":
        assert state == drafts.REMNANT and classified == "input_busy"
        with pytest.raises(CctError, match="input_busy"):
            lifecycle._refuse_unready_conversion(iso.cfg, world, name, True)
    else:
        assert state == drafts.EMPTY and classified in ("idle", "idle_bg")
        lifecycle._refuse_unready_conversion(iso.cfg, world, name, True)
    # Without an escape capture, suggestion text is conservatively protected; a cursor at
    # home alone cannot distinguish it from a real draft whose cursor was moved left.
    monkeypatch.setattr(world.tmux, "capture_pane_esc", lambda n: "", raising=False)
    if key == "suggestion":
        assert drafts.classify(world, name, "claude")[0] == drafts.UNDECIDABLE
        assert monitor.classify(iso.cfg, world, name) == "input_busy"


def test_rpf_05_refused_legacy_switch_does_not_allocate_a_supervisor_identity(iso, monkeypatch):
    cfg = replace(iso.cfg, pty_default=True)
    name = iso.name("legacy-switch")
    iso.write_mapping(
        name, uuid="11111111-1111-4111-8111-111111111111", cwd=str(Path(iso.agent_root, "gone"))
    )
    world = FakeWorld(cfg, live=[name])
    assert "cct_uuid" not in world.mapping(name)
    root = Path(cfg.map_dir)
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*.json")}
    monkeypatch.setattr(world.tmux, "has_session", lambda n: True, raising=False)
    with pytest.raises(CctError, match=r"recorded cwd.*is gone"):
        lifecycle.switch(cfg, world, name, "a")
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*.json")} == before
    assert world.has_live(name)
