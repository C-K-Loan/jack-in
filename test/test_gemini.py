"""gemini engine (Google Gemini CLI): v1 driver.

Markers are MEASURED: test/fixtures/gemini-*.txt are captures of Gemini CLI 0.70.0
(120x40 tmux pane, loopback fake model, 2026-12-08). What the driver has to get right, and what
these tests pin:

* the turn row sits ABOVE the composer and is INDENTED, so neither bottom-row precedence nor the
  codex walk (which skips indented rows) finds it: `turn_near_prompt`;
* the ready marker is the empty-composer placeholder, so a pane WITHOUT it (sign-in chooser,
  a draft) must not fall through to `idle`: `ready_is_placeholder`;
* the session id is pinned at spawn (`--session-id`) and resumed BY ID (`--resume <id>`), and a
  resume is refused up front when the engine's own store has no such session (gemini deletes a
  session that never got a message), falling back to a fresh conversation with a NEW pinned id.
"""

import dataclasses
import os
import pathlib
from types import SimpleNamespace

import pytest
from conftest import DUMMY

GEM_ENV = {"CCT_ENGINE_CMD_GEMINI": DUMMY, "DUMMY_GEMINI": "1"}
READY = "Type your message or @path/to/file"
SID = "11111111-2222-3333-4444-666666666666"


def _pane(name):
    body = pathlib.Path(__file__).parent.joinpath("fixtures", name).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


def _tail(pane):
    """What monitor / messaging actually classify: the last 6 non-blank rows."""
    return "\n".join([ln for ln in pane.splitlines() if ln.strip()][-6:])


def _store(home, sid, stamp="2026-12-08T03-09"):
    """One session file in gemini's own store, shaped like the real one (first row names the id)."""
    d = os.path.join(home, ".gemini", "tmp", "ws", "chats")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"session-{stamp}-{sid[:8]}.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('{"sessionId":"%s","kind":"main"}\n' % sid)
    return path


# ── markers ──────────────────────────────────────────────────────────────────
def test_gem_01_idle_capture_is_idle():
    from cct.engines import classify

    pane = _pane("gemini-idle.txt")
    assert classify("gemini", pane) == "idle"
    assert classify("gemini", _tail(pane)) == "idle"


def test_gem_02_busy_capture_is_cooking_not_idle():
    # The composer (and its placeholder) stays drawn BELOW the turn row while a turn runs, so
    # bottom-row precedence alone reads this pane idle and a send would type into a live turn.
    from cct.engines import classify

    pane = _pane("gemini-busy.txt")
    assert "(esc to cancel, 7s)" in pane and READY in pane
    assert classify("gemini", pane) == "cooking"
    assert classify("gemini", _tail(pane)) == "cooking"  # the turn row is the 6th row up: in reach


def test_gem_03_a_marker_quoted_far_above_does_not_outrank_the_prompt():
    from cct.engines import classify

    quoted = " the docs say: press (esc to cancel, 3s)\n" + "prose\n" * 8
    assert classify("gemini", quoted + _pane("gemini-idle.txt")) == "idle"


def test_gem_04_no_composer_is_blocked_never_idle():
    from cct.engines import classify

    chooser = _pane("gemini-auth-chooser.txt")
    assert READY not in chooser
    assert classify("gemini", chooser) == "blocked"
    assert classify("gemini", _tail(chooser)) == "blocked"
    # a human's half-typed draft replaces the placeholder: same verdict, nothing typed over it
    draft = _pane("gemini-idle.txt").replace(READY, "fix the flaky test in")
    assert classify("gemini", draft) == "blocked"
    # the fall-through is unchanged for an engine whose marker is not a placeholder
    assert classify("claude", "some output\nno prompt glyph here") == "idle"


# ── argv ─────────────────────────────────────────────────────────────────────
def _noupdate_prefix():
    from cct.version import code_root

    return [
        "env",
        f"GEMINI_CLI_SYSTEM_SETTINGS_PATH={code_root()}/etc/engines/gemini-settings.json",
    ]


def test_gem_05_launch_argv_pins_the_id_and_skips_trust():
    from cct import engines

    cfg = SimpleNamespace(env={}, home="/h")
    e = engines.ENGINES["gemini"]
    pre = _noupdate_prefix()
    assert e.launch_argv(cfg) == [*pre, "gemini", "--skip-trust"]
    assert e.launch_argv(cfg, model="gemini-3-pro", session_id=SID, yolo=True) == [
        *pre,
        "gemini",
        "--skip-trust",
        "--session-id",
        SID,
        "-m",
        "gemini-3-pro",
        "--approval-mode",
        "yolo",
    ]


def test_gem_06_resume_is_by_id_and_only_when_the_store_has_it(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["gemini"]
    assert e.resume_argv(cfg) is None  # no id: "latest" would cross two agents in one cwd
    assert e.resume_argv(cfg, session_id=SID) is None  # id the store does not hold
    path = _store(home, SID)
    assert e.session_file(cfg, SID) == path
    pre = _noupdate_prefix()
    assert e.resume_argv(cfg, session_id=SID) == [*pre, "gemini", "--skip-trust", "--resume", SID]
    assert e.resume_argv(cfg, model="M", session_id=SID, yolo=True) == [
        *pre,
        "gemini",
        "--skip-trust",
        "--resume",
        SID,
        "-m",
        "M",
        "--approval-mode",
        "yolo",
    ]


def test_gem_07_an_id8_prefix_twin_is_not_this_session(tmp_path):
    # The file name carries only the first 8 chars of the id. A twin sharing them must not make
    # an absent session look resumable, and an unreadable match is skipped, not fatal.
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["gemini"]
    twin = SID[:8] + "-aaaa-bbbb-cccc-dddddddddddd"
    _store(home, twin)
    os.makedirs(os.path.join(home, ".gemini", "tmp", "ws", "chats", f"session-dir-{SID[:8]}.jsonl"))
    assert e.session_file(cfg, SID) == ""
    assert e.resume_argv(cfg, session_id=SID) is None
    assert e.session_file(cfg, twin).endswith(f"-{SID[:8]}.jsonl")


def test_gem_08_session_file_contract_for_other_glob_shapes(tmp_path):
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    assert engines.ENGINES["agy"].session_file(cfg, SID) == ""  # no store declared
    assert engines.ENGINES["gemini"].session_file(cfg, "") == ""  # no id
    # a glob carrying the FULL id needs no first-row confirmation (the engines that follow)
    full = dataclasses.replace(engines.ENGINES["gemini"], session_glob="store/*/{id}.jsonl")
    assert full.session_file(cfg, SID) == ""
    os.makedirs(os.path.join(home, "store", "p"))
    path = os.path.join(home, "store", "p", SID + ".jsonl")
    pathlib.Path(path).write_text("{}\n")
    assert full.session_file(cfg, SID) == path


# ── spawn / resume through the real CLI, against the dummy ───────────────────
@pytest.mark.integration
def test_gem_09_spawn_records_the_pinned_id(iso):
    name = iso.name("spawn")
    iso.run(name, "--detach", "--new", "--engine", "gemini", "--yolo", env=GEM_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    m = iso.read_mapping(name)
    argv = iso.dummy_launches()[-1]["argv"]
    assert m["engine"] == "gemini" and m["uuid"]
    assert argv[argv.index("--session-id") + 1] == m["uuid"]
    assert "--skip-trust" in argv
    assert argv[argv.index("--approval-mode") + 1] == "yolo"


@pytest.mark.integration
def test_gem_10_revive_resumes_by_id_when_the_store_has_the_session(iso):
    name = iso.name("resume")
    _store(iso.env["HOME"], SID)
    # the dummy refuses `--resume <id>` without ITS transcript, like the real CLI without a session
    dummy_tx = iso.transcript_path(iso.agent_root, SID)
    os.makedirs(os.path.dirname(dummy_tx), exist_ok=True)
    pathlib.Path(dummy_tx).write_text("")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="gemini")
    iso.run(name, "--detach", env=GEM_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    argv = iso.dummy_launches()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == SID
    assert "--session-id" not in argv
    m = iso.read_mapping(name)
    assert m["resume_status"] == "resumed" and m["uuid"] == SID


@pytest.mark.integration
def test_gem_11_revive_of_a_session_the_store_lost_starts_fresh_with_a_new_pinned_id(iso):
    name = iso.name("lost")
    iso.write_mapping(name, uuid=SID, cwd=iso.agent_root, engine="gemini")
    r = iso.run(name, "--detach", env=GEM_ENV, check=0)
    iso.wait_ready(name, marker=READY)
    assert "cannot reliably resume" in r.stderr
    argv = iso.dummy_launches()[-1]["argv"]
    assert "--resume" not in argv
    m = iso.read_mapping(name)
    assert m["resume_status"] == "fresh-fallback"
    assert m["uuid"] and m["uuid"] != SID  # not id-less, and not the id the engine dropped
    assert argv[argv.index("--session-id") + 1] == m["uuid"]


def test_gem_13_a_session_that_vanishes_between_glob_and_stat_is_not_a_crash(tmp_path):
    # gemini deletes a session that never got a message. A dangling symlink is what glob sees
    # for it (the entry exists, its target does not): the old getmtime key raised
    # FileNotFoundError on a revive; the intended result is "no such session", a fresh start.
    from cct import engines

    home = str(tmp_path)
    cfg = SimpleNamespace(env={}, home=home)
    e = engines.ENGINES["gemini"]
    chats = os.path.join(home, ".gemini", "tmp", "ws", "chats")
    os.makedirs(chats)
    os.symlink(os.path.join(chats, "gone.jsonl"), os.path.join(chats, f"session-x-{SID[:8]}.jsonl"))
    assert e.session_file(cfg, SID) == ""
    assert e.resume_argv(cfg, session_id=SID) is None
    path = _store(home, SID)  # a real one beside the dangling one still wins
    assert e.session_file(cfg, SID) == path


def test_gem_12_the_builtin_launch_switches_gemini_self_update_off(tmp_path):
    # gemini 0.70.0 tries `npm install -g @google/gemini-cli` at launch ("Automatic update failed"):
    # a global npm run that can rewrite shared packages. Its SYSTEM settings file outranks the
    # user's own, so cct points the engine at a shipped one instead of editing ~/.gemini.
    import json

    from cct import engines
    from cct.version import code_root

    cfg = SimpleNamespace(env={}, home=str(tmp_path))
    argv = engines.ENGINES["gemini"].launch_argv(cfg)
    assert argv[0] == "env" and argv[2] == "gemini"
    name, _, path = argv[1].partition("=")
    assert name == "GEMINI_CLI_SYSTEM_SETTINGS_PATH"
    assert path == os.path.join(code_root(), "etc/engines/gemini-settings.json")
    general = json.loads(pathlib.Path(path).read_text())["general"]
    assert general.pop("sessionRetention") == {"enabled": False}  # else chats go after 30 days
    assert general == {"enableAutoUpdate": False, "enableAutoUpdateNotification": False}
    # an operator's own command is theirs: no env prefix is added to it
    own = SimpleNamespace(env={"CCT_ENGINE_CMD_GEMINI": "/opt/gemini"}, home=str(tmp_path))
    assert engines.ENGINES["gemini"].launch_argv(own)[0] == "/opt/gemini"
