"""RELOC: only sandboxed mappings, projects trees and isolated tmux dummy sessions."""

import dataclasses
import io
import json
import os
import time
from pathlib import Path

import pytest
from conftest import FakeWorld, wait_for

from cct import engines, ids, lifecycle, mapping, ptyholder
from cct import relocate as R
from cct.errors import CctError
from cct.resolve import World
from cct.transcripts import encode


def layout(iso, old_name="old"):
    old = str(Path(iso.agent_root) / old_name)
    new = str(Path(iso.agent_root) / "org" / "moved")
    Path(new).mkdir(parents=True)
    return old, new


def session(iso, old, suffix="one", **fields):
    name = iso.name(suffix)
    uuid, jf = iso.seed_transcript(old)
    os.utime(jf, (0, 0))  # Historical dormant conversations, outside the writer quiet window.
    iso.write_mapping(name, cwd=old, uuid=uuid, **fields)
    return name, uuid, Path(jf)


def journal(iso):
    return [
        json.loads(row) for row in (Path(iso.cct_dir) / "relocate.jsonl").read_text().splitlines()
    ]


def snapshot(iso):
    return {
        str(p): (p.stat().st_mtime_ns, p.read_bytes())
        for root in (iso.cct_dir, iso.projects_dir)
        for p in Path(root).rglob("*")
        if p.is_file()
    }


def test_reloc_01_exact_prefix_near_miss_dual_store_and_idempotency(iso):
    old, new = layout(iso, "cct-clean")
    exact, uid, jf = session(iso, old, "exact", fleet="kept", tags=["important"])
    child, _, cj = session(iso, old + "/sub", "child")
    Path(new, "sub").mkdir()
    near, _, nj = session(iso, old + "-usagemeter", "near")
    world = FakeWorld(iso.cfg)
    assert R.relocate(iso.cfg, world, old + "/", new + "/") == 0
    assert not jf.parent.exists() and not cj.parent.exists()
    target = Path(iso.projects_dir, encode(new), uid + ".jsonl")
    assert target.read_bytes().startswith(b'{"type": "session-start"')
    for name, cwd in ((exact, new), (child, new + "/sub")):
        assert mapping.load(iso.cfg, name)["cwd"] == cwd
        assert iso.read_mapping(name)["cwd"] == cwd
        assert ids.find_by_name(iso.cfg, name)["cwd"] == cwd
    assert mapping.load(iso.cfg, exact)["fleet"] == "kept"
    assert mapping.load(iso.cfg, exact)["tags"] == ["important"]
    assert mapping.load(iso.cfg, exact)["uuid"] == uid
    assert nj.exists() and mapping.load(iso.cfg, near)["cwd"] == old + "-usagemeter"
    before = snapshot(iso)
    out = io.StringIO()
    assert R.relocate(iso.cfg, world, old, new, out=out) == 0
    assert "no-op" in out.getvalue() and snapshot(iso) == before
    assert [row["action"] for row in journal(iso)] == [
        "rename-dir",
        "mapping",
        "rename-dir",
        "mapping",
    ]


def test_reloc_02_merge_keeps_bytes_and_deduplicates_identical_files(iso):
    old, new = layout(iso)
    name, uid, jf = session(iso, old)
    dst = Path(iso.projects_dir, encode(new))
    dst.mkdir()
    (dst / jf.name).write_bytes(jf.read_bytes())
    (dst / "other.jsonl").write_bytes(b"keep me")
    (jf.parent / uid / "subagents").mkdir(parents=True)
    (jf.parent / uid / "subagents" / "agent.jsonl").write_bytes(b"child")
    (jf.parent / "empty").mkdir()
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
    assert not jf.parent.exists()
    assert (dst / uid / "subagents" / "agent.jsonl").read_bytes() == b"child"
    assert (dst / "empty").is_dir()
    assert (dst / "other.jsonl").read_bytes() == b"keep me"
    assert (dst / jf.name).read_bytes().startswith(b'{"type"')
    assert iso.read_mapping(name)["cwd"] == new
    actions = [row["action"] for row in journal(iso)]
    assert {"mkdir", "deduplicate", "move-file", "remove-empty-dir"} <= set(actions)


@pytest.mark.parametrize(
    "collision", ["different", "file-dir", "dir-file", "source-link", "target-link"]
)
def test_reloc_03_collision_preflight_changes_nothing(iso, collision):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    dst = Path(iso.projects_dir, encode(new))
    dst.mkdir()
    if collision == "different":
        (dst / jf.name).write_bytes(b"different bytes")
    elif collision == "file-dir":
        (dst / jf.name).mkdir()
    elif collision == "dir-file":
        (jf.parent / "nested").mkdir()
        (dst / "nested").write_text("file")
    elif collision == "source-link":
        (jf.parent / "link").symlink_to(jf)
    else:
        (dst / jf.name).symlink_to(jf)
    before = snapshot(iso)
    with pytest.raises(CctError, match=r"collision|symlink"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert snapshot(iso) == before
    assert iso.read_mapping(name)["cwd"] == old and jf.exists()


def test_reloc_04_lossy_encoding_alias_refused(iso):
    old, new = layout(iso, "project_one")
    name, _, jf = session(iso, old)
    alias, _, aj = session(iso, old.replace("project_one", "project.one"), "alias")
    with pytest.raises(CctError, match="ambiguous encoded cwd"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert jf.exists() and aj.exists()
    assert iso.read_mapping(name)["cwd"] == old
    assert iso.read_mapping(alias)["cwd"].endswith("project.one")


def test_reloc_05_live_shared_directory_skipped_while_dormant_child_moves(iso):
    old, new = layout(iso)
    live, _, jf = session(iso, old, "live")
    shared, _, sj = session(iso, old, "shared")
    child, _, cj = session(iso, old + "/sub", "child")
    Path(new, "sub").mkdir()
    out = io.StringIO()
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg, live=[live]), old, new, out=out) == 0
    assert jf.exists() and sj.exists() and not cj.exists()
    assert iso.read_mapping(live)["cwd"] == old
    assert iso.read_mapping(shared)["cwd"] == old
    assert iso.read_mapping(child)["cwd"] == new + "/sub"
    assert f"LIVE {live}: skipped" in out.getvalue()
    assert f"SKIP mapping {shared}" in out.getvalue()
    assert "skip-live" in [row["action"] for row in journal(iso)]


@pytest.mark.parametrize("restart", [False, True])
def test_reloc_06_dry_run_prints_full_plan_and_writes_nothing(iso, restart):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    child, _, _ = session(iso, old + "/sub", "child")
    Path(new, "sub").mkdir()
    before = snapshot(iso)
    out = io.StringIO()
    assert (
        R.relocate(
            iso.cfg,
            FakeWorld(iso.cfg, live=[name]),
            old,
            new,
            dry_run=True,
            restart_live=restart,
            out=out,
        )
        == 0
    )
    assert snapshot(iso) == before and jf.exists()
    assert not (Path(iso.cct_dir) / "relocate.lock").exists()
    assert not (Path(iso.cct_dir) / "relocate.jsonl").exists()
    for text in (name, child, str(jf.parent), encode(new), "LIVE", "dry-run"):
        assert text in out.getvalue()


@pytest.mark.parametrize("old_kind", ["directory", "file", "symlink", "dangling"])
def test_reloc_07_path_preconditions_and_old_symlink(iso, old_kind):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    if old_kind == "directory":
        Path(old).mkdir()
    elif old_kind == "file":
        Path(old).touch()
    else:
        Path(old).symlink_to(new if old_kind == "symlink" else new + "-missing")
    if old_kind in ("file", "directory"):
        with pytest.raises(CctError, match="nothing was moved") as e:
            R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
        assert e.value.exit_code == 1 and jf.exists()
        assert iso.read_mapping(name)["cwd"] == old
    else:
        assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
        assert Path(old).is_symlink() and iso.read_mapping(name)["cwd"] == new


def test_reloc_08_restart_attached_refuses_before_mutations(iso, monkeypatch):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(world.tmux, "is_attached", lambda n: True)
    before = snapshot(iso)
    with pytest.raises(CctError, match="attached tmux client"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert snapshot(iso) == before and jf.exists()


@pytest.mark.parametrize("why", ["no-uuid", "no-resume", "self", "kill-timeout"])
def test_reloc_09_unsafe_restart_refuses_without_moving(iso, monkeypatch, why):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    if why == "no-uuid":
        mapping.set_fields(iso.cfg, name, uuid="")
        # No transcript directory can be selected by an empty uuid. Isolate the LIVE guard.
        jf.unlink()
        jf.parent.rmdir()
    if why == "no-resume":
        mapping.set_fields(iso.cfg, name, engine="opencode")
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: name if why == "self" else "")
    monkeypatch.setattr(R, "_kill_and_wait", lambda *a: False)
    with pytest.raises(CctError, match=r"safely|THIS session|live writer"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert iso.read_mapping(name)["cwd"] == old
    if why != "no-uuid":
        assert jf.exists()


def test_reloc_10_restart_stops_every_shared_writer_then_moves_and_verifies(iso, monkeypatch):
    old, new = layout(iso)
    first, uid, jf = session(iso, old, "a")
    second, _, sj = session(iso, old, "b")
    world = FakeWorld(iso.cfg, live=[first, second])
    events = []

    def kill(w, name):
        assert jf.exists() and sj.exists()
        events.append(("kill", name))
        w.live.remove(name)
        return True

    def create(cfg, w, res, sa):
        assert not jf.exists() and not sj.exists()
        assert iso.read_mapping(res.name)["cwd"] == new
        assert res.cwd == new and sa.detach
        assert res.uuid == iso.read_mapping(res.name)["uuid"]
        events.append(("resume", res.name))
        w.live.add(res.name)

    monkeypatch.setattr(R, "_kill_and_wait", kill)
    monkeypatch.setattr(lifecycle, "prepare_session", lambda *a: lambda: create(*a))
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(
        world.tmux,
        "capture_pane",
        lambda n: engines.get(iso.cfg, "claude").ready_marker,
        raising=False,
    )
    out = io.StringIO()
    assert R.relocate(iso.cfg, world, old, new, restart_live=True, out=out) == 0
    assert events == [("kill", first), ("kill", second), ("resume", first), ("resume", second)]
    assert f"verified {first}" in out.getvalue() and f"verified {second}" in out.getvalue()
    assert mapping.load(iso.cfg, first)["uuid"] == uid
    assert [row["action"] for row in journal(iso)].count("verified") == 2


@pytest.mark.parametrize("mode", ["dead", "timeout", "eventually-ready"])
def test_reloc_11_verification_observes_pane_and_refuses_failure(iso, monkeypatch, mode):
    name = iso.name("verify")
    world = FakeWorld(iso.cfg, live=[] if mode == "dead" else [name])
    cfg = dataclasses.replace(iso.cfg, ready_timeout=0 if mode == "timeout" else 10)
    panes = iter(["loading", engines.get(cfg, "claude").ready_marker])
    monkeypatch.setattr(world.tmux, "capture_pane", lambda n: next(panes), raising=False)
    monkeypatch.setattr(R.time, "sleep", lambda n: None)
    if mode == "eventually-ready":
        R._verify(cfg, world, name, {})
    else:
        with pytest.raises(CctError, match="did not return ready"):
            R._verify(cfg, world, name, {})


@pytest.mark.parametrize("change", ["cwd", "live"])
def test_reloc_12_plan_rechecks_state_before_killing(iso, change):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    world = FakeWorld(iso.cfg)
    group = R._groups(iso.cfg, world, old, new)[0]
    if change == "cwd":
        mapping.set_fields(iso.cfg, name, cwd=new)
    else:
        world.live.add(name)
    with pytest.raises(CctError, match="changed since planning"):
        R._apply(iso.cfg, world, group, io.StringIO())
    assert jf.exists()


def test_reloc_13_uuid_proof_missing_target_and_new_root_errors(iso):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    mapping.set_fields(iso.cfg, name, uuid="unrelated")
    with pytest.raises(CctError, match="no mapped uuid"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert jf.exists()
    with pytest.raises(CctError, match="new directory does not exist"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new + "-absent")
    mapping.set_fields(iso.cfg, name, cwd=old + "/missing-child")
    with pytest.raises(CctError, match="relocated cwd does not exist"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)


def test_reloc_14_no_transcript_non_claude_same_encoding_and_account_roots(iso):
    old, new = layout(iso)
    name = iso.name("codex")
    iso.write_mapping(name, cwd=old, uuid="codex-id", engine="codex")
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
    assert iso.read_mapping(name)["cwd"] == new
    old2 = str(Path(iso.agent_root) / "old_two")
    new2 = old2.replace("old_two", "old.two")
    Path(new2).mkdir()
    same, _, jf = session(iso, old2, "same-encoding")
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old2, new2) == 0
    assert jf.exists() and iso.read_mapping(same)["cwd"] == new2
    old3 = str(Path(iso.agent_root) / "third")
    account, _, aj = session(iso, old3, "account", account="b")
    root = Path(iso.claude_dir + "-b", "projects")
    root.mkdir(parents=True)
    aj.parent.rename(root / aj.parent.name)
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old3, new) == 0
    assert (root / encode(new) / aj.name).exists()
    assert iso.read_mapping(account)["cwd"] == new


def test_reloc_15_retry_after_directory_moved_before_mapping_write(iso):
    old, new = layout(iso)
    name, uid, jf = session(iso, old)
    jf.parent.rename(Path(iso.projects_dir, encode(new)))
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
    assert iso.read_mapping(name)["cwd"] == new
    assert Path(iso.projects_dir, encode(new), uid + ".jsonl").exists()


@pytest.mark.parametrize("args", [[], ["a"], ["a", "b", "c"], ["a", "b", "--typo"]])
def test_reloc_16_cli_usage_refused(iso, args):
    r = iso.run("relocate", *args, check=1)
    assert "usage: cct relocate" in r.stderr


@pytest.mark.integration
def test_reloc_17_cli_restarts_real_dummy_same_uuid_in_new_cwd(iso):
    old, new = layout(iso)
    Path(old).mkdir()
    Path(new).rmdir()
    name = iso.name("live-relocate")
    iso.run(name, "--new", "--cwd", old, "--detach", check=0)
    iso.wait_ready(name)
    uid = iso.read_mapping(name)["uuid"]
    jf = Path(iso.projects_dir, encode(old), uid + ".jsonl")
    before = jf.read_bytes()
    Path(old).rename(new)
    r = iso.run("relocate", old, new, "--restart-live", check=0)
    assert f"verified {name}" in r.stdout
    launch = wait_for(lambda: iso.dummy_launch(uid), desc="relocated dummy launch")
    assert launch["resumed"] and launch["cwd"] == new
    assert iso.read_mapping(name)["uuid"] == uid
    assert iso.read_mapping(name)["cwd"] == new
    target = Path(iso.projects_dir, encode(new), uid + ".jsonl")
    assert target.read_bytes().startswith(before)
    assert not jf.parent.exists()
    assert World(iso.cfg).has_live(name)


def test_reloc_20_verification_failure_is_reported_and_never_journaled_as_verified(
    iso, monkeypatch
):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(R, "_kill_and_wait", lambda *a: True)
    monkeypatch.setattr(lifecycle, "prepare_session", lambda *a: lambda: None)
    monkeypatch.setattr(world.tmux, "capture_pane", lambda n: "never ready", raising=False)
    cfg = dataclasses.replace(iso.cfg, ready_timeout=0)
    out = io.StringIO()
    assert R.relocate(cfg, world, old, new, restart_live=True, out=out) == 3
    assert "did not return ready" in out.getvalue()
    assert f"cct peek {name}" in out.getvalue()
    assert not jf.exists() and iso.read_mapping(name)["cwd"] == new
    assert "resume" in [row["action"] for row in journal(iso)]
    assert "verified" not in [row["action"] for row in journal(iso)]


def test_reloc_21_uuidless_live_skips_but_dormant_directory_needs_uuid_evidence(iso):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    mapping.set_fields(iso.cfg, name, uuid="")
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg, live=[name]), old, new) == 0
    assert jf.exists() and iso.read_mapping(name)["cwd"] == old
    with pytest.raises(CctError, match="no mapped uuid"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert jf.exists() and iso.read_mapping(name)["cwd"] == old


def test_reloc_22_collision_created_during_final_append_refuses_move(iso, monkeypatch):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    account_root = Path(iso.claude_dir + "-b", "projects")
    account_src = account_root / encode(old)
    account_src.mkdir(parents=True)
    (account_src / jf.name).write_bytes(jf.read_bytes())
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")

    def kill(w, n):
        dst = account_root / encode(new)
        dst.mkdir()
        (dst / jf.name).write_bytes(b"last-minute collision")
        w.live.remove(n)
        return True

    monkeypatch.setattr(R, "_kill_and_wait", kill)
    with pytest.raises(CctError, match="different-content collision"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert jf.exists() and iso.read_mapping(name)["cwd"] == old
    assert (account_src / jf.name).exists()


def test_reloc_23_encoded_destination_overlaps_another_source(iso):
    old = str(Path(iso.agent_root) / "old.project")
    new = str(Path(iso.agent_root) / "old_project" / "sub")
    Path(new, "sub").mkdir(parents=True)
    first, _, jf = session(iso, old, "first")
    second, _, sj = session(iso, old + "/sub", "second")
    assert encode(new) == encode(old + "/sub")
    before = snapshot(iso)
    with pytest.raises(CctError, match="overlapping encoded directories"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert snapshot(iso) == before
    assert jf.exists() and sj.exists()
    assert iso.read_mapping(first)["cwd"] == old
    assert iso.read_mapping(second)["cwd"] == old + "/sub"


@pytest.mark.parametrize("suffix", ["", "/child"])
def test_reloc_24_symlink_destinations_within_old_prefix_refuse(iso, suffix):
    old, new = layout(iso)
    Path(old).symlink_to(new)
    Path(new, "child").mkdir()
    name, _, jf = session(iso, old)
    before = snapshot(iso)
    with pytest.raises(CctError, match="within old prefix") as e:
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, old + suffix)
    assert e.value.exit_code == 1
    assert snapshot(iso) == before and jf.exists()
    assert iso.read_mapping(name)["cwd"] == old


def test_reloc_25_explicit_tilde_arguments_use_the_sandbox_home(iso):
    old = str(Path(iso.env["HOME"], "old"))
    new = str(Path(iso.env["HOME"], "new"))
    Path(new).mkdir(parents=True)
    name, uid, jf = session(iso, old)
    iso.run("relocate", "~/old", "~/new", check=0)
    assert not jf.exists()
    assert Path(iso.projects_dir, encode(new), uid + ".jsonl").exists()
    assert iso.read_mapping(name)["cwd"] == new


def test_reloc_26_client_attaching_during_another_writers_shutdown_is_not_killed(iso, monkeypatch):
    old, new = layout(iso)
    first, _, jf = session(iso, old, "a")
    second, _, sj = session(iso, old, "b")
    world = FakeWorld(iso.cfg, live=[first, second])
    killed = []
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(world.tmux, "is_attached", lambda n: bool(killed) and n == second)

    def kill(w, n):
        killed.append(n)
        w.live.remove(n)
        return True

    monkeypatch.setattr(R, "_kill_and_wait", kill)
    with pytest.raises(CctError, match="attached tmux client"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert killed == [first] and second in world.live
    assert jf.exists() and sj.exists()
    assert iso.read_mapping(first)["cwd"] == old and iso.read_mapping(second)["cwd"] == old


def test_reloc_27_failed_first_verify_does_not_strand_later_session(iso, monkeypatch):
    old, new = layout(iso)
    first, _, jf = session(iso, old, "a")
    second, _, _ = session(iso, old, "b")
    os.utime(jf, None)  # This recent writer is exempt only because we stop it.
    world = FakeWorld(iso.cfg, live=[first, second])
    events = []
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")

    def kill(w, name):
        w.live.remove(name)
        return True

    def create(cfg, w, res, sa):
        events.append(("resume", res.name))
        w.live.add(res.name)

    def pane(name):
        assert events[:2] == [("resume", first), ("resume", second)]
        events.append(("verify", name))
        return "loading" if name == first else engines.get(iso.cfg, "claude").ready_marker

    monkeypatch.setattr(R, "_kill_and_wait", kill)
    monkeypatch.setattr(lifecycle, "prepare_session", lambda *a: lambda: create(*a))
    monkeypatch.setattr(world.tmux, "capture_pane", pane, raising=False)
    cfg = dataclasses.replace(iso.cfg, ready_timeout=0)
    out = io.StringIO()
    assert R.relocate(cfg, world, old, new, restart_live=True, out=out) == 3
    assert events == [("resume", first), ("resume", second), ("verify", first), ("verify", second)]
    assert f"FAILED {first}" in out.getvalue() and f"cct peek {first}" in out.getvalue()
    assert f"verified {second}" in out.getvalue()
    assert first in world.live and second in world.live
    assert iso.read_mapping(first)["cwd"] == new and iso.read_mapping(second)["cwd"] == new
    results = [(r["action"], r.get("name")) for r in journal(iso)]
    assert ("verify-failed", first) in results
    assert ("verified", first) not in results and ("verified", second) in results


@pytest.mark.parametrize("age", [0, 121])
def test_reloc_28_unmapped_transcript_requires_a_quiet_window(iso, monkeypatch, age):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    _, foreign = iso.seed_transcript(old)
    _, other = iso.seed_transcript(old)
    _, historical = iso.seed_transcript(old)
    now = time.time()
    for path in (foreign, other):
        os.utime(path, (now - age, now - age))
    os.utime(historical, (0, 0))
    (jf.parent / "README.txt").write_text("fresh non-transcript")
    world = FakeWorld(iso.cfg, live=[name] if age == 0 else [])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")

    # Any attempt to kill would raise TypeError instead of the required preflight refusal.
    monkeypatch.setattr(R, "_kill_and_wait", None)
    before = snapshot(iso)
    if age == 0:
        with pytest.raises(CctError, match="possible untracked live writer") as exc:
            R.relocate(iso.cfg, world, old, new, restart_live=True)
        assert foreign in str(exc.value) and other in str(exc.value)
        assert historical not in str(exc.value)
        assert snapshot(iso) == before
        assert jf.exists() and iso.read_mapping(name)["cwd"] == old
    else:
        assert R.relocate(iso.cfg, world, old, new) == 0
        assert not jf.exists() and iso.read_mapping(name)["cwd"] == new
        assert Path(iso.projects_dir, encode(new), Path(foreign).name).exists()
        assert Path(iso.projects_dir, encode(new), "README.txt").exists()


def test_reloc_29_unmapped_writer_waking_during_shutdown_refuses_move(iso, monkeypatch):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    _, foreign = iso.seed_transcript(old)
    os.utime(foreign, (0, 0))
    world = FakeWorld(iso.cfg, live=[name])
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")

    def kill(w, n):
        os.utime(foreign, None)
        w.live.remove(n)
        return True

    monkeypatch.setattr(R, "_kill_and_wait", kill)
    with pytest.raises(CctError, match="possible untracked live writer") as exc:
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert foreign in str(exc.value) and jf.exists()
    assert iso.read_mapping(name)["cwd"] == old
    assert not Path(iso.projects_dir, encode(new)).exists()


def test_reloc_30_recent_window_cli_override_and_dry_run(iso):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    _, foreign = iso.seed_transcript(old)
    now = time.time()
    os.utime(foreign, (now - 60, now - 60))
    before = snapshot(iso)
    r = iso.run("relocate", old, new, "--dry-run", check=3)
    assert foreign in r.stderr
    r = iso.run("relocate", old, new, "--recent-seconds", "30", "--dry-run", check=0)
    assert "quiet window: 30s" in r.stdout and snapshot(iso) == before
    iso.run("relocate", old, new, "--recent-seconds", "30", check=0)
    assert not jf.exists() and iso.read_mapping(name)["cwd"] == new


@pytest.mark.parametrize(
    "args", [["--recent-seconds"], ["--recent-seconds", "bad"], ["--recent-seconds", "0"]]
)
def test_reloc_31_bad_quiet_window_refuses(iso, args):
    old, new = layout(iso)
    r = iso.run("relocate", old, new, *args, check=1)
    assert "--recent-seconds" in r.stderr


@pytest.mark.parametrize("error", ["cct", "os"])
def test_reloc_32_failed_launch_does_not_prevent_later_launch(iso, monkeypatch, error):
    old, new = layout(iso)
    first, _, _ = session(iso, old, "a")
    second, _, _ = session(iso, old, "b")
    world = FakeWorld(iso.cfg, live=[first, second])
    attempted = []
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(R, "_kill_and_wait", lambda *a: True)

    def create(cfg, w, res, sa):
        attempted.append(res.name)
        if res.name == first:
            raise CctError("launch failed") if error == "cct" else OSError("launch failed")

    monkeypatch.setattr(lifecycle, "prepare_session", lambda *a: lambda: create(*a))
    monkeypatch.setattr(
        world.tmux,
        "capture_pane",
        lambda n: engines.get(iso.cfg, "claude").ready_marker,
        raising=False,
    )
    out = io.StringIO()
    assert R.relocate(iso.cfg, world, old, new, restart_live=True, out=out) == 3
    assert attempted == [first, second]
    assert f"FAILED {first}" in out.getvalue() and f"cct peek {first}" in out.getvalue()
    assert f"verified {second}" in out.getvalue()
    results = [(r["action"], r.get("name")) for r in journal(iso)]
    assert ("resume-failed", first) in results and ("verified", second) in results


def test_reloc_33_non_claude_uuid_does_not_exempt_a_recent_claude_file(iso):
    old, new = layout(iso)
    session(iso, old)
    uid, foreign = iso.seed_transcript(old)
    name = iso.name("codex-live")
    iso.write_mapping(name, cwd=old, uuid=uid, engine="codex")
    with pytest.raises(CctError, match="possible untracked live writer") as exc:
        R.relocate(iso.cfg, FakeWorld(iso.cfg, live=[name]), old, new, restart_live=True)
    assert foreign in str(exc.value)


def test_reloc_34_final_move_boundary_rechecks_unmapped_writers(iso):
    old, new = layout(iso)
    _, _, jf = session(iso, old)
    _, foreign = iso.seed_transcript(old)
    dst = str(Path(iso.projects_dir, encode(new)))
    with pytest.raises(CctError, match="possible untracked live writer"):
        R._move(iso.cfg, str(jf.parent), dst, set(), 120)
    assert jf.exists() and Path(foreign).exists() and not Path(dst).exists()


def test_reloc_35_recent_dormant_mapping_is_not_a_stopped_writer(iso):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    os.utime(jf, None)
    before = snapshot(iso)
    with pytest.raises(CctError, match="possible untracked live writer") as exc:
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert str(jf) in str(exc.value) and snapshot(iso) == before
    assert iso.read_mapping(name)["cwd"] == old


@pytest.mark.parametrize("how", ["renamed", "damaged"])
def test_reloc_36_a_member_that_cannot_be_written_fails_alone(iso, monkeypatch, how):
    """X7, or a torn identity record, when the cwd is written: the other member still resumes."""
    old, new = layout(iso)
    first, _, _ = session(iso, old, "a")
    second, _, _ = session(iso, old, "b")
    world = FakeWorld(iso.cfg, live=[first, second])
    resumed = []
    monkeypatch.setattr(lifecycle, "self_session_name", lambda *a: "")
    monkeypatch.setattr(R, "_kill_and_wait", lambda *a: True)
    monkeypatch.setattr(
        lifecycle, "prepare_session", lambda _c, _w, res, _sa: lambda: resumed.append(res.name)
    )
    monkeypatch.setattr(
        world.tmux,
        "capture_pane",
        lambda n: engines.get(iso.cfg, "claude").ready_marker,
        raising=False,
    )
    real = mapping.set_fields

    def break_first(cfg, name, **kw):
        if name == first and how == "renamed":
            mapping.rename_mapping(cfg, first, first + "-new")
        elif name == first:
            cid = real(cfg, first, model="m")["cct_uuid"]  # now it has an identity record
            Path(ids.record_path(cfg, cid)).write_text("{torn")
        return real(cfg, name, **kw)

    monkeypatch.setattr(mapping, "set_fields", break_first)
    out = io.StringIO()
    assert R.relocate(iso.cfg, world, old, new, restart_live=True, out=out) == 3
    assert resumed == [second] and iso.read_mapping(second)["cwd"] == new
    assert f"FAILED {first}: " in out.getvalue()
    left = mapping.load(iso.cfg, first)
    assert left is None if how == "renamed" else left["cwd"] == old
    assert ("mapping-failed", first) in [(r["action"], r.get("name")) for r in journal(iso)]


def _kept_engine(cfg, name):
    """The record of a pty holder that outlived tmux with its engine: this process plays both."""
    me, start = os.getpid(), ptyholder._proc_start(os.getpid())
    rec = {"holder_pid": me, "holder_start": start, "engine_pid": me, "engine_start": start}
    path = Path(ptyholder.record_path(cfg, mapping.session_ident(mapping.load(cfg, name), name)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**rec, "state": "orphaned", "launch": "l"}))
    return path


def test_reloc_36_a_kept_engine_without_a_pane_is_a_live_writer(iso):
    """B3: planned as dormant, its project directory moved away under the running engine."""
    old, new = layout(iso)
    name, _, jf = session(iso, old, pty=True)
    rec = _kept_engine(iso.cfg, name)
    world = FakeWorld(iso.cfg)
    out = io.StringIO()
    assert R.relocate(iso.cfg, world, old, new, out=out) == 0
    assert f"LIVE {name}: skipped" in out.getvalue()
    with pytest.raises(CctError, match=r"no pane but its engine still runs.*cct kill"):
        R.relocate(iso.cfg, world, old, new, restart_live=True)
    assert jf.exists() and iso.read_mapping(name)["cwd"] == old
    rec.unlink()  # stopped
    assert R.relocate(iso.cfg, world, old, new) == 0
    assert not jf.exists() and iso.read_mapping(name)["cwd"] == new


def test_reloc_37_a_merge_that_died_half_way_is_finished_by_the_same_command(iso, monkeypatch):
    """B5: "no mapped uuid in <src>; refusing to move it", for ever."""
    old, new = layout(iso)
    name, uid, jf = session(iso, old)
    late = jf.parent / "zz-other.jsonl"
    late.write_text("{}\n")
    os.utime(late, (0, 0))
    dst = Path(iso.projects_dir, encode(new))
    dst.mkdir()
    real = os.rename

    def dies(a, b):
        if a == str(late):
            raise OSError("host went down")
        real(a, b)

    with monkeypatch.context() as patch:
        patch.setattr(R.os, "rename", dies)
        with pytest.raises(OSError, match="went down"):
            R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert (dst / jf.name).exists() and late.exists() and iso.read_mapping(name)["cwd"] == old
    log = Path(iso.cct_dir, "relocate.jsonl")
    kept = log.read_text()
    log.unlink()  # without the journal nothing proves that the rest belongs to the pair
    with pytest.raises(CctError, match="no mapped uuid"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    log.write_text('{"action": "kill", "name": "other"}\n')  # nor does another move's row
    with pytest.raises(CctError, match="no mapped uuid"):
        R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    log.write_text('{"torn\n' + kept)
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
    assert (dst / late.name).exists() and not jf.parent.exists()
    assert iso.read_mapping(name)["cwd"] == new and mapping.load(iso.cfg, name)["uuid"] == uid


def test_reloc_38_a_file_written_during_the_merge_is_a_clean_refusal_then_a_retry(iso, monkeypatch):
    old, new = layout(iso)
    name, _, jf = session(iso, old)
    Path(iso.projects_dir, encode(new)).mkdir()
    real = os.rename
    late = jf.parent / "late.jsonl"

    def rename(a, b):
        real(a, b)
        late.write_text("{}\n")
        os.utime(late, (0, 0))

    with monkeypatch.context() as patch:
        patch.setattr(R.os, "rename", rename)
        with pytest.raises(CctError, match="is not empty after the merge"):
            R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new)
    assert R.relocate(iso.cfg, FakeWorld(iso.cfg), old, new) == 0
    assert not jf.parent.exists() and iso.read_mapping(name)["cwd"] == new
