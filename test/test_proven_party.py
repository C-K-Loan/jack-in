"""A claimed sender name never takes a private agent's text out of hiding.

Made-up agents in a sandbox: `p` is in a private fleet, `n` and `n2` are not.
"""

import contextlib
import io
import json
import os
import time

import pytest
from conftest import as_host

from cct import (
    cli,
    headless,
    inbox,
    isolation,
    items,
    jsonio,
    ledger,
    mapping,
    messaging,
    orgs,
    outbox,
    privacy,
    provenance,
    queuewatch,
    reaper,
    settings,
)
from cct.errors import CctError
from cct.resolve import World

FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
}


@pytest.fixture
def names(iso, monkeypatch):
    """The agents; `names["claim"](real)` makes this process prove to be `real`, saying `n`."""
    cfg = iso.cfg
    # who is an ordinary agent, the host itself says
    as_host(monkeypatch, os.path.join(iso.state_dir, "account"), iso.env)
    orgs.add_fleet(cfg, "Demo", "quiet", create_org=True)
    orgs.add_fleet(cfg, "Demo", "loud")
    got = {k: iso.name(k) for k in ("p", "n", "n2", "t")}
    for k, name in got.items():
        iso.write_mapping(name, uuid=f"u-{k}", fleet="quiet" if k == "p" else "loud")
    settings.set_value(cfg, "fleet", "quiet", privacy.SETTING_KEY, {"on": True})
    monkeypatch.setattr(isolation, "_not_human", lambda _c: "")
    monkeypatch.setattr(messaging, "resolved_sender_prov", lambda *_a: (got["n"], "claimed"))
    got["claim"] = lambda real: monkeypatch.setattr(provenance, "tree_name", lambda *_a: got[real])
    os.makedirs(os.path.dirname(cfg.bus), exist_ok=True)
    open(cfg.bus, "w").close()
    privacy.reset()
    yield got
    privacy.reset()


def _rows(path):
    with open(path) as fh:
        return [json.loads(x) for x in fh if x.strip()]


def _hidden(cfg, row):
    """What a reader without a name of its own is told about a bus row."""
    return privacy.row_hidden(cfg, row, (row["from"], row["to"]), caller="")


@pytest.mark.parametrize(("real", "fleet"), [("p", "quiet"), ("n2", None)])
def test_ppa_01_the_row_of_a_parked_claim_is_stamped_with_who_really_wrote_it(
    iso, names, real, fleet
):
    names["claim"](real)
    world = World(iso.cfg)
    messaging.send(
        iso.cfg, world, names["t"], "later", from_override=names["n"], on_wake=True, tree=""
    )
    (parked,) = inbox.rows(iso.cfg, names["t"])
    assert parked["from"] == f"{names[real]} (as {names['n']})"
    (row,) = [r for r in _rows(iso.cfg.bus) if r["text"] == "later"]
    assert (row["from"], row.get("private_fleet")) == (names["n"], fleet)  # shown as claimed
    assert _hidden(iso.cfg, row) is (fleet is not None)


@pytest.mark.parametrize(("real", "fleet"), [("p", "quiet"), ("n2", None)])
def test_ppa_02_every_end_of_a_live_send_is_stamped(iso, names, real, fleet):
    cfg, n, t = iso.cfg, names["n"], names["t"]
    names["claim"](real)
    who = {"worker_identity": None, "from_override": n, "kind": "send", "attribute": True}
    sender, prov, pane, party = messaging._sender_and_payload(
        cfg, World(cfg), t, "x", **who, tree=""
    )
    assert (sender, party) == (n, names[real])
    out = {"target": t, "sender": sender, "kind": "send", "typed_ts": "", "target_state": "idle"}
    done = {"project": "", "priority": "normal", "prov": prov, "receipt": None, "real": party}
    messaging._deliver_confirmed(
        cfg, m=None, ob_id="a", pane_text=pane, msg="ran", outcome="confirmed", best_effort=False,
        **out, **done,
    )  # fmt: skip
    messaging._report_undelivered(
        cfg, ob_id="b", msg="lost", outcome="unknown", resumed=False, **out, **done
    )
    queued = {**out, "kind": "send", "payload": "queued"}
    messaging._report_undelivered(
        cfg, ob_id="d", msg="queued", outcome=messaging.QUEUED, resumed=False, **queued, **done
    )
    (entry,) = queuewatch._files(cfg)
    assert queuewatch._read(cfg, entry)["party"] == names[real]
    messaging._unconfirmed_error(
        cfg, CctError("late"), high=False, msg="late", outcome="", prov=prov, real=party, **out
    )
    messaging._record_refusal(
        cfg, messaging._bounced(CctError("draft", 3), "human-draft"),
        sender=sender, target=t, msg="refused", txn="", ob_id="c", real=party,
    )  # fmt: skip
    rows = {r["text"]: r for r in _rows(cfg.bus)}
    assert {k: rows[k].get("private_fleet") for k in ("ran", "lost", "late")} == dict.fromkeys(
        ("ran", "lost", "late"), fleet
    )
    (refused,) = ledger.read_blocked(cfg, t)
    assert (refused["from"], refused.get("private_fleet")) == (n, fleet)


def test_ppa_03_a_send_that_ends_after_its_process_keeps_the_proof(iso, names):
    cfg, n, t = iso.cfg, names["n"], names["t"]
    mid = outbox.open_row(cfg, t, sender=n, text="again", pane_text="again", party=names["p"])
    (row,) = [r for r in outbox._rows(cfg, t) if r["id"] == mid]
    outbox._log(cfg, row, "replayed")
    queuewatch.record(cfg, t, "dropped", 0.0, "human-cli", party=names["p"])
    (entry,) = queuewatch._files(cfg)
    assert queuewatch._tell(cfg, queuewatch._read(cfg, entry), "it was lost")
    got = {r["text"]: r.get("private_fleet") for r in _rows(cfg.bus)}
    assert (got["again"], got["dropped"]) == ("quiet", "quiet")


def test_ppa_04_a_whole_send_hands_the_proof_to_its_own_row(iso, names, monkeypatch):
    """`send` itself, refused before anything is typed: its journal row and the bounce know."""
    cfg, n, t = iso.cfg, names["n"], names["t"]
    names["claim"]("p")
    opened, real_open = [], outbox.open_row

    def seen(*a, **k):
        opened.append(k["party"])
        return real_open(*a, **k)

    def draft(*_a, **_k):
        raise messaging._bounced(CctError("a draft is there", 3), "human-draft")

    monkeypatch.setattr(outbox, "open_row", seen)
    monkeypatch.setattr(messaging, "_revive_check", lambda *_a: None)
    monkeypatch.setattr(messaging, "_revive_serialised", draft)
    with pytest.raises(CctError, match="a draft is there"):
        messaging.send(cfg, World(cfg), t, "hello", from_override=n, tree="")
    assert opened == [names["p"]]
    assert ledger.read_blocked(cfg, t)[-1]["private_fleet"] == "quiet"


def test_ppa_05_the_human_feed_and_a_pane_less_inbox(iso, names, monkeypatch):
    cfg, n = iso.cfg, names["n"]
    names["claim"]("p")
    monkeypatch.setattr(items, "post", lambda *_a, **_k: {"id": "i"})
    messaging._human_deliver(cfg, World(cfg), "global", "to you", origin=n)
    (row,) = [r for r in _rows(cfg.bus) if r["text"] == "to you"]
    assert row["private_fleet"] == "quiet"
    send = {"kind": "send", "high": False, "from_override": n, "tree": ""}
    with pytest.raises(CctError):  # the wall holds: nothing is stored or logged
        headless.receive(cfg, World(cfg), "calls", "secret", **send)
    names["claim"]("n2")
    parties = []
    monkeypatch.setattr(headless, "log_message", lambda *_a, **k: parties.append(k["party"]))
    headless.receive(cfg, World(cfg), "calls", "hello", **send)
    assert parties == [names["n2"]] and "secret" not in json.dumps(_rows(cfg.bus))


def test_ppa_06_a_keep_for_the_reaper_in_another_name(iso, names, monkeypatch):
    cfg = iso.cfg
    monkeypatch.setattr(messaging, "resolved_sender", lambda *_a: names["n"])
    names["claim"]("p")
    monkeypatch.setattr(reaper, "receive", lambda *_a: 0)
    messaging._reaper_keep(cfg, World(cfg), "cct-reaper", "KEEP secret", names["n"], "send")
    (row,) = [r for r in _rows(cfg.bus) if r["text"] == "KEEP secret"]
    assert (row["from"], row["private_fleet"]) == (names["n"], "quiet")


def test_ppa_07_a_delivered_send_from_a_private_pane_in_another_name(iso, names, monkeypatch):
    """The real chain: a pane of a private agent runs `cct send --from <a public one>`."""
    cfg, n = iso.cfg, names["n"]
    target = iso.name("live")
    iso.run(target, "--detach", check=0)
    iso.wait_ready(target)
    monkeypatch.setattr(time, "time_ns", lambda: 777)  # what the helper names its pane after
    me = {"tmux_name": "inpane-777", "fleet": "quiet", "uuid": "u-me", "engine": "claude"}
    jsonio.write_json_atomic(mapping.path(cfg, "inpane-777"), me)
    iso.run_under_server("send", "--from", n, target, "my secret", env=FAST, check=0)
    (row,) = [r for r in _rows(cfg.bus) if r["text"] == "my secret" and r["kind"] == "send"]
    assert (row["from"], row.get("private_fleet")) == (n, "quiet")
    assert _hidden(cfg, row)


def test_ppa_08_an_agent_that_hides_who_it_is_counts_as_private(iso, names):
    cfg, n, t = iso.cfg, names["n"], names["t"]

    def say(text):
        messaging.log_message(cfg, n, t, "", "normal", "send", text, party=messaging.UNKNOWN_AGENT)
        return _rows(cfg.bus)[-1]

    row = say("who am I")
    assert (row["from"], row["private_fleet"]) == (n, privacy.UNPLACED) and _hidden(cfg, row)
    settings.set_value(cfg, "fleet", "quiet", privacy.SETTING_KEY, {"on": False})
    privacy.reset()
    row = say("no private fleet here")
    assert "private_fleet" not in row and not _hidden(cfg, row)


def test_ppa_09_the_outbox_list_hides_the_text_and_not_the_claim(iso, names):
    cfg, n, t = iso.cfg, names["n"], names["t"]
    outbox.open_row(cfg, t, sender=n, text="SECRET", pane_text="x", party=names["p"])
    outbox.open_row(cfg, t, sender=n, text="plain", pane_text="x", party=names["n2"])
    for argv in ([], ["--json"]):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), privacy.no_caller():
            assert cli.cmd_outbox(cfg, argv) == 0
        shown = out.getvalue()
        assert "SECRET" not in shown and "plain" in shown and n in shown
        assert names["p"] not in shown and "party" not in shown


@pytest.mark.parametrize(("real", "fleet"), [("p", "quiet"), ("n2", None)])
def test_ppa_10_a_send_its_transport_refuses_hands_the_proof_on(
    iso, names, monkeypatch, real, fleet
):
    """Refused after the wake, while the transport is resolved: the bounce is stamped too."""
    cfg, n, t = iso.cfg, names["n"], names["t"]
    names["claim"](real)

    def refuse(*_a, **_k):
        raise messaging._bounced(CctError("no socket for this transport", 3), "transport")

    monkeypatch.setattr(messaging, "_revive_check", lambda *_a: None)
    monkeypatch.setattr(messaging, "_revive_serialised", lambda _c, _w, _t, m, **_k: m)
    monkeypatch.setattr(messaging, "_resolve_transport", refuse)
    with pytest.raises(CctError, match="no socket for this transport"):
        messaging.send(cfg, World(cfg), t, "hello", from_override=n, tree="")
    (refused,) = ledger.read_blocked(cfg, t)
    assert (refused["from"], refused.get("private_fleet")) == (n, fleet)
    assert outbox.inflight(cfg, t) == []  # closed as refused
