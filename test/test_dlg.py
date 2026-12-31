"""DLG section — dialog-guard + stale-pane (TEST_SPEC §31; USER allowlist rule 2026-07-28).

DATA-DESTROYING bug: classify() called any pane containing the prompt glyph idle, so send
C-u-cleared queued/half-typed input and typed INTO footer-style dialogs — where
Enter selects the highlighted default ('Resume from summary' = silent permanent
compaction). Fix: 'idle' = proof of readiness (EMPTY prompt row, incl. in-box
continuation rows); non-empty prompt = 'input_busy'; 'enter to confirm' joins
the dialog ladder (NEVER bare 'esc to cancel' — that is agy's busy marker).

STALE-PANE fold: dialogs are SPATIAL (bottom-scoped — a dialog above the last
prompt row is dismissed history); error states (needs_login/usage_capped/
rate_limited) are TIME-gated instead (transcripts.time_gate_error): an error
marker counts only if the transcript's last error-shaped record POSTDATES the
mapping's started_at — a replayed pre-start error is history; no proof =
conservative refuse. Send AND monitor share the ONE gate. Plus the live-layout
pin: claude's status footer carries the busy marker while cooking ('… · esc to
interrupt · …'), so the footer is skipped for input/dialog purposes but NOT
blanket-skipped for the busy check (the ccdb635 regression).

All sandboxed; no real session is ever touched and no real dialog is ever
answered.
"""

import json
import os
import time
from datetime import datetime, timezone

import pytest

from cct import engines as engines_mod
from cct.engines import classify, input_line_text
from cct.transcripts import time_gate_error

pytestmark = pytest.mark.integration

FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · gh auth login for PR status · esc…"

# ── real dialog texts: the three that PASS today ───────────────────────────
DLG_PERMISSION = """\
 Do you want to make this edit to config.py?
 ❯ 1. Yes
   2. Yes, allow all edits during this session (shift+tab)
   3. No, and tell Claude what to do differently (esc)
"""
DLG_EXITPLAN = """\
 Would you like to proceed?
 ❯ 1. Yes, and auto-accept edits
   2. Yes, and manually approve edits
   3. No, keep planning
"""
DLG_TRUST_FOLDER = """\
 Do you trust the files in this folder?
 /home/user/Agent/some-repo
 ❯ 1. Yes, proceed
   2. No, exit
"""
# ── the three that FAIL today (footer-style: 'Enter to confirm') ───────────
DLG_QUESTIONNAIRE = """\
 Auth method
 How should we handle authentication for the new service?
 ❯ 1. OAuth flow (Recommended)
   2. Static API keys
   3. Other
 Enter to confirm · Esc to cancel
"""
# UPDATED 2026-08-27 from the shipped binary (2.1.247) + a field capture. The previous
# fixture read "Continue this conversation? / Resume from summary / Start a fresh session"
# and described a dialog that DOES NOT EXIST: the real picker has THREE options with
# different labels and a usage-cost preamble. Nothing caught it because the guard only ever
# needed one marker to fire — the fixture was right about the VERDICT and wrong about the
# dialog, which is precisely the shape DIALOG-CORPUS exists to catch, and it would have been
# the thing AUTO-RESUME was built against.
DLG_RESUME = """\
 This session is 21d 4h old and 187k tokens.
 Resuming the full session will consume a substantial portion of your usage limits.
 We recommend resuming from a summary.
 ❯ 1. Resume from summary (recommended)
   2. Resume full session as-is
   3. Don't ask me again
 Enter to confirm · Esc to cancel
"""
DLG_MCP_TRUST = """\
 New MCP server detected: playwright
 ❯ Use this and all future MCP servers in this project
   Use this MCP server only
   Don't use this MCP server
 Enter to confirm · Esc to cancel
"""
ALL_DIALOGS = {
    "permission": DLG_PERMISSION,
    "exitplan": DLG_EXITPLAN,
    "trust-folder": DLG_TRUST_FOLDER,
    "questionnaire": DLG_QUESTIONNAIRE,
    "resume-from-summary": DLG_RESUME,
    "mcp-trust": DLG_MCP_TRUST,
}

# ── prompt-state fixtures ──────────────────────────────────────────────────
PANE_EMPTY_PROMPT = "─────────────\n ❯ \n─────────────\n" + FOOTER
PANE_QUEUED = "─────────────\n ❯ Press up to edit queued messages\n─────────────\n" + FOOTER
PANE_HALF_TYPED = "─────────────\n ❯ fix the flaky test in\n─────────────\n" + FOOTER
PANE_COOKING = " ❯ \n· Cooking… (esc to interrupt)\n"
PANE_AGY_GENERATING = " some output streaming\n ⚡ Generating\n esc to cancel\n"

# ── LIVE-layout fixtures (captured read-only from real claude panes,
# 2026-07-30): the busy marker rides the STATUS FOOTER while cooking; the
# spinner row carries no marker; the input box top border embeds the session
# name; an IDE-attach '⧉' row can sit below the footer. ─────────────────────
FOOTER_COOKING = (
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · gh auth login for PR "
    "status · esc to interrupt · ← 6 …"
)
PANE_LIVE_COOKING = (
    "✽ Scampering… (4m 53s · ↓ 17.0k tokens · thought for 29s)\n"
    "───────────────────────────── cctt-live ──\n"
    " ❯ \n"
    "──────────────────────────────────────────\n" + FOOTER_COOKING
)
PANE_LIVE_IDLE = (
    "───────────────────────────── cctt-live ──\n"
    " ❯ \n"
    "──────────────────────────────────────────\n" + FOOTER + "\n  ⧉  aw_matrix_dashboard"
)
PANE_LIVE_DRAFT = (
    "───────────────────────────── cctt-live ──\n"
    " ❯ Read the new specs once they're done\n"
    "──────────────────────────────────────────\n" + FOOTER
)
PANE_WRAPPED_DRAFT = (
    "─────────────\n ❯ a very long draft that\nwraps onto the next row\n─────────────\n" + FOOTER
)
PANE_401 = (
    "Invalid authentication credentials · Please run /login\n"
    "─────────────\n ❯ \n─────────────\n" + FOOTER
)


# ── [U] the classify matrix ────────────────────────────────────────────────


@pytest.mark.parametrize("label", sorted(ALL_DIALOGS))
def test_dlg_01_all_six_dialogs_classify_blocked(label):
    # the 3 legacy forms AND the 3 footer-style forms (missed today) -> blocked
    assert classify("claude", ALL_DIALOGS[label]) == "blocked", label


def test_dlg_02_prompt_state_arms():
    # READY-AND-EMPTY is the ONLY idle; text on the prompt row = input_busy;
    # the ⏵⏵ status footer never shadows the verdict.
    assert classify("claude", PANE_EMPTY_PROMPT) == "idle"
    assert classify("claude", PANE_QUEUED) == "input_busy"
    assert classify("claude", PANE_HALF_TYPED) == "input_busy"
    assert classify("claude", PANE_COOKING) == "cooking"


def test_dlg_03_agy_generating_is_cooking_never_blocked():
    # REGRESSION GUARD: 'esc to cancel' is agy's BUSY marker; the blocked
    # ladder must not swallow a generating agy (bare 'esc to cancel' must
    # never be a blocked marker — only the full dialog footer via 'enter to
    # confirm' blocks).
    state = classify("agy", PANE_AGY_GENERATING)
    assert state == "cooking"
    assert state != "blocked"


def test_dlg_04_non_prompt_engines_keep_plain_ready(iso):
    # codex/opencode/agy ready markers are status hints, not input rows — text
    # around them must NOT manufacture input_busy.
    # CODEX-BUSY: still "idle", but by a DIFFERENT mechanism, and the distinction matters
    # because this line used to document "Tip: is codex's ready marker". It is not: a lone
    # Tip row now matches no prompt row at all and reaches the no-prompt fall-through,
    # which is idle when nothing says otherwise. A test that keeps passing for a new
    # reason is the kind that silently stops pinning what its name claims.
    assert classify("codex", " Tip: use /help for commands\n") == "idle"
    assert classify("codex", "› Ask Codex to do anything\n") == "idle"  # the real ready row
    assert classify("agy", " ? for shortcuts\n") == "idle"


def test_dlg_09_live_layout_footer_busy_marker_is_cooking():
    # LIVE-LAYOUT PIN (ccdb635 regression): current claude puts 'esc to
    # interrupt' on the STATUS FOOTER while cooking and the spinner row has no
    # marker. Blanket-skipping the footer classified a cooking pane 'idle' ->
    # C-u + type + RE-TYPE into a mid-turn session (double-queue). The footer
    # is skipped for input/dialog purposes but its busy marker MUST count.
    assert classify("claude", PANE_LIVE_COOKING) == "cooking"
    # and the same footer WITHOUT the marker stays stateless
    assert classify("claude", PANE_LIVE_IDLE) == "idle"


def test_dlg_10_live_layout_ancillary_rows_never_input():
    # The '⧉' IDE row below the footer and the session name embedded in the
    # box top border are NOT input-line content.
    assert classify("claude", PANE_LIVE_IDLE) == "idle"
    assert input_line_text("claude", PANE_LIVE_IDLE) == ""
    assert classify("claude", PANE_LIVE_DRAFT) == "input_busy"
    assert input_line_text("claude", PANE_LIVE_DRAFT) == "Read the new specs once they're done"


def test_dlg_11_dialog_is_spatial_history_above_prompt():
    # STALE-PANE (dialog half): a dialog marker ABOVE the last prompt row is
    # dismissed history -> idle; the same dialog AT the bottom = blocked
    # (DLG-01 pins the bottom case for all six forms).
    dismissed = DLG_RESUME + "─────\n ❯ \n─────\n" + FOOTER
    assert classify("claude", dismissed) == "idle"
    assert classify("claude", DLG_RESUME) == "blocked"


def test_dlg_12_wrapped_draft_continuation_rows_are_input():
    # 'empty input line' includes in-box continuation rows: a wrapped draft
    # whose prompt row spills onto following rows is input_busy, and the whole
    # visible content is readable (R2's comparison source).
    assert classify("claude", PANE_WRAPPED_DRAFT) == "input_busy"
    assert input_line_text("claude", PANE_WRAPPED_DRAFT) == (
        "a very long draft that wraps onto the next row"
    )
    # no visible prompt row -> None (cannot see one), never '' (empty)
    assert input_line_text("claude", "some scrolling output\nno prompt\n") is None
    assert input_line_text("codex", " Tip: anything\n") is None


# ── [I] keystone: the send path never types into a dialog / over input ─────


def _static_target(iso, suffix, pane_text, engine="claude"):
    """A LIVE session rendering pane_text verbatim + a mapping naming it `engine`."""
    name = iso.name(suffix)
    fx = os.path.join(iso.state_dir, f"{suffix}.pane")
    with open(fx, "w", encoding="utf-8") as fh:
        fh.write(pane_text)
    iso.raw_session(name, f"cat {fx}; sleep 300")
    iso.write_mapping(name, uuid="33333333-3333-4333-8333-333333333333", engine=engine)
    from conftest import wait_for

    wait_for(lambda: pane_text.splitlines()[0].strip() in iso.pane_text(name), desc="pane painted")
    return name


FAST = {"CCT_SEND_SETTLE_TIMEOUT": "3", "CCT_SEND_TOTAL_TIMEOUT": "6", "CCT_SEND_MAX_ATTEMPTS": "2"}


def test_dlg_05_keystone_resume_dialog_refused_pane_untouched(iso):
    # (a) resume dialog up -> send REFUSES rc2, and the pane is BYTE-IDENTICAL:
    # no C-u, no text, no Enter — the compaction trigger never fires.
    #
    # SCOPED TO auto-resume OFF (§43). With the knob ON — its default — the send path is
    # ORDERED to answer this one dialog, and proving a picker is live costs one probe
    # keystroke, so byte-identity cannot survive and should not: that is the feature. The
    # keystone still says what it always said, for every dialog a human must answer, which is
    # every dialog when auto-resume is off and every dialog but this one when it is on. The
    # ON case is AR-10b below: still refused, still nothing confirmed.
    name = _static_target(iso, "dlgresume", DLG_RESUME)
    before = iso.pane_snapshot(name)
    r = iso.run("send", name, "please do not compact me", env={**FAST, "CCT_AUTO_RESUME": "off"})
    assert r.returncode == 2 and "dialog" in r.stderr
    assert iso.pane_snapshot(name) == before  # byte-identical
    assert "please do not compact me" not in iso.pane_text(name)
    assert [ln for ln in iso.bus_lines() if '"kind": "send"' in ln] == []


def test_dlg_06_keystone_queued_text_waits_then_fails_explicit(iso):
    # (b) the queued-messages placeholder -> send WAITS (settle window, not an
    # instant refusal), then fails EXPLICITLY with nothing typed. The queue is
    # NEITHER a human draft NOR a stale remnant (fixture-Q conservative arm):
    # C-u must never gamble with claude's mid-turn queue, so this refuses even
    # DETACHED — unlike a plain detached remnant (HTY-04/05 C-u+deliver).
    name = _static_target(iso, "dlgqueue", PANE_QUEUED)
    before = iso.pane_snapshot(name)
    t0 = time.time()
    # CCT_SEND_WAIT_IDLE=1: the pre-M18 behaviour (the default now queues into it, see test_bfq)
    r = iso.run(
        "send",
        name,
        "would overwrite the queue",
        env={**FAST, "CCT_SEND_WAIT_IDLE": "1"},
        timeout=30,
    )
    elapsed = time.time() - t0
    assert r.returncode == 3
    assert "input line busy" in r.stderr and "queued messages" in r.stderr  # explicit, never silent
    assert elapsed >= 2.5  # it WAITED for the input to clear (settle window)
    assert iso.pane_snapshot(name) == before  # byte-identical: no C-u, no text
    assert [ln for ln in iso.bus_lines() if '"kind": "send"' in ln] == []


def test_dlg_08_monitor_shows_input_busy_not_idle(iso):
    # monitor surfaces the new state (and the reaper arm keys off idle, so an
    # input_busy session is structurally un-reapable).
    name = _static_target(iso, "dlgmon", PANE_QUEUED)
    r = iso.run("monitor", "--once", env={"CCT_REAP": "off"}, check=0, timeout=40)
    line = next(ln for ln in (r.stdout + r.stderr).splitlines() if name in ln)
    assert "input_busy" in line


# ── [STL] stale-pane: error states are TIME-gated, never spatial ────────────

UUID_STL = "44444444-4444-4444-8444-444444444444"


def _iso_z(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_error_transcript(iso, uuid, err_epoch):
    """A transcript whose last error-shaped record has the given timestamp."""
    p = iso.transcript_path(iso.agent_root, uuid)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "session-start", "cwd": iso.agent_root}) + "\n")
        fh.write(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "timestamp": _iso_z(err_epoch),
                    "message": {"role": "assistant", "content": "API error (synthetic)"},
                }
            )
            + "\n"
        )
    return p


def test_stl_01_replayed_error_predating_start_proceeds(iso):
    # A resumed pane REPLAYS the old 401 above a fresh prompt. The transcript's
    # error record PREDATES started_at -> history -> send proceeds past the
    # error ladder (it is NOT refused as needs_login).
    now = time.time()
    name = _static_target(iso, "stlreplay", PANE_401)
    iso.write_mapping(name, uuid=UUID_STL, started_at=int(now))
    _seed_error_transcript(iso, UUID_STL, now - 3600)
    r = iso.run("send", name, "hello after resume", env=FAST, timeout=30)
    assert r.returncode != 4 and "needs_login" not in r.stderr
    # the crisp gate-level assert (same cfg the CLI ran under)
    m = iso.read_mapping(name)
    assert time_gate_error(iso.cfg, m, "claude", "needs_login", PANE_401) == "idle"


def test_stl_02_fresh_error_postdating_start_refuses(iso):
    # The error record POSTDATES started_at -> a live dead agent -> refuse
    # loud, nothing typed (spatial scoping here would feed a 401-looping
    # session and silently eat the message — worse than refusing forever).
    now = time.time()
    name = _static_target(iso, "stlfresh", PANE_401)
    iso.write_mapping(name, uuid=UUID_STL, started_at=int(now - 100))
    _seed_error_transcript(iso, UUID_STL, now)
    before = iso.pane_snapshot(name)
    r = iso.run("send", name, "should be refused", env=FAST, timeout=30)
    assert r.returncode == 4 and "needs_login" in r.stderr
    assert iso.pane_snapshot(name) == before  # byte-identical: nothing typed
    assert [ln for ln in iso.bus_lines() if '"kind": "send"' in ln] == []


def test_stl_03_no_proof_is_conservative_refuse(iso):
    # Transcript unavailable / no started_at / no error-shaped record: cannot
    # prove the error is replayed -> keep refusing (never feed a dead agent).
    cfg = iso.cfg
    m_no_jf = {"uuid": UUID_STL, "started_at": int(time.time())}  # no file on disk
    assert time_gate_error(cfg, m_no_jf, "claude", "needs_login", PANE_401) == "needs_login"
    assert time_gate_error(cfg, {}, "claude", "needs_login", PANE_401) == "needs_login"
    p = _seed_error_transcript(iso, UUID_STL, time.time() - 3600)
    m = {"uuid": UUID_STL, "started_at": 0}  # no baseline
    assert time_gate_error(cfg, m, "claude", "needs_login", PANE_401) == "needs_login"
    # error-record-free transcript (what a real fresh 401 looks like before the
    # flush, and what dummy LOGIN401 writes): unprovable -> refuse
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "session-start", "cwd": iso.agent_root}) + "\n")
    m = {"uuid": UUID_STL, "started_at": int(time.time())}
    assert time_gate_error(cfg, m, "claude", "needs_login", PANE_401) == "needs_login"


def test_stl_04_all_three_error_states_gate_uniformly(iso):
    # needs_login + usage_capped + rate_limited: ONE mechanism, all three.
    # Replayed -> the underlying bottom-row state; fresh (ts == started_at
    # boundary included) -> kept.
    cfg = iso.cfg
    now = time.time()
    _seed_error_transcript(iso, UUID_STL, now - 3600)
    old = {"uuid": UUID_STL, "started_at": int(now)}
    for state, marker in (
        ("needs_login", "Please run /login"),
        ("usage_capped", "Usage limit reached"),
        ("rate_limited", "We are temporarily limiting requests"),
    ):
        tail = marker + "\n─────\n ❯ \n─────\n" + FOOTER
        assert time_gate_error(cfg, old, "claude", state, tail) == "idle", state
    _seed_error_transcript(iso, UUID_STL, now)  # ts == started_at -> NOT older -> fresh
    for state in ("needs_login", "usage_capped", "rate_limited"):
        assert time_gate_error(cfg, old, "claude", state, PANE_401) == state, state
    # non-error states pass through untouched
    assert time_gate_error(cfg, old, "claude", "cooking", PANE_LIVE_COOKING) == "cooking"


def test_stl_05_monitor_same_gate_kills_replayed_401_alarm(iso):
    # The monitor calls the SAME gate: a replayed pre-start 401 must NOT page
    # the human channel; a fresh one still must.
    now = time.time()
    name = _static_target(iso, "stlmon", PANE_401)
    iso.write_mapping(name, uuid=UUID_STL, started_at=int(now))
    _seed_error_transcript(iso, UUID_STL, now - 3600)
    r = iso.run("monitor", "--once", env={"CCT_REAP": "off"}, check=0, timeout=40)
    line = next(ln for ln in (r.stdout + r.stderr).splitlines() if name in ln)
    assert "needs_login" not in line and "idle" in line
    assert [ln for ln in iso.bus_lines() if '"kind": "dm"' in ln] == []  # no false alarm
    _seed_error_transcript(iso, UUID_STL, now + 3600)  # now a FRESH error postdates start
    r = iso.run("monitor", "--once", env={"CCT_REAP": "off"}, check=0, timeout=40)
    line = next(ln for ln in (r.stdout + r.stderr).splitlines() if name in ln)
    assert "needs_login" in line
    alerts = [ln for ln in iso.bus_lines() if '"kind": "dm"' in ln]
    assert len(alerts) == 1 and "LOGIN NEEDED" in alerts[0]


def test_stl_06_codex_rollout_un_caps_only_on_a_completed_turn(iso):
    # G16 (S6), CONSERVATIVE: whether a live codex usage cap writes a rollout record is
    # UNVERIFIED (no real capture exists; S8's live harness will confirm), so an old failed
    # turn ALONE must not un-cap a pane still showing the banner (it may be capped RIGHT NOW,
    # writing nothing). The un-cap needs positive evidence: a turn that COMPLETED after the
    # newest error. A fresh error still refuses, and no record at all proves nothing (never
    # feed a dead agent).
    now = time.time()
    tail = "Usage limit reached\nChoose an option below\n ❯ \n"

    def ev(ts, **payload):
        return json.dumps({"type": "event_msg", "timestamp": _iso_z(ts), "payload": payload})

    # replayed: an old cap, then a turn that ran to completion after it -> the banner is history
    uuid_ok, rollout_ok = iso.seed_codex(iso.agent_root)
    with open(rollout_ok, "a", encoding="utf-8") as fh:
        fh.write(
            ev(now - 7200, type="task_complete", error={"message": "Usage limit reached"}) + "\n"
        )
        fh.write(ev(now - 3600, type="task_complete", last_agent_message="all done") + "\n")
    ok = {"uuid": uuid_ok, "engine": "codex", "started_at": int(now)}
    assert time_gate_error(iso.cfg, ok, "codex", "usage_capped", tail) == "idle"

    # an old error with NOTHING completed after it: the banner may be a live cap -> keep it
    uuid_lone, rollout_lone = iso.seed_codex(iso.agent_root)
    with open(rollout_lone, "a", encoding="utf-8") as fh:
        fh.write(
            ev(now - 3600, type="task_complete", error={"message": "Usage limit reached"}) + "\n"
        )
    lone = {"uuid": uuid_lone, "engine": "codex", "started_at": int(now)}
    assert time_gate_error(iso.cfg, lone, "codex", "usage_capped", tail) == "usage_capped"

    # a completed turn OLDER than the error is not evidence either
    uuid_stale, rollout_stale = iso.seed_codex(iso.agent_root)
    with open(rollout_stale, "a", encoding="utf-8") as fh:
        fh.write(ev(now - 7200, type="task_complete", last_agent_message="old ok") + "\n")
        fh.write(
            ev(now - 3600, type="task_complete", error={"message": "Usage limit reached"}) + "\n"
        )
    stale = {"uuid": uuid_stale, "engine": "codex", "started_at": int(now)}
    assert time_gate_error(iso.cfg, stale, "codex", "usage_capped", tail) == "usage_capped"

    # a fresh error (postdating started_at) still refuses
    fresh = {"uuid": uuid_ok, "engine": "codex", "started_at": int(now - 10800)}
    assert time_gate_error(iso.cfg, fresh, "codex", "usage_capped", tail) == "usage_capped"

    # no error-shaped record at all: cannot prove replay -> keep
    uuid_clean, _ = iso.seed_codex(iso.agent_root)
    unprovable = {"uuid": uuid_clean, "engine": "codex", "started_at": int(now)}
    assert time_gate_error(iso.cfg, unprovable, "codex", "usage_capped", tail) == "usage_capped"


# ── CDX — codex busy misread (synthetic panes in codex-cli 0.162.1 shapes) ───
def _capture(section):
    """One pane from test/fixtures/codex-busy-misread.txt.

    The text is made up; the row order, glyphs, indents and engine rows are those measured on real
    panes, because two of the three traps here are invisible to anyone writing the pattern from the
    error message alone.
    """
    import pathlib

    body = pathlib.Path(__file__).parent.joinpath("fixtures/codex-busy-misread.txt").read_text()
    block = body.split(f"## {section}")[1].split("\n##")[0]
    rows = [ln for ln in block.splitlines()[1:] if ln.strip()]
    return "\n".join(rows) + "\n"


def test_cdx_01_a_busy_codex_pane_is_cooking_not_idle():
    """THE DEFECT: 15 of 16 BUSY codex workers read 'idle' in cct top (measured on host-b).

    codex's ready_marker was 'Tip:', and codex 0.162.1 paints '└ Tip: ...' DIRECTLY BELOW
    '◦ Working (39m 39s • esc to interrupt)'. The bottom-up scan hit the tip row, returned idle,
    and never reached the turn row above it. Correlation was exact: all 15 misreads had a Tip row;
    the one correct read had none.

    Everything downstream of this classifier believed it: `cct top` showed plain idle, the
    producer's heartbeat kept firing ticks into mid-turn sessions, and `send` would have taken the
    idle path into a cooking pane. A busy-target feature built on a reading that is wrong 94% of
    the time cannot work, which is why this jumped the queue ahead of busy --fast.
    FIX-REVERT: ready_marker back to 'Tip:' -> this capture reads idle -> RED.
    """
    assert classify("codex", _capture("BUSY")) == "cooking"


def test_cdx_01b_an_idle_codex_pane_is_still_idle():
    """THE OTHER DIRECTION, and it is why 'Tip:' was wrong twice over.

    An IDLE codex pane carries NO Tip row at all, so the old marker was not even a reliable
    readiness signal — and the row it does carry is past tense: 'Worked for 5s • 8:16 PM'. That
    string contains 'Work', so a cooking test keyed on the word rather than on 'Working (' with
    its paren would read a pane that JUST FINISHED as busy: the same two-directional mistake in
    the other direction. The prompt row is what both states share, which is what makes it the
    right ready marker.
    WHAT ACTUALLY KEEPS THIS CAPTURE IDLE, stated correctly because my first draft of this
    docstring claimed a mechanism the code does not have (a "Working (" paren match): the window
    check keys on the engine's busy marker, `esc to interrupt`, and the idle capture's
    'Worked for 5s • 8:16 PM' carries no interrupt hint. The paren would matter to a future
    implementation that keyed on the word "Working"; this one never looks at it.
    FIX-REVERT: widen the window match to the bare word "work" -> this capture reads cooking.
    """
    assert classify("codex", _capture("IDLE")) == "idle"


# ── CQD — codex queued-message block hides the turn row (real captures, same fleet) ──────────
def test_cqd_01_a_queued_message_block_cannot_hide_the_running_turn():
    """THE FOLLOW-UP DEFECT: after 7443f52 deployed, 21 of 22 live codex panes read correctly and
    ONE still read busy-as-idle. Not the marker this time — the WINDOW.

    codex paints a pending-submission block BETWEEN the turn row and the prompt: a 'Messages to
    be submitted after next tool call' header plus one indented '↳ [from <agent>]' row per queued
    message, each wrapping over several more. With 4 messages queued, the turn row sat 17
    non-blank rows above the prompt, so all 6 rows of the window were queued text and the
    '◦ Compacting context (8m 28s • esc to interrupt)' row was never consulted. The session read
    idle while it was compacting, and the producer's heartbeat kept firing ticks into it.

    THE BUDGET IS SPENT ON NON-INDENTED ROWS, which is what makes a block of ANY height
    traversable while the search stays BOUNDED — the bound is what stops a transcript that merely
    quotes 'esc to interrupt' from outranking a ready prompt, which is the per-row discipline the
    rest of this ladder is built on. Measured: no 'esc to interrupt' row in 31 captures is
    indented, because codex renders every turn-state row at column 0.

    FIX-REVERT: drop the indented-row skip -> this capture reads idle -> RED.
    """
    assert classify("codex", _capture("QUEUED-PRODUCER")) == "cooking"


def test_cqd_01b_a_second_capture_with_a_shorter_queue_also_reads_cooking():
    """A DIFFERENT SESSION AND A DIFFERENT QUEUE DEPTH, so the rule is not fitted to one capture.

    perf had 2 messages queued and its turn row 9 non-blank rows up — still outside the 6-row
    window, so the deployed build misread it too, but at a depth where simply widening the window
    to some larger constant would have 'fixed' it while leaving producer's 17 broken. Two
    instances at different depths are what distinguish a structural rule from a tuned number.
    """
    assert classify("codex", _capture("QUEUED-PERF")) == "cooking"


def test_cqd_02_a_consumed_message_is_not_evidence_of_a_running_turn():
    """THE REJECTED FIX, pinned so nobody re-adopts it. 'Treat a [from ...] block as cooking' was
    the simpler-looking option and it is WRONG.

    A CONSUMED message renders a U+203A-prefixed '[from <agent>]' row -- the same glyph as the
    prompt, at column 0,
    with no submit header — and sits in history on a perfectly idle pane. 3 of the 22 panes
    captured were idle and carried one, so that rule would have turned 3 panes falsely busy to
    fix 1. The error is not symmetric either: a false 'cooking' makes `send` wait out its entire
    timeout against a pane that was ready the whole time, and blocks the titler besides.

    FIX-REVERT: treat any '[from' row above the prompt as cooking -> this capture reads cooking.
    """
    assert classify("codex", _capture("CONSUMED-IDLE")) == "idle"


def test_cqd_02b_a_provably_finished_pane_carrying_a_delivered_message_is_idle():
    """The second negative control, which answers the architect's own caveat about the first.

    CONSUMED-IDLE has no status row at all, so it is 'probably idle but could be a turn that had
    not painted its status row yet'. This one carries a past-tense 'Worked for 8m 16s • 9:16 PM'
    row, so the turn is PROVABLY over -- and it still carries a consumed '[from ...]' message.
    An ambiguous negative control plus an unambiguous one is worth more than either alone.
    """
    assert classify("codex", _capture("DELIVERED-IDLE")) == "idle"


def test_cqd_03_a_pane_that_is_only_a_prompt_row_has_no_rows_to_search():
    """The zero-iteration edge: the prompt is the first row, so there is nothing above it to walk.
    A fresh codex pane that has painted its prompt and nothing else is exactly this shape, and it
    must read idle rather than fall through to the no-prompt-at-all tail of the ladder."""
    assert classify("codex", "› Ask Codex to do anything\n") == "idle"


def test_cqd_04_the_walk_budget_is_spent_only_on_rows_that_could_carry_a_marker():
    """The budget is per NON-INDENTED, NON-BLANK row, and the second half is a contract the
    helper must keep ITSELF rather than inherit from its caller.

    `classify` filters blanks out of `rows` before building the window, so a blank row never
    reaches the walk on the live path — measured, producer and perf both resolve at depth 1
    through `classify`. But a bound that is correct only because of what its single caller
    happens to do is correct by coincidence, and `"".isspace()` is False, so the indent test
    does NOT cover a blank row. Six blanks would have eaten the whole budget and lost the turn
    row sitting right above them.

    A blank row cannot carry a marker, so skipping it can only ever help: this widens what the
    walk can see without widening what the bound protects against.
    """
    rows = ["◦ working (1s • esc to interrupt)", "", "", "", "", "", "", "› ask codex"]
    window = engines_mod._turn_window(rows, 7)
    assert any("esc to interrupt" in r for r in window)  # the blanks cost no budget
    assert "" not in window  # and never enter the window at all


# ── rc2 false positive (2026-11-30 05:51): a busy pane QUOTING a marker is not blocked ─────────
COOKING_FOOTER = " ❯ \n  ⏵⏵ bypass permissions on · esc to interrupt"


def test_dlg_20_quoted_dialog_text_on_a_cooking_pane_is_not_a_dialog():
    quoted = "the reply lists:\n  1. Yes it works\nand says press Enter to confirm\n"
    assert engines_mod.classify("claude", quoted + COOKING_FOOTER) == "cooking"
    assert engines_mod.tail_kind("claude", quoted) == "none"
    assert engines_mod.dialog_row("  1. yes it works") == ""
    assert engines_mod.dialog_row("see: enter to confirm") == ""


def test_dlg_21_the_selected_row_and_the_footer_are_the_dialog():
    assert engines_mod.dialog_row(" ❯ 1. yes") == "1. yes"
    assert engines_mod.dialog_row("│ › 1. yes, proceed (y)") == "1. yes"
    assert engines_mod.dialog_row(" enter to confirm · esc to cancel") == "enter to confirm"
    # the cursor moved off the first option: the selected later row carries the dialog
    assert engines_mod.dialog_row(" ❯ 2. no, and tell claude") == "2. no"
    assert engines_mod.classify("claude", "ok?\n   1. Yes\n ❯ 2. No\n") == "blocked"
    assert engines_mod.dialog_row(" ❯ 2. a draft the human typed") == ""


def test_dlg_22_cap_and_rate_markers_are_ignored_while_cooking_but_kept_when_not():
    said = "● the log says: API Error: overloaded, rate limited, usage limit reached\n"
    assert (
        engines_mod.classify(
            "claude", said + "✻ Thinking… (2s · esc to interrupt)\n" + COOKING_FOOTER
        )
        == "cooking"
    )
    assert (
        engines_mod.tail_kind(
            "claude", said + "✻ Thinking… (2s · esc to interrupt)\n" + COOKING_FOOTER
        )
        == "prompt"
    )
    assert engines_mod.classify("claude", "usage limit reached\n ❯ \n") == "usage_capped"
    assert engines_mod.classify("claude", "API Error: overloaded\n ❯ \n") == "rate_limited"
    assert engines_mod.tail_kind("claude", "API Error: overloaded\n ❯ \n") == "rate"
    # login is never excused by busy
    assert engines_mod.classify("claude", "please run /login\n" + COOKING_FOOTER) == "needs_login"


def test_dlg_23_the_refusal_names_the_matched_marker():
    mm = engines_mod.matched_marker
    assert mm("ok?\n ❯ 1. Yes\n   2. No\n", "blocked") == "1. yes"
    assert mm("Continue\n Enter to confirm · Esc", "blocked") == "enter to confirm"
    assert mm("x\nAPI Error: overloaded", "rate_limited") == "api error: overloaded"
    assert mm("usage limit reached", "usage_capped") == "usage limit reached"
    assert mm("please run /login", "needs_login") == "please run /login"
    assert mm("nothing", "blocked") == "" and mm("x", "idle") == ""


def test_dlg_24_a_lost_connection_is_not_a_rate_limit_and_the_pane_takes_the_resend():
    """hx-tetris-m37b 2026-12-07: `API Error: Connection lost mid-response` blocked every send."""
    lost = "∷ API Error: Connection lost mid-response. Resend your message to try again.\n ❯ \n"
    assert engines_mod.classify("claude", lost) == "idle"
    assert engines_mod.tail_kind("claude", lost) == "prompt"
    assert engines_mod.matched_marker(lost, "rate_limited") == ""
    # the real thing is untouched: an overloaded API and the explicit rate wording still block
    assert engines_mod.classify("claude", "API Error: overloaded\n ❯ \n") == "rate_limited"
    rate = "temporarily limiting requests\n ❯ \n"
    assert engines_mod.classify("claude", rate) == "rate_limited"
    # both on screen: the rate wording still wins
    assert engines_mod.classify("claude", "connection lost\n" + rate) == "rate_limited"
    assert (
        engines_mod.matched_marker("API Error: overloaded", "rate_limited")
        == "api error: overloaded"
    )


def test_dlg_24b_a_transient_api_error_at_an_idle_prompt_is_not_a_rate_limit():
    """B8: a 500 / a timed-out request left in the tail is not a rate state: the pane is an idle
    prompt and deliverable. Only overloaded / 429 / 529 are."""
    for err in ("API Error: 500 Internal server error", "API Error: Request timed out"):
        assert engines_mod.classify("claude", err + "\n ❯ \n") == "idle", err
    for err in ("API Error: 529 overloaded_error", "API Error: 429 Too many requests"):
        assert engines_mod.classify("claude", err + "\n ❯ \n") == "rate_limited", err


# ── S4: a codex / opencode COMPOSER holds a human draft (ENGINE-PARITY G5) ───────────────────
# Both engines counted as "nothing to protect", so a send C-u'd and typed over the human's
# half-typed line. These are the end-to-end half: the refusal PLUS a byte-identical pane.
def _fixture(name, where=None):
    """A fixture's pane text (its `# ` header lines are comments, not screen)."""
    here = os.path.dirname(os.path.abspath(__file__))
    base = where or os.path.join(here, "fixtures")
    with open(os.path.join(base, name), encoding="utf-8") as fh:
        return "".join(ln for ln in fh if not ln.startswith("# "))


@pytest.mark.parametrize(
    ("suffix", "engine", "fixture", "where"),
    [
        ("cdxdraft", "codex", "codex-draft.txt", None),
        # r1 finding 1: the SAME protection for a draft that starts with a numbered item
        ("cdxnum", "codex", "codex-draft-numbered.txt", None),
        ("ocdraft", "opencode", "opencode-draft.txt", None),
    ],
)
def test_dlg_25_a_draft_on_a_codex_or_opencode_composer_is_refused_untouched(
    iso, suffix, engine, fixture, where
):
    """The human's own text stays; nothing is typed, nothing is cleared."""
    here = os.path.dirname(os.path.abspath(__file__))
    pane = _fixture(fixture, os.path.join(here, where) if where else None)
    name = _static_target(iso, suffix, pane, engine=engine)
    before = iso.pane_snapshot(name)
    d = iso.run("draft", name)  # read-only: the same sensor the send path uses
    assert "fix the flaky test in test_snd" in d.stdout
    r = iso.run("send", name, "please do not eat my draft", env=FAST)
    # parked, never typed: the refusal is queueable (the outbox retries at the next idle), so the
    # exit code is the unconfirmed one, and the pane is untouched either way.
    assert r.returncode == 5, r.stderr
    assert "nothing was typed" in r.stderr and "text was NOT cleared" in r.stderr
    assert "QUEUED" in r.stderr
    assert iso.pane_snapshot(name) == before  # byte-identical: no C-u, no text, no Enter
    assert "please do not eat my draft" not in iso.pane_text(name)
