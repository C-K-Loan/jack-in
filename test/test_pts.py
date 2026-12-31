"""PTS section — the pen is a SEND CARRIER (#112 PR-3): `cct send` types through the face.

PR-1 built the pty-host binary and PR-2 put it in the pane (`--pty`); until this unit every
`cct send` to a penned session still PASTED KEYSTROKES into tmux and scraped the pane for its
guards. Here `send()` resolves the pen FIRST (ruling 4: `auto` = pty > ipc > keystrokes, the
order MEASURED in DESIGN.md §12 on the dummy), types one chunk + Enter through the face's
control socket under the throttle, and carries the face's RECEIPT onto the bus row
(`target_state: pty`, `receipt: "written=N echo=observed ..."`). The inbox drain and the outbox
replay ride the same carrier, and the titler's on-wake drain resolves it identically.

What the receipt does NOT do (DESIGN.md §5): upgrade an rc. `ok: true` means the kernel took
the bytes; `_verify_turn` still decides 0 / 5 from the transcript exactly as after a keystroke
Enter. What the carrier does NOT do (ruling 3, refuse-not-drop): fall back to keystrokes when
a pty-mapped session's face is down — rc 3, nothing typed.

Tiers. [U] `wanted` / `extra_roots` / `typed` / `deliver` / `receipt_text` / the extra process
roots of ipc + codexid, on fakes. [I] a real penned dummy in a real tmux pane.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import time
from dataclasses import replace

import pytest
from conftest import attached, wait_for
from test_cxid import SID, rollout_for
from test_hty import arrivals, send, type_draft, user_count
from test_ipc import _ipc_env, _Tmux, _via_ipc, _World
from test_spn import spawn

from cct import codexid, ipc, mapping, ptydraft, ptyhost
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError
from cct.resolve import World

# ── helpers ─────────────────────────────────────────────────────────────────


def spawn_pen(iso, suffix, *extra, env=None):
    """A penned dummy (`--pty`), ready and titled; (name, uuid, ident)."""
    name = iso.name(suffix)
    spawn(iso, name, "--pty", *extra, env=env)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler done")
    m = iso.read_mapping(name)
    return name, m["uuid"], mapping.session_ident(m, name)


def face_sock(iso, name, ident):
    return wait_for(
        lambda: ptyhost.socket_for(iso.cfg, World(iso.cfg), name, ident), desc="verified face"
    )


def send_rows(iso):
    return [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]


def via_keys(iso, uuid, payload):
    """Arrivals that came in on the engine's stdin (the pen types there; so do keystrokes)."""
    return [r for r in arrivals(iso, uuid, payload) if r.get("via") != "ipc"]


# ── unit tier ───────────────────────────────────────────────────────────────


def test_pts_01_wanted_is_the_transport_knob_crossed_with_the_mapping_rider(iso):
    """PTS-01 [U] `pty` REQUIRES the pen whatever the mapping says (the knob is the operator's
    word; a non-pen target is refused by the caller); `auto` takes the pen only when the
    mapping carries the rider; `ipc`/`control`/`scrape` never ask for it; the config default
    is the fallback for an unset argument."""
    cfg = iso.cfg
    pen = {"pty": True}
    assert ptyhost.wanted(cfg, pen, "pty") == "require"
    assert ptyhost.wanted(cfg, None, "pty") == "require"  # the caller refuses non-pens
    assert ptyhost.wanted(cfg, {}, "pty") == "require"
    assert ptyhost.wanted(cfg, pen, "auto") == "auto"
    assert ptyhost.wanted(cfg, pen, None) == "auto"  # cfg default is auto
    assert ptyhost.wanted(cfg, {"pty": False}, "auto") == ""
    assert ptyhost.wanted(cfg, None, "auto") == ""
    assert ptyhost.wanted(cfg, {}, None) == ""
    for knob in ("ipc", "control", "scrape"):
        assert ptyhost.wanted(cfg, pen, knob) == "", knob
    assert ptyhost.wanted(replace(cfg, send_transport="pty"), None, None) == "require"
    assert ptyhost.wanted(replace(cfg, send_transport="scrape"), pen, None) == ""
    # "" reads as auto, like send() itself
    assert ptyhost.wanted(replace(cfg, send_transport=""), pen, None) == "auto"


def test_pts_02_typed_maps_every_refusal_to_a_raised_rc3_and_passes_a_receipt_through(
    monkeypatch,
):
    """PTS-02 [U] `typed` never returns a refusal: `human-pending` raises a PenRefusedError that
    NAMES the guard (the send path marks it as the human-draft bounce); any other `ok: false`
    raises one that says nothing was delivered; a missing reason reads `refused`. `deliver`
    (the drain/replay carrier) is `typed` with Enter and the receipt dropped. The request the
    face sees is pinned: text, enter=True, the clear flag as passed."""
    seen = []

    def fake_inject(path, text, *, enter, clear, echo_timeout=1.5):
        seen.append((path, text, enter, clear))
        return fake_inject.reply

    monkeypatch.setattr(ptyhost, "inject", fake_inject)
    fake_inject.reply = {"ok": True, "written": 5, "echo": "observed", "echo_ms": 12}
    assert ptyhost.typed("/s", "hello")["written"] == 5
    assert seen[-1] == ("/s", "hello", True, False)
    assert ptyhost.typed("/s", "hello", clear=True)["echo"] == "observed"
    assert seen[-1][3] is True
    assert ptyhost.deliver("/s", "mail") is None and seen[-1] == ("/s", "mail", True, False)

    fake_inject.reply = {"ok": False, "reason": "human-pending", "human_pending": 7}
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        ptyhost.typed("/s", "x")
    assert ei.value.reason == "human-pending" and ei.value.exit_code == EXIT_FAILED
    assert "human draft (7 byte(s)" in str(ei.value) and "NOT typed" in str(ei.value)
    assert isinstance(ei.value, CctError)

    fake_inject.reply = {"ok": False, "reason": "superseded"}
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        ptyhost.deliver("/s", "x")
    assert ei.value.reason == "superseded" and "nothing delivered" in str(ei.value)
    assert "superseded" in str(ei.value)

    fake_inject.reply = {"ok": False}
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        ptyhost.typed("/s", "x")
    assert ei.value.reason == "refused"


def test_pts_03_receipt_text_is_one_line_with_the_optional_fields_only_when_set():
    """PTS-03 [U] the bus-row string: `written` and `echo` always; `echo_ms` when measured (0 is
    a measurement, None is not); `cleared`/`queued` only when non-zero."""
    assert ptyhost.receipt_text({}) == "written=0 echo=none"
    assert (
        ptyhost.receipt_text({"written": 9, "echo": "observed", "echo_ms": 0, "queued": 0})
        == "written=9 echo=observed echo_ms=0"
    )
    assert (
        ptyhost.receipt_text(
            {"written": 4, "echo": "silent", "echo_ms": None, "cleared": 2, "queued": 3}
        )
        == "written=4 echo=silent cleared=2 queued=3"
    )


def test_pts_04_extra_roots_is_the_pen_s_live_engine_or_nothing(iso, monkeypatch):
    """PTS-04 [U] a non-pen mapping contributes no root (and never reads the record); a pen's
    record contributes its LIVE engine pid; a pen whose engine is gone contributes nothing."""
    cfg = iso.cfg
    reads = []

    def fake_engine_pid(c, ident):
        reads.append(ident)
        return fake_engine_pid.pid

    monkeypatch.setattr(ptyhost, "engine_pid", fake_engine_pid)
    fake_engine_pid.pid = 4242
    assert ptyhost.extra_roots(cfg, None, "n") == [] and reads == []
    assert ptyhost.extra_roots(cfg, {"uuid": "u1"}, "n") == [] and reads == []
    assert ptyhost.extra_roots(cfg, {"uuid": "u1", "pty": True}, "n") == [4242]
    assert reads == [mapping.session_ident({"uuid": "u1", "pty": True}, "n")]
    fake_engine_pid.pid = None
    assert ptyhost.extra_roots(cfg, {"uuid": "u1", "pty": True}, "n") == []


def test_pts_05_wait_for_socket_returns_on_the_first_answer_or_at_the_deadline(iso, monkeypatch):
    """PTS-05 [U] the bound re-ask: answers as soon as `socket_for` does (no extra sleep after
    a hit); gives up with None once the deadline passes; a zero timeout asks exactly once."""
    answers = iter([None, None, "/face.sock"])
    monkeypatch.setattr(ptyhost, "socket_for", lambda *a: next(answers, None))
    slept = []
    monkeypatch.setattr(ptyhost.time, "sleep", slept.append)
    assert ptyhost.wait_for_socket(iso.cfg, World(iso.cfg), "n", "i", 5.0) == "/face.sock"
    assert slept == [0.1, 0.1]
    answers = iter([])
    clock = iter([0.0, 0.05, 0.11])
    monkeypatch.setattr(ptyhost.time, "monotonic", lambda: next(clock))
    slept.clear()
    assert ptyhost.wait_for_socket(iso.cfg, World(iso.cfg), "n", "i", 0.1) is None
    assert slept == [0.1]  # one miss inside the window; the second look is past the deadline
    slept.clear()
    clock = iter([0.0, 0.0])
    assert ptyhost.wait_for_socket(iso.cfg, World(iso.cfg), "n", "i", 0.0) is None
    assert slept == []


def test_pts_06_ipc_and_codexid_discovery_walk_the_extra_roots_too(iso, tmp_path, monkeypatch):
    """PTS-06 [U] after a tier-1 respawn the holder (so the engine) is no longer under the pane:
    `ipc.socket_for` and `codexid.session_id_for_pane` take extra roots and union THEIR
    descendants into the pid set (the bare root when the table shows no children under it).
    Without the root the same engine is invisible. Pinned on a fake process tree: pane 4000 has
    child 4001; the reparented holder 600 has the engine 777."""
    tree = {4000: {4000, 4001}, 600: {600, 777}}  # root -> root + descendants

    def descendants(root, parents=None, **k):
        return tree.get(root, set())  # a pid with no children walks to an EMPTY set

    monkeypatch.setattr(codexid, "_descendants", descendants)
    # ipc: only the ENGINE under the extra root has a socket
    cfg = Config.from_env({**iso.env, "CCT_IPC_SOCK_DIR": str(tmp_path)})
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(tmp_path / "777.sock"))
    try:
        world = _World(_Tmux("4000\n"))
        assert ipc.socket_for(cfg, world, "x") is None  # the pane's tree alone: nothing
        assert ipc.socket_for(cfg, world, "x", [600]) == str(tmp_path / "777.sock")
        assert ipc.socket_for(cfg, world, "x", [999]) is None  # an unknown root adds only itself
        # a root with no listed children is walked as ITSELF (the engine may be the root)
        lone = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        lone.bind(str(tmp_path / "999.sock"))
        try:
            assert ipc.socket_for(cfg, world, "x", [999]) == str(tmp_path / "999.sock")
        finally:
            lone.close()
        # wait_for_socket passes the roots through (first look hits: no sleep)
        monkeypatch.setattr(ipc.time, "sleep", lambda s: pytest.fail("slept"))
        assert ipc.wait_for_socket(cfg, world, "x", 1.0, [600]) == str(tmp_path / "777.sock")
    finally:
        srv.close()
    # codexid: the rollout file is open in the engine under the extra root only
    monkeypatch.setattr(codexid, "_open_targets", {777: [rollout_for(iso.cfg, SID)]}.get)
    assert codexid.session_id_for_pane(iso.cfg, 4000) == codexid.ID_UNKNOWN  # 4000/4001 unreadable
    assert codexid.session_id_for_pane(iso.cfg, 4000, extra_roots=[600]) == SID
    assert codexid.capture(iso.cfg, "nobody", 4000, extra_roots=[600])[0] == SID
    assert codexid.session_id_for_pane(iso.cfg, 4000, extra_roots=[999]) == codexid.ID_UNKNOWN


def test_pts_07_pty_inject_keeps_r1_s_discriminator_and_maps_the_pen_s_refusals(monkeypatch):
    """PTS-07 [U] the send-path wrapper around the pen: ATTACHED + pending bytes -> the
    human-draft bounce (nothing typed, `typed` never called); DETACHED + pending -> the SAME
    verified stash path (cct-36 O1: a bare C-u merged a mid-line remainder into the message);
    no pending -> plain `typed`; a `human-pending` refusal raised by the face
    (a byte landed between the probe and the write) -> the SAME bounce; any other refusal
    propagates unmarked (an ordinary rc 3, not a ledger bounce)."""
    from cct import messaging

    calls = []

    class _Tmux:
        human = False

        def has_human_client(self, name):
            return self.human

    class _World:
        tmux = _Tmux()

    world = _World()
    monkeypatch.setattr(ptyhost, "probe", lambda path: {"human_pending": _Tmux.pending})
    monkeypatch.setattr(
        ptyhost,
        "typed",
        lambda path, text: calls.append((path, text)) or {"ok": 1},
    )
    _Tmux.pending = 0
    assert messaging._pty_inject(world, "n", "/s", "hi") == {"ok": 1}
    assert calls == [("/s", "hi")]
    monkeypatch.setattr(ptydraft, "send_stashed", lambda *args: {"stashed": True})
    _Tmux.pending = 12  # a detached pane's draft is stashed too, never C-u'd blind
    assert messaging._pty_inject(world, "n", "/s", "hi") == {"stashed": True}
    _Tmux.pending, _Tmux.human = 0, True  # attached, even with an empty box
    assert messaging._pty_inject(world, "n", "/s", "hi") == {"stashed": True}
    assert len(calls) == 1  # no unheld plain injection
    _Tmux.human = False
    _Tmux.pending = 0

    def refuse(path, text):
        raise ptyhost.PenRefusedError("pen says no", refuse.reason)

    monkeypatch.setattr(ptyhost, "typed", refuse)
    refuse.reason = "human-pending"
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        messaging._pty_inject(world, "n", "/s", "hi")
    assert ei.value.bounce_reason == "human-draft"
    refuse.reason = "inject-busy"
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        messaging._pty_inject(world, "n", "/s", "hi")
    assert not getattr(ei.value, "bounce_reason", "")

    # cct-38: only the STASH path's capture refusal may be parked in the outbox
    def stash_refuse(*args):
        raise ptyhost.PenRefusedError("capture refused", "human-pending")

    monkeypatch.setattr(ptydraft, "send_stashed", stash_refuse)
    _Tmux.pending = 3
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        messaging._pty_inject(world, "n", "/s", "hi")
    assert ei.value.queueable is True
    refuse.reason = "human-pending"
    _Tmux.pending = 0
    with pytest.raises(ptyhost.PenRefusedError) as ei:
        messaging._pty_inject(world, "n", "/s", "hi")
    assert ei.value.queueable is False


def test_pts_08_the_titler_resolves_the_on_wake_carrier_the_way_send_does(iso, monkeypatch):
    """PTS-08 [U] `lifecycle._revive_carrier`: a pen whose face answers -> the pen's deliver,
    bound to the face socket; a pen whose face does NOT answer -> a loud refusal (the rows stay
    parked; nothing is typed blind) and the socket is never asked; not a pen -> the IPC socket
    when the engine has one (with the pen's roots passed through), else None = the keystroke
    paste. The titler and send() must agree or a backlog splits across two carriers."""
    from cct import ipc as ipc_mod
    from cct import lifecycle, messaging

    asked = []
    monkeypatch.setattr(
        ptyhost,
        "wait_for_socket",
        lambda cfg, w, n, ident, t: asked.append(("pen", ident, t)) or pen,
    )
    monkeypatch.setattr(
        ipc_mod,
        "wait_for_socket",
        lambda cfg, w, n, t, roots=(): asked.append(("ipc", t, list(roots))) or isock,
    )
    monkeypatch.setattr(
        ptyhost, "extra_roots", lambda cfg, m, n: [4242] if (m or {}).get("pty") else []
    )
    cfg, world = iso.cfg, World(iso.cfg)
    pen, isock = "/face.sock", "/ipc.sock"
    m_pen = {"uuid": "u1", "pty": True, "engine": "claude"}
    got = lifecycle._revive_carrier(cfg, world, "n", m_pen)
    assert got.func is messaging._pty_deliver and got.args == (world, "n", "/face.sock")
    assert got.keywords == {"cfg": cfg, "engine_name": "claude"}  # #1188: guard armed
    assert asked == [("pen", mapping.session_ident(m_pen, "n"), 2.0)]  # the socket never asked
    pen = None
    with pytest.raises(CctError) as ei:
        lifecycle._revive_carrier(cfg, world, "n", m_pen)
    assert "face is not answering" in str(ei.value) and "stays parked" in str(ei.value)
    assert ei.value.exit_code == EXIT_FAILED and len(asked) == 2
    m_plain = {"uuid": "u2", "engine": "claude"}  # claude has the socket capability
    got = lifecycle._revive_carrier(cfg, world, "n", m_plain)
    assert got.func is ipc_mod.deliver and got.args == ("/ipc.sock",)
    assert asked[-1] == ("ipc", 2.0, [])
    isock = None
    assert lifecycle._revive_carrier(cfg, world, "n", m_plain) is None
    assert lifecycle._revive_carrier(cfg, world, "n", {"uuid": "u3", "engine": "codex"}) is None
    assert len(asked) == 4  # codex never asks for a socket


# ── integration tier ────────────────────────────────────────────────────────


@pytest.mark.integration
def test_pts_10_a_send_to_a_penned_session_rides_the_face_and_carries_a_receipt(iso):
    """PTS-10 [I] the carrier end to end: rc 0 turn-confirmed, the message in the engine's
    stdin WITH its attribution prefix, the bus row marked `target_state: pty` and carrying the
    face's receipt (bytes written, echo observed); the pane shows nothing a human would not
    have typed (no stray C-u, the line echoed by the engine); the face's compose counter is
    back to zero (the pen's own bytes are never counted as a human's)."""
    name, uuid, ident = spawn_pen(iso, "pts-plain")
    sock = face_sock(iso, name, ident)
    r = send(iso, name, "through the pen")
    assert r.returncode == 0, r.stderr
    got = via_keys(iso, uuid, "through the pen")
    assert (
        len(got) == 1 and got[0]["text"].startswith("[from ") and _via_ipc(iso, uuid, "pen") == []
    )
    row = send_rows(iso)[-1]
    assert row["target_state"] == "pty" and row["text"] == "through the pen"
    assert row["receipt"].startswith("written=") and "echo=observed" in row["receipt"]
    assert "cleared=" not in row["receipt"]  # nothing was pending: nothing was cleared
    assert "turn confirmed" in r.stderr
    assert ptyhost.probe(sock)["human_pending"] == 0
    # the bus's other rows never gained the field: it is the pen's alone
    assert all("receipt" not in x for x in send_rows(iso)[:-1])


@pytest.mark.integration
def test_pts_11_the_knob_requires_the_pen_or_selects_keystrokes_over_it(iso):
    """PTS-11 [I] `CCT_SEND_TRANSPORT=pty` against a session that is NOT a pen refuses rc 3
    before anything is typed (the operator asked for receipts; a keystroke paste cannot
    give them); `scrape` against a penned session still pastes keystrokes (the knob is the
    operator's word) and the row is NOT marked pty and has no receipt."""
    plain = iso.name("pts-nopen")
    spawn(iso, plain)
    iso.wait_ready(plain)
    wait_for(lambda: "Renamed to:" in iso.pane_text(plain), desc="titler done")
    uuid_plain = iso.read_mapping(plain)["uuid"]
    r = send(iso, plain, "must not be typed", env={"CCT_SEND_TRANSPORT": "pty"})
    assert r.returncode == 3, r.stderr
    assert "pty transport required" in r.stderr and "not a pty-host session" in r.stderr
    assert arrivals(iso, uuid_plain, "must not be typed") == []
    name, uuid, _ident = spawn_pen(iso, "pts-keys")
    r = send(iso, name, "typed on purpose", env={"CCT_SEND_TRANSPORT": "scrape"})
    assert r.returncode == 0, r.stderr
    assert len(via_keys(iso, uuid, "typed on purpose")) == 1
    row = send_rows(iso)[-1]
    assert row["target_state"] != "pty" and "receipt" not in row


@pytest.mark.integration
def test_pts_12_a_busy_penned_target_is_waited_for_then_typed_with_a_receipt(iso):
    """PTS-12 [I] the pen owns the PANE's input line, so unlike the socket it does not queue
    into a cooking target: the settle wait runs (DESIGN.md §9), the message is typed once the
    turn ends, and the verdict is turn-confirmed with a receipt. Nothing is refused."""
    name = iso.name("pts-busy")
    spawn(iso, name, "--pty", env={"BUSY_SECONDS": "3"})
    wait_for(lambda: "esc to interrupt" in iso.pane_text(name), desc="busy")
    uuid = iso.read_mapping(name)["uuid"]
    before = user_count(iso, uuid)
    r = send(iso, name, "after the turn", timeout=40)
    assert r.returncode == 0, r.stderr
    assert len(via_keys(iso, uuid, "after the turn")) == 1
    row = send_rows(iso)[-1]
    assert row["target_state"] == "pty" and row["receipt"].startswith("written=")
    wait_for(lambda: user_count(iso, uuid) == before + 1, desc="one user record")


@pytest.mark.integration
def test_pts_13_a_detached_draft_is_stashed_and_restored_not_cleared_blind(iso):
    """PTS-13 [I] cct-36 (O1): a draft parked in a DETACHED pane is still a human's text. The
    send stashes it (verified, cached), types the message, and puts the draft back; nothing is
    C-u'd blind and nothing of the draft rides into the message."""
    name, uuid, ident = spawn_pen(iso, "pts-remnant", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    draft = "half a thought nobody is finishing"
    type_draft(iso, name, draft)
    wait_for(lambda: ptyhost.probe(sock)["human_pending"] > 0, desc="draft counted")
    r = send(iso, name, "lands clean", timeout=40)
    assert r.returncode == 0, r.stderr
    got = arrivals(iso, uuid, "lands clean")
    assert len(got) == 1 and "half a thought" not in got[0]["text"]
    wait_for(
        lambda: ptydraft.screen(World(iso.cfg).tmux, name, "claude") == draft,
        desc="draft restored",
    )
    assert "cleared=" not in send_rows(iso)[-1]["receipt"]


@pytest.mark.integration
def test_pts_14_an_attached_human_draft_is_stashed_and_restored(iso):
    """PTS-14 amended: a real raw composer accepts a send while its draft is preserved."""
    name, uuid, ident = spawn_pen(iso, "pts-draft", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    draft = "half a thought café"
    type_draft(iso, name, draft)
    wait_for(lambda: ptyhost.probe(sock)["human_pending"] == len(draft.encode()), desc="draft")
    with attached(iso, name):
        r = send(iso, name, "lands without clobbering", timeout=40)
        assert r.returncode == 0, r.stderr
        assert ptydraft.screen(World(iso.cfg).tmux, name, "claude") == draft
        assert ptyhost.probe(sock)["human_hex"] == draft.encode().hex()
    got = arrivals(iso, uuid, "lands without clobbering")
    assert len(got) == 1 and draft not in got[0]["text"]
    assert len(send_rows(iso)) == 1
    rows = [json.loads(s) for s in iso.bus_lines() if '"kind": "pty-host"' in s]
    assert {r["status"] for r in rows} >= {"draft-stash", "draft-restore"}
    assert all("verified=yes" in r["text"] for r in rows if r["status"].startswith("draft-"))


@pytest.mark.integration
def test_pts_15_auto_takes_the_pen_over_a_live_socket_and_ipc_finds_the_engine_via_the_pen(
    iso,
):
    """PTS-15 [I] ruling 4's order on a target that offers BOTH carriers: `auto` rides the
    pen (row `pty`, arrival on stdin, nothing on the socket); `ipc` still rides the socket
    when asked. Then the face is killed and respawned (tier 1): the holder, and so the engine,
    is reparented out from under the pane, and the socket is found ONLY through the pen's
    recorded engine pid (the control: the pane's tree alone no longer finds it)."""
    env = _ipc_env(iso)
    name, uuid, ident = spawn_pen(iso, "pts-both", env=env)
    face_sock(iso, name, ident)
    r = send(iso, name, "auto picks the pen", env=env)
    assert r.returncode == 0, r.stderr
    assert len(via_keys(iso, uuid, "auto picks the pen")) == 1
    assert _via_ipc(iso, uuid, "auto picks the pen") == []
    assert send_rows(iso)[-1]["target_state"] == "pty"
    r = send(iso, name, "asked for the socket", env={**env, "CCT_SEND_TRANSPORT": "ipc"})
    assert r.returncode == 0, r.stderr
    assert len(_via_ipc(iso, uuid, "asked for the socket")) == 1
    assert via_keys(iso, uuid, "asked for the socket") == []
    assert send_rows(iso)[-1]["target_state"] == "ipc" and "receipt" not in send_rows(iso)[-1]
    # tier-1 respawn: SIGKILL the face; the holder relaunches it in the pane
    face = int(iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout)
    os.kill(face, signal.SIGKILL)
    wait_for(
        lambda: (
            ptyhost.read_record(iso.cfg, ident) is not None
            and int(iso.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}").stdout or 0)
            not in (0, face)
        ),
        desc="face respawned",
    )
    face_sock(iso, name, ident)
    cfg = Config.from_env({**iso.env, **env})
    world = World(cfg)
    m = iso.read_mapping(name)
    roots = ptyhost.extra_roots(cfg, m, name)
    assert roots == [ptyhost.engine_pid(cfg, ident)]
    wait_for(lambda: ipc.socket_for(cfg, world, name) is None, desc="holder reparented")  # control
    assert ipc.socket_for(cfg, world, name, roots)  # the pen's root is what finds it
    r = send(iso, name, "still over the socket", env={**env, "CCT_SEND_TRANSPORT": "ipc"})
    assert r.returncode == 0, r.stderr
    assert len(_via_ipc(iso, uuid, "still over the socket")) == 1


@pytest.mark.integration
def test_pts_16_a_penned_session_whose_face_is_down_is_refused_never_typed_blind(iso):
    """PTS-16 [I] ruling 3 (refuse-not-drop): the mapping promises receipts; when no face
    answers (here: cct pointed at an empty pty dir, so the record is simply not there) the
    send waits its bound AFTER the settle and refuses rc 3 with the socket path -- it does not
    fall back to keystrokes. Nothing arrives, the pane never shows the text."""
    name, uuid, _ident = spawn_pen(iso, "pts-noface")
    empty = os.path.join(iso.cfg.cct_dir, "pty-empty")
    os.makedirs(empty, exist_ok=True)
    t0 = time.monotonic()
    r = send(iso, name, "never typed blind", env={"CCT_PTY_DIR": empty})
    took = time.monotonic() - t0
    assert r.returncode == 3, r.stderr
    assert "face is not answering" in r.stderr and "pty-empty" in r.stderr
    assert "nothing typed" in r.stderr and took >= 2.0  # the post-settle wait was paid
    assert arrivals(iso, uuid, "never typed blind") == []
    assert "never typed blind" not in iso.pane_text(name)
    assert send_rows(iso) == []


@pytest.mark.integration
def test_pts_17_parked_mail_drains_through_the_pen_before_the_payload_on_a_revive(iso):
    """PTS-17 [I] IPC-09 on the pen: a dormant penned session with mail parked is revived by
    a send; the face is NOT up at the first look (the pane is being created), the post-settle
    wait finds it, and the drain AND the payload ride the pen in order -- the backlog first.
    Nothing is pasted as keystrokes, nothing goes over a socket."""
    name, _uuid, _ident = spawn_pen(iso, "pts-park")
    iso.tmux("kill-session", "-t", f"={name}:")
    wait_for(lambda: name not in iso.live_sessions(), desc="dormant")
    r = iso.run("send", "--on-wake", name, "parked first", check=0)
    assert r.returncode == 0, r.stderr
    # The revive boots the pen's face; the send waits a FIXED 2 s for it after the settle. On a
    # starved box (full gate: xdist + coverage + a train) a booting face can miss that bound and
    # the send refuses rc 3, "face is not answering", with nothing typed and the backlog still
    # parked -- the documented "retry in a moment". That is load, not the drain's ordering, so
    # retry ONLY that refusal; any other verdict (or a second refusal) fails with the evidence.
    attempts = []

    def _sent():
        attempts.append(send(iso, name, "the wake-up", timeout=60))
        return attempts[-1].returncode == 0 or "face is not answering" not in attempts[-1].stderr

    wait_for(_sent, timeout=45, interval=1.0, desc="the revive send is answered, not refused")
    r = attempts[-1]
    assert r.returncode == 0, [a.stderr for a in attempts]
    row = send_rows(iso)[-1]
    assert row["target_state"] == "pty" and row["receipt"].startswith("written="), row
    uuid2 = iso.read_mapping(name)["uuid"]
    assert iso.read_mapping(name)["pty"] is True
    texts = [x["text"] for x in iso.dummy_received(uuid2) if x.get("via") != "ipc"]
    first = next(i for i, t in enumerate(texts) if "parked first" in t)
    second = next(i for i, t in enumerate(texts) if "the wake-up" in t)
    assert first < second
    assert not [x for x in iso.dummy_received(uuid2) if x.get("via") == "ipc"]


@pytest.mark.integration
def test_pts_18_the_titler_s_on_wake_drain_rides_the_pen_too(iso):
    """PTS-18 [I] INB-02 on the pen: a `cct <name>` revive of a dormant penned session drains
    its backlog through the face from the titler (the same carrier resolution as send()), in
    order, with attribution; the inbox is cleared and nothing was refused on the bus."""
    from cct import inbox

    name, _uuid, _ident = spawn_pen(iso, "pts-titler")
    iso.tmux("kill-session", "-t", f"={name}:")
    wait_for(lambda: name not in iso.live_sessions(), desc="dormant")
    inbox.park(iso.cfg, name, "peer-a", "update one")
    inbox.park(iso.cfg, name, "peer-b", "update two")
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    uuid2 = iso.read_mapping(name)["uuid"]
    wait_for(
        lambda: any("update two" in x["text"] for x in iso.dummy_received(uuid2)),
        desc="backlog drained",
        timeout=30,
    )
    texts = [x["text"] for x in iso.dummy_received(uuid2)]
    one = next(i for i, t in enumerate(texts) if "update one" in t)
    two = next(i for i, t in enumerate(texts) if "update two" in t)
    assert one < two and "[from peer-a]" in texts[one] and "[from peer-b]" in texts[two]
    wait_for(lambda: not inbox.has_mail(iso.cfg, name), desc="inbox cleared")
    assert not [ln for ln in iso.bus_lines() if "REFUSED" in ln]


@pytest.mark.parametrize("gap", [0.5, 2.5, 5, 30, 4000])
def test_pts_21_popped_text_in_a_penned_box_is_recovered_whatever_the_gap(iso, gap):
    """PTS-21 [I] M21b/c: text the ENGINE put back into the box (a popAll; the pen's tracker never
    saw it typed) was typed onto by the next pen send (fused row), then DELETED by the guard's
    clear once the sweep had expired the journal entry (any next send >2 s after the pop).
    A real pen sandbox: the queue record says enqueue+popAll, the journal entry is `gap` seconds
    old (0.5 = before the sweep's 2 s minimum, 4000 = past its one-hour limit), the popped text is
    the box text. The next send delivers it FIRST, then itself, as two rows, and tells its sender.
    FIX-REVERT: let the sweep consume an in-box entry (or clear unproven text) -> X is lost -> RED.
    """
    import json as _json

    from test_fr3 import _age, _op

    from cct import queuewatch

    name, uuid, ident = spawn_pen(iso, "pts-popped", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    popped = "[from alice] POPPED-X body"
    cfg = replace(iso.cfg, cct_dir=iso.env["CCT_DIR"])
    with open(iso.transcript_path(iso.agent_root, uuid), "a", encoding="utf-8") as fh:
        fh.write(_op("enqueue", popped) + _op("popAll"))
    queuewatch.record(cfg, name, popped, 0.0, "", popped=True)
    _age(cfg, gap)
    assert ptyhost.inject(sock, popped, enter=False)["ok"]  # in the box, never typed by a human
    wait_for(lambda: "POPPED-X" in iso.pane_text(name), desc="popped text in the box")
    r = send(iso, name, "NEXT-Y", timeout=40)
    assert r.returncode == 0, r.stderr
    assert "delivered it now" not in r.stderr  # M21e 3: a popped send's sender is told once
    rows = [x["text"] for x in iso.dummy_received(uuid) if not x["text"].startswith("/rename ")]
    assert len(rows) == 2 and rows[0].endswith("POPPED-X body") and rows[1].endswith("NEXT-Y"), rows
    assert _json.dumps(rows).count("POPPED-X") == 1  # once: never fused, never duplicated


def test_pts_22_unproven_text_in_a_penned_box_is_refused_never_cleared(iso):
    """PTS-22 M21c: text no journal or own typing proves ours (a human's, or a popped message
    whose entry is gone) is NOT cleared by the next send: rc 3 human-draft, nothing typed, the
    text still in the box for its owner.
    FIX-REVERT: clear it (SND-16c's old behaviour) -> the leftover is destroyed -> RED.
    """
    name, uuid, ident = spawn_pen(iso, "pts-unproven", env={"DUMMY_COMPOSER": "1"})
    sock = face_sock(iso, name, ident)
    assert ptyhost.inject(sock, "unjournaled leftover", enter=False)["ok"]
    wait_for(lambda: "unjournaled" in iso.pane_text(name), desc="leftover in the box")
    r = send(iso, name, "NEXT-Z", timeout=40)
    assert r.returncode == 5, r.stderr  # M21e 1: parked in the outbox, not a final rc 3
    assert "cannot prove" in r.stderr and "QUEUED" in r.stderr
    assert arrivals(iso, uuid, "NEXT-Z") == []
    assert "unjournaled leftover" in iso.pane_text(name)
