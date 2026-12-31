"""Burst cap and loop guard for agent-to-agent sends: over a limit a send is QUEUED, not lost."""

import dataclasses
import fcntl
import time
import types

import pytest
from conftest import wait_for
from test_obx import _spawn_live

from cct import cluster, items, messaging, outbox, sendcaps
from cct.errors import CctError
from cct.resolve import World


def _env(cfg, **kw):
    for key, value in kw.items():
        cfg.env[f"CCT_SEND_{key.upper()}"] = str(value)
    return cfg


def test_cap_01_burst_books_later_slots_and_keeps_order(iso):
    """The third send inside the window waits for the first to leave it; the fourth goes behind."""
    cfg = iso.cfg  # one object: the property builds a new one each time
    _env(cfg, burst=2, burst_window=100, loop=0)
    t = time.time()
    assert sendcaps.admit(cfg, "a", "b", "one") == (0.0, "")
    assert sendcaps.admit(cfg, "a", "b", "two") == (0.0, "")
    slot, why = sendcaps.admit(cfg, "a", "b", "three")
    assert t + 99 < slot < t + 102 and "burst cap: 2 sends per 100s" in why
    slot4, _ = sendcaps.admit(cfg, "a", "b", "four")
    assert slot4 >= slot
    # another target and another sender have their own budget
    assert sendcaps.admit(cfg, "a", "c", "x") == (0.0, "")
    assert sendcaps.admit(cfg, "c", "b", "x") == (0.0, "")


def test_cap_02_queued_rows_keep_later_sends_behind_them_even_with_the_cap_off(iso):
    cfg = iso.cfg  # one object: the property builds a new one each time
    _env(cfg, burst=1, burst_window=100, loop=0)
    sendcaps.admit(cfg, "a", "b", "one")
    slot, _ = sendcaps.admit(cfg, "a", "b", "two")
    _env(cfg, burst=0)
    again, why = sendcaps.admit(cfg, "a", "b", "three")
    assert again == slot and "still queued" in why


def test_cap_03_loop_needs_both_directions(iso):
    """One agent repeating itself is the burst cap's job; a ping-pong of one text is a loop."""
    cfg = iso.cfg  # one object: the property builds a new one each time
    _env(cfg, burst=0, loop=3, loop_window=100)
    for _ in range(5):
        assert sendcaps.admit(cfg, "a", "b", "same  text") == (0.0, "")
    assert sendcaps.admit(cfg, "c", "d", "ok") == (0.0, "")
    assert sendcaps.admit(cfg, "d", "c", "ok") == (0.0, "")
    assert sendcaps.admit(cfg, "c", "d", " ok\n") == (0.0, "")
    slot, why = sendcaps.admit(cfg, "d", "c", "ok")
    assert slot > time.time() + 90 and "loop guard" in why
    assert sendcaps.admit(cfg, "c", "d", "different") == (0.0, "")


def test_cap_04_bad_values_fall_back_and_an_unwritable_state_admits(iso, tmp_path):
    cfg = iso.cfg  # one object: the property builds a new one each time
    _env(cfg, burst="lots")
    assert sendcaps._limit(cfg, "CCT_SEND_BURST", 20) == 20
    blocker = tmp_path / "file"
    blocker.write_text("")
    cfg = dataclasses.replace(cfg, outbox_dir=str(blocker / "outbox"))
    assert sendcaps.admit(cfg, "a", "b", "x") == (0.0, "")


def test_cap_05_a_rate_limited_row_is_the_replayers_only_at_its_time(iso):
    """Its writer (this process) is alive: the time decides, not the pid."""
    cfg = iso.cfg  # one object: the property builds a new one each time
    name = iso.name("held")
    for msg_id, when in (("later", time.time() + 100), ("due", time.time() - 1)):
        outbox._append(cfg, name, {"op": "open", "id": msg_id, "pid": 2**30}, sync=False)
        outbox.park(cfg, name, msg_id, not_before=when)
    assert [r["id"] for r in outbox.stranded(cfg, name)] == ["due"]
    assert outbox.has_parked(cfg, name)


def test_cap_06_waiting_since_counts_from_the_release(iso):
    """A row released late is not at once "stuck for too long"."""
    assert messaging._waiting_since({"t": 10.0, "not_before": 50.0}, 99.0) == 50.0
    assert messaging._waiting_since({}, 99.0) == 99.0


def test_cap_08_a_stopped_holder_of_the_state_lock_cannot_block_a_send(iso, monkeypatch):
    """The limiter lock is waited for briefly, then the send is admitted."""
    cfg = _env(iso.cfg, burst=1, burst_window=100, loop=0)
    monkeypatch.setattr(sendcaps, "LOCK_WAIT", 0.1)
    sendcaps.admit(cfg, "a", "b", "one")  # creates the state and the lock
    with open(f"{cfg.outbox_dir}/sendcaps.json.lock", "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)  # a holder that never lets go
        t = time.monotonic()
        assert sendcaps.admit(cfg, "a", "b", "two") == (0.0, "")  # over the cap, still admitted
        assert time.monotonic() - t < 5
    assert sendcaps.admit(cfg, "a", "b", "three")[0] > 0  # lock free again: the cap applies


def test_cap_09_only_known_agents_are_limited_never_a_relayed_human(iso):
    cfg = iso.cfg
    world = World(cfg)
    name = iso.name("known")
    iso.run(name, "--detach", "--new", check=0)
    assert messaging._known_agent(cfg, world, name)
    assert not messaging._known_agent(cfg, world, "nobody")
    assert not messaging._known_agent(cfg, world, "human@far")  # no slice for that host
    cluster.write_slice(cfg, "far", ["peer-agent"])
    assert messaging._known_agent(cfg, world, "peer-agent@far")
    assert not messaging._known_agent(cfg, world, "human@far")  # a relayed human or alert
    assert not messaging._known_agent(cfg, world, "peer-agent@elsewhere")


def test_cap_10_a_head_is_given_up_on_by_its_release_time_not_its_age(iso, monkeypatch):
    """Two rows of the same age: the one free to go all along is stuck; the one the cap held back
    until a second ago is not, so it stays and ours queues behind it."""
    cfg, name, old = iso.cfg, iso.name("heads"), time.time() - messaging.HOL_CAP - 60
    for msg_id in ("stuck", "released"):
        row = {"op": "open", "id": msg_id, "pid": 2**30, "t": old, "from": "a", "text": msg_id}
        outbox._append(cfg, name, row, sync=False)
    outbox.park(cfg, name, "released", not_before=time.time() - 1)
    mine = outbox.open_row(cfg, name, sender="me", text="new", pane_text="new")
    told = []
    monkeypatch.setattr(items, "post", lambda *a, **_k: told.append(a[3]))
    world = World(cfg)
    monkeypatch.setattr(
        world.tmux, "session_created", lambda _name: old
    )  # the pane was up all along
    with pytest.raises(CctError) as err:
        messaging._no_overtake(cfg, world, name, mine)
    assert "1 older message(s)" in err.value.park_note
    assert [r["id"] for r in outbox.inflight(cfg, name)] == ["released", mine]
    assert len(told) == 1 and "'stuck'" in told[0]


def test_cap_11_a_row_parked_without_a_time_belongs_to_its_writer(iso):
    """No rate limit, no `not_before`: whether the writer lives decides, as before the caps."""
    cfg, name = iso.cfg, iso.name("parked")
    outbox._append(cfg, name, {"op": "open", "id": "dead", "pid": 2**30}, sync=False)
    alive = outbox.open_row(cfg, name, sender="me", text="m", pane_text="m")
    for msg_id in ("dead", alive):
        outbox.park(cfg, name, msg_id)
    rows = outbox.inflight(cfg, name)
    assert [(r["id"], r["parked"], "not_before" in r) for r in rows] == [
        ("dead", True, False),
        (alive, True, False),
    ]
    assert [r["id"] for r in outbox.stranded(cfg, name)] == ["dead"]


@pytest.mark.integration
def test_cap_07_an_agent_over_the_cap_is_queued_then_delivered_once(iso, monkeypatch):
    cfg = iso.cfg  # one object: the property builds a new one each time
    sender, target = _spawn_live(iso, "from"), _spawn_live(iso, "to")
    _env(cfg, burst=1, burst_window=3600, loop=0)  # no send below can run into the release time
    cfg.env["CCT_OUTBOX_AUTOREPLAY"] = "0"
    world = World(cfg)

    def send(text, **kw):
        return messaging.send(cfg, world, target, text, from_override=sender, **kw)

    assert send("first-msg") == 0
    with pytest.raises(CctError) as err:
        send("second-msg")
    assert err.value.exit_code == messaging.EXIT_UNCONFIRMED
    for part in ("burst cap", "QUEUED (not dropped)", "DO NOT RETRY"):
        assert part in str(err.value)
    (row,) = outbox.inflight(cfg, target)
    assert row["text"] == "second-msg" and row["parked"] and not outbox.stranded(cfg, target)
    assert "second-msg" not in iso.pane_text(target)
    # --high is never limited; a sender that is no agent is not either
    assert send("urgent-msg", high=True) == 0
    assert messaging.send(cfg, world, target, "human-msg", from_override="someone") == 0
    assert not outbox.stranded(cfg, target)
    # the release time comes: the outbox's clock moves, nobody waits
    later = types.SimpleNamespace(time=lambda: time.time() + 3601, sleep=time.sleep)
    monkeypatch.setattr(outbox, "time", later)
    assert [r["text"] for r in outbox.stranded(cfg, target)] == ["second-msg"]

    def replayed():  # a pane still busy with the message before defers a replay to the next one
        outbox.replay(cfg, world, target, "claude")
        return not outbox.inflight(cfg, target)

    wait_for(replayed, desc="queued message replayed")
    uuid = world.mapping(target)["uuid"]
    got = lambda: [x["text"] for x in iso.dummy_received(uuid) if "second-msg" in x["text"]]  # noqa: E731
    wait_for(got, desc="queued message arrived")
    assert len(got()) == 1


def _state(cfg):
    return cfg.outbox_dir + "/sendcaps.json"


@pytest.mark.parametrize(
    "shape",
    [
        {"v": 1},
        7,
        None,
        "text",
        [[]],
        [7],
        [[time.time(), "a", "b"]],  # a row without its hash
        [["now", "a", "b", "h"]],  # a text time
        [[None, "a", "b", "h"]],  # a null time
        [[time.time(), 1, "b", "h"]],  # a number where a name belongs
    ],
)
def test_cap_12_a_damaged_state_shape_admits_and_is_replaced(iso, shape):
    """Valid JSON of another shape never fails a send (its row is open: a retry could double)."""
    import json

    cfg = iso.cfg
    _env(cfg, burst=1, burst_window=100, loop=0)
    sendcaps.admit(cfg, "x", "y", "prime")  # makes the folder
    with open(_state(cfg), "w") as fh:
        json.dump(shape, fh)
    assert sendcaps.admit(cfg, "a", "b", "one") == (0.0, "")
    slot, why = sendcaps.admit(cfg, "a", "b", "two")  # the file works again
    assert slot and "burst cap" in why


def test_cap_13_a_slot_from_a_clock_that_went_back_does_not_hold_a_pair(iso):
    import json

    cfg = iso.cfg
    _env(cfg, burst=1, burst_window=100, loop=0)
    sendcaps.admit(cfg, "x", "y", "prime")
    year = 365 * 86400
    with open(_state(cfg), "w") as fh:
        json.dump([[time.time() + year, "a", "b", "h"]], fh)
    assert sendcaps.admit(cfg, "a", "b", "one") == (0.0, "")  # a year ahead: not counted
    with open(_state(cfg), "w") as fh:
        json.dump([[time.time() + 3600, "a", "b", "h"]], fh)
    slot, why = sendcaps.admit(cfg, "a", "b", "two")  # an hour ahead is a real queue
    assert slot > time.time() + 3000 and why


def test_cap_14_the_cap_counts_the_proven_caller_not_a_claimed_from(iso, monkeypatch):
    cfg = iso.cfg
    caller, target, victim = (_spawn_live(iso, n) for n in ("caller", "to", "victim"))
    _env(cfg, burst=1, burst_window=100, loop=0)
    cfg.env["CCT_OUTBOX_AUTOREPLAY"] = "0"
    world = World(cfg)
    monkeypatch.setattr(messaging.privacy, "proven_caller", lambda c: caller)
    assert messaging.send(cfg, world, target, "m1", from_override=victim) == 0
    with pytest.raises(CctError) as err:  # counted on the caller, however the name is claimed
        messaging.send(cfg, world, target, "m2", from_override=victim)
    assert "burst cap" in str(err.value)
    with pytest.raises(CctError):  # a --from that is no agent does not leave the caller's cap
        messaging.send(cfg, world, target, "m3", from_override="someone")
    assert sendcaps.admit(cfg, victim, target, "own") == (
        0.0,
        "",
    )  # the victim's own budget is whole
