"""INB section — the ON-WAKE INBOX (TEST_SPEC §63).

USER's four acceptance cases are inb_01..inb_04, in his words:
  (1) --on-wake to a dormant target: parked, NO revive, the file holds the row;
  (2) revive via `cct <name>`: the backlog is injected chronologically before prompt handover;
  (3) a parked row plus a later NORMAL send: the revive delivers the on-wake row first, then
      the trigger;
  (4) --on-wake to a LIVE target: immediate delivery, the inbox untouched.

Store-level facts are unit tier (no tmux); the four acceptance cases are integration, because
what they pin is ORDER IN A REAL PANE and only a real engine can show that.
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import types

import pytest
from conftest import wait_for

from cct import config, inbox, lifecycle, messaging
from cct.errors import CctError, failed
from cct.resolve import World
from cct.throttle import throttle

# An ABSENCE wait, the one kind that cannot be polled: "the drain has NOT injected" is only
# observable by giving it time and finding nothing. Same category as test_brc2's BOUND_TIMEOUT,
# and deliberately not the bare-sleep habit -- every positive fact in this file waits on an
# Event and returns the instant it holds.
LOCK_TIMEOUT = 1.0

SEND_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "8",
    "CCT_SEND_TOTAL_TIMEOUT": "12",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_TRANSPORT": "scrape",
    "CCT_SEND_THROTTLE": "0",
}


# ── unit tier: the store ──────────────────────────────────────────────────────
def test_inb_cov_inbox_dir_is_isolated_by_cct_dir(iso):
    """The new store must land INSIDE the test's CCT_DIR, or every test below would be
    writing into the real fleet's inbox. inbox_dir has no env of its own in conftest, so this
    asserts the derivation rather than trusting it."""
    cfg = config.Config.from_env(iso.env)
    assert cfg.inbox_dir.startswith(iso.cct_dir + os.sep)


def test_inb_05_rows_come_back_in_append_order_not_ts_order(iso):
    """FILE ORDER IS THE CHRONOLOGY, and `ts` is not a safe sort key.

    `ts` is a wall-clock string written by whichever process parked the row, so it can
    disagree with append order for reasons the reader cannot see: an NTP step backwards, or
    two hosts parking into one agent's queue. The store is append-only, so append order IS
    the sequence USER asked for ("chronological") and the reader must not re-sort.

    THE ROWS BELOW CARRY DESCENDING STAMPS ON PURPOSE. An earlier version of this test parked
    three rows normally and asserted they shared one `ts` — which is true, and is exactly what
    made the defect invisible: `sorted` is STABLE, so sorting by equal keys is a no-op and the
    "sort by ts" mutant SURVIVED. Equal timestamps cannot falsify a claim about sorting; only
    disagreeing ones can.
    """
    name = iso.name("store")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        for stamp, text in (
            ("2026-01-01T03:00:00Z", "first"),  # newest stamp, parked FIRST
            ("2026-01-01T02:00:00Z", "second"),
            ("2026-01-01T01:00:00Z", "third"),  # oldest stamp, parked LAST
        ):
            fh.write(json.dumps({"ts": stamp, "from": "tester", "text": text}) + "\n")
    got = [r["text"] for r in inbox.rows(iso.cfg, name)]
    assert got == ["first", "second", "third"], f"re-sorted by ts: {got}"


def test_inb_05b_two_rows_parked_in_one_second_keep_their_order(iso, monkeypatch):
    """The everyday face of the same property: `ts` has one-second resolution, so a burst of
    messages shares a stamp and carries no ordering information at all.

    THE CLOCK IS FROZEN, and the first version of this test is why. It parked three rows and
    asserted they shared one stamp — true most of the time, and FALSE whenever the burst
    straddles a second boundary. My own gate's flake leg caught it at 2 of 10 runs, with the
    stamps one second apart. That is a wall-clock value standing in for a CONDITION, which is
    the dominant flake shape in this suite; the fix is to force the condition rather than hope
    for it, so the premise is now a fact by construction and the ordering assertion is the
    test's actual content.
    """
    name = iso.name("burst")
    frozen = time.gmtime(0)
    monkeypatch.setattr(inbox.time, "gmtime", lambda *_a: frozen)
    for text in ("alpha", "beta", "gamma"):
        inbox.park(iso.cfg, name, "tester", text)
    rows = inbox.rows(iso.cfg, name)
    assert len({r["ts"] for r in rows}) == 1, "the clock is frozen: one stamp is guaranteed"
    assert [r["text"] for r in rows] == ["alpha", "beta", "gamma"]


def test_inb_06_a_torn_line_is_skipped_not_fatal(iso):
    """A single unreadable row must not wedge every future revive of that agent. The row is
    already unrecoverable; refusing to parse the file would cost the readable ones too."""
    name = iso.name("torn")
    inbox.park(iso.cfg, name, "tester", "good one")
    with open(inbox.path(iso.cfg, name), "a", encoding="utf-8") as fh:
        fh.write('{"ts": "broken", "from"\n')  # truncated mid-record
    inbox.park(iso.cfg, name, "tester", "good two")
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["good one", "good two"]


def test_inb_07_a_newer_store_is_forward_refused(iso):
    """VER-02: a reader must refuse a strictly-newer artifact rather than parse or rewrite it.
    The drain REWRITES (clears) the file, so parsing a format we do not understand and then
    deleting it would destroy messages a newer cct wrote."""
    name = iso.name("newer")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": "x", "from": "a", "text": "b", "schema": 99}) + "\n")
    with pytest.raises(CctError, match="inbox artifact is schema 99"):
        inbox.rows(iso.cfg, name)
    assert os.path.exists(inbox.path(iso.cfg, name))  # refused, NOT consumed


def test_inb_08_an_empty_file_is_not_mail(iso):
    """A zero-byte file is debris from a half-written park, not a backlog. If it counted as
    mail, every revive would spawn a titler to drain nothing — and on codex, where the titler
    spawns for no other reason, that is a process per wake forever."""
    name = iso.name("empty")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    open(inbox.path(iso.cfg, name), "w").close()
    assert inbox.has_mail(iso.cfg, name) is False


def test_inb_13_blank_and_non_object_lines_are_skipped(iso):
    """Three kinds of junk a reader must survive, because the drain DELETES the file after it:
    a blank line, and valid JSON that is not an object (a bare array or string). Each would
    otherwise raise inside the loop and strand the whole backlog of a single agent forever.

    `rec.get` on a list raises AttributeError, not a ValueError the json guard catches, so the
    isinstance check is what stops a well-formed-but-wrong-shaped line from being fatal.
    """
    name = iso.name("junk")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write("\n")  # blank
        fh.write("[1, 2, 3]\n")  # valid JSON, not an object
        fh.write('"just a string"\n')  # ditto
        fh.write(json.dumps({"ts": "t", "from": "peer", "text": "the real one"}) + "\n")
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["the real one"]


def test_inb_14_a_file_with_no_usable_rows_is_cleared_not_retried_forever(iso):
    """has_mail() is a stat(), so a file holding only junk reads as MAIL while rows() yields
    nothing. Without the clear on that path, every future revive of this agent would spawn a
    titler, find nothing to inject, and leave the file for the next one — forever, since
    nothing else ever deletes it."""
    name = iso.name("debris")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write("\n\n")
    assert inbox.has_mail(iso.cfg, name) is True  # the premise: it LOOKS like mail
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 0
    assert not os.path.exists(inbox.path(iso.cfg, name))


def test_inb_15_a_row_with_no_body_is_never_typed_as_a_bare_enter(iso, monkeypatch):
    """A bodyless row must not reach the pane. `_inject` types the text and then presses Enter,
    and a bare Enter into a pane CONFIRMS whatever row is selected — which on a resume picker
    is the lossy default. `send` refuses an empty message, so this can only arrive from a
    hand-edited or future-written file, and that is exactly when a guard has to hold."""
    name = iso.name("nobody")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": "t", "from": "peer", "text": "   "}) + "\n")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: typed.append(a[4]))
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 0  # INJECTED, not read (F4)
    assert typed == [], f"a bodyless row reached the pane: {typed}"
    assert not os.path.exists(inbox.path(iso.cfg, name))  # still cleared


def test_inb_19_the_drain_holds_the_global_injection_lock(iso, monkeypatch):
    """`_inject` documents that it runs UNDER the throttle lock and does not take it itself —
    its callers do. The drain did not, which left two defects at once:

    1. a concurrent send could splice into a half-typed backlog message, and
    2. the ordering guarantee was only probable. On a revive-by-send BOTH the send path and the
       titler drain, and without the lock the titler could inject after the trigger. That showed
       up as a 1-in-20 flake in INB-03 — a product race surfacing as a flaky test.

    Holding the lock across READ+INJECT+CLEAR serialises the two drainers and keeps the send's
    own payload (which also takes the throttle) from landing mid-backlog.
    """
    name = iso.name("locked")
    inbox.park(iso.cfg, name, "peer", "backlog")
    typed = []
    monkeypatch.setattr(messaging, "_inject", lambda *a, **_k: typed.append(a[4]))
    done = threading.Event()

    def drain_in_background():
        inbox.drain(iso.cfg, World(iso.cfg), name, "claude")
        done.set()

    with throttle(iso.cfg):  # stand in for a concurrent send holding the injection lock
        threading.Thread(target=drain_in_background, daemon=True).start()
        assert not done.wait(LOCK_TIMEOUT), "the drain injected WITHOUT the injection lock"
        assert typed == []
    assert done.wait(20), "the drain never completed after the lock was released"
    assert typed == ["[from peer] backlog"]


# ── integration tier: USER's four acceptance cases ─────────────────────────────
def _spawn_live(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def _dormant(iso, suffix):
    """A session cct can resume: a real seeded transcript uuid, no live tmux."""
    name = iso.name(suffix)
    repo = iso.repo(suffix)
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    return name


@pytest.mark.integration
def test_inb_01_on_wake_to_a_dormant_target_parks_and_does_not_revive(iso):
    """USER (1). The whole point of the flag: no revive. A normal send to a dormant target
    wakes it, and that behaviour is KEPT — this one must not."""
    name = _dormant(iso, "park")
    r = iso.run("send", "--on-wake", name, "parked update", env=SEND_ENV, check=None)
    assert r.returncode == 0
    assert "PARKED" in r.stderr
    assert [x["text"] for x in inbox.rows(iso.cfg, name)] == ["parked update"]
    assert name not in iso.live_sessions(), "it must NOT have been revived"
    assert "auto-resuming" not in r.stderr


@pytest.mark.integration
def test_inb_04_on_wake_to_a_live_target_delivers_now_and_leaves_the_inbox_alone(iso):
    """USER (4). --on-wake is about the DORMANT case only; a live agent is reachable now, and
    parking for it would silently delay a message that could have been delivered."""
    name = _spawn_live(iso, "livenow")
    r = iso.run("send", "--on-wake", name, "live hello", env=SEND_ENV, check=None)
    assert r.returncode == 0
    wait_for(lambda: "live hello" in iso.pane_text(name), desc="immediate delivery")
    assert inbox.rows(iso.cfg, name) == []
    assert not os.path.exists(inbox.path(iso.cfg, name))


@pytest.mark.integration
def test_inb_02_a_revive_injects_the_backlog_chronologically(iso):
    """USER (2). Revive by `cct <name>` (the detached form a test can drive) and the parked
    rows arrive in order, before the agent is handed over."""
    name = _dormant(iso, "revive")
    inbox.park(iso.cfg, name, "peer-a", "update one")
    inbox.park(iso.cfg, name, "peer-b", "update two")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "update two" in iso.pane_text(name), desc="backlog drained", timeout=30)
    pane = iso.pane_text(name)
    assert pane.index("update one") < pane.index("update two")  # POSITION, not presence
    assert "[from peer-a]" in pane and "[from peer-b]" in pane
    wait_for(lambda: not inbox.has_mail(iso.cfg, name), desc="inbox cleared")


@pytest.mark.integration
def test_inb_03_a_later_normal_send_delivers_the_backlog_first(iso):
    """USER (3), and the ordering guarantee that made the drain synchronous on the send path.

    The trigger message is what revives the agent, so a drain that ran in the detached titler
    would RACE it and land after it some of the time. The send path drains itself, after the
    settle wait and before typing its own payload, so the parked row provably precedes it.
    """
    name = _dormant(iso, "trigger")
    inbox.park(iso.cfg, name, "peer-a", "parked first")
    r = iso.run("send", name, "the trigger", env=SEND_ENV, check=None, timeout=60)
    assert r.returncode in (0, 5), r.stderr
    wait_for(lambda: "the trigger" in iso.pane_text(name), desc="trigger delivered", timeout=30)
    pane = iso.pane_text(name)
    assert pane.index("parked first") < pane.index("the trigger")
    assert inbox.rows(iso.cfg, name) == []


@pytest.mark.integration
def test_inb_09_broadcast_refuses_wake_and_on_wake_together(iso):
    """ONE LETTER APART, OPPOSITE MEANINGS. --wake resumes a dormant member and delivers now;
    --on-wake parks and never resumes. Honouring both would have to pick one silently, and
    would look exactly like the other one worked."""
    name = _dormant(iso, "bothflags")
    r = iso.run("broadcast", "--wake", "--on-wake", name, "msg", env=SEND_ENV, check=None)
    assert r.returncode == 1  # usage, not a failure
    assert "opposites" in r.stderr
    assert inbox.rows(iso.cfg, name) == []  # refused BEFORE any park


def _live(iso, name):
    return World(iso.cfg).has_live(name)


@pytest.mark.integration
def test_inb_10_on_wake_crosses_the_relay_and_the_far_side_parks_with_attribution(iso):
    """`cct send --on-wake host:name` rides the relay: a REAL flag plus the usual `--from`
    origin, so the far side PARKS for the dormant agent (never revives it) and the parked mail
    carries who sent it. It used to be refused outright, so the dash ssh'd `cct send` instead
    and arrived as an unknown agent."""
    from test_outbatch import _link_sh

    name = _dormant(iso, "relaypark")
    env, _down, log = _link_sh(iso)
    r = iso.run("send", "--on-wake", f"peer:{name}", "relayed update", env={**SEND_ENV, **env})
    assert r.returncode == 0 and "PARKED on-wake" in r.stderr  # the FAR side answered
    rows = inbox.rows(iso.cfg, name)
    assert len(rows) == 1 and rows[0]["text"] == "relayed update"
    assert rows[0]["from"].endswith(f"@{iso.cfg.host_label}"), rows[
        0
    ]  # origin carried, not human-cli
    hop = json.loads(log.read_text().splitlines()[-1])
    assert "--on-wake" in hop and "--from" in hop
    assert not _live(iso, name)  # parked, NOT revived


@pytest.mark.integration
def test_inb_10b_a_peer_that_cannot_park_is_refused_never_revived(iso):
    """An old far side would drop or misread --on-wake and REVIVE the agent. The feature guard
    runs in the far shell: no `on-wake-send` feature -> rc 1, nothing delivered, nothing parked."""
    from test_outbatch import _link_sh

    name = _dormant(iso, "oldpeer")
    env, _down, _log = _link_sh(iso, old=True)
    r = iso.run("send", "--on-wake", f"peer:{name}", "must not revive", env={**SEND_ENV, **env})
    assert r.returncode == 1 and "cannot park a relayed message" in r.stderr
    assert inbox.rows(iso.cfg, name) == [] and not _live(iso, name)
    # a plain send to the same old peer is untouched by the guard
    from cct import remote

    row = {"id": "a" * 16, "name": name, "msg": "m", "high": False}
    assert "--version --json" not in remote._send_cmd(iso.cfg, row, "1.1.0")


def test_inb_10c_a_batch_with_an_on_wake_row_uses_the_guarded_shell_lines(iso):
    from cct import netoutbox, remote

    plain = {"id": netoutbox.new_id(), "name": "n", "msg": "m", "high": False}
    wake = {**plain, "id": netoutbox.new_id(), "on_wake": True}
    one = remote._batch_command(iso.cfg, [plain], "1.1.0", "nn")
    assert "_batch-recv" in one.split("; else ")[0]  # an ordinary batch keeps the fast path
    both = remote._batch_command(iso.cfg, [plain, wake], "1.1.0", "nn")
    assert "_batch-recv" not in both and "on-wake-send" in both and "--on-wake" in both
    assert remote._send_call(iso.cfg, wake, "1.1.0")[0][:3] == ["send", "--on-wake", "n"]


@pytest.mark.integration
def test_inb_11_a_parked_message_is_included_in_a_backup_snapshot(iso):
    """THE STORE MUST BE SNAPSHOTTED, and it is not free. backup._sources is an EXPLICIT list
    of dirs, NOT a walk of CCT_DIR, so a new store under cct_dir is invisible to it until
    named. A parked on-wake message can sit for days waiting on an agent that may never wake,
    so the one store whose whole purpose is keeping undelivered messages would have been the
    one a restore silently lost."""
    name = iso.name("backedup")
    inbox.park(iso.cfg, name, "peer", "survive the restore")
    dest = os.path.join(iso.cct_dir, "backups")
    r = iso.run("backup", env={"CCT_TEST_BACKUP_STAMP": "20260101-000000"}, check=None)
    assert r.returncode == 0, r.stderr
    snap = os.path.join(dest, "snap-20260101-000000", "inbox", f"{name}.jsonl")
    listing = sorted(os.listdir(os.path.join(dest, "snap-20260101-000000")))
    assert os.path.isfile(snap), f"inbox absent from the snapshot; it holds {listing}"
    assert "survive the restore" in open(snap, encoding="utf-8").read()


def test_inb_12_a_crash_mid_drain_leaves_every_row_on_disk(iso, monkeypatch):
    """READ-THEN-CLEAR, pinned (architect's ruling, 2026-10-19): the file is cleared only after
    EVERY row has been typed, so a crash part-way through loses nothing.

    USER's rule is "duplicates preferred over loss", and this is the half that is actually
    dangerous to get wrong. Clearing before or during the loop would silently drop the rows
    that had not been injected yet — and nobody would ever find out, because the evidence
    deletes itself. The cost of this ordering is that the next revive re-injects the whole
    backlog, duplicating the rows that DID land; the architect withdrew pop-per-message
    (which would bound duplication to one message) as not worth a rebuild.

    The crash is injected at row TWO on purpose: one row before it has been delivered and one
    after it has not, so a mutant that clears early cannot pass by accident on an empty or
    single-row queue.
    """
    name = iso.name("crash")
    for text in ("one", "two", "three"):
        inbox.park(iso.cfg, name, "peer", text)
    typed = []

    def boom(_cfg, _world, _name, _engine, text, *_a, **_k):
        typed.append(text)
        if len(typed) == 2:
            raise RuntimeError("crash mid-drain")

    monkeypatch.setattr(messaging, "_inject", boom)
    with pytest.raises(RuntimeError):
        inbox.drain(iso.cfg, World(iso.cfg), name, "claude")
    assert len(typed) == 2, "premise: the crash lands mid-backlog, not before or after it"
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["one", "two", "three"]


@pytest.mark.integration
def test_inb_03b_the_send_path_itself_drains_before_typing_its_payload(iso):
    """THE SEND-PATH DRAIN, pinned where it is the ONLY mechanism that can deliver.

    INB-03 revives the target, and a revive also starts the titler — whose drain can satisfy
    the ordering assertion on its own. So INB-03 proves the end-to-end outcome but only
    PROBABILISTICALLY pins which code produced it: with the send-path drain removed, the arm
    SURVIVED because the titler won the race on this machine. Two mechanisms, one assertion.

    Here the target is already LIVE, so no revive happens and no titler is ever spawned. The
    backlog can only reach the pane through the send path's own drain, and it must still land
    before the payload. This is also exactly the case the `has_mail()` keying exists for
    (rather than keying on `resumed`): an agent woken by a human attach still has its standing
    list delivered first on the next send.
    """
    name = _spawn_live(iso, "livemail")
    inbox.park(iso.cfg, name, "peer-a", "backlog line")  # parked while it was reachable
    r = iso.run("send", name, "payload line", env=SEND_ENV, check=None, timeout=60)
    assert r.returncode in (0, 5), r.stderr
    wait_for(lambda: "payload line" in iso.pane_text(name), desc="payload delivered", timeout=30)
    pane = iso.pane_text(name)
    assert "backlog line" in pane, "the send path never drained the backlog"
    assert pane.index("backlog line") < pane.index("payload line")
    assert inbox.rows(iso.cfg, name) == []


@pytest.mark.integration
def test_inb_16_on_wake_to_a_name_cct_does_not_know_is_refused(iso):
    """Parking for an unknown name would write a file nothing will ever drain: the drain only
    runs on a revive, and cct cannot revive a session it has no mapping for. A silent accept
    would look exactly like a delivery that is merely pending."""
    ghost = iso.name("ghost")  # never spawned, no mapping
    r = iso.run("send", "--on-wake", ghost, "into the void", env=SEND_ENV, check=None)
    assert r.returncode == 1  # usage, not a retryable failure
    assert "has no mapping" in r.stderr
    assert not os.path.exists(inbox.path(iso.cfg, ghost))


@pytest.mark.integration
def test_inb_17_a_debris_inbox_announces_nothing_on_the_send_path(iso):
    """has_mail() is a stat(), so a file holding only unusable rows reads as MAIL and the drain
    runs and delivers NOTHING. The send must not then claim it delivered parked messages — a
    count of zero reported as a delivery is the sort of line an operator later builds a wrong
    theory on. The file is still cleared, so this cannot repeat forever."""
    name = _spawn_live(iso, "debrissend")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write("\n[1,2]\n")  # looks like mail to stat(), yields no rows
    r = iso.run("send", name, "ordinary message", env=SEND_ENV, check=None, timeout=60)
    assert r.returncode in (0, 5), r.stderr
    wait_for(lambda: "ordinary message" in iso.pane_text(name), desc="delivery")
    assert "parked on-wake message" not in r.stderr
    assert not os.path.exists(inbox.path(iso.cfg, name))


@pytest.mark.integration
def test_inb_18_a_debris_inbox_is_cleared_on_the_revive_path_too(iso):
    """The same debris reaching the TITLER's drain instead of the send path's. Asserted by the
    file disappearing, which is the only observable the detached titler leaves behind — and it
    is sufficient, because only the drain unlinks it."""
    name = _dormant(iso, "debrisrevive")
    os.makedirs(iso.cfg.inbox_dir, exist_ok=True)
    with open(inbox.path(iso.cfg, name), "w", encoding="utf-8") as fh:
        fh.write("\n\n")
    assert inbox.has_mail(iso.cfg, name) is True  # premise: the titler will be spawned for it
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    wait_for(
        lambda: not os.path.exists(inbox.path(iso.cfg, name)), desc="debris cleared", timeout=30
    )


def _dormant_in_fleet(iso, suffix, fleet, tag=None):
    """A dormant member of `fleet` (and optionally carrying `tag`)."""
    name = iso.name(suffix)
    repo = iso.repo(suffix)
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(name, uuid=uuid, cwd=repo, fleet=fleet, tags=[tag] if tag else [])
    return name


@pytest.mark.integration
def test_inb_20_broadcast_on_wake_parks_dormant_members_under_fleet_and_tag(iso):
    """F1, reviewer-measured at f1ff866: 0 of 2 parked under `--fleet` AND under `--tag`, rc 3,
    while the explicit-name form parked 2 of 2.

    TARGET SELECTION HAPPENS IN broadcast(), BEFORE send() EVER RUNS, and it consulted only
    `wake` — so threading `on_wake` down to send() parked nothing on the bulk selectors. Those
    are the documented headline use ("a standing list of updates" at fleet scale) and the shape
    `fleets-tags.md` advertises, and the advice printed instead was `--wake`, whose behaviour is
    the one thing `--on-wake` exists to prevent. rc 3 is RETRY in the fleet contract, so a
    wrapper would retry a condition that can never succeed.

    INB-09, the unit's only broadcast test, used an EXPLICIT NAME — which `_resolve_targets`
    returns verbatim — so it could not see this. A selector test is a different test.
    """
    fleet = iso.name("flt-ow")
    iso.repo("flt-ow")
    a = _dormant_in_fleet(iso, "ow-a", fleet, tag="standing")
    b = _dormant_in_fleet(iso, "ow-b", fleet, tag="standing")

    r = iso.run(
        "broadcast", "--on-wake", "--fleet", fleet, "fleet update", env=SEND_ENV, check=None
    )
    assert r.returncode == 0, r.stderr
    assert [x["text"] for x in inbox.rows(iso.cfg, a)] == ["fleet update"]
    assert [x["text"] for x in inbox.rows(iso.cfg, b)] == ["fleet update"]
    assert "use --wake" not in r.stderr, "advised the flag --on-wake exists to avoid"
    assert a not in iso.live_sessions() and b not in iso.live_sessions()  # nothing revived

    inbox.clear(iso.cfg, a)
    inbox.clear(iso.cfg, b)
    r2 = iso.run(
        "broadcast", "--on-wake", "--tag", "standing", "tag update", env=SEND_ENV, check=None
    )
    assert r2.returncode == 0, r2.stderr
    assert [x["text"] for x in inbox.rows(iso.cfg, a)] == ["tag update"]
    assert [x["text"] for x in inbox.rows(iso.cfg, b)] == ["tag update"]


@pytest.mark.integration
def test_inb_21_broadcast_without_on_wake_still_skips_dormant_members(iso):
    """The negative control for F1: the skip notice and its `--wake` advice are CORRECT when
    `--on-wake` was not asked for, so the fix must not turn a plain fleet broadcast into a
    silent park."""
    fleet = iso.name("flt-plain")
    iso.repo("flt-plain")
    a = _dormant_in_fleet(iso, "pl-a", fleet)
    r = iso.run("broadcast", "--fleet", fleet, "plain update", env=SEND_ENV, check=None)
    assert r.returncode != 0  # no live targets matched
    assert "use --wake" in r.stderr
    assert inbox.rows(iso.cfg, a) == []  # NOT parked


@pytest.mark.integration
def test_inb_22_rename_carries_the_inbox_and_declines_a_collision(iso):
    """F2, reviewer-measured at f1ff866: `cct rename` returned 0 and left `inbox/old.jsonl`
    behind, so the renamed agent drained nothing and the next occupant of a recycled name would
    drain a stranger's mail on its first wake — and `backup` snapshotted the orphan.

    `_sweep_satellites` is the explicit registry of name-keyed state a rename has to chase, and
    its own docstring says "Do not add satellites; a file a rename must chase is the hazard."
    This unit added one, so it belongs in the list — which also buys `_move_satellite`'s
    destination-exists DECLINE, the right answer for a recycled name: refuse to merge two
    agents' mail loudly rather than concatenate it silently.
    """
    old, new = iso.name("inbren-old"), iso.name("inbren-new")
    iso.write_mapping(old, uuid="", cwd=iso.agent_root)
    inbox.park(iso.cfg, old, "peer", "parked before the rename")
    r = iso.run("rename", old, new, check=None)
    assert r.returncode == 0, r.stderr
    assert [x["text"] for x in inbox.rows(iso.cfg, new)] == ["parked before the rename"]
    assert not inbox.has_mail(iso.cfg, old), "rows stranded under the old name"

    # COLLISION: both names hold mail -> decline loudly, and lose nothing.
    old2, new2 = iso.name("coll-old"), iso.name("coll-new")
    iso.write_mapping(old2, uuid="", cwd=iso.agent_root)
    inbox.park(iso.cfg, old2, "peer", "senders own mail")
    inbox.park(iso.cfg, new2, "peer", "occupants own mail")
    r2 = iso.run("rename", old2, new2, check=None)
    assert "satellite NOT moved" in r2.stderr
    assert [x["text"] for x in inbox.rows(iso.cfg, new2)] == ["occupants own mail"]
    assert [x["text"] for x in inbox.rows(iso.cfg, old2)] == ["senders own mail"]


def test_inb_23_the_drain_is_ordered_above_the_verification_window():
    """STRUCTURAL ORDER-PIN, deliberately NOT a behavioural arm (architect's ruling, 2026-10-20).

    It asserts source ORDER and nothing about behaviour, because behaviour here is not reachable
    by a simple test: see the declared survivor in TEST_SPEC §63. The order is free and is the
    only order that can ever matter, so this exists to stop it eroding silently under a later
    edit — it reddens on a pure move of the drain below `since` and claims nothing more.
    """
    src = pathlib.Path(messaging.__file__).read_text()
    assert src.index("if inbox.has_mail(cfg, target):") < src.index("since = time.time() - 1.0")


@pytest.mark.integration
def test_inb_24_send_human_refuses_on_wake_rather_than_dropping_it(iso):
    """F10. `_parse_send_flags` accepts `--on-wake` for both verbs with no `dm_only` guard,
    unlike `--fyi`, and `_send_human_cli` never received it — so it looked exactly like it
    worked. Parking makes no sense on the human feed: there is no dormant agent to wake and
    nothing would ever drain it. This unit states the principle twice already, for the host hop
    and for `--wake`: a dropped flag is worse than a refusal."""
    r = iso.run("send-human", "--on-wake", "parked for a human?", env=SEND_ENV, check=None)
    assert r.returncode == 1  # usage, not a retryable failure
    assert "does not apply to the human feed" in r.stderr


@pytest.mark.integration
def test_inb_25_a_revive_drain_leaves_a_bus_row_the_titler_cannot_swallow(iso):
    """F5. The titler is spawned with stdout=stderr=DEVNULL, so `_drain_inbox`'s print could
    never reach anyone, and a drain that REFUSED was equally invisible — `_inject` raises on a
    human draft, a tmux failure or a refused Enter, and `rows()` raises on a forward-refused
    generation, any of which killed the detached titler before `/rename` with no output
    anywhere. That is USER's acceptance case 2, the headline path, and it was the one of the two
    drain call sites with no observable at all.

    The bus row also closes the parked -> delivered story: until now a row sat at
    `status=parked-on-wake` forever with nothing ever recording the handover.
    """
    name = _dormant(iso, "busrow")
    inbox.park(iso.cfg, name, "peer-a", "update that must be auditable")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    # WAIT ON THE BUS ROW, WHICH IS THE LAST OBSERVABLE, not on has_mail, which is an EARLIER
    # one that merely correlates. `drain()` ends with `clear()` INSIDE `with throttle(cfg)`, so
    # has_mail goes False while the flock is still held; the row is written by the CALLER after
    # drain() returns and the flock releases (lifecycle.py:563), in the detached titler PROCESS.
    # So this wait used to be satisfied STRICTLY BEFORE the thing the next line asserts, across
    # a process boundary the scheduler can stretch arbitrarily. Found by cct-rev-lastact as a
    # 1-in-6 red across six full-suite make check runs (0 in ten runs of the 58-suite flake
    # configuration, which does not produce the same co-scheduling pressure). Waiting on the row
    # makes the has_mail wait redundant rather than additional, because the row is written after
    # clear. THE RULE: wait on exactly the condition you are about to assert.
    wait_for(
        lambda: any("inbox-drain" in l for l in iso.bus_lines()),
        desc="the drain bus row",
        timeout=30,
    )
    rows = [json.loads(l) for l in iso.bus_lines() if "inbox-drain" in l]
    assert rows, "the revive drain left no bus row: it is unobservable again"
    assert rows[-1]["status"] == "drain-delivered"
    assert name in rows[-1]["text"]


def test_inb_26_parked_mail_is_not_counted_as_a_confirmed_delivery(iso):
    """F3. `bus_unconfirmed_rate.py` counted `delivered-unconfirmed` and `delivered-queued`, then
    computed `confirmed = total - unconfirmed - queued`. The new `parked-on-wake` status landed
    in that remainder, so the metric that exists to measure UNDELIVERED messages reported the one
    status meaning "accepted, never delivered" as delivered.

    Counted in its own bucket rather than dropped from `total`: the send happened and the
    operator asked for it, so hiding it would understate how much of the fleet's traffic is
    still in flight.

    A NEW BUS STATUS HAS ITS OWN CONSUMER LIST, which is a fifth place beyond the four a new
    STORE must register (backup._sources, _KNOWN_PROFILE_KEYS, schema.KNOWN, the exact-registry
    test). Today that list has exactly one entry, which is what made it cheap to miss.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "synthetic-bus.jsonl")
    base = {"ts": "t", "from": "a", "to": "b", "project": "p", "priority": "normal", "kind": "send"}
    with open(bus, "w", encoding="utf-8") as fh:
        for st in (
            None,
            "delivered-unconfirmed",
            "delivered-queued",
            "parked-on-wake",
            "parked-on-wake",
        ):
            row = dict(base, text="x")
            if st:
                row["status"] = st
            fh.write(json.dumps(row) + "\n")
    out = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py"],
        env={**iso.env, "CCT_BUS": bus},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert "parked          2 =  40.0%" in out.stdout, out.stdout
    assert "confirmed       1 =  20.0%" in out.stdout, out.stdout  # was 3 = 60.0%


def test_inb_27_a_refused_revive_drain_leaves_a_bus_row_and_still_raises(iso, monkeypatch):
    """F5's OTHER DIRECTION, which the reviewer named and I then shipped untested: "a drain that
    REFUSES is equally invisible".

    `_inject` raises on a human draft in the input line, on a tmux failure and on a refused
    Enter, and `rows()` raises on a forward-refused generation. Any of those kills the DETACHED
    titler before `/rename` and before the brief, with stdout and stderr both DEVNULL — so
    without a bus row, "it worked" and "it refused" are indistinguishable on the one path that
    is USER's acceptance case 2.

    The refusal must still PROPAGATE: the row is a record, not a swallow. Driven in-process
    because the titler is a subprocess no test can monkeypatch into.
    """
    name = _dormant(iso, "refused")
    inbox.park(iso.cfg, name, "peer", "an update that cannot be injected")
    monkeypatch.setattr(
        inbox, "drain", lambda *a, **k: (_ for _ in ()).throw(failed("pane refused"))
    )
    with pytest.raises(CctError, match=r"^pane refused$"):
        lifecycle._drain_inbox(iso.cfg, World(iso.cfg), name, {"engine": "claude"})
    rows = [json.loads(l) for l in iso.bus_lines() if "inbox-drain" in l]
    assert rows, "a refused drain left no trace at all"
    assert rows[-1]["status"] == "drain-refused"
    assert "REFUSED" in rows[-1]["text"] and name in rows[-1]["text"]


def test_inb_35_a_revive_drain_that_finds_the_mail_already_taken_says_nothing(
    iso, monkeypatch, capsys
):
    """The send path's drain can empty the inbox between `has_mail` and this drain's lock: the
    revive then delivered nothing, and must not claim a delivery on the bus or on stderr."""
    name = _dormant(iso, "beaten")
    inbox.park(iso.cfg, name, "peer", "taken by the other drainer")
    monkeypatch.setattr(inbox, "drain", lambda *a, **k: 0)
    lifecycle._drain_inbox(iso.cfg, World(iso.cfg), name, {"engine": "claude"})
    assert not [l for l in iso.bus_lines() if "inbox-drain" in l]
    assert "delivered" not in capsys.readouterr().err


@pytest.mark.integration
@pytest.mark.integration
def test_inb_29_a_real_park_row_still_reaches_the_parked_bucket(iso):
    """THE INTERACTION THE ALLOW-LIST CREATED, pinned BEHAVIOURALLY at the join.

    F3's parked bucket keys on STATUS; the metric's new filter keys on KIND. So if the park
    log site ever writes a NON-send kind -- a dedicated `inbox-park`, say, which is a natural
    refactor now that `inbox-drain` exists -- the filter would drop park rows, F3's bucket
    would silently zero, and the defect F3 fixed would be restored on the live bus with no test
    going red. The reviewer verified the code is correct today (park logs with the `kind`
    variable, defaulting to "send"); this pins that it STAYS correct.

    `test_inb_26` cannot catch it: its synthetic rows HARDCODE `"kind": "send"`, which predates
    the allow-list, so it would keep passing while the real bus broke. Same recurring shape --
    a test that passes for a reason other than the property -- so this one parks through the
    REAL path and lets the metric read the REAL row, asserting no literal of its own.
    """
    name = _dormant(iso, "parkkind")
    r = iso.run("send", "--on-wake", name, "parked update", env=SEND_ENV, check=None)
    assert r.returncode == 0 and "PARKED" in r.stderr
    assert any('"parked-on-wake"' in l for l in iso.bus_lines()), "the park left no bus row"
    out = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py"],
        env={**iso.env, "CCT_BUS": iso.cfg.bus},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    parked = int(re.search(r"parked\s+(\d+) =", out.stdout).group(1))
    assert parked >= 1, (
        f"a REAL park row did not reach the parked bucket:\n{out.stdout}\n"
        "the allow-list is dropping the kind the park path writes, so F3's bucket is zeroed"
    )


def test_inb_28_the_send_path_drain_leaves_a_bus_row_too(iso):
    """F5 REACHED ONLY ONE OF THE TWO DRAIN SITES, which I claimed it reached generally.

    `lifecycle.py` logged `drain-delivered` / `drain-refused`; `messaging.py` drained and
    printed to STDERR only, writing no row. So "a drain leaves a bus row" held for the titler
    path and NOT for the send path -- the one a human triggers. Found by me after handover and
    parked; the reviewer's own F5 measurement had sampled the titler path.

    Target is already LIVE so no titler exists: the row can only come from the send path.
    """
    name = _spawn_live(iso, "sendrow")
    inbox.park(iso.cfg, name, "peer-a", "auditable backlog")
    r = iso.run("send", name, "payload", env=SEND_ENV, check=None, timeout=60)
    assert r.returncode in (0, 5), r.stderr
    wait_for(
        lambda: any("inbox-drain" in l for l in iso.bus_lines()),
        desc="the send-path drain bus row",
        timeout=30,
    )
    rows = [json.loads(l) for l in iso.bus_lines() if "inbox-drain" in l]
    assert rows, "the send-path drain left no bus row"
    assert rows[-1]["status"] == "drain-delivered"
    assert name in rows[-1]["text"] and "before a send" in rows[-1]["text"]


def test_inb_28b_a_refused_send_path_drain_leaves_a_row_and_still_raises(iso, monkeypatch):
    """INB-28's refusal half, written because the REFUSAL half is the one I have now shipped
    untested three times: F5's own row, `--_no-attribution`'s host-hop guard, and this. The
    pattern is mine and the coverage leg is what keeps catching it, as uncovered statements
    rather than as a failing test.

    Driven in-process: `iso.run` is a subprocess that no monkeypatch reaches, which is the same
    reason INB-27 drives the revive path in-process.
    """
    name = _spawn_live(iso, "sendrefuse")
    inbox.park(iso.cfg, name, "peer", "an update that cannot be injected")
    monkeypatch.setattr(
        inbox, "drain", lambda *a, **k: (_ for _ in ()).throw(failed("pane refused"))
    )
    with pytest.raises(CctError, match=r"^pane refused$"):
        messaging.send(iso.cfg, World(iso.cfg), name, "payload")
    rows = [json.loads(l) for l in iso.bus_lines() if "inbox-drain" in l]
    assert rows, "a refused send-path drain left no trace at all"
    assert rows[-1]["status"] == "drain-refused"
    assert "REFUSED" in rows[-1]["text"] and name in rows[-1]["text"]
    assert "send path" in rows[-1]["text"]  # distinguishes it from the revive row


def test_inb_30_a_dm_row_is_not_counted_as_a_confirmed_delivery(iso):
    """THE ALLOW-LIST MUST NOT READMIT `dm`, which is the HUMAN FEED and not a pane delivery.

    `dm` sat in `_SEND_KINDS` and did not belong: `monitor.py` logs a login alert with
    `to="human"`, so it never injects into an agent pane and cannot carry a pane-delivery status.
    Measured on the live bus: 779 dm rows, ZERO with `delivered-unconfirmed` or
    `delivered-queued`, 779 of 779 status-absent -- all landing in the `confirmed` remainder,
    the same defect the 736 lifecycle rows had, on a larger population.

    HOW IT WAS FOUND, because the method is the transferable part: cct-rev-lastact and I both
    measured "736 non-send rows" using the SAME definition, so our agreement tested the DATA and
    not the DEFINITION. Two measurements agreeing is independent evidence only if they do not
    share the component that generates the answer. The independent check was asking what the
    kinds MEAN, which GR-13 now does mechanically.

    Six synthetic rows: three real sends (one unconfirmed, one queued, one confirmed) and three
    `dm` rows. Only the sends may be counted, so the dm rows must change NO number -- the
    reviewer's invariant: a filter that touches a numerator reached something it should not.
    """
    os.makedirs(iso.cct_dir, exist_ok=True)
    bus = os.path.join(iso.cct_dir, "dm-bus.jsonl")
    base = {"ts": "t", "from": "a", "to": "b", "project": "p", "priority": "normal"}
    with open(bus, "w", encoding="utf-8") as fh:
        for kind, st in (
            ("send", None),
            ("send", "delivered-unconfirmed"),
            ("send", "delivered-queued"),
            ("dm", None),
            ("dm", None),
            ("dm", None),
        ):
            row = dict(base, kind=kind, text="x")
            if st:
                row["status"] = st
            fh.write(json.dumps(row) + "\n")
    out = subprocess.run(
        [sys.executable, "_scripts/bus_unconfirmed_rate.py"],
        env={**iso.env, "CCT_BUS": bus},
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    # THREE sends, not six rows: the dm rows are outside the metric entirely
    assert "sends=3" in out.stdout, out.stdout
    assert "unconfirmed     1 =  33.3%" in out.stdout, out.stdout
    assert "queued          1 =  33.3%" in out.stdout, out.stdout
    assert "confirmed       1 =  33.3%" in out.stdout, out.stdout


# ── INB-31 a park DURING a drain is never lost ─────────────────────────────────
def test_inb_31_a_row_parked_while_the_drain_runs_survives_the_clear(iso, monkeypatch):
    """The drain held the THROTTLE across read+inject+clear, and park() takes only the inbox
    file's flock -- two different locks. A park that landed between rows() and clear() was
    unlinked with the file it had just been fsynced into: a parked message silently gone, in
    a window as long as the whole injection sequence. The drain now also holds the file lock,
    so the park WAITS; and when it wakes holding an inode the drain unlinked, it re-opens the
    path and lands in the fresh file. Forced with threads and events, never a sleep: the park
    is started from INSIDE the drain's injection, so it provably overlaps."""
    name = iso.name("race")
    inbox.park(iso.cfg, name, "peer", "old")
    parked_started = threading.Event()
    park_done = threading.Event()
    typed = []

    def park_in_background():
        parked_started.set()
        inbox.park(iso.cfg, name, "late", "new")  # blocks on the file lock the drain holds
        park_done.set()

    def inject(_cfg, _world, _name, _engine, text, *_a, **_k):
        typed.append(text)
        threading.Thread(target=park_in_background, daemon=True).start()
        assert parked_started.wait(LOCK_TIMEOUT)
        # the park must NOT complete while the drain holds the inbox: that is the lock
        assert not park_done.wait(LOCK_TIMEOUT), "park() wrote while the drain was mid-flight"

    monkeypatch.setattr(messaging, "_inject", inject)
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 1
    assert typed == ["[from peer] old"]
    assert park_done.wait(20), "the park never completed after the drain released the lock"
    # the late row is on disk IN A FRESH FILE, not in the unlinked one
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["new"]
    assert inbox.has_mail(iso.cfg, name)


def test_inb_31b_park_reopens_when_the_locked_inode_was_replaced_not_only_unlinked(
    iso, monkeypatch
):
    """The inode check has two false arms: the path is GONE (the drain's unlink) and the path
    names a DIFFERENT file (a rename landed a fresh inbox there). Both route the row into
    whatever the path names now. Forced deterministically by swapping the file under the first
    flock, so the retry loop is exercised exactly once."""
    import fcntl as _fcntl

    name = iso.name("swap")
    p = inbox.path(iso.cfg, name)
    inbox.park(iso.cfg, name, "peer", "first")  # the file exists
    real_flock = _fcntl.flock
    swapped = []

    def flock_then_swap(fd, op):
        real_flock(fd, op)
        if op == _fcntl.LOCK_EX and not swapped:
            swapped.append(True)
            os.replace(p + ".fresh", p)  # a different inode now sits at the path

    with open(p + ".fresh", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": "t", "from": "other", "text": "fresh"}) + "\n")
    monkeypatch.setattr(_fcntl, "flock", flock_then_swap)
    inbox.park(iso.cfg, name, "late", "second")
    assert swapped == [True]  # the swap happened under the FIRST lock, so the loop retried
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["fresh", "second"]


def test_inb_31c_a_drain_with_no_inbox_file_is_zero_and_touches_nothing(iso, monkeypatch):
    name = iso.name("nofile")
    monkeypatch.setattr(messaging, "_inject", lambda *a, **k: pytest.fail("typed into a pane"))
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 0
    assert not os.path.exists(inbox.path(iso.cfg, name))  # the probe open never created one


@pytest.mark.integration
def test_inb_32_a_refusal_mid_drain_keeps_only_the_rows_that_did_not_land(iso, monkeypatch):
    """B7: row 1 is typed, row 2 is REFUSED (human draft): the file must keep rows 2 and 3 only,
    so the next drain types each of them once and row 1 is not typed again. (A crash, as opposed
    to a refusal, still keeps every row: test_inb_12.)"""
    name = iso.name("refuse")
    for text in ("one", "two", "three"):
        inbox.park(iso.cfg, name, "peer", text)
    typed = []

    def refuse_second(_cfg, _world, _name, _engine, text, *_a, **_k):
        if text.endswith("two") and "refused" not in typed:
            typed.append("refused")
            raise failed("human draft in the input line")
        typed.append(text)

    monkeypatch.setattr(messaging, "_inject", refuse_second)
    with pytest.raises(CctError, match=r"^human draft in the input line$"):
        inbox.drain(iso.cfg, World(iso.cfg), name, "claude")
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["two", "three"]
    assert inbox.drain(iso.cfg, World(iso.cfg), name, "claude") == 2
    assert typed == ["[from peer] one", "refused", "[from peer] two", "[from peer] three"]
    assert inbox.rows(iso.cfg, name) == []
    # a file that cannot be rewritten leaves every row (duplicates over loss) and still raises
    for text in ("a", "b"):
        inbox.park(iso.cfg, name, "peer", text)
    monkeypatch.setattr(inbox.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("ro")))
    monkeypatch.setattr(
        messaging, "_inject", lambda *a, **k: (_ for _ in ()).throw(failed("refused"))
    )
    with pytest.raises(CctError, match=r"^refused$"):
        inbox.drain(iso.cfg, World(iso.cfg), name, "claude")
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["a", "b"]


class _EatsFirstEnter:
    """A pane whose first Enter after a wake is swallowed: the typed text stays in the box."""

    def __init__(self, eats=1):
        self.box, self.eats, self.enters, self.human = "", eats, 0, False

    def has_human_client(self, name):
        return self.human

    def capture_pane(self, name, scrollback=0):
        return f"─────\n ❯ {self.box}\n─────\n"

    def send_enter(self, name):
        self.enters += 1
        if self.eats:
            self.eats -= 1
        else:
            self.box = ""
        return True


def test_inb_33_a_swallowed_enter_keeps_the_parked_rows(iso, monkeypatch):
    """W4: the drain counted a row as gone the moment _inject returned and unlinked the file; an
    Enter eaten after a wake left the text in the box and the message nowhere else."""
    name = iso.name("swallow")
    for text in ("one", "two"):
        inbox.park(iso.cfg, name, "peer", text)
    pane = _EatsFirstEnter(eats=2)  # the first Enter and the drain's one re-Enter are both eaten
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def type_it(_cfg, _world, _name, _engine, text, *_a, **_k):
        pane.box = text

    monkeypatch.setattr(messaging, "_inject", type_it)
    world = types.SimpleNamespace(tmux=pane)
    assert inbox.drain(iso.cfg, world, name, "claude") == 0
    assert [r["text"] for r in inbox.rows(iso.cfg, name)] == ["one", "two"]  # nothing lost
    assert pane.enters == 1  # re-Entered once, then stopped


def test_inb_33b_one_swallowed_enter_is_repaired_by_the_re_enter(iso, monkeypatch):
    name = iso.name("swallow1")
    for text in ("one", "two"):
        inbox.park(iso.cfg, name, "peer", text)
    pane = _EatsFirstEnter(eats=0)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(
        messaging, "_inject", lambda _c, _w, _n, _e, text, *_a, **_k: setattr(pane, "box", text)
    )
    assert inbox.drain(iso.cfg, types.SimpleNamespace(tmux=pane), name, "claude") == 2
    assert inbox.rows(iso.cfg, name) == [] and pane.enters == 2  # one re-Enter per typed row


def test_inb_33c_a_humans_short_text_is_never_re_entered(iso, monkeypatch):
    """#1120: `ok` is a substring of the payload; the drain must not press Enter on it."""
    name = iso.name("swallowh")
    inbox.park(iso.cfg, name, "peer", "look at the tokens now")
    pane = _EatsFirstEnter(eats=0)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def type_then_human(_c, _w, _n, _e, text, *_a, **_k):
        pane.box = "ok"  # Enter accepted, a human then typed `ok`

    monkeypatch.setattr(messaging, "_inject", type_then_human)
    monkeypatch.setattr(pane, "send_enter", lambda n: setattr(pane, "enters", pane.enters + 1))
    assert inbox.drain(iso.cfg, types.SimpleNamespace(tmux=pane), name, "claude") == 1
    assert pane.enters == 0 and inbox.rows(iso.cfg, name) == []


def test_inb_33d_attached_human_blocks_re_enter_unless_box_is_exactly_ours(iso, monkeypatch):
    name = iso.name("swallowa")
    pane = _EatsFirstEnter(eats=1)
    pane.human = True
    monkeypatch.setattr(time, "sleep", lambda s: None)
    world = types.SimpleNamespace(tmux=pane)
    payload = "x" * 40 + "tail text that is long enough to need a tail match"
    # our payload plus a human's trailing keystrokes still ends differently: not ours
    pane.box = payload + " hmm"
    assert inbox._swallowed(world, name, "claude", payload) is False and pane.enters == 0
    # a box holding only the payload's tail (not exact) while a human is attached: no Enter
    pane.box = payload.replace(" ", "")[-32:]
    assert inbox._swallowed(world, name, "claude", payload) is False and pane.enters == 0
    # exactly ours with a human attached: the swallowed-Enter repair still runs
    pane.box = payload
    assert inbox._swallowed(world, name, "claude", payload) is True and pane.enters == 1


class _VibePane:
    """A vibe idle pane whose composer row holds `box` (the measured 3.2.3 shape); the first
    `eats` Enters are swallowed (the box keeps the marker), later ones submit and empty it."""

    def __init__(self, box="", eats=0):
        self.box, self.eats, self.enters = box, eats, 0

    def has_human_client(self, name):
        return False

    def capture_pane(self, name, scrollback=0):
        mid = f"> {self.box}" if self.box else ">"
        return "\n".join(
            [
                "  Done. The addendum is applied.",
                "─" * 40 + " Mistral Large 4[high] · auto approve |",
                mid,
                "─" * 40,
                "← sessions · ~/Agent/x  usage ▏  0% · ctx ███▏  95.2k/400k",
            ]
        )

    def send_enter(self, name):
        self.enters += 1
        if self.eats:
            self.eats -= 1
        else:
            self.box = ""
        return True


def test_inb_34_a_swallowed_enter_over_our_vibe_marker_is_repaired_by_count(iso, monkeypatch):
    """P1 2026-12-21: the drain's swallowed-Enter repair must recognise OUR collapsed vibe
    paste — the marker's exact count names the parked payload — and must NEVER press Enter on
    a marker whose count is not ours (that is a human's paste sitting in their box)."""
    name = iso.name("swallowv")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    payload = "v" * 1279
    # our marker, re-Enter swallowed again: still unsubmitted, the row must stay
    pane = _VibePane("[Pasted 1279 characters]", eats=1)
    assert inbox._swallowed(types.SimpleNamespace(tmux=pane), name, "vibe", payload) is True
    assert pane.enters == 1 and pane.box == "[Pasted 1279 characters]"
    # our marker, the re-Enter submits: gone, the drain may drop the row
    pane = _VibePane("[Pasted 1279 characters]", eats=0)
    assert inbox._swallowed(types.SimpleNamespace(tmux=pane), name, "vibe", payload) is False
    assert pane.enters == 1 and pane.box == ""
    # a count nobody parked: a HUMAN's paste — no Enter at all
    foreign = _VibePane("[Pasted 42 characters]")
    assert inbox._swallowed(types.SimpleNamespace(tmux=foreign), name, "vibe", payload) is False
    assert foreign.enters == 0 and foreign.box == "[Pasted 42 characters]"
