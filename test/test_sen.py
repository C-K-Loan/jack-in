"""SEN — SND-SENTINEL: an unknown sender must leave a RECORD and raise a NUDGE (unit G).

Two tiers, same split the other identity suites use:
  * in-process unit drives for the dispositions, the throttle, the loop guard and the count —
    every one of which has to be exercised without a real DM, because the whole point of the
    module is that it sends one;
  * integration (`iso`, real tmux, real subprocess `cct`) for the three DELIVERY SITES, where the
    thing under test is that the hook is actually WIRED — a unit test of `note_unknown_sender`
    cannot tell a wired site from an unwired one.

Every test is fix-revert honest. The record-is-unconditional case (SEN-01) is the one that found a
real defect during the build: `parse_addr` RAISES on a malformed `CCT_ALERT_TARGET`, the outer
swallow caught it, and a bad config silently wrote NO row at all.
"""

import io
import json
import os

import pytest

from cct import alerts, fleet
from cct import provenance as prov_mod
from cct.config import Config
from cct.names import validate_name
from cct.provenance import PROVENANCE_VALUES, UNKNOWN, Peer

KW = {"target": "tgt", "text": "hello", "sender": "unknown-agent@host-a", "provenance": UNKNOWN}


def _cfg(tmp_path, **env):
    """A Config whose every store is inside tmp_path. CCT_PROFILE is pointed at a path that does
    not exist on purpose: a test that reads the real ~/.cct profile is not a test of this box."""
    base = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_PROFILE": str(tmp_path / "no-such-profile"),
        "CCT_HOST": "testbox",
    }
    base.update(env)
    return Config.from_env(base)


class _Tmux:
    def __init__(self, live):
        self.live = set(live)

    def has_session(self, name):
        return name in self.live


class _World:
    """The two reads `_route` makes, and nothing else — a fake with a method the path under test
    never calls is an uncovered line the floor reports as mine (twice over, by now)."""

    def __init__(self, live=(), mapped=()):
        self.tmux = _Tmux(live)
        self._mapped = set(mapped)

    def mapping(self, name):
        return {"name": name} if name in self._mapped else None


def _rows(cfg, kind=alerts.UNKNOWN_KIND):
    path = alerts.alerts_path(cfg)
    if not os.path.exists(path):
        return []
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    return [r for r in rows if kind is None or r.get("kind") == kind]


@pytest.fixture
def no_send(monkeypatch):
    """Capture every outbound leg. A sentinel test that really sends has stopped being a test."""
    calls = []
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: calls.append(("send", a, k)) or 0)
    monkeypatch.setattr("cct.remote.send", lambda *a, **k: calls.append(("relay", a, k)) or 0)
    monkeypatch.setattr("cct.inbox.park", lambda *a, **k: calls.append(("park", a, k)) or "p")
    return calls


# ── the record ──────────────────────────────────────────────────────────────
def test_sen_01_the_record_is_unconditional(tmp_path, no_send):
    """EVERY unknown sender appends exactly one row, whatever happens to the DM.

    The four non-notifying dispositions, including the two that are OPERATOR ERROR. bad-target is
    the regression: with `parse_addr` left uncaught, `CCT_ALERT_TARGET=foo@nohost` wrote ZERO rows
    and the forensic record — the one output this unit promises unconditionally — vanished on a
    typo. FIX-REVERT: drop the `except CctError` in `_route` -> this case goes red with 0 rows.
    """
    want = {
        "none": "off",  # silenced on purpose
        "foo@nohost": "bad-target",  # malformed address: RAISES inside parse_addr
        "ghost": "no-target",  # well-formed, nobody home
    }
    for target, disposition in want.items():
        cfg = _cfg(tmp_path / target.replace("@", "_"), CCT_ALERT_TARGET=target)
        assert alerts.note_unknown_sender(cfg, _World(), kind="send", **KW) is False
        got = _rows(cfg)
        assert len(got) == 1, f"{target}: wanted one row, got {got}"
        assert got[0]["dm"] == disposition
    assert no_send == []  # nothing reached a target on any of the three


def test_sen_01b_the_row_carries_the_forensics(tmp_path, no_send):
    """The row's whole shape, as one comparison: a field-by-field drip lets a new key go unread."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    long = "a b" * 100
    alerts.note_unknown_sender(
        cfg,
        _World(),
        target="tgt",
        text=long,
        sender="unknown-agent",
        provenance=UNKNOWN,
        kind="send",
    )
    row = _rows(cfg)[0]
    assert sorted(row) == [
        "caller",
        "dm",
        "host",
        "kind",
        "peer_candidates",
        "pid",
        "provenance",
        "sender",
        "target",
        "text",
        "ts",
        "why",
    ]
    assert row["host"] == "testbox"  # THIS box, not the sender's claim
    assert row["pid"] == os.getpid()
    assert row["provenance"] == UNKNOWN
    assert len(row["text"]) == alerts.TEXT_HEAD and row["text"].endswith("…")


def test_sen_01c_the_text_head_is_one_line(tmp_path, no_send):
    """A multi-line body is squashed: the record is scanned by eye, and a row that spans lines in
    a reader's terminal is a row that hides the next one."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    alerts.note_unknown_sender(
        cfg,
        _World(),
        target="t",
        text="one\n\ntwo   three\t",
        sender="unknown-agent",
        provenance=UNKNOWN,
        kind="send",
    )
    assert _rows(cfg)[0]["text"] == "one two three"


# ── the guards ──────────────────────────────────────────────────────────────
def test_sen_02_the_loop_guard_is_structural(tmp_path, no_send):
    """An alert can never alarm about itself, and the guard is reachable from PRODUCTION.

    Two halves, and the second is the one that matters: asserting `kind=ALERT_KIND` is ignored
    proves nothing unless the alert's own send actually carries that kind. The second half reads
    the kwargs the module really passes, so a refactor that drops `kind=ALERT_KIND` from the send
    fails here rather than in a storm.
    """
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    assert alerts.note_unknown_sender(cfg, _World(), kind=alerts.ALERT_KIND, **KW) is False
    assert _rows(cfg) == []  # not even a row: the guard is the first line
    assert no_send == []
    assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is True
    ((leg, _args, kwargs),) = no_send
    assert leg == "send" and kwargs["kind"] == alerts.ALERT_KIND


@pytest.mark.parametrize("provenance", [p for p in PROVENANCE_VALUES if p != UNKNOWN])
def test_sen_03_only_an_unknown_sender_alarms(tmp_path, no_send, provenance):
    """Established, env-asserted, bridged and claimed senders are all SILENT — the alarm is about
    unidentifiable senders, and a nudge on an ordinary relay hop is a nudge nobody reads."""
    cfg = _cfg(tmp_path / provenance, CCT_ALERT_TARGET="arch")
    assert (
        alerts.note_unknown_sender(
            cfg,
            _World(live=["arch"]),
            target="t",
            text="x",
            sender="real-agent",
            provenance=provenance,
            kind="send",
        )
        is False
    )
    assert _rows(cfg) == [] and no_send == []


# ── the throttle ────────────────────────────────────────────────────────────
def test_sen_04_the_throttle_bounds_the_dm_and_never_the_record(tmp_path, no_send):
    """One DM per (label, origin-host) per hour; a different label is its own budget.

    FIX-REVERT: make `_reserve` always return True -> the second send DMs again and the
    disposition is "live" twice.
    """
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    world = _World(live=["arch"])
    assert alerts.note_unknown_sender(cfg, world, kind="send", **KW) is True
    assert alerts.note_unknown_sender(cfg, world, kind="send", **KW) is False
    assert [r["dm"] for r in _rows(cfg)] == ["live", "throttled"]  # BOTH recorded
    assert len(no_send) == 1
    # a DIFFERENT sender label is a different incident, not the same one twice
    assert (
        alerts.note_unknown_sender(cfg, world, **{**KW, "sender": "unknown-agent@mac"}, kind="send")
        is True
    )
    assert len(no_send) == 2


def test_sen_04b_the_timestamp_reader_refuses_what_is_not_a_number():
    """`_ts`'s CONTRACT, pinned at the helper, because that is where the guard actually bites.

    HONEST SCOPE, measured by arm sen-05 rather than assumed: excluding `bool` changes NOTHING
    observable in throttle behaviour today. `True` would read as epoch second 1, which is ANCIENT,
    so the window check fails open and the alarm still fires either way — the first version of
    this case asserted that fail-open and the arm SURVIVED, correctly, because the case tested a
    property the mutant also has.

    It is kept and pinned anyway, for two reasons that are about the helper, not the throttle:
    `bool` is a subclass of `int`, so `isinstance(x, int)` says yes to `true` and the function
    would be returning a timestamp it was told was not one; and the inputs are NOT constrained —
    both callers read arbitrary JSON off disk, where a hand-edited or torn file can hold anything.
    A FUTURE caller comparing the other direction (is this stamp newer than X) would be bitten by
    1970 reading as a number.
    """
    assert alerts._ts(True) is None and alerts._ts(False) is None  # bool is an int subclass
    assert alerts._ts(None) is None and alerts._ts("soon") is None
    assert alerts._ts(3) == 3.0 and alerts._ts(2.5) == 2.5


@pytest.mark.parametrize("stamp", [None, "soon", True, 0])
def test_sen_04b2_an_unusable_throttle_stamp_does_not_mute_the_alarm(tmp_path, no_send, stamp):
    """And the DIRECTION of the failure: a corrupt or absent stamp must fail OPEN. Which way an
    unreadable stamp resolves decides whether a storm is announced or swallowed, so it is asserted
    rather than left to follow from the reader's contract."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    os.makedirs(cfg.cct_dir, exist_ok=True)
    key = f"{KW['sender']}|"
    with open(os.path.join(cfg.cct_dir, "alerts-throttle.json"), "w", encoding="utf-8") as fh:
        json.dump({key: stamp}, fh)
    assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is True


def test_sen_04c_a_stale_stamp_is_pruned_not_inherited(tmp_path, no_send):
    """The window is a WINDOW: an hour-old reservation stops holding, and a pruned file does not
    grow a row per sender forever."""
    import time

    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    os.makedirs(cfg.cct_dir, exist_ok=True)
    path = os.path.join(cfg.cct_dir, "alerts-throttle.json")
    old = time.time() - alerts.THROTTLE_WINDOW - 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({f"{KW['sender']}|": old, "someone-else|": old}, fh)
    assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is True
    kept = json.load(open(path, encoding="utf-8"))
    assert list(kept) == [f"{KW['sender']}|"]  # stale peer dropped, ours refreshed


# ── routing: the alarm must not create state ────────────────────────────────
def test_sen_06_the_alarm_never_spawns_a_session(tmp_path, no_send):
    """A dormant alert target is PARKED, never revived.

    `messaging.send` revives a dormant target via `create_session`, so the naive alert let an
    unauthenticated third party cause PROCESS CREATION on this box — and fired inside the test
    suite, where every detached `iso.run("send", ...)` resolves to unknown-agent. FIX-REVERT:
    return "live" for a dormant target in `_route` -> the park leg disappears and `send` is
    called, which this case names explicitly.
    """
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    assert alerts.note_unknown_sender(cfg, _World(mapped=["arch"]), kind="send", **KW) is True
    assert [leg for leg, _a, _k in no_send] == ["park"]
    assert _rows(cfg)[0]["dm"] == "park"


def test_sen_12_a_cross_host_alert_claims_the_sentinel_identity(tmp_path, no_send):
    """The relay leg carries `cct-sentinel@<host>`, and that is the CROSS-HOST loop guard.

    `remote.send`'s surface is FROZEN (C8), so `kind` cannot cross a hop — the local guard is
    unavailable there. An alert relayed with no origin would arrive as an UNKNOWN sender, fire the
    far side's sentinel, and DM back; the throttle would bound that ping-pong but not prevent it.
    An explicit origin is graded CLAIMED on arrival, and the far side only alarms on UNKNOWN.
    FIX-REVERT: drop `from_origin=` from the relay call -> this case goes red.
    """
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="host-b:arch")
    assert alerts.note_unknown_sender(cfg, _World(), kind="send", **KW) is True
    ((leg, args, kwargs),) = no_send
    assert leg == "relay" and args[1:3] == ("host-b", "arch")
    assert kwargs["from_origin"] == f"{alerts.SENTINEL_NAME}@testbox"
    assert kwargs["fast"] is True  # the alert must not wait on the far side's next turn
    assert _rows(cfg)[0]["dm"] == "relay"


def test_sen_07_a_failed_alert_is_recorded_and_never_raised(tmp_path, monkeypatch):
    """A notification that does not land is its own row, and the delivery it rode on is unharmed.

    BOTH failure shapes, because the two sending legs report failure differently: `messaging.send`
    and `remote.send` return an EXIT CODE (the first version recorded "relay" for an alert that
    never left the box), while a raise comes from anywhere below. FIX-REVERT: drop the
    `rc not in (EXIT_OK, EXIT_UNCONFIRMED)` check -> the rc 3 half goes red.
    """
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    monkeypatch.setattr("cct.messaging.send", lambda *a, **k: 3)
    assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is False
    failed = _rows(cfg, kind=alerts.FAILED_KIND)
    assert len(failed) == 1 and failed[0]["error"] == "rc 3" and failed[0]["route"] == "live"

    def _boom(*_a, **_k):
        raise RuntimeError("pane gone")

    cfg2 = _cfg(tmp_path / "raise", CCT_ALERT_TARGET="arch")
    monkeypatch.setattr("cct.messaging.send", _boom)
    assert alerts.note_unknown_sender(cfg2, _World(live=["arch"]), kind="send", **KW) is False
    assert _rows(cfg2, kind=alerts.FAILED_KIND)[0]["error"] == "pane gone"
    assert len(_rows(cfg2)) == 1  # the incident row survived the failure


def test_sen_07b_a_broken_record_never_fails_a_delivery(tmp_path, monkeypatch, capsys):
    """Even the APPEND is allowed to fail: the sentinel is a side channel on the send path, and an
    exception here would turn an unknown-sender send into a messaging OUTAGE."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    monkeypatch.setattr(
        alerts, "append_jsonl", lambda *_a, **_k: (_ for _ in ()).throw(OSError("full"))
    )
    assert alerts.note_unknown_sender(cfg, _World(), kind="send", **KW) is False
    assert "sentinel failed" in capsys.readouterr().err


# ── the peer forensics ──────────────────────────────────────────────────────
def test_sen_10_a_multi_match_peer_stays_bare_but_is_recorded(tmp_path, no_send, monkeypatch):
    """Architect refinement (a): the LABEL may not pick between two matching aliases, and the ROW
    must still carry both. `Peer.host` is derived from the set rather than stored beside it, so
    "bare on multi-match" is a property of the type, not a branch a caller can forget."""
    assert (
        Peer(()).host == ""
        and Peer(("host-a",)).host == "host-a"
        and Peer(("host-a", "host-b")).host == ""
    )
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    monkeypatch.setattr(prov_mod, "peer", lambda _cfg: Peer(("host-a", "host-b")))
    alerts.note_unknown_sender(cfg, _World(), **{**KW, "sender": "unknown-agent"}, kind="send")
    assert _rows(cfg)[0]["peer_candidates"] == ["host-a", "host-b"]


def test_sen_10b_the_dm_body_tells_the_reader_what_the_label_could_not(
    tmp_path, no_send, monkeypatch
):
    """The candidate set has to reach a HUMAN, not just the row: the DM names every alias the peer
    matched, which is the half a bare label cannot carry. Driven with a live route because the
    body is only built when something is actually being notified."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    monkeypatch.setattr(prov_mod, "peer", lambda _cfg: Peer(("host-a", "host-b")))
    assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is True
    body = no_send[0][1][3]  # messaging.send(cfg, world, dest, body, ...)
    assert "peer matched 2 registered hosts: host-a, host-b" in body
    assert alerts.alerts_path(cfg) in body  # where to look for the rest
    # and a SINGLE match says nothing extra: the host is already in the label
    monkeypatch.setattr(prov_mod, "peer", lambda _cfg: Peer(("host-a",)))
    cfg2 = _cfg(tmp_path / "one", CCT_ALERT_TARGET="arch")
    alerts.note_unknown_sender(cfg2, _World(live=["arch"]), kind="send", **KW)
    assert "peer matched" not in no_send[1][1][3]


def test_sen_18_the_peer_is_measured_from_the_socket(tmp_path, monkeypatch):
    """LEG 2's own body: WHICH registered host this invocation came from, measured, never claimed.

    Monkeypatched at the same IO seams test_idn.py uses for `_bridge_host` (`list_hosts`,
    `_ancestor_sshd`, `_peer_addrs`, `_host_addrs`), because the real ones need a live sshd hop.
    The three cheap exits are driven in order, then the matching itself, including the ORDER claim:
    the candidate set is sorted so a forensic row reads the same on two hosts for the same two
    matches -- registry order is not a stable fact about a pair of hosts.
    """
    cfg = _cfg(tmp_path)
    # no hosts registered: nothing to match against, and no process walk is paid
    monkeypatch.setattr("cct.remote.list_hosts", lambda _cfg: [])
    monkeypatch.setattr(prov_mod, "hop_sshd", lambda *_a, **_k: pytest.fail("walked with no hosts"))
    assert prov_mod.peer(cfg) == Peer(())
    # hosts, but no sshd ancestor: a LOCAL unknown sender, the common case
    monkeypatch.setattr("cct.remote.list_hosts", lambda _cfg: ["host-b", "host-a"])
    monkeypatch.setattr(prov_mod, "hop_sshd", lambda *_a, **_k: 0)
    monkeypatch.setattr(
        prov_mod, "_peer_addrs", lambda _pid: pytest.fail("read addresses with no ancestor")
    )
    assert prov_mod.peer(cfg) == Peer(())
    # an ancestor whose socket yields no peer address: nothing proven, nothing guessed
    monkeypatch.setattr(prov_mod, "hop_sshd", lambda *_a, **_k: os.getpid())
    monkeypatch.setattr(prov_mod, "_peer_addrs", lambda _pid: set())
    assert prov_mod.peer(cfg) == Peer(())
    # a peer that matches NO registered host: still bare, still no claim
    monkeypatch.setattr(prov_mod, "_peer_addrs", lambda _pid: {"192.0.2.9"})
    monkeypatch.setattr(
        prov_mod, "_host_addrs", lambda h: {"host-b": {"100.64.0.84"}}.get(h, set())
    )
    assert prov_mod.peer(cfg) == Peer(())
    # exactly one match: the label may name it
    monkeypatch.setattr(prov_mod, "_peer_addrs", lambda _pid: {"100.64.0.84"})
    assert prov_mod.peer(cfg) == Peer(("host-b",))
    assert prov_mod.peer_host(cfg) == "host-b"  # the narrowing adapter, same measurement
    # two matches: SORTED, and the label refuses to pick while the set is still returned
    monkeypatch.setattr(prov_mod, "_host_addrs", lambda _h: {"100.64.0.84"})
    assert prov_mod.peer(cfg) == Peer(("host-a", "host-b"))  # registry order was host-b, host-a
    assert prov_mod.peer_host(cfg) == ""


# ── the 24h surface ─────────────────────────────────────────────────────────
def test_sen_08_the_count_reads_incidents_only(tmp_path, no_send):
    """`unknown_recent` answers "how many unknown senders", so a failed-DM row, a torn line and
    an out-of-window row must all leave it alone. A missing file is 0, the truth on a fresh box."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    assert alerts.unknown_recent(cfg) == 0  # nothing written yet
    for _ in range(3):
        alerts.note_unknown_sender(cfg, _World(), kind="send", **KW)
    with open(alerts.alerts_path(cfg), "a", encoding="utf-8") as fh:
        fh.write('{"kind": "alert-failed", "ts": 99999999999}\n')
        fh.write("{not json\n")
        fh.write('{"kind": "unknown-sender"}\n')  # no ts: uncountable, not an error
        fh.write('{"kind": "unknown-sender", "ts": 1}\n')  # 1970: outside any window
    assert alerts.unknown_recent(cfg) == 3
    assert alerts.unknown_recent(cfg, window=-1) == 0  # window honoured, not ignored


def test_sen_09_who_shows_the_count_and_is_silent_at_zero(tmp_path, no_send):
    """The brief asked for this on `cct doctor`; doctor was DROPPED (cli.REMOVED, 2026-10-04), so
    the leg lands on `who`, which already owns host-level warnings. Silent at zero like the stall
    prompt beside it: a line that always reads 0 is a line nobody sees."""
    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="none")
    quiet = io.StringIO()
    fleet._unknown_sender_prompt(cfg, quiet)
    assert quiet.getvalue() == ""
    alerts.note_unknown_sender(cfg, _World(), kind="send", **KW)
    loud = io.StringIO()
    fleet._unknown_sender_prompt(cfg, loud)
    out = loud.getvalue()
    assert "1 message(s) from an UNKNOWN sender" in out
    assert alerts.alerts_path(cfg) in out  # the reader is told where to look


def test_sen_19_the_alert_author_is_a_reserved_identity(tmp_path):
    """The alarm's VOICE cannot be borrowed: no session may be spawned as `cct-sentinel`.

    Found by the architect at 7c2b99c, not by me, and it is the hole the rest of the unit leans
    on. The alert signs its DMs `cct-sentinel`, which is CLAIMED -- convention, not
    authentication. But a session actually SPAWNED under that name resolves by ANCESTRY, so its
    sends would carry ESTABLISHED provenance under the alert author's name and OUTRANK the real
    sentinel's own rows. An alarm whose voice can be borrowed is worse than no alarm: it is a
    channel a reader has been trained to trust.

    Same disposal as `unknown-agent` (test_attr_08), and pinned the same way: the literal lives in
    names.py, below messaging and alerts in the import order, so the test is what ties it to the
    constant. Pinned at the REFUSAL and not only at membership, because membership in
    RESERVED_NAMES is only useful if a spawn path consults it.
    FIX-REVERT: drop the name from `_RESERVED_IDENTITIES` -> both halves go red.
    """
    from cct.errors import CctError
    from cct.names import RESERVED_NAMES, is_reserved, validate_spawn_name

    assert alerts.SENTINEL_NAME in RESERVED_NAMES
    with pytest.raises(CctError, match="reserved name"):
        validate_spawn_name(alerts.SENTINEL_NAME)
    # and the grandfathering rule is intact: RESOLVING an existing session of that name is not
    # refused, only CREATING one (RES-27 / CCT_SPEC 1.3 never-lost).
    assert is_reserved(alerts.SENTINEL_NAME) is True
    assert validate_name(alerts.SENTINEL_NAME) == alerts.SENTINEL_NAME


def test_sen_20_no_spelling_can_normalise_onto_a_reserved_name(tmp_path):
    """QUANTIFIED OVER `RESERVED_NAMES` ITSELF, so a future reservation inherits the protection.

    RES-23's anchor is `\\Z`, not `$`. In Python `$` matches at end-of-string OR just before a
    TRAILING NEWLINE, so the one place that guarantees the cct name charset accepted exactly one
    illegal character in exactly one position. `is_reserved` is exact-set membership, so a spelling
    the validator tolerated but tmux NORMALISES onto a reserved name was simply not in the set,
    and the spawn door opened.

    SCALE, measured by cct-rev-lastact at cad4a9a, which is why this is quantified and not
    per-name: **43 of the 46 reserved names were bypassable this way, and the worst was not the
    one unit G added -- it was the human's own identity**, which an agent could then occupy
    and resolve by ancestry under. The three survivors resisted by ACCIDENT: `validate_name`
    rejects a leading underscore, so `_hb-status` and its two siblings never got as far as the
    newline. Nothing about the reservation protected them, which means the reservation mechanism
    protected ZERO names on its own.

    NO NAME IS SPELLED IN THIS BODY (architect order). The set is the subject, so the next
    reservation anyone adds is covered the moment it is added. NOT A SUBSTITUTE FOR SEN-19: a
    quantified test iterates the set, so it cannot notice a member being REMOVED from it --
    membership needs its own per-name pin, and the two catch different mutations.
    FIX-REVERT: put `$` back in `_NAME_RE` -> this goes red for 43 of the 46.
    """
    from cct.errors import CctError
    from cct.names import RESERVED_NAMES, validate_spawn_name

    assert len(RESERVED_NAMES) >= 46, "the set collapsed; this test would vacuously pass"
    for name in sorted(RESERVED_NAMES):
        # the name itself cannot be spawned (by reservation, or by charset for the _-prefixed)
        with pytest.raises(
            CctError, match="invalid session name" if name.startswith("_") else "is a reserved name"
        ):
            validate_spawn_name(name)
        # NOR any spelling that normalises onto it. The trailing newline is the one the validator
        # used to accept; the rest are controls proving the property is broader than the one bug.
        for suffix in ("\n", "\n\n", " ", "\t", "\r", "\x0b"):
            with pytest.raises(CctError, match=r"session name|reserved name"):
                validate_spawn_name(name + suffix)


def test_sen_20b_the_tightened_anchor_rejects_nothing_legitimate(tmp_path):
    """The other half of the fix, and the half that makes it a fix rather than a trade.

    A tightened validator is only safe if it still accepts every real name, so the shapes live
    sessions actually use are checked explicitly. The architect censused the store for this:
    1358 mappings, ZERO whitespace-contaminated names, so the strict anchor breaks nothing live.
    """
    legit = ["a", "a1", "0abc", "x-9-y", "cct-dev-lastact", "unknown-agent", alerts.SENTINEL_NAME]
    for good in legit:
        assert validate_name(good) == good, f"the tightened anchor rejected {good!r}"
    assert validate_name("a" * 64) == "a" * 64  # the length rule is untouched by the anchor


def test_sen_21_the_laundering_spelling_is_refused_and_the_honest_label_is_dropped(iso):
    """rev's evasion, end to end, and the control that the honest label still works.

    MEASURED BY cct-rev-lastact at cad4a9a: `--from unknown-agent\\n@host-a` graded CLAIMED, because
    the drop was an exact `==` on the caller's raw spelling and `"unknown-agent\\n"` is not
    `"unknown-agent"`. The sentinel fires only on UNKNOWN, so there was NO alerts.jsonl row and NO
    DM -- the quiet failure of an alarm, under a bus name a human reads as the minted label.

    THE OUTCOME CHANGED WITH THE ARCHITECT'S ORDERING, and this case pins the change rather than
    my first guess at it. The drop now runs AFTER the choke point, so a malformed spelling is
    REFUSED by the origin validator -- the same loud refusal every other malformed origin already
    gets (test_snd_46) -- instead of being silently dropped by a hardened comparison, which would
    have been a third behaviour invented for one spelling. The well-formed label is still DROPPED,
    not refused, because a refusal there is a relay outage on every hop.
    """
    target = iso.name("sen5")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    before = len(_bus(iso))
    r = iso.run("send", "--from", "unknown-agent\n@host-a", target, "evasion")
    assert r.returncode != 0 and "invalid send origin" in r.stderr
    assert len(_bus(iso)) == before  # nothing written: refused pre-delivery, no identity faked
    assert _alert_rows(iso) == []  # and no alarm, because nothing was delivered
    # THE CONTROL: the honest minted label is dropped, derivation runs, and the alarm DOES fire
    iso.run("send", "--from", "unknown-agent@host-a", target, "honest", check=0)
    row = _bus(iso)[-1]
    assert (row["from"], row["provenance"]) == ("unknown-agent", "unknown")
    assert [x["text"] for x in _alert_rows(iso)] == ["honest"]


# ── leg 2: the label must not launder into a claim ──────────────────────────
def test_sen_16_an_unknown_agent_origin_is_never_honoured_as_a_claim(iso):
    """Leg 2 names an unknown sender `unknown-agent@<host>` -- which is a SYNTACTICALLY VALID
    ORIGIN, and origin is rung 1 on arrival.

    So the label Leg 2 invented opens a laundering path Leg 1 then depends on: `cmd_send`'s relay
    passes an origin containing '@' through un-suffixed, the far side reads it as rung 1, and a
    sender that could not identify itself AT ALL would arrive graded CLAIMED -- or BRIDGED, if the
    peer corroborated the host. That blinds the far side's sentinel, which fires only on UNKNOWN,
    so the guard is what makes the cross-host forensics travel while the authority does not.

    DRIVEN THROUGH THE REAL CLI, not the resolver in isolation, because the path that matters is
    the relay's: the claim has to survive argv parsing, origin validation and rung 1 to be worth
    guarding against. DROPPED, NOT REFUSED -- a refusal would make an honest label a delivery
    outage on every hop -- and the control is the point: a real name still claims.
    FIX-REVERT: delete the `o = ""` in resolved_sender_prov -> the first row comes back CLAIMED
    and its alert row disappears.
    """
    target = iso.name("sen3")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    iso.run("send", "--from", "unknown-agent@host-a", target, "laundered", check=0)
    row = _bus(iso)[-1]
    assert row["from"] == "unknown-agent"  # re-derived locally; the @host-a claim is dropped
    assert row["provenance"] == "unknown"  # NOT claimed, NOT bridged
    assert [r["text"] for r in _alert_rows(iso)] == ["laundered"]  # the sentinel still fired
    # the control: an ordinary relay origin is untouched by the guard
    iso.run("send", "--from", "real-agent@mac", target, "honest", check=0)
    row = _bus(iso)[-1]
    assert (row["from"], row["provenance"]) == ("real-agent@mac", "claimed")
    assert len(_alert_rows(iso)) == 1  # and it raises no alarm


# ── integration: the hook is WIRED at every delivery site ───────────────────
def _bus(iso):
    return [json.loads(line) for line in iso.bus_lines() if line.strip()]


def _alert_rows(iso):
    path = os.path.join(iso.cct_dir, "alerts.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]


def test_sen_11_every_delivery_site_alarms(iso):
    """All three sites, end to end, through the real CLI.

    A detached `iso.run("send", ...)` resolves to unknown-agent (SND-ORIGIN: no pane, no tty, no
    runtime marker), which is what makes this drivable without faking identity at all. A unit test
    of `note_unknown_sender` cannot distinguish a wired site from an unwired one, so the hook's
    PLACEMENT is pinned here: FIX-REVERT any one of the three call sites -> its row disappears.

    The default alert target has no mapping in the sandbox, so every row is "no-target": the
    record is written and NOTHING is spawned, which is the no-spawn property end to end.
    """
    iso.env["CCT_ALERT_TARGET"] = "cct-architect"  # no default target any more
    target = iso.name("sen")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    iso.run("send", target, "live site", check=0)
    iso.run("send-human", "a human site", check=0)
    parked = iso.name("dorm")
    iso.run(parked, "--detach", check=0)
    iso.wait_ready(parked)
    iso.run("kill", parked, check=0)
    iso.run("send", "--on-wake", parked, "park site", check=0)

    rows = _alert_rows(iso)
    by_text = {r["text"]: r for r in rows}
    assert set(by_text) == {"live site", "a human site", "park site"}, rows
    assert {r["dm"] for r in rows} == {"no-target"}  # nobody notified, nothing spawned
    assert {r["sender"] for r in rows} == {"unknown-agent"}
    assert {r["provenance"] for r in rows} == {"unknown"}
    # the human-feed row is addressed to a CHANNEL, not an agent: proof it came from site 3
    assert by_text["a human site"]["target"] in Config.from_env(iso.env).channels


def test_sen_17_a_live_alert_target_really_gets_the_dm(iso):
    """The one path that actually SENDS, driven for real: a live alert target gets the alert.

    Every other case captures the send, so the whole outbound chain -- `fast=True`, the literal
    `kind="alert"`, the `cct-sentinel` author claim, and the LOOP GUARD's production reachability
    -- has been asserted only against a stub. The guard is the reason this matters: the alert is
    itself a send, so if it did not carry the kind, THIS case would hang or storm rather than fail
    an assertion.

    FIX-REVERT: drop `kind="alert"` from the send in `_deliver` -> the alert's own delivery
    re-enters the sentinel and the alert row count stops being 1.
    """
    arch = iso.name("arch")
    iso.run(arch, "--detach", check=0)
    iso.wait_ready(arch)
    target = iso.name("sen4")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    iso.run("send", target, "watched", env={"CCT_ALERT_TARGET": arch}, check=0)

    rows = _alert_rows(iso)
    assert [r["dm"] for r in rows] == ["live"], rows  # ONE incident, routed to the live pane
    alerts_on_bus = [r for r in _bus(iso) if r.get("kind") == "alert"]
    assert len(alerts_on_bus) == 1
    assert alerts_on_bus[0]["from"] == "cct-sentinel"  # the author is the MECHANISM
    assert alerts_on_bus[0]["to"] == arch
    assert "UNKNOWN SENDER" in alerts_on_bus[0]["text"] and "watched" in alerts_on_bus[0]["text"]
    # and the alert's OWN delivery raised no second alarm: the loop guard, in production
    assert len(_alert_rows(iso)) == 1


def test_sen_11b_an_identified_sender_leaves_no_alert(iso):
    """The control for SEN-11: the same three verbs with a derived identity write NOTHING. Without
    it, "the sentinel fires" could just mean "the sentinel always fires"."""
    target = iso.name("sen2")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    iso.run("send", "--from", "real-agent@mac", target, "relayed", check=0)
    iso.run_as_human("send", target, "human msg", check=0, human="alex")
    assert _alert_rows(iso) == []


def test_sen_20_the_alert_send_does_not_steal_the_callers_planned_ledger_id(tmp_path, monkeypatch):
    """B9: `run_recorded` plans the caller's id; the alert is a nested send whose open_row claims
    the planned id. It must see none, and the caller's id must be back afterwards."""
    from cct import sendledger

    cfg = _cfg(tmp_path, CCT_ALERT_TARGET="arch")
    seen = []

    def nested_send(*a, **k):
        seen.append(sendledger.claim_id())  # what the alert's own open_row would take
        return 0

    monkeypatch.setattr("cct.messaging.send", nested_send)
    mine = sendledger.plan()
    try:
        assert alerts.note_unknown_sender(cfg, _World(live=["arch"]), kind="send", **KW) is True
        assert len(seen) == 1 and seen[0] != mine  # the alert minted its own id
        assert sendledger.claim_id() == mine  # and the caller's is still there for its own row
    finally:
        sendledger.unplan()
