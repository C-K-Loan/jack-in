"""X-07 positive control (§5 of the canary spec): the tripwire that can't trip
is the most dangerous kind. Runs the sweep primitive against a THROWAWAY fake
'protected' dir — never the real ones."""

import json
import os

from conftest import PREFIX, namespace_file_sweep, tmp_cwd_map_sweep


def test_x07_positive_control_tripwire_trips(tmp_path):
    fake_protected = tmp_path / "fake-real-claude" / "tmux-sessions"
    fake_protected.mkdir(parents=True)
    (fake_protected / "acme-dev.json").write_text("{}")  # innocent bystander
    leak = fake_protected / (PREFIX + "leaked.json")  # deliberate leak
    leak.write_text("{}")
    hits = namespace_file_sweep([str(tmp_path)])
    assert hits == [str(leak)], (
        "positive control must produce EXACTLY one violation, got: %r" % hits
    )


def test_x07_sweep_clean_on_innocent_dir(tmp_path):
    d = tmp_path / "clean"
    d.mkdir()
    (d / "normal.json").write_text("{}")
    assert namespace_file_sweep([str(tmp_path)]) == []


def test_x07_tmp_cwd_residue_flagged(tmp_path):
    # Reviewer rider (§4A(e)): a real-map-dir mapping with a /tmp cwd is test
    # residue REGARDLESS of its name-prefix (catches foreign residue like the 48
    # legacy cctsend-* mappings the cctt-prefix sweep misses).
    mapdir = tmp_path / "fake-real-claude" / "tmux-sessions"
    mapdir.mkdir(parents=True)
    # innocent: a real session cwd'd into a real repo — must NOT flag
    (mapdir / "acme-dev.json").write_text(json.dumps({"cwd": "/home/user/Agent/x"}))
    # foreign residue: a non-cctt name but a /tmp cwd — MUST flag, prefix-independent
    residue = mapdir / "cctsend-legacy.json"
    residue.write_text(json.dumps({"cwd": "/tmp/cctt-sandbox-abc/agent"}))
    hits = tmp_cwd_map_sweep([str(mapdir)])
    assert [h["path"] for h in hits] == [str(residue)], (
        "must flag EXACTLY the /tmp-cwd residue (prefix-independent), got: %r" % hits
    )


def test_x07_tmp_cwd_sweep_clean_on_real_cwds(tmp_path):
    # fix-revert companion: mappings with real (non-/tmp) cwds produce NO finding,
    # so the flag above provably comes from the /tmp cwd, not from any mapping.
    mapdir = tmp_path / "sessions"
    mapdir.mkdir()
    (mapdir / "a.json").write_text(json.dumps({"cwd": "/home/user/Agent/repo"}))
    (mapdir / "b.json").write_text(json.dumps({"cwd": ""}))  # no cwd
    (mapdir / "c.json").write_text("not json")  # malformed skipped
    assert tmp_cwd_map_sweep([str(mapdir)]) == []


def test_x07_self_heal_concurrency_safe(tmp_path, monkeypatch):
    """Reviewer patch: self-heal must NOT delete a LIVE concurrent run's plant
    (its lockfile pid is alive), and MUST heal a dead run's plant."""
    import conftest

    lockdir = tmp_path / "locks"
    lockdir.mkdir()
    monkeypatch.setattr(conftest, "LOCK_DIR", str(lockdir))

    # live run: lockfile holds OUR pid (definitely alive)
    live_runid = "live01"
    (lockdir / f"{live_runid}.pid").write_text(str(os.getpid()))
    live_plant = tmp_path / (PREFIX_P + live_runid)
    live_plant.write_bytes(b"x" * 64)

    # dead run: lockfile holds an almost-certainly-dead pid
    dead_runid = "dead02"
    (lockdir / f"{dead_runid}.pid").write_text("2000000000")
    dead_plant = tmp_path / (PREFIX_P + dead_runid)
    dead_plant.write_bytes(b"y" * 64)

    # young lock-less plant: unproven -> must be LEFT ALONE
    orphan_runid = "orph03"
    orphan_plant = tmp_path / (PREFIX_P + orphan_runid)
    orphan_plant.write_bytes(b"z" * 64)

    assert conftest._foreign_runid_dead(live_runid, str(live_plant)) is False
    assert conftest._foreign_runid_dead(dead_runid, str(dead_plant)) is True
    assert conftest._foreign_runid_dead(orphan_runid, str(orphan_plant)) is False


PREFIX_P = ".x07-canary-"
