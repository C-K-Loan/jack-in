"""HTY section — human-draft integrity (TEST_SPEC §31; DIALOG-GUARD R1/R2/R3).

R1 attached-client discriminator: a live human draft requires an ATTACHED tmux
client. attached + non-empty input line = human draft -> bounded wait, then a
LOUD non-zero refusal — never C-u, never Escape, never paste. detached +
non-empty = stale remnant -> the SND-16c C-u+retype path stays allowed
(exactly-once retry for the detached fleet). R2 verify-before-enter (TOCTOU):
after the paste, the visible input line must end with OUR text or the Enter
never fires. R3: --high and the monitor nudge pass the same gate.

Attach simulation: a genuine `tmux attach` on the ISOLATED test socket, backed
by a pty. Control-mode clients (-C) deliberately do NOT count as a human — the
product discriminates on #{client_control_mode} because cct's own control-
transport send attaches one (counting it would deadlock R1 against ourselves).
All sandboxed; no real session, socket, or human is ever touched.
"""

import json
import os
import threading
import time

import pytest
from conftest import attached, human_clients, wait_for
from test_eao import _copies as arrivals

pytestmark = pytest.mark.integration

FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "3",
    "CCT_SEND_TOTAL_TIMEOUT": "6",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


# ── helpers ─────────────────────────────────────────────────────────────────
def spawn_ready(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", env=env or None, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    return name, iso.read_mapping(name)["uuid"]


def send(iso, *args, env=None, timeout=45, **kw):
    e = dict(FAST_ENV)
    if env:
        e.update(env)
    return iso.run("send", *args, env=e, timeout=timeout, **kw)


def user_count(iso, uuid):
    from cct.transcripts import user_line_count

    p = iso.transcript_path(iso.agent_root, uuid)
    return user_line_count(p) if os.path.exists(p) else 0


def bus_sends(iso):
    return [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]


def type_draft(iso, name, text):
    iso.tmux("send-keys", "-t", f"={name}:", "-l", text)
    wait_for(lambda: text in iso.pane_text(name), desc="draft visible")


def _static_target(iso, suffix, pane_text):
    name = iso.name(suffix)
    fx = os.path.join(iso.state_dir, f"{suffix}.pane")
    with open(fx, "w", encoding="utf-8") as fh:
        fh.write(pane_text)
    iso.raw_session(name, f"cat {fx}; sleep 300")
    iso.write_mapping(name, uuid="33333333-3333-4333-8333-333333333333")
    wait_for(lambda: pane_text.splitlines()[0].strip() in iso.pane_text(name), desc="pane painted")
    return name


# ── R1: attached = human draft, detached = stale remnant ────────────────────
def test_hty_01_attached_draft_refuses_byte_intact(iso):
    # attached + draft at classify -> LOUD non-zero refusal; the draft is
    # BYTE-INTACT (zero C-u, zero paste, zero Enter); sink + bus empty.
    name, uuid = spawn_ready(iso, "htydraft")
    type_draft(iso, name, "half a thought the human is still typing")
    with attached(iso, name):
        before = iso.pane_snapshot(name)
        r = send(iso, name, "must not clobber the draft", timeout=30)
        assert r.returncode == 3
        assert "input line busy" in r.stderr and "human draft" in r.stderr
        assert iso.pane_snapshot(name) == before  # byte-intact draft
    assert arrivals(iso, uuid, "must not clobber") == []
    assert bus_sends(iso) == []


def test_hty_02_draft_cleared_mid_wait_delivers_exactly_once(iso):
    # attached + draft, but the human finishes (clears the line) mid-wait ->
    # the settle loop sees ready-and-empty and delivery completes exactly-once.
    name, uuid = spawn_ready(iso, "htyclear")
    type_draft(iso, name, "draft the human clears")
    with attached(iso, name):
        threading.Timer(1.2, lambda: iso.tmux("send-keys", "-t", f"={name}:", "C-u")).start()
        r = send(iso, name, "lands after the clear", timeout=30)
        assert r.returncode == 0
    a = arrivals(iso, uuid, "lands after the clear")
    assert len(a) == 1  # exactly-once, byte-exact tail
    assert a[0]["text"].endswith("lands after the clear")


def test_hty_03_race_draft_after_paste_no_enter(iso):
    # R2 TOCTOU: input empty at classify; the SND-21-style seam types a human
    # draft AFTER our paste -> the visible tail no longer matches -> NO Enter,
    # NO C-u, non-zero; merged text stays visible; sink + transcript + bus
    # untouched.
    name, uuid = spawn_ready(iso, "htyrace")
    before_turns = user_count(iso, uuid)
    r = send(
        iso,
        name,
        "our message body",
        env={"CCT_TEST_INJECT_DRAFT": "zzhumanracezz", "CCT_SEND_TRANSPORT": "scrape"},
        timeout=30,
    )
    assert r.returncode == 6  # contested: its own code in the send taxonomy
    assert "contested input line" in r.stderr
    assert "zzhumanracezz" in iso.pane_text(name)  # merged text left visible
    assert arrivals(iso, uuid, "our message body") == []  # Enter never fired
    assert user_count(iso, uuid) == before_turns
    assert bus_sends(iso) == []


def test_hty_04_detached_own_remnant_cu_redelivery(iso):
    # SND-16c REGRESSION GUARD under R1: a prior attempt died between type and
    # Enter (SND-20 kill hook) leaving OUR half-ingested remnant, detached ->
    # C-u fires and the retry delivers clean, exactly-once.
    # #99 OBX: the first attempt is no longer LOST. It was journaled before it typed, so the
    # second send replays it FIRST (as its own clean paste, the remnant C-u'd away, never
    # merged into either message) and then delivers its own: two arrivals, one each, in order.
    name, uuid = spawn_ready(iso, "htyremnant")
    r1 = iso.run(
        "send",
        name,
        "first attempt remnant",
        env={**FAST_ENV, "CCT_TEST_SEND_KILL_AFTER": "type", "CCT_SEND_TRANSPORT": "scrape"},
        timeout=20,
    )
    assert r1.returncode != 0  # died between type and Enter
    wait_for(lambda: "first attempt remnant" in iso.pane_text(name), desc="remnant visible")
    r2 = send(iso, name, "second attempt clean", timeout=30)
    assert r2.returncode == 0
    a = arrivals(iso, uuid, "second attempt clean")
    assert len(a) == 1
    assert "first attempt remnant" not in a[0]["text"]  # C-u cleared the remnant
    first = arrivals(iso, uuid, "first attempt remnant")
    assert len(first) == 1  # #99: replayed exactly once, not lost (was: never delivered)
    assert first[0]["text"] == "[from unknown-agent] first attempt remnant"  # clean, unmerged
    assert first[0]["ts"] < a[0]["ts"]  # the orphan lands BEFORE the trigger (open order)


def test_hty_05_detached_foreign_junk_is_refused_never_cleared(iso):
    # M21c (was: C-u clears it): detached + text nothing proves ours -> it may be a human's draft or
    # a popped message, so it is NEVER cleared; rc 3, nothing typed, the text still there.
    name, uuid = spawn_ready(iso, "htyjunk")
    type_draft(iso, name, "xxforeignjunkxx")
    assert human_clients(iso, name) == 0  # genuinely detached
    r = send(iso, name, "clean delivery", timeout=30)
    assert r.returncode == 5  # M21e 1: parked in the outbox (was a final rc 3), never typed now
    assert "cannot prove" in r.stderr and "QUEUED" in r.stderr
    assert arrivals(iso, uuid, "clean delivery") == []
    assert "xxforeignjunkxx" in iso.pane_text(name)


# ── R3: --high and the monitor nudge pass the SAME gate ─────────────────────
def test_hty_06_high_attached_draft_refuses_before_any_key(iso):
    # --high + attached + draft on an idle pane: same refusal, draft intact,
    # no Escape, no C-u (skip_wait must never skip the human-draft gate).
    name, uuid = spawn_ready(iso, "htyhigh")
    type_draft(iso, name, "draft under a high send")
    with attached(iso, name):
        before = iso.pane_snapshot(name)
        r = send(iso, "--high", name, "urgent but not destructive", timeout=30)
        assert r.returncode == 3
        assert "human draft" in r.stderr
        assert iso.pane_snapshot(name) == before
    assert arrivals(iso, uuid, "urgent but not destructive") == []


FOOTER_COOKING = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 6 …"
PANE_COOKING_DRAFT = (
    "✽ Simmering… (12s · ↓ 1.2k tokens)\n"
    "───────────────────────────── cctt-live ──\n"
    " ❯ draft typed while the agent cooks\n"
    "──────────────────────────────────────────\n" + FOOTER_COOKING
)


def test_hty_06b_high_on_a_cooking_draft_refuses_before_any_key(iso):
    # R3 core: --high skips the idle wait on a COOKING pane, never the draft gate:
    # attached + draft refuses before the C-u that would clear it.
    name = _static_target(iso, "htyesc", PANE_COOKING_DRAFT)
    with attached(iso, name):
        before = iso.pane_snapshot(name)
        r = send(iso, "--high", name, "would wipe the draft", timeout=30)
        assert r.returncode == 3
        assert "human draft" in r.stderr
        assert iso.pane_snapshot(name) == before  # no Escape, no C-u, no paste


PANE_RATELIMIT_DRAFT = (
    "We are temporarily limiting requests. Please try again later.\n"
    "───────────────────────────── cctt-live ──\n"
    " ❯ waiting for my human to finish\n"
    "──────────────────────────────────────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 6 …"
)


def test_hty_07_monitor_nudge_attached_draft_refuses(iso):
    # The monitor nudge types keystrokes too: attached + draft -> refuse, ZERO
    # keystrokes (the pane stays byte-identical across both passes).
    name = _static_target(iso, "htynudge", PANE_RATELIMIT_DRAFT)
    with attached(iso, name):
        before = iso.pane_snapshot(name)
        env = {"CCT_REAP": "off"}
        iso.run("monitor", "--auto", "--once", env=env, check=0, timeout=40)  # cnt=1
        r2 = iso.run("monitor", "--auto", "--once", env=env, check=0, timeout=40)  # cnt=2 -> nudge
        out = r2.stdout + r2.stderr
        assert "nudge REFUSED" in out and name in out
        assert iso.pane_snapshot(name) == before  # zero keystrokes


# ── R2-HOTFIX: claude's paste-collapse placeholder is OUR paste, not a contest ──
def test_hty_08_collapsed_paste_delivers(iso):
    # Real claude COLLAPSES multi-line/long pastes into '[Pasted text #N +M
    # lines]' — the read-back can never equal our text, and pre-hotfix R2
    # false-refused every such send (post-deploy regression, reviewer 2026-07-30).
    # DUMMY_PASTE_COLLAPSE reproduces the real input transform (cbreak, echo
    # off, placeholder row): the send must DELIVER byte-exact, exactly-once.
    # FIX-REVERT: drop the bare-placeholder branch in _verify_input_line ->
    # this arm goes RED (rc3 'contested input line').
    name, uuid = spawn_ready(iso, "htycollapse", DUMMY_PASTE_COLLAPSE="1")
    msg = "line one of the long body\nline two\nline three\nline four\nline five"
    r = send(iso, name, msg, timeout=30)
    assert r.returncode == 0
    a = arrivals(iso, uuid, "line five")
    assert len(a) == 1  # exactly-once
    assert a[0]["text"].endswith(msg)  # byte-exact after claude-side expansion
    assert "[Pasted text #" in iso.pane_text(name)  # the collapse really rendered


def test_hty_08b_placeholder_with_foreign_text_still_contests(iso):
    # A human typing during the window renders LITERAL text around the
    # placeholder -> still a CONTEST: no Enter, loud failure (R2's reason to
    # exist survives the hotfix). Unit-level: the pane fixture IS the decision
    # input, so the (a)/(b)/(c) split from the reviewer spec pins directly.
    from cct.errors import CctError
    from cct.messaging import _verify_input_line

    class _Tmux:
        def __init__(self, line):
            self._line = line

        def capture_pane(self, name, scrollback=0):
            return f" ❯ {self._line}\n"

    # (a) bare placeholder (with/without +M, singular/plural) -> deliver
    for ln in ("[Pasted text #47 +4 lines]", "[Pasted text #3]", "[Pasted text #9 +1 line]"):
        _verify_input_line(_Tmux(ln), "t", "claude", "our multi\nline\nbody")
    # (b) placeholder + foreign literal text (either side) -> contested, no Enter
    for ln in ("[Pasted text #7 +2 lines] xy", "zz [Pasted text #7 +2 lines]"):
        with pytest.raises(CctError, match="contested input line"):
            _verify_input_line(_Tmux(ln), "t", "claude", "our multi\nline\nbody")


# ── M21: text left in the box by the ENGINE (a human popAll) is never typed onto ──
PANE_POPPED = (
    "● ok\n"
    "───────────────────────────── cctt-live ──\n"
    " ❯ [from alice] M21 popped back by Up, run me later\n"
    "──────────────────────────────────────────\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle)"
)


def test_hty_22_unattended_foreign_text_parks_every_send_flags_the_pane_and_delivers_once_cleared(
    iso,
):
    """M21e 1: foreign box text on an UNATTENDED pane used to refuse every send forever (final
    rc 3, nothing delivered later, nothing visible). Now each send is PARKED (rc 5 QUEUED), the
    text is never cleared, the pane is FLAGGED once the text has been there across two checks
    that span `boxstuck._AFTER_SECS` (a burst of refusals is not age: the record's first sighting
    is moved back here instead of sleeping two minutes; `cct peek` says so), and once the
    owner clears the line the next send delivers and the flag ends (the monitor replays the
    parked rows at idle, as for the stash path).
    FIX-REVERT: drop `err.queueable = True` -> rc 3 and the parked sends are never delivered.
    """
    name, uuid = spawn_ready(iso, "htypark")
    # a pane that started seconds ago is still SETTLING and its refusals are not counted (580);
    # the real process start cannot be aged from here, so the window is switched off for this run
    iso.env["CCT_TEST_BOXSTUCK_SETTLE"] = "0"
    type_draft(iso, name, "xxforeignjunkxx")
    t_first = time.time()
    for i in range(3):
        r = send(iso, name, f"PARKED-{i}", timeout=30)
        assert r.returncode == 5 and "QUEUED" in r.stderr, (
            f"send {i} rc={r.returncode} {time.time() - t_first:.1f}s after the first\n{r.stderr}"
            f"\npane:\n{iso.pane_text(name)[-1200:]}"
        )
    assert "xxforeignjunkxx" in iso.pane_text(name)  # never cleared
    assert arrivals(iso, uuid, "PARKED-0") == []
    quick = iso.run("peek", name)
    span = time.time() - t_first  # a burst is not age: this must stay under boxstuck._AFTER_SECS
    assert "cannot prove is its own" not in quick.stdout + quick.stderr, (
        f"flagged {span:.1f}s after the first send (flag needs >= 120 s of span)\n{quick.stdout}"
    )
    rec_path = os.path.join(iso.cfg.cct_dir, "box-stuck", f"{name}.json")
    with open(rec_path) as fh:
        rec = json.load(fh)
    rec["first"] -= 200  # the text has been there 200 s: the same record, older first sighting
    with open(rec_path, "w") as fh:
        json.dump(rec, fh)
    p = iso.run("peek", name)
    assert "cannot prove is its own" in p.stdout + p.stderr, (  # the visible flag
        f"record {rec}\npeek:\n{p.stdout}{p.stderr}\npane:\n{iso.pane_text(name)[-1200:]}"
    )
    ob = iso.run("outbox", "--name", name)
    assert (ob.stdout + ob.stderr).count("PARKED-") == 3, ob.stdout + ob.stderr  # all three wait
    iso.tmux("send-keys", "-t", f"={name}:", "C-u")  # the owner clears their line
    wait_for(lambda: "xxforeignjunkxx" not in iso.pane_text(name), desc="line cleared")
    # FIFO per target (W5): the replay types the parked rows first; if the pane is still busy
    # with one of them, AFTER is QUEUED behind the rest (rc 5) rather than overtaking them
    r = send(iso, name, "AFTER", timeout=45)
    assert r.returncode in (0, 5), r.stderr
    wait_for(lambda: len(arrivals(iso, uuid, "AFTER")) == 1, timeout=60, desc="AFTER delivered")
    assert all(len(arrivals(iso, uuid, f"PARKED-{i}")) == 1 for i in range(3))
    assert "cannot prove is its own" not in (iso.run("peek", name).stdout)  # flag ended


@pytest.mark.parametrize("flags", [(), ("--fast",)])
def test_hty_21_popped_text_in_the_box_is_never_glued_in_front_of_the_next_send(iso, flags):
    """M21 (7/7): popAll moves the queued line into the box, cursor at its start, so C-u kills
    nothing and the next send's paste was typed BEHIND it and Enter fired: one fused user row.
    The pane here is that state (a detached claude-shaped box whose text no C-u clears): both a
    plain and a --fast send must refuse rc 3 with the reason, type NOTHING, journal no send.
    FIX-REVERT: drop the residue check after `_clear_input` in `_inject` -> the paste and the
    Enter go out -> RED (rc 0/5 and the body on the pane).
    """
    name = _static_target(iso, "m21popped", PANE_POPPED)
    r = send(iso, *flags, name, "NEXTSEND-BODY-77", timeout=30)
    assert r.returncode == 5  # M21e 1: parked for the next idle, not a final rc 3
    assert "cannot prove" in r.stderr and "QUEUED" in r.stderr
    assert "NEXTSEND-BODY-77" not in iso.pane_text(name)  # nothing typed onto the popped text
    assert "run me later" in iso.pane_text(name)  # the popped text is intact for its owner
    assert bus_sends(iso) == []
