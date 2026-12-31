"""PICK integration tier — the curses picker driven in a REAL tmux pane (a pty), plus the
non-TTY refusal path via a piped subprocess. The pure logic is covered by test_cov_pick.py.

Bare `cct` in a pane is a pty with TERM set -> the picker (PICK-01 TTY path). Keys go in via
`iso.tmux('send-keys', ...)`; the screen is read with `iso.pane_text`.
"""

import pytest
from conftest import CCT_BIN, wait_for

pytestmark = pytest.mark.integration


def _launch(iso, suffix):
    """Bare cct in a pane -> the picker; returns the session name once the banner renders."""
    name = iso.name(suffix)
    iso.raw_session(name, cmd=CCT_BIN)  # inherits the sandbox env from the iso tmux server
    wait_for(lambda: "pick a session" in iso.pane_text(name), desc="picker banner")
    return name


def _keys(iso, name, *keys):
    assert iso.tmux("send-keys", "-t", f"={name}:", *keys).returncode == 0


# ── PICK-01 non-TTY (no pane; piped subprocess) ──────────────────────────────
def test_pick_01_non_tty_usage_never_spawns(iso):
    before = set(iso.live_sessions())
    r = iso.run()  # bare cct, stdout is a PIPE -> not interactive
    assert r.returncode == 1  # EXIT_USAGE
    assert "not an interactive terminal" in r.stderr
    assert set(iso.live_sessions()) == before  # NOTHING spawned


def test_pick_10_term_dumb_falls_back_to_non_tty(iso):
    # TERM=dumb is treated as non-interactive (curses can't drive it) -> usage, exit 1.
    r = iso.run(env={"TERM": "dumb"})
    assert r.returncode == 1
    assert "not an interactive terminal" in r.stderr


# ── PICK-01 TTY (pane) ───────────────────────────────────────────────────────
# NOTE: the picker's OWN pane session is itself live, so it appears as a live row and the
# count is always +1 — assert on the seeded rows/marks, not on absolute totals. (PICK-06's
# empty state can't occur in a pane for the same reason; it is a [U] case in test_cov_pick.)
def test_pick_01_tty_opens_picker_with_rows(iso):
    u, _ = iso.seed_transcript(iso.agent_root, title="pk dorm")
    nm = iso.name("pk-dorm")
    iso.write_mapping(nm, uuid=u, engine="claude", fleet="grove", cwd=iso.agent_root)
    gone = iso.name("pk-gone")
    iso.write_mapping(gone, uuid="u-gone", engine="claude", fleet="grove", cwd="/w/gone")
    picker = _launch(iso, "pk1")
    wait_for(lambda: nm in iso.pane_text(picker), desc="dormant row shown")
    txt = iso.pane_text(picker)
    assert "○" in txt  # dormant mark
    assert (
        "✗" in txt and gone in txt
    )  # #56: no transcript -> broken, marked, never offered as resume
    assert "grove" in txt  # the row's fleet column rendered


# ── PICK-05 q / Esc quit cleanly ─────────────────────────────────────────────
def test_pick_05_q_quits_clean(iso):
    picker = _launch(iso, "pk5")
    _keys(iso, picker, "q")
    # picker returns EXIT_OK -> the pane's cct exits -> the session ends (no live session)
    wait_for(lambda: picker not in iso.live_sessions(), desc="picker exited on q")


# ── PICK-03 type-to-filter (pane) ────────────────────────────────────────────
def test_pick_03_filter_narrows(iso):
    a = iso.name("pk3-alpha")
    b = iso.name("pk3-beta")
    iso.write_mapping(a, uuid="ua", engine="claude", cwd="/w/a")
    iso.write_mapping(b, uuid="ub", engine="claude", cwd="/w/b")
    picker = _launch(iso, "pk3")
    wait_for(lambda: a in iso.pane_text(picker) and b in iso.pane_text(picker), desc="both rows")
    _keys(iso, picker, "-l", "alpha")  # literal filter text
    wait_for(lambda: b not in iso.pane_text(picker), desc="beta filtered out")
    assert a in iso.pane_text(picker)  # alpha still matches the filter


# ── PICK-08 read-only until selection ────────────────────────────────────────
def test_pick_08_read_only_browse(iso):
    nm = iso.name("pk8")
    iso.write_mapping(nm, uuid="u8", engine="claude", cwd="/w/8")
    before = iso.mapping_path(nm)
    import os

    sig0 = (os.path.getmtime(before), os.path.getsize(before))
    picker = _launch(iso, "pk8p")
    wait_for(lambda: nm in iso.pane_text(picker), desc="row shown")
    _keys(iso, picker, "-l", "pk8")  # browse: filter
    _keys(iso, picker, "Down", "Up")  # browse: move
    _keys(iso, picker, "q")  # quit without selecting
    wait_for(lambda: "pk8p" not in iso.live_sessions(), desc="picker exited")
    assert (os.path.getmtime(before), os.path.getsize(before)) == sig0  # mapping untouched
