"""`--dedup-key` on `cct send` / `cct broadcast` (cct/sendkeys.py): a retry types once.

Unit tier drives `sendkeys.once` and the CLI verbs with a recording stand-in for the delivery
core; the last test sends into a real dummy pane.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys

import pytest
from conftest import wait_for
from test_obx import _spawn_live

from cct import (
    broadcast,
    cli,
    headless,
    inbox,
    mcp,
    messaging,
    netoutbox,
    outbox,
    provenance,
    remote,
    sendkeys,
    sendledger,
)
from cct.errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_HELD,
    EXIT_IN_PROGRESS,
    EXIT_UNCONFIRMED,
    EXIT_USAGE,
    CctError,
)
from cct.resolve import World


def _once(cfg, rc=0, **kw):
    """One keyed send whose delivery answers `rc`; returns ((rc, duplicate), typed count)."""
    typed: list[int] = []

    def run():
        typed.append(1)
        return rc

    args = {"sender": "alice", "key": "k", "target": "peer", "msg": "hi", **kw}
    return sendkeys.once(cfg, run, **args), len(typed)


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", ""])
    p.wait()
    return p.pid


def _record(cfg):
    root = os.path.join(cfg.cct_dir, "send-keys")
    (name,) = [n for n in os.listdir(root) if n.endswith(".json")]
    return os.path.join(root, name)


def _edit(cfg, **fields):
    path = _record(cfg)
    with open(path) as fh:
        rec = json.load(fh)
    rec.update(fields)
    for gone in [k for k, v in fields.items() if v is None]:
        del rec[gone]
    with open(path, "w") as fh:
        json.dump(rec, fh)


@pytest.mark.parametrize("rc", [0, 5, 8, 9])
def test_a_verdict_nobody_may_retry_is_replayed_not_typed(iso, capsys, rc):
    assert _once(iso.cfg, rc) == ((rc, False), 1)
    assert _once(iso.cfg, rc) == ((rc, True), 0)
    assert sendkeys.DUPLICATE in capsys.readouterr().err


@pytest.mark.parametrize("rc", [1, 2, 3, 4, 6])
def test_a_verdict_that_typed_nothing_releases_the_key(iso, rc):
    assert _once(iso.cfg, rc) == ((rc, False), 1)
    assert _once(iso.cfg) == ((0, False), 1)


def test_a_refusal_releases_the_key_and_keeps_its_code(iso):
    def run():
        raise CctError("dialog open", EXIT_BLOCKED)

    with pytest.raises(CctError, match="dialog open"):
        sendkeys.once(iso.cfg, run, sender="alice", key="k", target="peer", msg="hi")
    assert _once(iso.cfg) == ((0, False), 1)


def test_keys_belong_to_their_sender(iso):
    """B2: bob's "done" is not alice's "done"."""
    assert _once(iso.cfg) == ((0, False), 1)
    assert _once(iso.cfg, sender="bob") == ((0, False), 1)
    assert _once(iso.cfg, sender="carol", msg="BLOCKED") == ((0, False), 1)


@pytest.mark.parametrize("other", [{"msg": "other"}, {"target": "elsewhere"}])
def test_a_key_reused_for_another_message_is_refused(iso, other):
    _once(iso.cfg)
    with pytest.raises(CctError, match="different message") as e:
        _once(iso.cfg, **other)
    assert e.value.exit_code == EXIT_USAGE


def test_a_retry_while_the_first_attempt_is_in_flight_is_not_typed(iso, capsys):
    """R1: the retry after an MCP reconnect arrives while the old process is still sending."""
    seen = []

    def run():
        seen.append(_once(iso.cfg))
        return 0

    sendkeys.once(iso.cfg, run, sender="alice", key="k", target="peer", msg="hi")
    assert seen == [((EXIT_IN_PROGRESS, True), 0)]
    assert "retry later with the SAME key" in capsys.readouterr().err


def test_a_first_attempt_that_fails_frees_the_key_for_the_waiting_retry(iso):
    """The retry was told to ask again, not "do not resend": asking again sends."""

    def run():
        assert _once(iso.cfg) == ((EXIT_IN_PROGRESS, True), 0)
        return EXIT_FAILED

    sendkeys.once(iso.cfg, run, sender="alice", key="k", target="peer", msg="hi")
    assert _once(iso.cfg) == ((0, False), 1)


def _abandon(iso, **fields):
    """A claim left by a sender that died before its verdict."""
    _once(iso.cfg)
    _edit(iso.cfg, rc=None, mark=None, pid=_dead_pid(), **fields)


def test_a_dead_claim_that_handed_the_message_on_is_unconfirmed(iso, capsys):
    _abandon(iso, handed=True)
    assert _once(iso.cfg) == ((5, True), 0)
    assert "without a verdict" in capsys.readouterr().err


def test_a_dead_claim_that_handed_nothing_on_is_taken_over(iso):
    """Killed while reviving a dormant target: nothing was written, so the retry must send."""
    _abandon(iso)
    assert _once(iso.cfg) == ((0, False), 1)


def test_a_recycled_pid_is_not_the_first_sender(iso):
    _once(iso.cfg)
    _edit(iso.cfg, rc=None, mark=None, handed=True, start="1")  # our pid, another process
    assert _once(iso.cfg) == ((5, True), 0)


def test_handed_marks_only_the_claim_of_the_send_that_runs(iso):
    sendkeys.handed()  # no keyed send: nothing to mark

    def run():
        sendkeys.handed()
        with open(_record(iso.cfg)) as fh:
            assert json.load(fh)["handed"] is True
        os.unlink(_record(iso.cfg))
        sendkeys.handed()  # the store vanished mid-send: nothing to mark
        return 0

    sendkeys.once(iso.cfg, run, sender="alice", key="k", target="peer", msg="hi")
    sendkeys.handed()


def test_records_expire_and_are_pruned(iso):
    _once(iso.cfg)
    path = _record(iso.cfg)
    _edit(iso.cfg, t=1.0)  # past the TTL, the file not yet pruned
    assert _once(iso.cfg) == ((0, False), 1)
    old = os.path.join(iso.cfg.cct_dir, "send-keys", "old.json")
    open(old, "w").close()
    os.utime(old, (1, 1))
    os.utime(os.path.join(iso.cfg.cct_dir, "send-keys", ".pruned"), (1, 1))
    _once(iso.cfg, key="another")
    assert not os.path.exists(old) and os.path.exists(path)


@pytest.mark.parametrize("junk", ["[1, 2", '["a"]', '{"t": "yesterday"}'])
def test_a_corrupt_record_is_no_record(iso, junk):
    _once(iso.cfg)
    with open(_record(iso.cfg), "w") as fh:
        fh.write(junk)
    assert _once(iso.cfg) == ((0, False), 1)


def test_an_unwritable_store_sends_and_says_so(iso, capsys):
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    open(os.path.join(iso.cfg.cct_dir, "send-keys"), "w").close()
    assert _once(iso.cfg) == ((0, False), 1)
    assert "NOT protected" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["", "-x", "a\nb", "k" * 201])
def test_a_useless_key_is_refused(iso, key):
    with pytest.raises(CctError, match="--dedup-key needs"):
        _once(iso.cfg, key=key)


def _caller(monkeypatch, name, kernel=""):
    """Say which session the process tree proves ("" = none) and which one the kernel sees."""
    found = (name, "resolved" if name else "bare", bool(name))
    monkeypatch.setattr(provenance, "_by_tree", lambda cfg, world: found)
    monkeypatch.setattr(provenance, "kernel_agent", lambda cfg: kernel)


def test_keys_are_owned_by_the_process_tree_not_by_from(iso, monkeypatch):
    world = World(iso.cfg)
    _caller(monkeypatch, "mallory")
    assert sendkeys.owner(iso.cfg, world, "alice") == "tree:mallory"
    _caller(monkeypatch, "")
    assert sendkeys.owner(iso.cfg, world, "alice") == "claim:alice"


def test_another_session_using_your_name_cannot_use_up_your_key(iso, typed, monkeypatch):
    argv = ["--from", "alice", "--dedup-key", "done", "peer"]
    _caller(monkeypatch, "mallory")
    assert cli.cmd_send(iso.cfg, [*argv, "theirs"]) == 0
    _caller(monkeypatch, "alice")
    assert cli.cmd_send(iso.cfg, [*argv, "mine"]) == 0
    assert [msg for _, msg in typed] == ["theirs", "mine"]


def test_a_name_that_is_only_seen_never_owns_the_proven_sessions_keys(iso, monkeypatch):
    """#1619: anyone can start a tmux server with a session named like another agent."""
    world = World(iso.cfg)
    _caller(monkeypatch, "", kernel="alice")
    assert sendkeys.owner(iso.cfg, world) == "seen:alice"
    _caller(monkeypatch, "", kernel="unknown-agent")  # in doubt: a claim, and no more than that
    assert sendkeys.owner(iso.cfg, world, "alice") == "claim:alice"


@pytest.mark.parametrize("proven", ["alice", ""])
def test_an_async_sender_has_one_owner_before_and_after_its_parent_exits(iso, monkeypatch, proven):
    """The child has the parent's pane above it for a moment; its key must not depend on that."""
    _caller(monkeypatch, proven)
    assert sendkeys.owner(iso.cfg, World(iso.cfg), "", "alice") == "seen:alice"


def test_two_async_senders_claiming_one_name_keep_their_own_keys(iso, typed, monkeypatch):
    """#1485: the detached child's own tree is empty; it is known by the session handed to it."""
    _caller(monkeypatch, "")

    def child(letter, tree, text):
        mid = letter * 32
        sendledger.queued(iso.cfg, mid)  # what `cct send --async` writes before it detaches
        argv = ["--from", "boss", "--dedup-key", "done", "peer", text]
        return cli.cmd_send(iso.cfg, ["--_async-run", mid, "--_tree", tree, *argv])

    assert child("a", "alice", "one") == child("b", "bob", "two") == 0
    assert child("c", "alice", "one") == 0  # alice's own retry
    assert [msg for _, msg in typed] == ["one", "two"]


def test_an_unknown_sender_cannot_hold_a_key(iso, monkeypatch):
    _caller(monkeypatch, "")
    monkeypatch.setattr(messaging, "resolved_sender", lambda *a: "unknown-agent")
    with pytest.raises(CctError, match="known sender"):
        sendkeys.owner(iso.cfg, World(iso.cfg))


# ── a sender killed right after it handed the message on ─────────────────


class _Killed(BaseException):
    """Stands for SIGKILL: no handler settles the claim."""


def _killed_after(monkeypatch, module, name):
    """`module.name` does its work, then the process dies; returns the retry's clean-up."""
    real = getattr(module, name)

    def then_die(*a, **k):
        real(*a, **k)
        raise _Killed

    monkeypatch.setattr(module, name, then_die)


def _retry_of_a_killed_send(iso, argv, monkeypatch):
    with pytest.raises(_Killed):
        cli.cmd_send(iso.cfg, argv)
    monkeypatch.undo()
    _caller(monkeypatch, "")
    _edit(iso.cfg, pid=_dead_pid())
    return cli.cmd_send(iso.cfg, argv)


@pytest.mark.integration
def test_a_parked_send_is_not_parked_again_after_a_crash(iso, monkeypatch):
    name = iso.name("cr")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    iso.run("kill", name, check=0)
    _caller(monkeypatch, "")
    _killed_after(monkeypatch, inbox, "park")
    argv = ["--from", "alice", "--on-wake", "--dedup-key", "c1", name, "park-me-once"]
    assert _retry_of_a_killed_send(iso, argv, monkeypatch) == 5
    with open(inbox.path(iso.cfg, name)) as fh:
        assert fh.read().count("park-me-once") == 1


def test_a_paneless_store_is_not_repeated_after_a_crash(iso, monkeypatch):
    stored = []

    def store(cfg, name, sender, msg):
        stored.append(msg)
        raise _Killed

    monkeypatch.setattr(headless, "is_headless", lambda m: True)
    monkeypatch.setattr(headless, "store", store)
    _caller(monkeypatch, "")
    argv = ["--from", "alice", "--dedup-key", "c2", "oncall", "page"]
    with pytest.raises(_Killed):
        cli.cmd_send(iso.cfg, argv)
    _edit(iso.cfg, pid=_dead_pid())
    assert cli.cmd_send(iso.cfg, argv) == 5
    assert stored == ["page"]


@pytest.mark.parametrize("point", ["outbox row", "hop to another host"])
def test_a_journaled_send_is_not_repeated_after_a_crash(iso, monkeypatch, point):
    """The hop covers a send rerouted over ssh, which leaves no local record of any kind."""
    calls = []

    def die(*a, **k):
        calls.append(a)
        raise _Killed

    if point == "outbox row":
        monkeypatch.setattr(sendledger, "claim_id", die)
        run = lambda: outbox.open_row(  # noqa: E731
            iso.cfg, "peer", sender="alice", text="t", pane_text="t", kind="send",
            priority="normal", provenance="claimed",
        )  # fmt: skip
    else:
        monkeypatch.setattr(netoutbox, "queue", die)
        run = lambda: remote.send(iso.cfg, "host-a", "peer", "t")  # noqa: E731
    args = {"sender": "alice", "key": "k", "target": "peer", "msg": "t"}
    with pytest.raises(_Killed):
        sendkeys.once(iso.cfg, run, **args)
    _edit(iso.cfg, pid=_dead_pid())
    assert sendkeys.once(iso.cfg, run, **args) == (5, True)
    assert len(calls) == 1


# ── the verbs ────────────────────────────────────────────────────────────


@pytest.fixture
def typed(monkeypatch):
    """Stand in for the delivery core: records (target, body), answers from `rcs`."""

    class Typed(list):
        rcs: dict

    out = Typed()
    out.rcs = {}

    def send(cfg, world, target, msg, **kw):
        out.append((target, msg))
        return out.rcs.get(target, 0)

    monkeypatch.setattr(messaging, "send", send)
    monkeypatch.setattr(broadcast, "send", send)
    return out


def test_cct_send_dedup_key_is_a_flag_not_message_text(iso, typed):
    """B1: the flag used to be typed into the message and gave no protection."""
    argv = ["peer", "DONE x", "--dedup-key", "x-done", "--from", "alice"]
    assert cli.cmd_send(iso.cfg, argv) == 0
    assert cli.cmd_send(iso.cfg, argv) == 0
    assert typed == [("peer", "DONE x")]


def test_cct_send_without_a_key_types_every_time(iso, typed):
    for _ in "ab":
        assert cli.cmd_send(iso.cfg, ["--from", "alice", "peer", "again"]) == 0
    assert typed == [("peer", "again")] * 2


def test_cct_send_refuses_a_reused_key(iso, typed):
    cli.cmd_send(iso.cfg, ["--dedup-key", "k", "--from", "alice", "peer", "one"])
    with pytest.raises(CctError, match="different message"):
        cli.cmd_send(iso.cfg, ["--dedup-key", "k", "--from", "alice", "peer", "two"])
    assert typed == [("peer", "one")]


def test_send_human_refuses_a_dedup_key(iso):
    with pytest.raises(CctError, match="agent sends only"):
        cli.cmd_send(iso.cfg, ["--dedup-key", "k", "hello"], dm_only=True)


@pytest.fixture
def members(monkeypatch):
    monkeypatch.setattr(broadcast, "_resolve_targets", lambda *a, **k: (["a", "b"], []))


def _bcast(iso, capsys, *extra):
    cfg = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_SEND_ORIGIN": "mgr"})
    rc = cli.cmd_broadcast(cfg, ["--fleet", "f", "--json", *extra, "--", "standup"])
    got = capsys.readouterr()
    return rc, json.loads(got.out)["results"], got.err


def test_broadcast_retry_with_its_key_reaches_only_the_failed(iso, typed, members, capsys):
    """B7: a partly failed broadcast says who got it; the retry types nothing twice."""
    typed.rcs["b"] = EXIT_FAILED
    rc, rows, err = _bcast(iso, capsys, "--dedup-key", "s1")
    assert rc == EXIT_FAILED
    assert [(r["name"], r["status"]) for r in rows] == [("a", "delivered"), ("b", "failed")]
    assert "retries safely" in err
    typed.clear()
    typed.rcs.clear()
    rc, rows, _err = _bcast(iso, capsys, "--dedup-key", "s1")
    assert rc == 0 and typed == [("b", "standup")]
    assert [r.get("deduplicated", False) for r in rows] == [True, False]


def test_broadcast_names_an_unconfirmed_and_a_held_member_apart(iso, typed, members, capsys):
    typed.rcs.update({"a": EXIT_UNCONFIRMED, "b": EXIT_HELD})
    _rc, rows, err = _bcast(iso, capsys)
    assert [r["status"] for r in rows] == ["delivered_unconfirmed", "held"]
    assert "? a: delivered-unconfirmed" in err and "✗ b: held-by-inbound-gate" in err


def test_broadcast_without_a_key_names_the_failed_to_retry(iso, typed, members, capsys):
    typed.rcs["b"] = EXIT_FAILED
    _rc, rows, err = _bcast(iso, capsys)
    assert "retry only: cct broadcast b -- <message>" in err
    assert "deduplicated" not in rows[0]


def test_broadcast_never_advises_to_retry_a_queued_member(iso, monkeypatch, capsys):
    """A rate-limited member (burst cap, loop guard) is queued: a second send would double it."""
    broken = ["b"]

    def send(cfg, world, target, msg, **kw):
        if target == "q":
            raise CctError("burst cap, so this message is QUEUED. DO NOT RETRY", EXIT_UNCONFIRMED)
        return EXIT_FAILED if target in broken else 0

    monkeypatch.setattr(broadcast, "send", send)
    monkeypatch.setattr(broadcast, "_resolve_targets", lambda *a, **k: (["b", "q"], []))
    assert "retry only: cct broadcast b -- <message>" in _bcast(iso, capsys)[2]
    broken.clear()
    rc, rows, err = _bcast(iso, capsys)
    assert rc == EXIT_FAILED and rows[1]["rc"] == EXIT_UNCONFIRMED
    assert "DO NOT RETRY" in err and "do NOT repeat" not in err


def test_broadcast_that_reached_nobody_gives_no_retry_advice(iso, typed, members, capsys):
    typed.rcs.update(a=EXIT_FAILED, b=EXIT_FAILED)
    assert "do NOT repeat" not in _bcast(iso, capsys)[2]


def test_broadcast_while_the_first_is_typing_reads_in_progress_not_failed(
    iso, typed, members, capsys, monkeypatch
):
    again, started = [], []

    def send(cfg, world, target, msg, **kw):
        assert not started  # the second broadcast must be answered from the key, never typed
        started.append(target)
        again.append(_bcast(iso, capsys, "--dedup-key", "s2"))  # while the first is still typing
        return 0

    monkeypatch.setattr(broadcast, "send", send)
    monkeypatch.setattr(broadcast, "_resolve_targets", lambda *a, **k: (["a"], []))
    _bcast(iso, capsys, "--dedup-key", "s2")
    rc, rows, err = again[0]
    # not rc 0: a member still running has no verdict, so the broadcast is not delivered yet
    assert rc == EXIT_IN_PROGRESS and [r["status"] for r in rows] == ["in_progress"]
    assert "0 ok, 0 failed, 1 in progress" in err and "do NOT repeat" not in err


def test_broadcast_lists_a_member_error(iso, members, monkeypatch, capsys):
    def send(*a, **k):
        raise CctError("target gone", EXIT_FAILED)

    monkeypatch.setattr(broadcast, "send", send)
    rows = _bcast(iso, capsys)[1]
    assert rows[0]["error"] == "target gone" and rows[0]["rc"] == EXIT_FAILED


@pytest.mark.parametrize("selector", [{"fleet": "f"}, {"tag": "t"}])
def test_broadcast_never_sends_to_the_caller(iso, typed, monkeypatch, selector):
    """B6: the caller's pane is busy running the broadcast."""
    rows = {n: {"fleet": "f", "tags": ["t"]} for n in ("dev", "mgr")}
    monkeypatch.setattr(broadcast, "_self", lambda cfg, world: "mgr")
    monkeypatch.setattr(broadcast.mapping_mod, "all_names", lambda cfg: list(rows))
    monkeypatch.setattr(broadcast.mapping_mod, "load_all_listing", lambda cfg: rows)
    world = World(iso.cfg)
    monkeypatch.setattr(world.tmux, "list_session_names", lambda: ["dev", "mgr"])
    out = io.StringIO()
    assert broadcast.broadcast(iso.cfg, world, "hi", out=out, **selector) == 0
    assert typed == [("dev", "hi")]
    assert "not sending to yourself ('mgr')" in out.getvalue()


# ── a retry never reads as a fresh delivery ──────────────────────────────


def _mcp_send(iso, **args):
    """The MCP `send` tool over the real CLI verb, run in-process."""

    def run(cfg, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.cmd_send(cfg, ["--from", "alice", *argv[1:]])
        return rc, "", err.getvalue()

    params = {"name": "send", "arguments": {"name": "peer", "text": "hi", **args}}
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    sc = mcp.handle(iso.cfg, req, run=run)["result"]["structuredContent"]
    return sc["status"], sc["delivered"], sc.get("deduplicated", False)


@pytest.mark.parametrize(
    ("mark", "rc", "status", "delivered"),
    [
        (sendkeys.QUEUED, 0, "queued", True),
        (sendkeys.PARKED, 0, "parked", False),
        (sendkeys.STORED, 0, "stored", False),
        ("", 0, "delivered", True),
        ("", 9, "queued", False),
    ],
)
def test_a_retry_over_mcp_keeps_the_first_outcome(iso, monkeypatch, mark, rc, status, delivered):
    def send(*a, **k):
        line = f"cct send: 'peer' {mark}"
        sendkeys.saw(line)
        if mark:  # a later notice of the same send changes nothing
            sendkeys.saw(sendkeys.QUEUED)
        print(line, file=sys.stderr)
        return rc

    monkeypatch.setattr(messaging, "send", send)
    assert _mcp_send(iso, dedup_key="k") == (status, delivered, False)
    assert _mcp_send(iso, dedup_key="k") == (status, delivered, True)


def test_a_retry_over_mcp_of_an_abandoned_send_claims_no_delivery(iso, typed):
    _mcp_send(iso, dedup_key="k")
    _edit(iso.cfg, rc=None, mark=None, pid=_dead_pid(), handed=True)
    assert _mcp_send(iso, dedup_key="k") == ("delivered_unconfirmed", False, True)


# ── a real pane ──────────────────────────────────────────────────────────


@pytest.mark.integration
def test_a_retried_send_is_typed_once_into_the_pane(iso):
    name = iso.name("dk")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    env = {"CCT_SEND_TRANSPORT": "scrape", "CCT_SEND_THROTTLE": "0"}
    argv = ["send", "--from", "alice", "--dedup-key", "r1", name, "ship-it-once"]
    first = iso.run(*argv, env=env, check=None, timeout=90)
    again = iso.run(*argv, env=env, check=None, timeout=90)
    assert again.returncode == first.returncode in (0, 5)
    assert sendkeys.DUPLICATE in again.stderr
    rows = [r for r in iso.bus_lines() if "ship-it-once" in r]
    assert len(rows) == 1


@pytest.mark.integration
def test_a_retried_parked_send_still_says_parked(iso):
    name = iso.name("pk")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    iso.run("kill", name, check=0)
    argv = ["send", "--from", "alice", "--on-wake", "--dedup-key", "p1", name, "later"]
    first = iso.run(*argv, check=0)
    again = iso.run(*argv, check=0)
    assert sendkeys.PARKED in first.stderr
    assert sendkeys.DUPLICATE in again.stderr and sendkeys.PARKED in again.stderr


@pytest.mark.integration
def test_a_retry_of_a_rate_limited_send_queues_no_second_copy_and_books_no_slot(iso, capsys):
    cfg = iso.cfg
    sender, target = _spawn_live(iso, "from"), _spawn_live(iso, "to")
    limits = {"BURST": "1", "BURST_WINDOW": "600", "LOOP": "0"}
    cfg.env.update({f"CCT_SEND_{k}": v for k, v in limits.items()}, CCT_OUTBOX_AUTOREPLAY="0")
    world = World(cfg)

    def run(text="over-the-cap"):
        return messaging.send(cfg, world, target, text, from_override=sender)

    def booked():
        with open(os.path.join(cfg.outbox_dir, "sendcaps.json")) as fh:
            return len(json.load(fh))

    assert run("first") == 0
    args = {"sender": sender, "key": "k", "target": target, "msg": "over-the-cap"}
    with pytest.raises(CctError, match="QUEUED"):
        sendkeys.once(cfg, run, **args)
    assert booked() == 2
    assert sendkeys.once(cfg, run, **args) == (EXIT_UNCONFIRMED, True)
    assert booked() == 2 and len(outbox.inflight(cfg, target)) == 1
    assert sendkeys.DUPLICATE in capsys.readouterr().err


@pytest.mark.integration
def test_a_retry_of_a_really_queued_send_says_queued_and_types_nothing(iso):
    """The queue verdict is proven by the target's own record; the key must keep that word."""
    release = os.path.join(iso.state_dir, "busy-release")
    name = iso.name("dkq")
    iso.run(
        name,
        "--detach",
        "--new",
        env={
            "BUSY_SECONDS": "120",
            "DUMMY_BUSY_RELEASE_FILE": release,
            "DUMMY_NARROW_FOOTER": "1",
            "DUMMY_QUEUE_OPS": "1",
        },
        check=0,
    )
    wait_for(lambda: "auto mode on" in iso.pane_text(name), desc="mid-turn pane")
    fast = {
        "CCT_SEND_SETTLE_TIMEOUT": "5",
        "CCT_SEND_TOTAL_TIMEOUT": "8",
        "CCT_SEND_VERIFY_TIMEOUT": "3",
    }
    argv = ("send", name, "queued once", "--dedup-key", "q1", "--from", "alice")
    first = iso.run(*argv, env=fast, timeout=40)
    again = iso.run(*argv, env=fast, timeout=40)
    open(release, "w").close()
    assert first.returncode == 0 and "DELIVERED-QUEUED" in first.stderr
    assert again.returncode == 0 and "DUPLICATE-NOT-TYPED" in again.stderr
    assert "DELIVERED-QUEUED" in again.stderr or "queued" in again.stderr
