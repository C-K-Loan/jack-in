"""Forward-refuse reach — the CLASS audit (manager 2026-07-12).

VER-03's load-time forward-refuse (mapping.load raises when schema > KNOWN) meets every READ path.
The RULE: a diagnostic / list / scan command MUST SURVIVE an unreadable-because-newer artifact —
skip-with-notice (like RSM-17 corrupt-mapping / FLT-06 corrupt-registry), NEVER crash. Only an
OPERATE-on-one path (resume/send-to/switch/rename THAT session) may hard-refuse the one artifact.

Every test here writes a schema=99 mapping (a v1.2+ peer's artifact on a shared state dir) beside a
good one and proves the read path DEGRADES: the good session survives, the newer one is skipped, no
traceback. FIX-REVERT for the whole class: mapping.load_listing() re-raising instead of degrading
turns each of these RED (an uncaught CctError).
"""

from cct import mapping
from cct.errors import CctError
from cct.resolve import World


def _good_and_newer(iso, fleet="f1"):
    good = iso.name("good")
    newer = iso.name("newer")
    iso.write_mapping(good, uuid="u1", engine="claude", fleet=fleet)
    iso.write_mapping(newer, uuid="u2", engine="claude", fleet=fleet, schema=99)
    return good, newer


# ── the shared degrade primitives ────────────────────────────────────────────
def test_load_listing_degrades_with_notice(iso, capsys):
    _good, newer = _good_and_newer(iso)
    assert mapping.load_listing(iso.cfg, newer) is None  # degrades, never raises
    err = capsys.readouterr().err
    assert "skipping" in err and newer in err and "newer cct" in err
    # load() itself STILL hard-refuses (operate-on-one keeps the loud refusal)
    import pytest

    with pytest.raises(CctError, match="schema 99"):
        mapping.load(iso.cfg, newer)


def test_exists_true_for_newer_never_clobbers(iso):
    _good, newer = _good_and_newer(iso)
    assert mapping.exists(iso.cfg, newer) is True  # present-but-newer counts as taken
    assert mapping.exists(iso.cfg, iso.name("absent")) is False


# ── list / scan / diagnostic paths that must survive ─────────────────────────
def test_who_scan_survives_newer(iso, capsys):
    import io

    from cct import fleet

    good, _newer = _good_and_newer(iso)
    buf = io.StringIO()  # explicit out — who()'s stdout default is import-bound (capsys-blind)
    fleet.who(iso.cfg, World(iso.cfg), "f1", out=buf)  # union loop must not crash
    assert good in buf.getvalue()  # the good member still listed
    assert "skipping" in capsys.readouterr().err  # the newer one skipped with a notice (stderr)


def test_broadcast_resolve_survives_newer(iso, capsys):
    from cct import broadcast

    good, newer = _good_and_newer(iso)
    live, dormant = broadcast._resolve_targets(iso.cfg, World(iso.cfg), fleet="f1")
    assert good in (live + dormant) and newer not in (live + dormant)  # newer dropped, good kept
    assert "skipping" in capsys.readouterr().err


def test_monitor_engine_of_survives_newer(iso, capsys):
    from cct import monitor

    _good, newer = _good_and_newer(iso)
    assert monitor.engine_of(iso.cfg, newer) == "claude"  # degrades to the default, no crash
    assert "skipping" in capsys.readouterr().err


def test_heartbeat_list_all_survives_newer(iso, capsys):
    import json
    import os

    from cct import heartbeat

    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.hb_dir, "newer.json"), "w") as fh:
        json.dump({"pid": 1, "schema": 5}, fh)  # a newer hb state file
    heartbeat.list_all(iso.cfg, World(iso.cfg))  # must not crash on the newer state
    assert "skipping" in capsys.readouterr().err


def test_heartbeat_status_survives_newer(iso):
    import json
    import os

    from cct import heartbeat

    os.makedirs(iso.cfg.hb_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.hb_dir, "s.json"), "w") as fh:
        json.dump({"pid": 1, "schema": 5}, fh)
    # the tmux status-bar contract: newer state -> print nothing, return 0, never a traceback
    assert heartbeat.hb_status(iso.cfg, World(iso.cfg), "s") == 0
