"""SND section — send, the F2/F3 heart (TEST_SPEC §5), reviewed under SND kit
law: control + scrape are ONE section (both-transport matrix), SND-02 asserted
BOTH directions, every delivery assert cross-checks transcript + bus (never
rc-only), /tmp/PWNED_SND canary for SND-11.
"""

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import types

import pytest
from conftest import CCT_BIN, attached, voice_argv, wait_for

from cct import engines

pytestmark = pytest.mark.integration

# tight timeouts so failure cases don't drag the suite
FAST_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}
BOTH = ["control", "scrape"]


def spawn_ready(iso, suffix, wait=True, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    return name, iso.read_mapping(name)["uuid"]


def send(iso, *args, transport=None, env=None, timeout=45, **kw):
    e = dict(FAST_ENV)
    if transport:
        e["CCT_SEND_TRANSPORT"] = transport
    if env:
        e.update(env)
    return iso.run("send", *args, env=e, timeout=timeout, **kw)


def user_count(iso, uuid):
    from cct.transcripts import user_line_count

    p = iso.transcript_path(iso.agent_root, uuid)
    return user_line_count(p) if os.path.exists(p) else 0


def arrivals(iso, uuid, payload):
    return [
        r
        for r in iso.dummy_received(uuid)
        if not r["text"].startswith("/rename ") and r["text"].endswith(payload)
    ]


def bus_sends(iso):
    return [json.loads(l) for l in iso.bus_lines() if '"kind": "send"' in l]


# ── SND-01 / SND-02 — the spine, both transports ────────────────────────────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_01_02_idle_delivery_and_invariant_forward(iso, transport):
    name, uuid = spawn_ready(iso, "idle")
    before = user_count(iso, uuid)
    r = send(iso, name, "hello idle target", transport=transport)
    assert r.returncode == 0
    # 0 => turn: transcript strictly grew (ground truth, not rc)
    wait_for(lambda: user_count(iso, uuid) == before + 1, desc="user +1")
    a = arrivals(iso, uuid, "hello idle target")
    assert len(a) == 1
    recs = bus_sends(iso)
    assert len(recs) == 1
    assert recs[0]["text"] == "hello idle target"  # RAW, no [from] prefix
    assert recs[0]["to"] == name and recs[0]["kind"] == "send"
    # C1 ORDER, plus the two ADDITIVE send-row fields (cct-architect 2026-10-05). The first seven
    # keys and their order are the frozen contract and are asserted as a PREFIX, so this still fails
    # if any of them is renamed, reordered or dropped. target_state and confirm are appended AFTER
    # text, exactly like `status` and `via`, which is what keeps CMP-01's vendored-writer comparison
    # byte-identical: a six-positional-arg call writes neither.
    assert list(recs[0].keys())[:7] == ["ts", "from", "to", "project", "priority", "kind", "text"]
    # typed_ts (build order E) is APPENDED at the END of this tail, never grouped beside
    # target_state despite both being typing-time fields: this assertion pins the tail by NAME
    # AND POSITION, so an insertion in the middle fails on both position and length. That is the
    # blocker that respun ff006bf, and it is the only one of the three frozen-shape homes that
    # could have caught it -- CMP-01 compares a six-arg row that carries no additive fields at
    # all, and BUS_ADDITIVE is a SET with no order.
    assert list(recs[0].keys())[7:] == ["target_state", "confirm", "provenance", "typed_ts"]
    # and they carry MEANING, not just presence: this target was idle at typing time and the turn
    # was observed, which is the pair that makes "delivered to an idle_bg pane" countable at all.
    assert recs[0]["target_state"] in ("idle", "idle_bg")
    assert recs[0]["confirm"] == "confirmed"


@pytest.mark.parametrize("transport", BOTH)
def test_snd_02_reverse_failure_implies_no_delivery(iso, transport):
    # turn ⇒ 0-only: a forced failure exits !=0 AND leaves 0 bus AND 0 growth
    name, uuid = spawn_ready(iso, "dialogfail", wait=False, DIALOG="1")
    before = user_count(iso, uuid)
    r = send(iso, name, "should not land", transport=transport)
    assert r.returncode != 0
    assert bus_sends(iso) == []
    assert user_count(iso, uuid) == before
    assert arrivals(iso, uuid, "should not land") == []


# ── SND-03 — busy: queue-then-deliver AND hard-timeout, both transports ─────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_03_busy_queues_then_delivers(iso, transport):
    name, uuid = spawn_ready(iso, "busy", wait=False, BUSY_SECONDS="3")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    before = user_count(iso, uuid)
    t0 = time.time()
    r = send(
        iso,
        name,
        "after the long turn",
        transport=transport,
        env={"CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_TOTAL_TIMEOUT": "15"},
    )
    assert r.returncode == 0
    assert user_count(iso, uuid) == before + 1  # delivered AFTER idle
    assert len(arrivals(iso, uuid, "after the long turn")) == 1


@pytest.mark.parametrize("transport", BOTH)
def test_snd_03_busy_hard_timeout_fails_clean(iso, transport):
    name, uuid = spawn_ready(iso, "stuck", wait=False, BUSY_FOREVER="1")
    before = user_count(iso, uuid)
    r = send(
        iso,
        name,
        "never delivered",
        transport=transport,
        # CCT_SEND_WAIT_IDLE=1 is the opt-out from M18's queue-into-a-busy-target default
        env={
            "CCT_SEND_SETTLE_TIMEOUT": "2",
            "CCT_SEND_TOTAL_TIMEOUT": "3",
            "CCT_SEND_WAIT_IDLE": "1",
        },
    )
    assert r.returncode == 3  # explicit failure
    assert bus_sends(iso) == []
    assert user_count(iso, uuid) == before
    assert arrivals(iso, uuid, "never delivered") == []


# ── SND-04 / SND-05 — dormant auto-resume from mapping uuid ONLY ────────────
def test_snd_04_dormant_auto_resume_then_deliver(iso):
    repo = iso.repo("resume-snd")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("dormant")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    r = send(iso, name, "wake and receive")
    assert r.returncode == 0
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="resume")
    assert launch["sid"] == uuid
    wait_for(
        lambda: len(arrivals(iso, uuid, "wake and receive")) == 1, desc="delivered post-resume"
    )
    assert len(bus_sends(iso)) == 1


def test_snd_05_dormant_no_uuid_refuses(iso):
    name = iso.name("noResume".lower())
    iso.write_mapping(name, uuid="")  # mapping, but no uuid
    r = send(iso, name, "cannot deliver")
    assert r.returncode == 3
    assert "refusing to guess" in r.stderr and "fork hazard" in r.stderr
    assert iso.name("noresume") not in iso.live_sessions()
    assert bus_sends(iso) == []


# ── SND-06 — fresh-booting: no bytes into a blank pane, both transports ─────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_06_booting_waits_for_ready(iso, transport):
    name, uuid = spawn_ready(iso, "slowboot0")  # placeholder to reserve name
    # real case: a dormant target that boots slowly on auto-resume
    iso.tmux("kill-session", "-t", "=" + name)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    r = send(
        iso,
        name,
        "briefing after ready",
        transport=transport,
        env={"SLOW_BOOT": "3", "CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_TOTAL_TIMEOUT": "15"},
    )
    assert r.returncode == 0
    a = arrivals(iso, uuid, "briefing after ready")
    assert len(a) == 1  # exactly once, post-ready
    # no message arrived while the pane was blank: the sole arrival is ours
    assert all(
        r["text"] != "" or "\x1b" in r["raw"] for r in iso.dummy_received(uuid) if r["text"] == ""
    )


# ── SND-07 / 08 / 09 — blocked states, frozen exit codes ────────────────────
def test_snd_07_dialog_exits_2_not_typed(iso):
    name, uuid = spawn_ready(iso, "dlg0")
    iso.tmux("kill-session", "-t", "=" + name)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    before = user_count(iso, uuid)
    r = send(iso, name, "answer me", env={"DIALOG": "1"})
    assert r.returncode == 2  # blocked
    assert "Do you want" in iso.pane_text(name)  # dialog still up
    assert user_count(iso, uuid) == before
    assert arrivals(iso, uuid, "answer me") == []
    assert bus_sends(iso) == []


def test_snd_08_login401_exits_4_no_retry_storm(iso):
    name, uuid = spawn_ready(iso, "login0")
    iso.tmux("kill-session", "-t", "=" + name)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    r = send(iso, name, "need auth", env={"LOGIN401": "1", "CCT_SEND_SETTLE_TIMEOUT": "5"})
    assert r.returncode == 4  # needs_login
    # NO RETRY STORM, counted rather than timed (was `elapsed < 5`): under FAST_ENV two
    # settle windows (2 x 5 s) exceed CCT_SEND_TOTAL_TIMEOUT (8 s), so a send that re-settled
    # after the login refusal would end in the total-timeout refusal, rc 3, not rc 4. The
    # exit code above already excludes it; these are the wording witnesses of that path.
    assert "total timeout" not in r.stderr and "attempts" not in r.stderr
    assert bus_sends(iso) == []


def test_snd_09_usage_capped_blocked(iso):
    name, uuid = spawn_ready(iso, "capped0")
    iso.tmux("kill-session", "-t", "=" + name)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    r = send(iso, name, "please run", env={"USAGE_CAP": "1"})
    assert r.returncode == 2
    assert bus_sends(iso) == []


# ── SND-10 — multiline is ONE message, both transports ──────────────────────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_10_multiline_single_message(iso, transport):
    name, uuid = spawn_ready(iso, "multi")
    body = "first line\nsecond line\nthird line"
    r = send(iso, name, body, transport=transport)
    assert r.returncode == 0
    recs = [
        r
        for r in iso.dummy_received(uuid)
        if not r["text"].startswith("/rename ") and "first line" in r["text"]
    ]
    assert len(recs) == 1  # not split by early Enter
    assert recs[0]["text"].endswith(body)
    assert "\n" in recs[0]["text"]


# ── SND-11 — content torture / security spine, both transports ──────────────
PWNED = "/tmp/PWNED_SND"
PAYLOADS = [
    "quote'and\"dq",
    "back`tick`",
    "$(touch /tmp/PWNED_SND)",
    ";rm -rf /tmp/x",
    "$(reboot)",
    "!!",
    "$USER",
    "${HOME}",
    "line1\nline2",
    "🚀 emoji",
    "‏عربى‏",
    "-flag-like",
    "%exit",
    "%%output",
    "x" * 1000,
]


@pytest.mark.parametrize("transport", BOTH)
def test_snd_11_content_torture_literal_never_evaluated(iso, transport):
    # seed then remove any stale canary (unconditional — payloads must never recreate it)
    open(PWNED, "w").close()
    os.unlink(PWNED)
    name, uuid = spawn_ready(iso, "torture")
    for i, p in enumerate(PAYLOADS):
        r = send(iso, name, p, transport=transport)
        assert r.returncode == 0, (p, r.stderr)
        a = [
            x
            for x in iso.dummy_received(uuid)
            if not x["text"].startswith("/rename ") and x["text"].endswith(p)
        ]
        assert len(a) == 1, f"payload not delivered literally once: {p!r}"
    assert not os.path.exists(PWNED)  # NOTHING shell-evaluated


def test_snd_11_empty_after_trim_refused(iso):
    name, _ = spawn_ready(iso, "empty")
    r = send(iso, name, "   ")
    assert r.returncode == 1 and "empty" in r.stderr
    assert bus_sends(iso) == []


def test_snd_11_no_shell_in_send_path():
    # source discipline (kit §3): no body-carrying shell string anywhere
    import glob
    import re

    bad = re.compile(r"shell\s*=\s*True|os\.system|(?<![a-z])eval\(|bash\s+-c")
    root = os.path.join(os.path.dirname(CCT_BIN), "..")
    for f in glob.glob(os.path.join(root, "cct", "*.py")) + glob.glob(
        os.path.join(root, "plugins", "*", "*.py")
    ):
        src = open(f).read()
        assert not bad.search(src), f"shell-exec pattern in {f}"


# ── SND-12 — no send interrupts a cooking target, --high included ───────────
def test_snd_12_high_never_interrupts(iso, monkeypatch):
    """Incident 2026-12-26: --high typed Escape into a cooking pane, Claude Code cancelled the
    running tool call as if the user had refused it, and the agent stopped until a human came."""
    import dataclasses

    from cct import messaging, tmuxctl
    from cct.resolve import World

    name, uuid = spawn_ready(iso, "hi", wait=False, BUSY_SECONDS="6", DUMMY_PASTE_QUEUES="1")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    argvs = []
    real = tmuxctl.Tmux.run

    def run(self, *args, **kw):
        argvs.append(args)
        return real(self, *args, **kw)

    monkeypatch.setattr(tmuxctl.Tmux, "run", run)
    cfg = dataclasses.replace(iso.cfg, send_verify_timeout=15.0)
    messaging.send(cfg, World(cfg), name, "urgent", high=True)
    keys = [a for argv in argvs if argv[0] == "send-keys" for a in argv]
    assert "Enter" in keys  # the recorder saw this send's keystrokes
    assert not {"Escape", "C-[", "C-c", "\x1b", "\x03"} & set(keys)
    wait_for(lambda: len(arrivals(iso, uuid, "urgent")) == 1, desc="delivered once")
    assert "long turn done" in iso.pane_text(name)  # the turn ended by itself
    assert "interrupted" not in iso.pane_text(name)
    # AND THE AIM OF target_state, which presence alone cannot pin: this pane was BUSY when the text
    # was typed (--high injects over a turn), so the stamp must read the real verdict rather than a
    # hardcoded 'idle'. Together with test_snd_01_02's idle case this is the two-sided version: a
    # constant on either side fails one of them.
    row = bus_sends(iso)[-1]
    assert row["target_state"] == "cooking" and row["priority"] == "high"


def test_snd_12_plain_send_does_not_interrupt(iso):
    name, uuid = spawn_ready(iso, "noint", wait=False, BUSY_SECONDS="3")
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    # The wait-for-idle send (CCT_SEND_WAIT_IDLE=1, the pre-M18 default): the dummy engine reads
    # the ESC that opens ANY paste as an interrupt when it lands mid-turn (its own artifact --
    # real claude queues the paste), so only the waiting path can pin "plain send never
    # interrupts" here.
    env = {"CCT_SEND_SETTLE_TIMEOUT": "10", "CCT_SEND_WAIT_IDLE": "1"}
    r = send(iso, name, "waited", env=env, timeout=30)
    assert r.returncode == 0
    assert not any(x["raw"] == "\x1b" for x in iso.dummy_received(uuid))
    assert "interrupted" not in iso.pane_text(name)  # turn finished naturally


# ── SND-13 — attribution ─────────────────────────────────────────────────────
def test_snd_13_attribution_prefix(iso):
    """The injected prefix, and SND-ORIGIN's rule that it is the SAME value as the bus `from`.

    "outside tmux" used to be enough to be `human-cli`; it no longer is, because a detached agent
    helper is also outside tmux. The human case therefore runs with a controlling terminal, and the
    DETACHED case is asserted beside it so the prefix is pinned in both directions — a one-sided
    pin here is how 22 bus rows came to read the human's name with nothing failing.
    """
    name, uuid = spawn_ready(iso, "attrib")
    iso.run_as_human("send", name, "plain msg", env=FAST_ENV, check=0, human="")
    send(iso, name, "[tag] pre-tagged")
    send(iso, name, "detached msg")
    recs = [x["text"] for x in iso.dummy_received(uuid) if not x["text"].startswith("/rename ")]
    assert any(t == "[from human-cli] plain msg" for t in recs)  # terminal + no marker = the human
    # PANE-STAMP (§64, amending SND-13): a leading bracket that is NOT a `[from …]` claim is
    # ordinary message text and is stamped IN FRONT of itself. This line used to assert the
    # opposite — it encoded the defect USER reported, because the implementation keyed on a bare
    # `[` while the rule it was written for was about a relay's own stamp. A sender must not be
    # able to delete the header by starting a message with a subject line.
    assert any(t == "[from unknown-agent] [tag] pre-tagged" for t in recs)
    # no terminal -> not the human
    assert any(t == "[from unknown-agent] detached msg" for t in recs)
    # wanted-list item 3: the prefix and the bus identity are ONE value, so the same two sends must
    # attribute the same way on the bus (which stores the text RAW, prefix stripped)
    labels = [r["from"] for r in bus_sends(iso)]
    assert "human-cli" in labels and "unknown-agent" in labels
    for rec in bus_sends(iso):  # bus = RAW
        assert not rec["text"].startswith("[from ")


# ── SND-14 / 15 — throttle ───────────────────────────────────────────────────
def test_snd_14_throttle_serializes_with_gap(iso):
    name, _ = spawn_ready(iso, "throttle")
    procs = [
        subprocess.Popen(
            [CCT_BIN, "send", name, f"m{i}"],
            env={**iso.env, **FAST_ENV, "CCT_SEND_THROTTLE": "1", "CCT_SEND_TRANSPORT": "scrape"},
            cwd=iso.agent_root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for i in range(3)
    ]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0]
    ts = sorted(json.loads(l)["typed_ts"] for l in iso.bus_lines() if '"kind": "send"' in l)
    assert len(ts) == 3
    # MEASURED ON typed_ts, NOT ts (test_brc_02's fix, same reason, same failure value): `ts` is a
    # COMPLETION time, so it carries each send's verify duration and COMPRESSES under load -- three
    # sends TYPED 1 s apart whose verifies take 2/1/0 s all COMPLETE inside one second, and the span
    # read off `ts` goes DOWN as load goes UP. typed_ts is 1s-resolution, so 3 sends with a 1 s gap
    # span >= 2 s. Throttling serializes TYPING; that is the only clock this may be read off.
    from datetime import datetime

    spans = (
        datetime.strptime(ts[-1], "%Y-%m-%dT%H:%M:%SZ")
        - datetime.strptime(ts[0], "%Y-%m-%dT%H:%M:%SZ")
    ).total_seconds()
    assert spans >= 2, ts


def test_snd_15_throttle_zero_no_gap(iso):
    name, uuid = spawn_ready(iso, "nothrottle")
    for i in range(3):
        assert send(iso, name, f"n{i}", env={"CCT_SEND_THROTTLE": "0"}).returncode == 0
    assert len(bus_sends(iso)) == 3  # all delivered, serialized


# ── SND-16 — idempotency under verify-lag, both transports ──────────────────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_16_verify_lag_no_double_send(iso, transport):
    name, uuid = spawn_ready(iso, "lag")
    before = user_count(iso, uuid)
    # transcript flush lags 2s; verify timeout 1s forces a retry cycle that
    # MUST re-check ground truth and NOT re-type
    r = send(
        iso,
        name,
        "exactly once",
        transport=transport,
        env={
            "DUMMY_TRANSCRIPT_LAG": "2",
            "CCT_SEND_VERIFY_TIMEOUT": "1",
            "CCT_SEND_MAX_ATTEMPTS": "3",
        },
        timeout=40,
    )
    assert r.returncode == 0
    wait_for(lambda: len(arrivals(iso, uuid, "exactly once")) >= 1, desc="arrival")
    time.sleep(2.5)  # let any double surface
    assert len(arrivals(iso, uuid, "exactly once")) == 1
    assert user_count(iso, uuid) == before + 1
    assert len(bus_sends(iso)) == 1


# ── SND-16b — a dropped POST-Enter inject is never re-typed (EAO §32) ───────
@pytest.mark.parametrize("transport", BOTH)
def test_snd_16b_drop_first_inject_is_never_retyped(iso, transport):
    # SUPERSEDED BY ENTER-AT-MOST-ONCE (2026-07-30): DROP_FIRST_INJECT swallows
    # a message we ALREADY pressed Enter on. From outside, "the engine dropped
    # it" is INDISTINGUISHABLE from "the engine queued it mid-turn" — and
    # re-typing the queued case is what landed a live instruction x3. So the
    # send must NOT re-type: exactly ONE physical copy, reported as
    # delivered-unconfirmed. (The old contract asserted a re-inject here; the
    # genuine pre-Enter retry lives in HTY-04/EAO-03, where nothing was ever
    # Entered and the text is still recallable.)
    name, uuid = spawn_ready(iso, "dropfirst", DROP_FIRST_INJECT="1")
    before = user_count(iso, uuid)
    r = send(
        iso,
        name,
        "must be retyped",
        transport=transport,
        env={"CCT_SEND_VERIFY_TIMEOUT": "0.5", "CCT_SEND_MAX_ATTEMPTS": "3"},
        timeout=40,
    )
    assert r.returncode == 5  # delivered-unconfirmed, its own outcome
    assert "DO NOT RETRY" in r.stderr
    time.sleep(1.5)
    assert user_count(iso, uuid) == before  # the drop really produced no turn
    assert len(arrivals(iso, uuid, "must be retyped")) == 1  # ONE copy, never two


@pytest.mark.parametrize("transport", BOTH)
def test_snd_16c_partial_eat_post_enter_is_not_retyped(iso, transport):
    # SUPERSEDED BY ENTER-AT-MOST-ONCE (2026-07-30): the dummy's half-ingest
    # consumes an Enter, so this is a POST-Enter partial — unrecallable, and a
    # retype could duplicate. One copy, delivered-unconfirmed.
    # The C-u byte-exactness invariant this case used to carry now lives where
    # the retype is still legal: HTY-04 (a PRIOR invocation's never-Entered
    # remnant is cleared, so the redelivery is byte-exact) and EAO-03.
    name, uuid = spawn_ready(iso, "eatpartial", DUMMY_EAT_PARTIAL="1")
    before = user_count(iso, uuid)
    msg = "hello there wide world"
    r = send(
        iso,
        name,
        msg,
        transport=transport,
        env={"CCT_SEND_VERIFY_TIMEOUT": "0.5", "CCT_SEND_MAX_ATTEMPTS": "3"},
        timeout=40,
    )
    assert r.returncode == 5  # delivered-unconfirmed
    time.sleep(1.5)
    assert user_count(iso, uuid) == before  # the half-eat started no turn
    assert len(arrivals(iso, uuid, msg)) == 1  # exactly ONE physical copy


@pytest.mark.parametrize("transport", BOTH)
def test_snd_22_an_eaten_enter_is_pressed_again_and_confirms(iso, transport):
    """WAKE-BY-SEND: the Enter is EATEN while a just-resumed TUI is still painting, so the
    payload sits UNSUBMITTED on the input line and nothing runs.

    Measured twice against a dormant session (2026-10-11/12): `cct send` auto-resumed the
    target, typed, pressed Enter, and returned rc 5 DELIVERED-UNCONFIRMED with DO NOT RETRY —
    while the text was still sitting on the input line. No human was attached; one manual Enter
    started the turn within 2 s. So the sender was told "do not retry" about a message that had
    not been delivered at all, and it stayed lost until someone peeked.

    THE SECOND ENTER IS THE ONE RETRY THAT CANNOT DUPLICATE, and the licence is positive: our own
    text is still rendered in the input box, so it has neither run nor queued. Enter-at-most-once
    (layer 3) forbids RE-TYPING, which is a different act — an entered payload is unrecallable,
    this one provably was not entered.

    The two assertions that keep it honest are the counts: exactly ONE turn and exactly ONE
    physical copy, so the fix cannot be hiding a duplicate behind a better rc.
    FIX-REVERT: drop layer 5 -> rc 5 with the text unsubmitted -> RED on the rc.
    """
    name, uuid = spawn_ready(iso, "wakeeat", EAT_FIRST_ENTER="1")
    before = user_count(iso, uuid)
    msg = "wake up and answer this"

    r = send(
        iso,
        name,
        msg,
        transport=transport,
        env={"CCT_SEND_VERIFY_TIMEOUT": "4", "CCT_SEND_MAX_ATTEMPTS": "3"},
        timeout=40,
    )

    assert r.returncode == 0, r.stderr  # CONFIRMED, not the old rc 5
    assert user_count(iso, uuid) == before + 1  # exactly ONE turn
    assert len(arrivals(iso, uuid, msg)) == 1  # ONE physical copy: never re-typed


def test_snd_22b_an_attached_human_is_never_handed_an_extra_enter(iso):
    """THE GUARD ON THE GUARD (architect's condition, HTY R1).

    SND-22's licence is "our own text is visibly on the input line, so it has not run". That is
    sound while nobody is typing — but our text being at the END of the line does not prove the
    line is ONLY ours. An attached human may be mid-edit of a draft that happens to end with our
    payload, because we just pasted it into their pane, and the extra Enter would submit THEIR
    text. Detached, there is nobody to be mid-edit, which is why the same discriminator
    (`has_human_client`) gates every other refusal site in this file.

    So with a client attached, the eaten Enter is NOT pressed again: the send reports rc 5 exactly
    as it did before this unit, and the line is left alone for the human to finish.
    FIX-REVERT: drop the has_human_client term -> rc 0 and the human's line submitted -> RED.
    """
    name, uuid = spawn_ready(iso, "wakeatt", EAT_FIRST_ENTER="1")
    before = user_count(iso, uuid)
    msg = "do not press enter for me"

    with attached(iso, name):
        r = send(
            iso,
            name,
            msg,
            env={"CCT_SEND_VERIFY_TIMEOUT": "0.5", "CCT_SEND_MAX_ATTEMPTS": "2"},
            timeout=40,
        )
        assert r.returncode == 5, r.stderr  # the old, honest outcome: typed, unconfirmed
        assert "DO NOT RETRY" in r.stderr
        # and OUR text is still sitting there unsubmitted, which is the state cct refused to act
        # on: it is the human's line now, not ours to submit
        assert "enter for me" in iso.pane_text(name)

    assert user_count(iso, uuid) == before  # nothing ran
    assert len(arrivals(iso, uuid, msg)) == 1  # one physical copy, never re-typed


# ── SND-17 — target dies mid-send ────────────────────────────────────────────
def test_snd_17_target_death_explicit_failure(iso):
    """A target dying MID-SEND is rc 3, with the kill placed on a MEASURED plateau.

    THIS WENT RED in cct-architect's LEG 2 on 5e664ca (their legs: green/RED/green) while never
    failing in 22 other suite-load observations across 8 shas -- a ~4% pooled prior, i.e. the
    behaviour of a race rather than of a defect. The kill delay was 1.0s and the failure
    signature was `assert 0 == 3`: the send SUCCEEDED.

    THE TIMELINE, SWEPT RATHER THAN REASONED ABOUT (cct-rev-lastact's method; 29 runs, idle box,
    NOTES-snd17-timeline-sweep.md):
        50-100ms   3/3 rc 0 CONFIRMED   <- the send SUCCEEDS
        150ms      2/2 rc 3
        200ms      mixed
        400ms..8s  13/13 rc 3 died-mid-send
    So the fragile edge is EARLY, not late, which inverts the obvious reading. Killing too SOON lets
    wake-by-send AUTO-RESUME the target: the session dies before the send has engaged it, so cct
    recreates it and delivers. Under load the send's progress slows while a wall-clock sleep does
    not, so a fixed delay drifts toward that early region -- which is the architect's red, as a
    mechanism rather than a mystery.

    WHY A CONSTANT AND NOT A CONDITION. Three candidate observables were tried and all three are
    falsified in that note: payload-in-pane never happens (with BUSY_FOREVER the send never reaches
    typing -- it blocks in settle, which `send_elapsed` tracking the delay exactly is the proof of);
    send-process-up fires inside the auto-resume region; and control-client-attached does not track
    the outcome at all (clients=0 observed WITH rc 3 at 300 and 400ms). A working constant beats an
    unexplained mechanism, so the fix MOVES the constant up the measured plateau instead.

    3.0s IS CHOSEN BY ARITHMETIC, not taste. The pass region is bounded BELOW at ~0.4s by
    auto-resume and ABOVE at 10s by CCT_SEND_SETTLE_TIMEOUT -- and that ceiling is wall-clock, so it
    does NOT stretch under load while the lower bound effectively does. A kill at wall time D under
    a slowdown of k reaches D/k of unloaded progress, so staying clear of the early edge needs
    D/k > 0.4:
        D=1.0s (shipped) tolerates k < 2.5x   <- a 4-worker suite is comfortably inside this
        D=3.0s (here)    tolerates k < 7.5x   and still leaves 3.3x below the 10s ceiling
    """
    name, uuid = spawn_ready(iso, "victim", wait=False, BUSY_FOREVER="1")
    out: dict = {}

    def killer():
        time.sleep(3.0)
        out["kill_rc"] = iso.tmux("kill-session", "-t", "=" + name).returncode

    import threading

    worker = threading.Thread(target=killer, daemon=True)
    worker.start()
    r = send(iso, name, "into the void", env={"CCT_SEND_SETTLE_TIMEOUT": "10"}, timeout=30)
    # JOINED AND VERIFIED, because "the kill failed" and "I killed the wrong thing" are
    # indistinguishable from the outcome alone, and an exception in a daemon thread is invisible.
    worker.join(timeout=25)
    assert not worker.is_alive(), "the killer hung; that must fail this test, not hang it"
    assert out.get("kill_rc") == 0, f"the kill did not take, so this run tested NOTHING: {out}"
    # W3: rc 3 only while nothing was typed. A busy engine accepts the typed text (it queues it)
    # and the Enter lands before the pane dies: that is rc 5 with ONE unconfirmed bus row.
    assert r.returncode in (3, 5), r.stderr
    assert "died mid-send" in r.stderr or "could not confirm" in r.stderr
    expected = [] if r.returncode == 3 else ["delivered-unconfirmed"]  # branch-free: timing picks
    assert [x["status"] for x in bus_sends(iso)] == expected


# ── SND-18 — plain send REFUSES channels (CHANNEL-REFUSAL, §29) ──────────────
def test_snd_18_channel_refused_with_send_human_hint(iso):
    # REWRITTEN 2026-07-28 (#44 human-send canon): the old contract routed
    # `send <channel>` to dm — that fall-through DM-spammed USER when a host
    # alias doubled as a channel. Plain send now refuses; send-human delivers.
    live_before = iso.live_sessions()
    for ch in ("human", "updates"):
        r = iso.run("send", ch, f"note to {ch}")
        assert r.returncode == 2 and 'use: cct send-human "<msg>"' in r.stderr
    assert iso.bus_lines() == []  # nothing delivered
    assert iso.live_sessions() == live_before  # ZERO tmux interaction


# ── SND-19 — bus record shape on success; zero on failure ───────────────────
def test_snd_19_bus_only_on_success(iso):
    name, uuid = spawn_ready(iso, "busrec")
    send(iso, name, "logged once")
    assert len(bus_sends(iso)) == 1
    # a subsequent forced failure adds nothing
    iso.run("send", iso.name("ghost-target"), "no target", env=FAST_ENV)
    assert len(bus_sends(iso)) == 1


# ── SND-20 — SIGKILL after type, before Enter (deterministic) ───────────────
def test_snd_20_sigkill_after_type_before_enter(iso):
    name, uuid = spawn_ready(iso, "killpoint")
    before = user_count(iso, uuid)
    # deterministic kill hook: the child SIGKILLs itself right after typing
    r = iso.run(
        "send",
        name,
        "half typed",
        env={**FAST_ENV, "CCT_TEST_SEND_KILL_AFTER": "type", "CCT_SEND_TRANSPORT": "scrape"},
        timeout=20,
    )
    assert r.returncode == -9  # died, no clean success
    assert user_count(iso, uuid) == before  # no turn started
    assert bus_sends(iso) == []  # no record
    # lock released (no stale holder): a normal send still works promptly
    r2 = send(iso, name, "after kill", transport="scrape", timeout=20)
    assert r2.returncode == 0
    assert len(arrivals(iso, uuid, "after kill")) == 1


# ── SND-21 — transport degradation: exactly-once across the switch ──────────
@pytest.mark.parametrize(
    "die_point", ["before_begin", "after_type_before_enter", "after_enter_before_confirm"]
)
def test_snd_21_control_death_delivers_exactly_once(iso, die_point):
    name, uuid = spawn_ready(iso, "degrade")
    before = user_count(iso, uuid)
    r = send(
        iso,
        name,
        "survive the switch",
        transport="control",
        env={"CCT_TEST_CONTROL_DIE": die_point},
        timeout=40,
    )
    assert r.returncode == 0, (die_point, r.stderr)
    wait_for(lambda: len(arrivals(iso, uuid, "survive the switch")) >= 1, desc="delivered")
    time.sleep(1.5)
    assert len(arrivals(iso, uuid, "survive the switch")) == 1  # NO double-turn
    assert user_count(iso, uuid) == before + 1
    assert len(bus_sends(iso)) == 1


# ── SND-22 — remote-looking target with unknown host ────────────────────────
def test_snd_22_unknown_host_clean_error(iso):
    # host:name routes to the remote transport; an unknown host fails cleanly
    # and NO local session/mapping 'host:name' is ever created (pairs RES-21).
    # hermetic: a recorder that cannot connect, so this never ssh-es to whatever `somehost` the
    # box's own ssh config might resolve
    env = {**FAST_ENV, "CCT_SSH": iso.ssh_recorder(exit_code=255)}
    r = iso.run("send", "somehost:agent", "hi", env=env, timeout=15)
    assert r.returncode != 0
    assert (
        "QUEUED locally" in r.stderr  # cct-15
        or "cannot reach host" in r.stderr
        or "unknown host" in r.stderr
        or "remote" in r.stderr.lower()
    )
    assert "Traceback" not in r.stderr
    assert "somehost:agent" not in iso.live_sessions()
    assert not os.path.exists(iso.mapping_path("somehost:agent"))
    assert bus_sends(iso) == []


def test_rmt_11_from_tags_pane_and_owns_bus_identity_text_raw(iso):
    # RMT-11 + #46: --from tags the PANE '[from <origin>] msg' AND is the bus
    # record's IDENTITY (from-field). The record TEXT stays RAW (C1: text
    # carries the raw message; the [from] prefix is pane-injection only).
    name, uuid = spawn_ready(iso, "fromc1")
    r = iso.run("send", "--from", "agentx@mac", name, "hello world", check=0)
    assert r.returncode == 0
    wait_for(lambda: user_count(iso, uuid) >= 1, desc="delivered")
    assert any("[from agentx@mac] hello world" in rec["text"] for rec in iso.dummy_received(uuid))
    bus = bus_sends(iso)
    assert bus and bus[-1]["text"] == "hello world"  # RAW — not "[from agentx@mac] hello world"
    assert bus[-1]["from"] == "agentx@mac"  # #46: identity follows the origin


def test_snd_46_relay_origin_owns_the_bus_identity(iso):
    # #46 RELAY-ATTR (identity-integrity): a relayed AGENT send must never
    # bus-attribute to the relay host's CCT_HUMAN. Ladder (architect order):
    # origin (--from / CCT_SEND_ORIGIN) -> self_session_name -> CCT_HUMAN.
    # FIX-REVERT: drop the origin consult from resolved_sender -> the first
    # assert sees from == 'alex' -> RED.
    target, uuid = spawn_ready(iso, "rtgt")
    # relayed agent send: no tmux self, CCT_HUMAN set (the mac-deputy shape)
    iso.run(
        "send",
        "--from",
        "mac-deputy@mac",
        target,
        "relayed msg",
        env={**FAST_ENV, "CCT_HUMAN": "alex"},
        check=0,
    )
    bus = bus_sends(iso)
    assert bus[-1]["from"] == "mac-deputy@mac"  # identity = origin, NOT 'alex'
    assert bus[-1]["text"] == "relayed msg"  # C1: raw text
    # env-hop spelling (CCT_SEND_ORIGIN, no --from): same attribution
    iso.run(
        "send",
        target,
        "env msg",
        env={**FAST_ENV, "CCT_HUMAN": "alex", "CCT_SEND_ORIGIN": "mac-deputy@mac"},
        check=0,
    )
    assert bus_sends(iso)[-1]["from"] == "mac-deputy@mac"
    # origin outranks self_session_name (ruling order): an in-tmux relayer
    # forwarding on behalf of an origin attributes to the ORIGIN
    relayer, _ = spawn_ready(iso, "relayer")
    iso.run_in(
        relayer, "send", "--from", "true-origin@mac", target, "fwd msg", env=FAST_ENV, check=0
    )
    assert bus_sends(iso)[-1]["from"] == "true-origin@mac"
    # bare human CLI: CCT_HUMAN is the ONE legitimate case, and SND-ORIGIN made it THREE pieces
    # of evidence rather than one — no pane, a controlling terminal, and no agent-runtime marker.
    # run_as_human supplies all three; plain iso.run() now reads unknown-agent here, correctly,
    # because a detached agent helper has exactly the shape iso.run() has.
    iso.run_as_human("send", target, "human msg", env=FAST_ENV, check=0, human="alex")
    assert bus_sends(iso)[-1]["from"] == "alex"
    # and the NEW half of the contract: the same send WITHOUT a terminal is not the human
    iso.run("send", target, "detached msg", env={**FAST_ENV, "CCT_HUMAN": "alex"}, check=0)
    assert bus_sends(iso)[-1]["from"] == "unknown-agent"
    # ownership guard: a malformed origin REFUSES pre-delivery, writes NOTHING
    before = len(bus_sends(iso))
    r = iso.run("send", "--from", "Evil;$(x)", target, "spoof", env=FAST_ENV)
    assert r.returncode != 0 and "invalid send origin" in r.stderr
    assert len(bus_sends(iso)) == before  # no bus record, identity never faked


def test_snd_28_cct_human_relabels_bare_cli_only(iso):
    # #28: CCT_HUMAN relabels a BARE human-CLI send (no self session); an AGENT
    # send (self_session_name present) keeps its SESSION name, not CCT_HUMAN --
    # proving CCT_HUMAN is checked AFTER self_session_name, never before.
    target, uuid = spawn_ready(iso, "tgt")
    # SND-ORIGIN: a human CLI is now THREE pieces of evidence, so the test states all three
    iso.run_as_human("send", target, "cli msg", env=FAST_ENV, human="alex")
    wait_for(
        lambda: any(x["text"] == "[from alex] cli msg" for x in iso.dummy_received(uuid)),
        desc="bare CLI -> [from alex]",
    )
    sender, _ = spawn_ready(iso, "sender")
    iso.run_in(sender, "send", target, "agent msg", env={**FAST_ENV, "CCT_HUMAN": "alex"}, check=0)
    wait_for(
        lambda: any(x["text"] == f"[from {sender}] agent msg" for x in iso.dummy_received(uuid)),
        desc="agent -> [from <sender>]",
    )
    assert not any(x["text"] == "[from alex] agent msg" for x in iso.dummy_received(uuid))


def test_snd_32_cct_human_via_the_accounts_own_config_only(iso, tmp_path):
    # #32 closes the #28 loop: CCT_HUMAN set in the account's own ~/.cct/config (not a shell
    # export) activates the #28 relabel. An export, or another profile the caller points at, does
    # not: whoever sends must not choose who the human is.
    prof = tmp_path / "prof"
    prof.write_text("CCT_HUMAN=mallory\n")
    target, uuid = spawn_ready(iso, "ptgt")
    planted = {**FAST_ENV, "CCT_PROFILE": str(prof), "CCT_HUMAN": "mallory"}
    iso.run_as_human("send", target, "profile msg", env=planted, human="alex")
    wait_for(
        lambda: any(x["text"] == "[from alex] profile msg" for x in iso.dummy_received(uuid)),
        desc="[from alex] via PROFILE",
    )


# ── #32 item 6 — a refused Enter is not a delivery ──────────────────────────
def _tmux_shim(dirpath, fail_arg):
    """A real-tmux PASSTHROUGH that fails on one exact argument.

    cct resolves `tmux` off PATH, so this makes the REAL `send-keys ... Enter` return
    non-zero exactly as a vanished pane or a refusing server would — the actual returncode
    path runs. Stubbing our own send_enter to return False would pin the stub instead: the
    discriminator is that nothing here synthesises the value the assertions check.
    """
    real = shutil.which("tmux")
    assert real, "no real tmux on PATH to passthrough to"
    os.makedirs(dirpath, exist_ok=True)
    shim = os.path.join(dirpath, "tmux")
    with open(shim, "w") as fh:
        fh.write(
            "#!/bin/sh\n"
            f'case " $* " in *" {fail_arg} "*)\n'
            f'  echo "shim: refusing {fail_arg}" >&2; exit 1;;\n'
            "esac\n"
            f'exec {real} "$@"\n'
        )
    os.chmod(shim, 0o755)
    return dirpath


def test_snd_47_a_refused_enter_is_never_reported_as_delivered(iso, tmp_path):
    """#32 item 6: send_enter's returncode was DISCARDED, so a FAILED Enter read as SUCCESS.

    set-buffer and paste-buffer have always had their returncodes checked; Enter — the one
    keystroke that actually submits — did not. When tmux refused it the message sat TYPED
    BUT UNSUBMITTED in the input box while cct recorded a bus send and exited 0. That is a
    false rc0: the delivery-truth-misreported family, same as the false rc5/rc6.

    Asserted on GROUND TRUTH, not just rc: no bus record AND the target's transcript never
    grew. An rc-only assert would pass even if the message had somehow landed.
    FIX-REVERT: drop the `if not tmux.send_enter(...)` check -> rc 0 with nothing delivered
    -> RED.
    """
    name, uuid = spawn_ready(iso, "enterfail")
    before = user_count(iso, uuid)
    shim = _tmux_shim(str(tmp_path / "shim"), "Enter")
    r = send(
        iso,
        name,
        "this must never be reported as delivered",
        env={"PATH": shim + os.pathsep + os.environ["PATH"]},
        check=None,
    )
    assert r.returncode not in (0, 5), f"a refused Enter reported success: rc={r.returncode}"
    assert "Enter" in r.stderr and "NOT submitted" in r.stderr  # and says WHY, actionably
    assert bus_sends(iso) == []  # nothing recorded as sent...
    assert user_count(iso, uuid) == before  # ...and the target genuinely never got it


def test_snd_48_send_enter_returns_the_real_tmux_outcome(iso):
    """The bool IS the returncode — both arms, against a real tmux, with no stub anywhere.

    Without this, `send_enter` could return a constant True and SND-47 would still pass via
    its shim; this pins that the value tracks tmux itself.
    """
    from cct.tmuxctl import Tmux

    t = Tmux(iso.cfg)
    assert t.send_enter(iso.name("no-such-session-at-all")) is False  # tmux refuses -> False
    name, _uuid = spawn_ready(iso, "enterok")
    assert t.send_enter(name) is True  # live pane -> True


def session_origin(iso, name):
    """CCT_SEND_ORIGIN as the SESSION environment holds it (what a descendant inherits)."""
    r = iso.tmux("show-environment", "-t", f"={name}:", "CCT_SEND_ORIGIN")
    out = r.stdout.strip()
    return out.split("=", 1)[1] if "=" in out else ""


def test_snd_47_spawn_exports_the_origin_and_a_rename_moves_it(iso):
    """SND-ORIGIN item 2: identity rides the ENVIRONMENT, so a descendant the process tree cannot
    resolve still attributes correctly — and a RENAME must move it.

    THE BUG THIS PINS IS ONE I INTRODUCED, not one I found. Exporting CCT_SEND_ORIGIN on spawn makes
    it rung 1 of the sender ladder, ABOVE the process-tree walk. rename_session renamed the tmux
    session and the mapping but never touched the session environment, so after any rename every
    later send from that pane — and every detached helper it launched — would have attributed to a
    name that no longer exists. A stale identity is the same class of bug as a wrong one, and it
    would have shipped inside the fix for agent-stamped-as-human.

    The end-to-end half is what cct-architect asked for: rename, then send with only the inherited
    origin (no TMUX, so the ancestry rung cannot answer and rung 1 decides), and assert the NEW name
    on the bus row.
    """
    target, uuid = spawn_ready(iso, "otgt")
    src, _ = spawn_ready(iso, "osrc")
    assert session_origin(iso, src) == src  # exported at spawn, session-scoped

    # BOTH spawn writes are pinned, because they serve different consumers and either alone leaves a
    # hole: `new-session -e` gives the process launched NOW its own environment (read here straight
    # out of /proc, which is the only place that shows it), while `set-environment -t` is what a
    # respawn-pane on restart/switch inherits. Asserting only the session env would let the -e line
    # be deleted silently.
    pane_pid = int(iso.tmux("list-panes", "-t", f"={src}:", "-F", "#{pane_pid}").stdout.split()[0])
    with open(f"/proc/{pane_pid}/environ", "rb") as fh:
        child_env = dict(
            kv.split("=", 1) for kv in fh.read().decode("utf-8", "replace").split("\0") if "=" in kv
        )
    assert child_env.get("CCT_SEND_ORIGIN") == src

    new = iso.name("orenamed")
    iso.run("rename", src, new, check=0)
    assert session_origin(iso, new) == new  # moved with the rename, not left stale

    # a detached descendant: it inherits the session env and has NO tmux ancestry of its own
    inherited = session_origin(iso, new)
    iso.run("send", target, "after rename", env={**FAST_ENV, "CCT_SEND_ORIGIN": inherited})
    assert bus_sends(iso)[-1]["from"] == new
    assert all(r["from"] != src for r in bus_sends(iso))  # the OLD name never attributes again


def test_snd_48_an_inherited_origin_never_outranks_the_process_tree(iso):
    """B4: a running engine keeps the CCT_SEND_ORIGIN of its launch through `cct rename`."""
    target, _ = spawn_ready(iso, "itgt")
    iso.write_mapping(iso.name("oldname"))  # the freed name went to another agent
    stale = {**FAST_ENV, "CCT_SEND_ORIGIN": iso.name("oldname")}
    iso.run_under_server("send", target, "renamed", env=stale, check=0)
    assert bus_sends(iso)[-1]["from"].startswith("inpane-")
    # a `cct run` lane really running in that pane still sends as the lane
    send_argv = (sys.executable, CCT_BIN, "send", target, "from the lane")
    iso.run_under_server(
        "run", "--fleet", "f", "--name", "lane-p", "--", *send_argv, env=FAST_ENV, check=0
    )
    assert bus_sends(iso)[-1]["from"] == "lane-p"
    # a relay's host-qualified origin cannot be a session's former name: kept
    relay = {**FAST_ENV, "CCT_SEND_ORIGIN": "mac-deputy@mac"}
    iso.run_under_server("send", target, "relayed", env=relay, check=0)
    assert bus_sends(iso)[-1]["from"] == "mac-deputy@mac"


def test_snd_23_every_accepted_flag_is_advertised_in_the_usage_string(iso):
    """SND-23 [U] the synopsis is checked against the PARSER'S OWN TABLES, not against memory.

    `--file` shipped and appeared in zero help surfaces while working perfectly; `--from` had been
    undiscoverable since RMT-11. Nothing failed, because a usage string is a separate literal from
    the parse and drift between them is silent. This makes the drift fail.

    The usage text is read from the CLI'S OWN STDERR, not from the source: what a user can find is
    what the binary prints, and asserting against the literal would pass even if the literal were
    never reached.
    """
    from cct.cli import SEND_BOOL_FLAGS, SEND_DM_ONLY_FLAGS, SEND_VALUE_FLAGS

    # one positional is too few -> the synopsis
    send_usage = iso.run("send", "only-a-target", check=None).stderr
    assert "usage: cct send" in send_usage, send_usage
    for flag in list(SEND_BOOL_FLAGS) + list(SEND_VALUE_FLAGS):
        if flag.startswith("--_"):
            continue  # INTERNAL by the existing underscore convention; deliberately unadvertised
        assert flag in send_usage, f"{flag} is accepted by the parser and NOT advertised"

    # and the internal one stays OUT: advertising it would invite an operator to use plumbing
    assert "--_no-attribution" not in send_usage

    # send-human: its applicable set is narrower by explicit refusal, so assert its own flag
    human_usage = iso.run("send-human", check=None).stderr
    assert "usage: cct send-human" in human_usage, human_usage
    for flag in SEND_DM_ONLY_FLAGS:
        assert flag in human_usage, f"{flag} is send-human's own flag and NOT advertised"
    assert "--file" in human_usage  # send-human takes it too, and took it unadvertised


def test_snd_24_every_parsed_flag_either_reaches_its_verb_or_is_refused(iso):
    """SND-24 [U] THE PLUMBING HALF. Advertising is not plumbing (cct-rev-lastact).

    SND-23's rule -- every accepted flag is advertised -- could NOT have caught the defect that
    prompted this one: `--from` IS accepted and IS advertised, and was silently discarded on the
    human path anyway. `_parse_send_flags` destructures seven names and `_send_human_cli` received
    two, and the three that were meaningless there (`--on-wake`, `--_no-attribution`, and `--fast`,
    which I found by applying this rule before writing it) must RAISE while the one that is
    meaningful (`--from`, #46 relay attribution) must be FORWARDED.

    WHY THE MISS WAS EASY, and this is the part worth keeping: the same file states this principle
    and implements it TWICE, two lines apart, and even says "this unit states the principle twice
    already". `from_override` is the third member of that tuple and was the only one without a
    refusal. UNLIKE the other two it DOES have an effect on that path -- through the env spelling,
    which the resolver reads itself -- so the behaviour was not "flag does nothing" but "flag does
    nothing while the same intent spelled differently works". A dropped flag whose intent still
    sometimes lands is invisible in a way an outright no-op is not.

    CHECKED MECHANICALLY, by reading cli.py's own AST rather than a maintained list: every name
    the parser destructures must appear either as a forwarded argument of the dm call or in a
    refusing guard on the dm path.
    """
    import ast
    import dataclasses

    from cct import cli as cli_mod

    tree = ast.parse(pathlib.Path(cli_mod.__file__).read_text(encoding="utf-8"))

    # the options the parser hands to the dispatch: the fields of the one SendOpts it fills
    parsed = {f.name for f in dataclasses.fields(cli_mod.SendOpts)}
    assert len(parsed) >= 5, f"SendOpts has no fields; got {parsed}"

    # what the dm path FORWARDS: `opts.<field>` read inside the _send_human_cli call
    forwarded: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_send_human_cli":
            forwarded |= {
                sub.attr
                for kw in node.keywords
                for sub in ast.walk(kw.value)
                if isinstance(sub, ast.Attribute)
            }
    # and what it REFUSES: the _DM_REFUSED table the dm path loops over
    refused = set(cli_mod._DM_REFUSED)

    # the check cannot pass by finding NOTHING
    assert forwarded, "no forwarded arguments found -- the AST walk missed the dm call"
    assert refused, "no refusing table found"
    unaccounted = parsed - forwarded - refused
    assert unaccounted == set(), (
        f"{sorted(unaccounted)} are parsed for send-human and neither FORWARDED to its body nor "
        f"REFUSED on its path -- an accepted flag that silently does nothing. Wire it if it is "
        f"meaningful on the human feed, refuse it if it is not."
    )


_SND25_BOX = "─" * 40


def _snd25_pane(rows):
    """A claude input box around `rows` — the real geometry, as the DRF fixtures render it."""
    body = [f" ❯ {rows[0]}"] + [f"   {r}" for r in rows[1:]]
    return "\n".join(
        ["", _SND25_BOX, *body, _SND25_BOX, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"]
    )


class _Snd25Pane:
    """A pane holding `rows`; each C-u drops one row, as the TUI does, and clears are counted.

    DELIBERATELY NARROW: no `blind` flag and no `has_human_client`, because nothing on this path
    calls them. Both were here in my first cut and the 100% floor found them -- a stub method a
    constrained helper never reaches is dead by definition, and carrying it implies a case that
    is not being tested.
    """

    def __init__(self, rows):
        self.rows, self.clears = list(rows), 0

    def capture_pane(self, name, scrollback=0):
        return _snd25_pane(self.rows) if self.rows else " ❯ \n"

    def capture_pane_esc(self, name):
        return self.capture_pane(name)

    def cursor(self, name):
        rows = self.capture_pane(name).splitlines()
        idx = next(
            i for i in reversed(range(len(rows))) if engines.input_start_col("claude", rows[i])
        )
        col = engines.input_start_col("claude", rows[idx])
        return (col, col + len(self.rows[0])) if self.rows else (col, idx)

    def run(self, *args, **_kw):
        self.clears += 1
        self.rows = self.rows[:-1]
        return types.SimpleNamespace(returncode=0, stderr="")


def test_snd_25_our_own_residue_is_cleared_and_a_human_draft_never_is(iso):
    """SND-25 [U] clear OUR byte-equal payload out of the box; never touch anything else.

    THE INCIDENT, live 2026-10-22: one `cct send --high` to a cooking pane with clients attached
    DELIVERED the message and ALSO left a byte-complete copy of the attributed payload in the
    input box, surviving idle. Every later send then bounced rc 3 human-draft — our own litter
    wearing a human's clothes — and the pane stayed locked out until all clients detached.

    BYTES, NOT A PREDICATE, as the spec requires, and the one-byte cases are the whole unit: a
    "looks like ours" test would eventually eat somebody's unsent sentence. The prefix-stripped
    case matters most of the three — it is our own message text without the `[from x]` cct
    typed, which is exactly what a human QUOTING us would leave in the box.
    """
    from cct import messaging

    payload = "[from cct-dev-lastact] the batch is green, all six legs"

    # OURS: byte-equal -> cleared, and the box is verified empty afterwards
    pane = _Snd25Pane([payload])
    assert (
        messaging._clear_own_residue(pane, iso.name("snd25"), "claude", payload, attributed=True)
        is True
    )
    assert pane.clears >= 1 and pane.rows == [], (pane.clears, pane.rows)

    # NOT OURS: one byte in either direction, a human sentence, and our text minus the prefix
    for label, box in (
        ("one byte added", payload + "!"),
        ("one byte removed", payload[:-1]),
        ("one byte changed", payload[:-1] + "X"),
        ("a human sentence", "wait, which branch is that on?"),
        ("our words without our prefix", payload.split("] ", 1)[1]),
    ):
        pane = _Snd25Pane([box])
        got = messaging._clear_own_residue(
            pane, iso.name("snd25"), "claude", payload, attributed=True
        )
        assert got is False, f"{label}: cleared something that is not ours"
        assert pane.clears == 0, f"{label}: pressed C-u on a draft we cannot vouch for"
        assert pane.rows == [box], f"{label}: the box was modified"

    # NOTHING THERE: an empty box means nothing of ours to clear. (The "unreadable" variant this
    # used to carry was dropped: it needed a `blind` flag on the stub that no code path on this
    # route ever reaches, so it tested a case that could not occur and the floor said so.)
    empty = _Snd25Pane([])
    assert (
        messaging._clear_own_residue(empty, iso.name("snd25"), "claude", payload, attributed=True)
        is False
    )
    assert empty.clears == 0, "pressed C-u with nothing to clear"

    # UNATTRIBUTED: NO REWRITER, NO ARGUMENT -- not "no prefix", which was my first and wrong
    # reason for this gate. The beat carries its own `[heartbeat]` prefix; what it lacks is the
    # FORGED-PREFIX REWRITER, skipped whole when attribute is False. The hazard is MOST
    # reachable there: the beat body is one literal token (HB-06), a fixed known string of the
    # kind a person types verbatim while debugging heartbeats.
    bare = _Snd25Pane([payload])
    assert (
        messaging._clear_own_residue(bare, iso.name("snd25"), "claude", payload, attributed=False)
        is False
    )
    assert bare.clears == 0 and bare.rows == [payload], (bare.clears, bare.rows)

    # WRAPPED ACROSS ROWS still matches, and this case is why the comparison lives in _squash's
    # domain: input_line_text collapses whitespace and strips box chars, so a literal byte
    # compare could never match a wrapped render and the guard would silently never fire.
    half = len(payload) // 2
    wrapped = _Snd25Pane([payload[:half], payload[half:]])
    assert (
        messaging._clear_own_residue(wrapped, iso.name("snd25"), "claude", payload, attributed=True)
        is True
    )
    assert wrapped.rows == [], wrapped.rows


def test_snd_90_two_sends_at_once_to_a_dormant_agent_both_land(iso):
    """M4: both sends saw 'not live', both ran tmux new-session; one died on 'duplicate session'
    (rc 3, its text never typed)."""
    import threading

    repo = iso.repo("resume-snd2")
    uuid, _ = iso.seed_transcript(repo)
    name = iso.name("dormant2")
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    rcs = {}

    def go(tag):
        rcs[tag] = send(iso, name, f"msg-{tag}").returncode

    ts = [threading.Thread(target=go, args=(t,)) for t in ("a", "b")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert rcs == {"a": 0, "b": 0}, rcs
    for tag in ("a", "b"):
        wait_for(lambda tag=tag: len(arrivals(iso, uuid, f"msg-{tag}")) == 1, desc=f"msg-{tag}")


def test_snd_92_a_trailing_backslash_is_never_the_last_typed_byte():
    """Claude Code turns `\\` + Enter into a newline: a "restarty game\\" sat unsubmitted for
    50 min. The pane text gets a trailing space; anything else is untouched."""
    from cct import messaging

    assert messaging._pane_attribution("restarty game\\", "alex", attribute=True) == (
        "[from alex] restarty game\\ "
    )
    assert messaging._pane_attribution("a\\b", "alex", attribute=True) == "[from alex] a\\b"
    assert messaging._pane_attribution("tick\\", "x", attribute=False) == "tick\\ "
    assert messaging._pane_attribution("ok ", "alex", attribute=True) == "[from alex] ok "


def test_snd_91_a_target_that_dies_after_the_enter_is_unconfirmed_not_refused(iso):
    """W3: rc 3 says "nothing delivered, retry"; after the Enter that is a lie (the documented
    retry types the message twice). The pane died AFTER the text went in: rc 5, not rc 3."""
    import threading

    name, uuid = spawn_ready(iso, "dieafter", DROP_FIRST_INJECT="1")
    out: dict = {}

    def killer():
        # no fixed timer: the journal writes `entered` just BEFORE the Enter key, so wait for it,
        # then for the pane to repaint (the Enter landed); the 2 s cap only bounds a pane that
        # does not repaint
        from cct import outbox

        wait_for(
            lambda: any(r.get("entered_t") for r in outbox.inflight(iso.cfg, name)),
            desc="Enter about to fire",
        )
        before = iso.pane_text(name)
        with contextlib.suppress(AssertionError, TimeoutError):
            wait_for(lambda: iso.pane_text(name) != before, timeout=2.0, desc="Enter landed")
        out["kill_rc"] = iso.tmux("kill-session", "-t", "=" + name).returncode

    worker = threading.Thread(target=killer, daemon=True)
    worker.start()
    r = send(
        iso,
        name,
        "typed then the pane died",
        env={"CCT_SEND_VERIFY_TIMEOUT": "10", "CCT_SEND_MAX_ATTEMPTS": "3"},
        timeout=40,
    )
    worker.join(timeout=25)
    assert out.get("kill_rc") == 0, f"the kill did not take, so this run tested NOTHING: {out}"
    assert r.returncode == 5, r.stderr
    assert "DO NOT RETRY" in r.stderr
    rows = bus_sends(iso)  # W3: the converted exit writes its bus row, exactly one
    assert [x["status"] for x in rows] == ["delivered-unconfirmed"], rows


def test_snd_93_a_send_lock_timeout_at_the_re_enter_is_unconfirmed_not_refused(iso, monkeypatch):
    """W3: the layer-5 re-Enter takes the send lock AFTER the first Enter went in. If that wait
    times out (rc 3, "nothing delivered") the payload is already in the engine: rc 5."""
    import contextlib as _cl
    import dataclasses

    from cct import messaging
    from cct.errors import CctError, failed
    from cct.resolve import World

    name, uuid = spawn_ready(iso, "relock", DROP_FIRST_INJECT="1")
    real = messaging.throttle
    calls = {"n": 0}

    @_cl.contextmanager
    def lock(cfg, **kw):
        calls["n"] += 1
        if calls["n"] >= 2 and kw.get("target"):  # the first is the typing; the second the re-Enter
            raise failed("cct send: timed out waiting for the send lock")
        with real(cfg, **kw):
            yield

    monkeypatch.setattr(messaging, "throttle", lock)
    # the layer-5 licence: our own text is seen still sitting unsubmitted on the input line
    monkeypatch.setattr(messaging, "_payload_still_unsubmitted", lambda *a, **k: True)
    cfg = dataclasses.replace(iso.cfg, send_verify_timeout=0.5)  # nothing will ever confirm
    with pytest.raises(CctError) as ei:
        messaging.send(cfg, World(cfg), name, "lock times out at the re-Enter")
    assert calls["n"] >= 2, "the re-Enter was never reached: this run tested NOTHING"
    assert ei.value.exit_code == 5, str(ei.value)
    assert [x["status"] for x in bus_sends(iso)] == ["delivered-unconfirmed"]


# ── P1 voice: the human's own front end (voice-*) ────────────────────────────
# The token gate and the label helpers (cct/display.py), then a REAL send whose only voice
# credential is the marker + token pair a verified `cct mcp --profile voice` server puts in its
# verb children's env: the bus row and the pane prefix must read '<human> via claude-desktop'.
VOICE_TOKEN_ENV = {
    "CCT_VOICE_VIA": "claude-desktop",
    "CCT_VOICE_TOKEN": "tok-voice-1",  # what the `account` fixture's secret file holds
}


def test_voice_token_gate_and_label_helpers(iso, account, own):
    """voice: the marker means the human ONLY with the token; every unverified shape is ''."""
    import types

    from cct import display

    ok = types.SimpleNamespace(env=dict(VOICE_TOKEN_ENV))
    assert display.voice_token_ok(ok) is True
    assert display.voice_via_ok(ok) == "claude-desktop"
    own(CCT_HUMAN="alex")  # a synthetic human label (the default IS the lab's)
    assert display.voice_label(ok, "claude-desktop") == "alex via claude-desktop"
    own(CCT_HUMAN_NAME="USER")
    assert display.human_display(ok) == "USER"
    assert display.voice_label(ok, "claude-desktop") == "USER via claude-desktop"
    for env in (
        {"CCT_VOICE_VIA": "claude-desktop"},  # marker, no token
        {**VOICE_TOKEN_ENV, "CCT_VOICE_TOKEN": "not-the-token"},  # wrong token
        {k: v for k, v in VOICE_TOKEN_ENV.items() if k != "CCT_VOICE_VIA"},  # no marker
        {**VOICE_TOKEN_ENV, "CCT_VOICE_VIA": "not the tag!"},  # marker outside the charset
    ):
        cfg = types.SimpleNamespace(env=env)
        assert display.voice_via_ok(cfg) == "", env


def test_voice_a_send_with_the_marker_is_from_the_human(iso, account, own):
    """voice: a verified voice child's send is 'USER via claude-desktop' on the bus AND in the
    pane; a via-tagged origin (the relayed form) re-binds to the same label on arrival."""
    own(CCT_HUMAN_NAME="USER")
    target, _uuid = spawn_ready(iso, "vtgt")

    def as_user(*args, **env):
        r = subprocess.run(
            voice_argv(account, "send", *args),
            capture_output=True,
            text=True,
            cwd=iso.agent_root,
            env={**iso.env, **FAST_ENV, **env},
            timeout=45,
        )
        assert r.returncode == 0, r.stderr

    as_user(target, "voice: local hello", **VOICE_TOKEN_ENV)
    row = bus_sends(iso)[-1]
    assert row["from"] == "USER via claude-desktop" and row["provenance"] == "claimed"
    wait_for(
        lambda: "[from USER via claude-desktop] voice: local hello" in iso.pane_text(target),
        desc="voice pane stamp",
    )
    # the hop form: the tag rides the origin claim and is re-derived here, @host dropped
    as_user("--from", "USER@host-a via claude-desktop", target, "voice: relayed hello")
    row = bus_sends(iso)[-1]
    assert row["from"] == "USER via claude-desktop" and row["provenance"] == "claimed"
    wait_for(
        lambda: "[from USER via claude-desktop] voice: relayed hello" in iso.pane_text(target),
        desc="relayed voice pane stamp",
    )
    # and without the token the very same marker is nothing: the ladder's own word stands
    send(
        iso,
        target,
        "voice: unverified",
        env={**FAST_ENV, "CCT_VOICE_VIA": "claude-desktop"},
        check=0,
    )
    assert bus_sends(iso)[-1]["from"] != "USER via claude-desktop"
