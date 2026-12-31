"""TOP integration tier — `cct top` driven in a REAL tmux pane (curses live loop) + the
non-TTY / --json snapshot paths via a piped subprocess. Pure logic is in test_cov_top.py.

Bare `cct top` in a pane is a pty with TERM set -> the live dashboard (TOP-01 TTY path).
"""

import json

import pytest
from conftest import CCT_BIN, wait_for

pytestmark = pytest.mark.integration


def _launch(iso, suffix):
    """`cct top` in a pane -> the live dashboard; returns the session name once it renders."""
    name = iso.name(suffix)
    iso.raw_session(name, cmd=f"{CCT_BIN} top --interval 1")
    wait_for(lambda: "sessions" in iso.pane_text(name), desc="dashboard header")
    return name


def _keys(iso, name, *keys):
    assert iso.tmux("send-keys", "-t", f"={name}:", *keys).returncode == 0


# ── non-TTY / --json (piped subprocess) ──────────────────────────────────────
def test_top_01_non_tty_snapshot_not_loop(iso):
    nm = iso.name("top-nt")
    iso.write_mapping(nm, uuid="u1", engine="claude", fleet="grove", cwd="/w")
    r = iso.run("top")  # stdout is a PIPE -> one snapshot + exit, never an animation loop
    assert r.returncode == 0
    assert "sessions" in r.stdout  # aggregate header
    assert nm in r.stdout


def test_top_05_term_dumb_snapshot_fallback(iso):
    r = iso.run("top", env={"TERM": "dumb"})  # TERM=dumb -> snapshot fallback, no curses
    assert r.returncode == 0
    assert "sessions" in r.stdout


def test_top_09_json_snapshot(iso):
    nm = iso.name("top-json")
    u, _ = iso.seed_transcript(iso.agent_root, title="top json")
    iso.write_mapping(nm, uuid=u, engine="claude", fleet="lunar", cwd=iso.agent_root)
    gone = iso.name("top-json-gone")
    iso.write_mapping(gone, uuid="u9", engine="claude", fleet="lunar", cwd="/w/j")
    r = iso.run("top", "--json")
    assert r.returncode == 0
    rows = json.loads(r.stdout)
    row = next(x for x in rows if x["name"] == nm)
    assert row["fleet"] == "lunar" and row["kind"] == "dormant" and row["uuid"] == u
    # #56: no transcript -> broken, the same word `cct ls` uses; #57: the uuid rides along
    assert next(x for x in rows if x["name"] == gone)["kind"] == "broken"
    assert set(row) >= {"name", "state", "engine", "fleet", "age", "cwd", "pid", "rss_kb"}
    # LEAN default: no unmanaged (adoptable transcript) rows; `--full` is the opt-in.
    assert all(x["kind"] != "unmanaged" for x in rows)
    iso.seed_transcript(iso.agent_root, title="top json stray")  # a transcript no mapping owns
    assert all(x["kind"] != "unmanaged" for x in json.loads(iso.run("top", "--json").stdout))
    full = json.loads(iso.run("top", "--json", "--full").stdout)
    assert any(x["kind"] == "unmanaged" for x in full)


# ── TTY live dashboard (pane) ────────────────────────────────────────────────
def test_top_01_tty_dashboard_renders(iso):
    nm = iso.name("top-live")
    iso.write_mapping(nm, uuid="u1", engine="claude", fleet="grove", cwd="/w/live")
    dash = _launch(iso, "top1")
    wait_for(lambda: nm in iso.pane_text(dash), desc="row shown")
    txt = iso.pane_text(dash)
    assert "grove" in txt  # the fleet column rendered
    assert "sort:" in txt  # the live hint line


def test_top_03_sort_and_filter_live(iso):
    # short suffixes so the full prefixed name fits the 20-col name column (not truncated).
    a = iso.name("t3aaa")
    b = iso.name("t3bbb")
    iso.write_mapping(a, uuid="ua", engine="claude", cwd="/w/a")
    iso.write_mapping(b, uuid="ub", engine="claude", cwd="/w/b")
    dash = _launch(iso, "top3")
    wait_for(lambda: a in iso.pane_text(dash) and b in iso.pane_text(dash), desc="both rows")
    _keys(iso, dash, "s")  # cycle sort — no crash, still both rows
    _keys(iso, dash, "-l", "t3aaa")  # type-to-filter to a
    wait_for(lambda: b not in iso.pane_text(dash), desc="beta filtered out")
    assert a in iso.pane_text(dash)


def test_top_06_quit_clean_and_read_only(iso):
    nm = iso.name("top6")
    iso.write_mapping(nm, uuid="u6", engine="claude", cwd="/w/6")
    import os

    mp = iso.mapping_path(nm)
    sig0 = (os.path.getmtime(mp), os.path.getsize(mp))
    dash = _launch(iso, "top6d")
    wait_for(lambda: nm in iso.pane_text(dash), desc="row shown")
    _keys(iso, dash, "-l", "top6")  # browse
    _keys(iso, dash, "q")  # quit
    wait_for(lambda: "top6d" not in iso.live_sessions(), desc="dashboard exited on q")
    assert (os.path.getmtime(mp), os.path.getsize(mp)) == sig0  # READ-ONLY: mapping untouched
