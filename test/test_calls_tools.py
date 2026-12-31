"""`cct calls tool ...` (plugins/calls/tools.py): what a call may know, and that it only reads.

One private agent (fleet `hush`), three ordinary ones, a throwaway HOME and CCT_DIR, no tmux
server. Nothing here starts an engine or a session.
"""

import contextlib
import io
import json
import os
import sys
import time
import types

import pytest
from conftest import as_host

from cct import (
    db,
    dbq,
    dbreports,
    display,
    headless,
    isolation,
    items,
    lifecycle,
    monitor,
    orgs,
    privacy,
    status,
    transcripts,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World
from plugins.calls import clones, observe, orders, switch, tools, toolsock

PRIV = "hush-agent"


def _ago(minutes):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60 * minutes - 5))


def _agent(cfg, name, fleet, **rec):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": fleet, "uuid": "u-" + name, "cct_uuid": "c-" + name},
    )
    if rec:
        os.makedirs(cfg.status_dir, exist_ok=True)
        row = {"session_name": name, "identifier": "u-" + name, "updated_at": _ago(7), **rec}
        write_json_atomic(os.path.join(cfg.status_dir, f"u-{name}.json"), row)


def _card(cfg, fleet, cooking):
    os.makedirs(cfg.fleet_report_dir, exist_ok=True)
    card = {"fleet": fleet, "manager": "disk-master", "ts": _ago(3), "cooking": cooking}
    write_json_atomic(os.path.join(cfg.fleet_report_dir, f"{fleet}.json"), card)


def _panes(monkeypatch, looked=None, **words):
    """What the classifier says of each pane (`_` for `-`); `looked` gets every name it is asked."""
    known = {n.replace("_", "-"): word for n, word in words.items()}

    def classify(_cfg, _world, name):
        if looked is not None:
            looked.append(name)
        return known.get(name, "a word nobody knows")

    monkeypatch.setattr(monitor, "classify", classify)


@pytest.fixture
def cfg(tmp_path, own, monkeypatch):
    own(CCT_HUMAN="alex")
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": "/nonexistent/calls-tools-test-profile",
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-calls-tools-no-server",
        }
    )
    # who is an ordinary agent, the host itself says
    as_host(monkeypatch, str(tmp_path / "account"), {**c.process_env, "CCT_HUMAN": "alex"})
    os.makedirs(os.path.join(c.agent_root, "proj-a"))
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    orgs.add_fleet(c, "Org", "hush", create_org=True)
    orgs.add_fleet(c, "Org", "Disks")
    orgs.add_fleet(c, "Org", "web")
    headless.register(c, display.DEFAULT_CALL, desc="calls", project="proj-a", fleet="web")
    _agent(c, PRIV, "hush", state="blocked", reason="hush words | Q: hush question?")
    _agent(c, "disk-master", "Disks", state="blocked", reason="No disk | Q: Buy one? | Q: Two?")
    _agent(c, "disk-dev", "Disks", state="working", reason="Copying\n files", task="Copy")
    _agent(c, "web-dev", "web")
    _agent(c, "loner", "")
    for fleet in ("hush", "Disks"):
        _card(c, fleet, f"{fleet} headline")
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    _panes(monkeypatch)
    yield c
    privacy.reset()


@pytest.fixture
def ask(cfg, capsys):
    def run(tool, **args):
        capsys.readouterr()
        assert switch.command(cfg, ["tool", tool, json.dumps(args)]) == 0
        out = capsys.readouterr().out
        assert len(out) <= tools.ANSWER_MAX + 1
        return json.loads(out)

    return run


def test_an_agent_says_what_it_does(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-dev")
    _panes(monkeypatch, disk_dev="idle_bg")
    _spoke(cfg, "disk-dev", 6)
    assert ask("agent_status", name=" Disk dev ") == {
        "agent": "disk-dev",
        "fleet": "Disks",
        "running": True,
        "observed": "idle",
        "last_activity_minutes_ago": 6,
        "state": "working",
        "reported_minutes_ago": 7,
        "doing": "Copying files",
        "task": "Copy",
    }
    silent = ask("agent_status", name="web-dev")
    assert (silent["running"], silent["state"], silent["doing"]) == (False, "not reported", "")
    assert (silent["reported_minutes_ago"], silent["observed"]) == (None, "gone")
    assert silent["last_activity_minutes_ago"] is None


def test_an_agent_that_turns_private_while_cct_looks_is_unknown(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-dev")
    unknown = ask("agent_status", name="nothing-like-it")

    def late(_cfg, names, _budget):
        with contextlib.redirect_stdout(io.StringIO()):
            assert privacy.command(cfg, ["Org", "on"], "Disks") == 0
        return dict.fromkeys(names, "working")

    monkeypatch.setattr(observe, "states", late)
    assert ask("agent_status", name="disk-dev") == {**unknown, "did_you_mean": []}


def test_no_pane_of_a_private_or_stopped_agent_is_looked_at(ask, monkeypatch):
    looked = []
    _live(monkeypatch, PRIV, "web-dev")
    _panes(monkeypatch, looked)
    ask("fleet_overview")
    for name in (PRIV, "web-dev", "disk-dev", "nobody"):
        ask("agent_status", name=name)
    ask("fleet_overview", fleet="hush")
    assert looked == ["web-dev", "web-dev"]
    ask("fleet_counts")
    ask("fleet_counts", fleet="web")
    assert len(looked) == 2


def test_a_fleet_says_who_works_and_who_waits(cfg, ask, monkeypatch):
    names = ("disk-master", "disk-dev", "disk-a", "disk-b", "disk-c", "disk-d")
    for n in names[2:]:
        _agent(cfg, n, "Disks")
    _live(monkeypatch, *names)
    _panes(monkeypatch, disk_master="cooking", disk_dev="wedged", disk_a="idle", disk_b="dead-pane")
    one = ask("fleet_overview", fleet="Disks")
    # the master wrote `blocked`, but its pane shows it at work
    assert (one["live"], one["working"], [b["agent"] for b in one["blocked"]]) == (
        6,
        1,
        ["disk-dev"],
    )
    assert "unread" not in one
    assert [(m["agent"], m["observed"]) for m in one["agents"]] == [
        ("disk-dev", "blocked"),
        ("disk-master", "working"),
        ("disk-a", "idle"),
        ("disk-c", "unknown"),
        ("disk-d", "unknown"),
        ("disk-b", "gone"),
    ]
    monkeypatch.setattr(observe, "states", lambda _cfg, _names, _budget: {"disk-a": "working"})
    (row,) = ask("fleet_overview")["fleets"]
    # nobody looked at the others in time: the master's own word still counts
    assert (row["working"], row["blocked"], row["unread"]) == (1, 1, 4)


def test_a_word_of_the_agent_is_not_what_its_pane_shows(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-dev", "disk-master")
    _panes(monkeypatch, disk_master="idle", disk_dev="cooking")
    master, dev = ask("fleet_overview", fleet="Disks")["agents"]
    # it wrote `blocked` and did nothing since: it waits, though its pane is idle
    assert (master["agent"], master["observed"], master["blocked"]) == ("disk-master", "idle", True)
    assert (dev["observed"], "blocked" in dev) == ("working", False)
    assert ask("agent_status", name="disk-master")["observed"] == "idle"


@pytest.mark.parametrize(("spent", "left"), [(0, 3.0), (5.5, 1.5), (8, 0.0)])
def test_slow_reads_leave_less_time_for_the_panes(ask, monkeypatch, spent, left):
    _live(monkeypatch, "disk-dev")
    now, facts, budgets = [100.0], tools._facts, []
    clock = types.SimpleNamespace(time=time.time, strptime=time.strptime, gmtime=time.gmtime)
    clock.monotonic = lambda: now[0]
    monkeypatch.setattr(tools, "time", clock)

    def slow(*args):
        now[0] += spent
        return facts(*args)

    monkeypatch.setattr(tools, "_facts", slow)
    monkeypatch.setattr(
        observe, "states", lambda _cfg, _names, budget: budgets.append(budget) or {}
    )
    (row,) = ask("fleet_overview")["fleets"]
    assert (budgets, row["unread"]) == ([pytest.approx(left)], 1)


def test_an_old_word_blocked_does_not_hold_for_one_that_went_on(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-master")
    _agent(cfg, "disk-master", "Disks", state="blocked", reason="No disk", updated_at=_ago(60))
    for active, blocked in ((55, 1), (5, 0)):
        _spoke(cfg, "disk-master", active)
        assert ask("fleet_overview")["fleets"][0]["blocked"] == blocked
    _agent(cfg, "disk-master", "Disks", state="blocked", reason="No disk", updated_at="")
    assert ask("fleet_overview")["fleets"][0]["blocked"] == 0


def test_a_hard_blocker_in_the_inbox_puts_its_fleet_first(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-dev", "web-dev")
    _spoke(cfg, "disk-dev", 1)
    assert [f["fleet"] for f in ask("fleet_overview")["fleets"]] == ["Disks", "web"]
    items.post(cfg, World(cfg), "hard", "No key", name="web-dev")
    items.post(cfg, World(cfg), "hard", "hush key", name=PRIV)
    web, disks = ask("fleet_overview")["fleets"]
    assert (web["fleet"], web["inbox_blockers"]) == ("web", 1) and "inbox_blockers" not in disks
    _live(monkeypatch, "disk-dev")
    assert ask("fleet_overview")["dormant_inbox_blockers"] == 1


def test_a_private_name_and_an_unknown_one_get_the_same_answer(cfg, ask):
    for tool, key, private, unknown in (
        ("agent_status", "name", PRIV, "husk-agent"),
        ("fleet_overview", "fleet", "hush", "husk"),
    ):
        got = ask(tool, **{key: private})
        assert got == ask(tool, **{key: unknown})
        assert got["error"].endswith("of that name on this computer")
        assert private not in got["did_you_mean"]
    # the private fleet leaves nothing in any answer
    everything = json.dumps([ask("fleet_overview"), ask("fleet_overview", fleet="Disks")])
    assert "hush" not in everything
    # and the filter is what hides it: the same questions work once the fleet is not private
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    assert ask("agent_status", name=PRIV)["doing"] == "hush words"
    assert ask("fleet_overview", fleet="hush")["headline"] == "hush headline"


def test_the_words_of_a_private_manager_are_not_shown(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-dev")
    path = os.path.join(cfg.fleet_report_dir, "Disks.json")
    card = {"fleet": "Disks", "ts": _ago(3), "cooking": "x"}

    def shown():
        one = ask("fleet_overview", fleet="disks")
        (row,) = ask("fleet_overview")["fleets"]
        assert [row[k] for k in ("headline", "headline_minutes_ago")] == [
            one["headline"],
            one["headline_minutes_ago"],
        ]
        return one["headline"], one["headline_from"], one["headline_minutes_ago"]

    write_json_atomic(path, {**card, "manager": PRIV})
    assert shown() == ("", "", None)
    write_json_atomic(path, {**card, "manager": "disk-master"})
    assert shown() == ("x", "disk-master", 3)
    _agent(cfg, "disk-master", "hush")  # it moved to a private fleet after it wrote
    privacy.reset()
    assert shown() == ("", "", None)
    write_json_atomic(path, card)  # nobody signed it
    assert shown() == ("x", "", 3)


def test_a_misheard_name_gets_candidates_and_no_guess(ask):
    got = ask("agent_status", name="disc master")
    assert got["did_you_mean"][0] == "disk-master" and "state" not in got
    assert ask("fleet_overview", fleet="disk")["did_you_mean"] == ["disks"]


def test_a_status_of_an_earlier_private_owner_of_the_name_is_not_read(cfg, ask):
    path = os.path.join(cfg.status_dir, "web-dev.json")
    row = {"session_name": "web-dev", "identifier": "u-" + PRIV, "state": "working"}
    write_json_atomic(path, {**row, "reason": "hush words"})
    assert ask("agent_status", name="web-dev")["state"] == "not reported"


def _live(monkeypatch, *names):
    monkeypatch.setattr(World, "live_names", lambda _self: list(names))


def _spoke(cfg, name, minutes):
    """The agent's transcript ends `minutes` ago."""
    jf = transcripts.transcript_path(cfg, cfg.agent_root, "u-" + name)
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    with open(jf, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": _ago(minutes)}) + "\n")


def test_the_overview_puts_who_waits_for_the_human_first(cfg, ask, monkeypatch):
    _live(monkeypatch, PRIV, "disk-master", "web-dev", "stranger")
    _spoke(cfg, "web-dev", 4)
    _spoke(cfg, "disk-master", 50)
    got = ask("fleet_overview")
    disks, web = got["fleets"]
    assert disks == {
        "fleet": "Disks",
        "live": 1,
        "working": 0,
        "last_activity_minutes_ago": 50,
        "headline": "Disks headline",
        "headline_minutes_ago": 3,
        "decisions": 0,
        "open_questions": 2,
        "blocked": 1,
    }
    assert (web["fleet"], web["headline"], web["last_activity_minutes_ago"]) == ("web", "", 4)
    assert (got["dormant_fleets"], got["dormant_open_questions"]) == (0, 0)
    # a question moves its fleet up, and of two that wait the last active one is first
    items.post(cfg, World(cfg), "q", "Which color?", name="web-dev")
    items.post(cfg, World(cfg), "fyi", "Done", name="web-dev")
    items.post(cfg, World(cfg), "q", "hush question?", name=PRIV)
    assert [f["fleet"] for f in ask("fleet_overview")["fleets"]] == ["Disks", "web"]  # blocked
    _panes(monkeypatch, disk_master="cooking")
    web, disks = ask("fleet_overview")["fleets"]
    assert (web["fleet"], web["open_questions"], disks["fleet"]) == ("web", 1, "Disks")
    _panes(monkeypatch)
    one = ask("fleet_overview", fleet="disks")
    why = {"agent": "disk-master", "why": "No disk", "reported_minutes_ago": 7}
    assert (one["blocked"], one["headline_from"], one["open_questions"]) == (
        [why],
        "disk-master",
        2,
    )


def test_a_fleet_without_a_live_agent_is_only_counted(ask, monkeypatch):
    _live(monkeypatch, "web-dev")
    got = ask("fleet_overview")
    assert [f["fleet"] for f in got["fleets"]] == ["web"]
    assert (got["dormant_fleets"], got["dormant_open_questions"]) == (1, 2)
    # what it said before it stopped is no blocker of now; its report and questions stay
    one = ask("fleet_overview", fleet="Disks")
    assert (one["live"], one["blocked"], one["last_activity_minutes_ago"]) == (0, [], None)
    assert (one["headline"], one["open_questions"]) == ("Disks headline", 2)


def test_an_agent_without_a_transcript_has_no_last_activity(cfg, ask, monkeypatch):
    path = mapping_mod.path(cfg, "web-dev")
    started = {"name": "web-dev", "fleet": "web", "uuid": "u-web-dev", "started_at": time.time()}
    write_json_atomic(path, started)
    _live(monkeypatch, "web-dev")
    assert ask("fleet_overview", fleet="web")["last_activity_minutes_ago"] is None


def test_the_overview_reads_only_live_agents_a_call_may_know(cfg, ask, monkeypatch):
    read = []
    record, recency = status.record, transcripts.recency_epoch
    monkeypatch.setattr(status, "record", lambda c, n, u="": read.append(n) or record(c, n, u))
    monkeypatch.setattr(
        transcripts, "recency_epoch", lambda c, m, **k: read.append(m["name"]) or recency(c, m, **k)
    )
    _live(monkeypatch, PRIV, "disk-dev", "web-dev")
    ask("fleet_overview")
    assert sorted(set(read)) == ["disk-dev", "web-dev"]
    read.clear()
    ask("fleet_overview", fleet="hush")
    ask("fleet_overview", fleet="disks")
    assert set(read) == {"disk-dev"}


def test_a_fleet_that_turns_private_while_cct_reads_is_left_out(cfg, ask, monkeypatch):
    _live(monkeypatch, "disk-master", "web-dev")
    unknown = ask("fleet_overview", fleet="nothing-like-it")
    asked = tools._asked

    def late(c):
        """Another process sets it: this one still remembers what it read before."""
        known, index = dict(privacy._CACHE), dict(privacy._INDEX)
        with contextlib.redirect_stdout(io.StringIO()):
            assert privacy.command(cfg, ["Org", "on"], "Disks") == 0
        privacy._CACHE.update(known)
        privacy._INDEX.update(index)
        return asked(c)

    monkeypatch.setattr(tools, "_asked", late)
    got = ask("fleet_overview")
    assert [f["fleet"] for f in got["fleets"]] == ["web"]
    assert (got["dormant_fleets"], got["dormant_open_questions"]) == (0, 0)
    assert privacy.command(cfg, ["Org", "off"], "Disks") == 0
    one = ask("fleet_overview", fleet="Disks")
    assert one == {**unknown, "did_you_mean": []} and "isk" not in json.dumps(one)


def test_when_nobody_can_say_who_is_private_no_fleet_is_there(ask, monkeypatch):
    _live(monkeypatch, PRIV, "disk-master", "web-dev")
    monkeypatch.setattr(privacy, "undecided", lambda _cfg: True)
    got = ask("fleet_overview")
    dormant = dict.fromkeys(
        ("dormant_fleets", "dormant_open_questions", "dormant_inbox_blockers"), 0
    )
    assert got == {"fleets": [], **dormant}
    assert "error" in ask("fleet_overview", fleet="Disks")


@pytest.mark.parametrize("name", ["hush", "Hush", "hushh", "hus"])
def test_a_private_fleet_leaves_no_trace_in_a_near_miss(cfg, ask, monkeypatch, name):
    _live(monkeypatch, PRIV, "disk-master")
    got = ask("fleet_overview", fleet=name)
    assert got["did_you_mean"] == [] and got["error"].endswith("of that name on this computer")
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    assert got != ask("fleet_overview", fleet=name)


def test_the_last_fleets_lose_their_headline_before_one_is_left_out(cfg, ask, monkeypatch):
    names = [f"crew-{n:02}" for n in range(60)]
    for n in names:
        orgs.add_fleet(cfg, "Org", n)
        _agent(cfg, n + "-dev", n)
        _card(cfg, n, "y" * 90)
    privacy.reset()  # it remembers for a moment which agents there are
    _live(monkeypatch, *(n + "-dev" for n in names[:30]))
    got = ask("fleet_overview")
    assert len(got["fleets"]) == 30 and "not_shown" not in got
    told = ["headline" in f for f in got["fleets"]]
    assert told == sorted(told, reverse=True) and told.count(False) == got["without_headline"] > 0
    _live(monkeypatch, *(n + "-dev" for n in names))
    got = ask("fleet_overview")
    assert len(got["fleets"]) + got["not_shown"] == 60


def test_what_waits_for_the_human_blockers_first(cfg, ask):
    items.post(cfg, World(cfg), "review", "Look at this", name="web-dev")
    items.post(cfg, World(cfg), "fyi", "Done", name="web-dev")
    items.post(cfg, World(cfg), "q", "hush question?", name=PRIV)
    path = os.path.join(cfg.fleet_report_dir, "Disks.json")
    needs = [
        {"item": "Buy disks", "why": "all full", "since": _ago(9)},
        {"item": "hush need", "agent": PRIV},
    ]
    card = {"fleet": "Disks", "manager": "disk-master", "cooking": "x", "needs_human": needs}
    write_json_atomic(path, card)
    got = ask("needs_human")
    assert got["count"] == {"blocker": 1, "decision": 1, "question": 2, "review": 1}
    blocker, decision, *_questions, review = got["waiting"]
    who = {"from": "disk-master", "fleet": "Disks"}
    who["live"] = False
    assert blocker == {"kind": "blocker", **who, "text": "No disk", "minutes_ago": 7}
    text = "Buy disks: all full"
    assert decision == {"kind": "decision", **who, "text": text, "minutes_ago": 9}
    assert (review["from"], review["text"]) == ("web-dev", "Look at this")
    assert "hush" not in json.dumps(got)
    assert ask("needs_human", fleet="web")["count"] == {"review": 1}
    assert ask("needs_human", fleet="hush")["did_you_mean"] == []
    assert privacy.command(cfg, ["Org", "off"], "hush") == 0
    assert "hush question?" in json.dumps(ask("needs_human", fleet="hush"))


def test_what_a_live_agent_waits_for_comes_first_and_the_newest_on_top(cfg, ask, monkeypatch):
    _agent(cfg, "web-old", "web", state="blocked", reason="Old", updated_at=_ago(900))
    _agent(cfg, "web-new", "web", state="blocked", reason="New", updated_at=_ago(2))
    _agent(cfg, "web-odd", "web", state="blocked", reason="No time", updated_at="")
    items.post(cfg, World(cfg), "review", "Look", name="web-dev")
    _live(monkeypatch, "web-old", "web-new", "web-odd", "web-dev")
    rows = [(r["text"], r["live"]) for r in ask("needs_human")["waiting"]]
    assert rows[:4] == [("New", True), ("Old", True), ("No time", True), ("Look", True)]
    assert rows[4] == ("No disk", False)


def test_a_blocker_that_is_reported_twice_counts_once(cfg, ask):
    items.post(cfg, World(cfg), "hard", "No key", name="web-dev")
    assert ask("needs_human", fleet="web")["count"] == {"blocker": 1}


def test_a_long_answer_is_cut_and_says_so(cfg, ask, monkeypatch):
    _live(monkeypatch, *(f"agent-{n}" for n in range(40)))
    for n in range(40):
        _agent(cfg, f"agent-{n}", "big", state="blocked", reason="x" * 900)
    got = ask("fleet_overview", fleet="big")
    assert len(got["blocked"]) + got["not_shown"] == 40
    assert (got["agents"], got["agents_not_shown"]) == ([], 40)  # the reasons tell more
    assert got["blocked"][0]["why"] == "x" * 199 + "…"


def test_replies_go_on_from_the_last_one_shown(cfg, ask, monkeypatch):
    monkeypatch.setattr(tools, "ANSWER_MAX", 1500)
    assert ask("replies") == {"replies": [], "next": 0}
    for n in range(6):
        headless.store(cfg, display.DEFAULT_CALL, "web-dev", f'{n}\x1b[2J "' + "\\" * 900)
    first = ask("replies", since=0)
    assert [r["id"] for r in first["replies"]] == [1]  # each of these fills most of an answer
    assert (first["not_shown"], first["next"]) == (5, 1)
    assert first["replies"][0]["from"] == "web-dev"
    text = first["replies"][0]["text"]
    assert len(text) == 400 and text.startswith('0 [2J "') and text.endswith("\\")
    assert first["replies"][0]["more"] is True  # cut: the rest is for reply_more
    assert [r["id"] for r in ask("replies", since=5)["replies"]] == [6]
    assert ask("replies", since=6) == {"replies": [], "next": 6}
    assert ask("replies", since=99)["replies"][0]["id"] == 1  # an inbox that began again


def _parts(ask, rid):
    """Every part of one reply after the first 400 characters: reply_more until `more` is gone."""
    parts, offset = [], 400
    while not parts or "more" in parts[-1]:
        parts.append(ask("reply_more", id=rid, offset=offset))
        assert len(json.dumps(parts[-1], ensure_ascii=False)) <= tools.ANSWER_MAX
        offset = parts[-1].get("next_offset", offset)
    return parts


@pytest.mark.parametrize("size", [900, 20000])
def test_a_long_reply_arrives_whole_over_its_parts(cfg, ask, size, monkeypatch):
    monkeypatch.setattr(headless, "_max_bytes", lambda _cfg: 10**5)  # the inbox cap is 4096
    text = "".join(f'w{n}\x1b "\\ ' for n in range(size))[:size]
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", text)
    row = ask("replies")["replies"][0]
    flat = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    assert row["more"] is True and row["left"] == len(flat) - 400
    parts = _parts(ask, row["id"])
    assert row["text"] + "".join(p["text"] for p in parts) == flat
    assert "more" not in parts[-1] and "next_offset" not in parts[-1]
    assert all("more" in p for p in parts[:-1]) and (len(parts) > 1) == (size == 20000)
    assert {p["from"] for p in parts} == {"web-dev"}


def test_a_short_reply_has_no_more_and_no_rest(cfg, ask):
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "short")
    (row,) = ask("replies")["replies"]
    assert "more" not in row and "left" not in row
    assert ask("reply_more", id=1, offset=0)["text"] == "short"
    assert ask("reply_more", id=1, offset=5) == {"error": "not found"}  # nothing left to give


def test_an_unknown_or_hidden_reply_has_no_part(cfg, ask):
    headless.store(cfg, display.DEFAULT_CALL, PRIV, "x" * 900)
    headless.store(cfg, display.DEFAULT_CALL, "nobody-knows", "y" * 900)
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "z" * 900)
    assert [r["id"] for r in ask("replies")["replies"]] == [3]
    for rid in (1, 2, 99):
        assert ask("reply_more", id=rid, offset=400) == {"error": "not found"}
    assert ask("reply_more", id=3, offset=400)["text"] == "z" * 500


def test_a_part_holds_the_answer_limit_for_text_that_needs_escapes(cfg, ask, monkeypatch):
    monkeypatch.setattr(headless, "_max_bytes", lambda _cfg: 10**5)
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", '"\\' * 3000)
    got = ask("reply_more", id=1, offset=0)
    assert len(json.dumps(got, ensure_ascii=False)) <= tools.ANSWER_MAX
    assert got["more"] and got["next_offset"] == len(got["text"])


# ---- the orders of a call
def _order(ask, to, oid, code=0):
    """`route_to` as the dash notes it; without a code the dash died while it was sent."""
    noted = ask("order", agent=to, id=oid, call="c1")["noted"]
    if code is not None:
        assert ask("order_end", id=oid, rc=code) == {"noted": True}
    return noted


def _back(cfg, seconds):
    """Every order was sent this many seconds earlier."""
    with open(orders.path(cfg), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    with open(orders.path(cfg), "w", encoding="utf-8") as f:
        f.writelines(json.dumps({**r, "ts": r["ts"] - seconds}) + "\n" for r in rows)


def test_an_order_is_open_until_a_reply_comes(cfg, ask):
    assert "orders" not in ask("replies")
    assert _order(ask, "web-dev", "a") and _order(ask, "disk-dev", "b")
    _back(cfg, 130)
    rows = ask("replies")["orders"]
    row = {"status": "open", "minutes_ago": 2}
    assert sorted(rows, key=lambda r: r["to"]) == [
        {"to": "disk-dev", **row},
        {"to": "web-dev", **row},
    ]
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "Yes")
    got = ask("replies")
    disk, web = got["orders"]  # what is still out comes first
    assert disk == {"to": "disk-dev", **row}
    assert web == {"to": "web-dev", "status": "answered", "minutes_ago": 2, "reply": 1}
    # it is told again after the reply itself was heard
    assert ask("replies", since=1)["orders"] == got["orders"]
    assert "words" not in open(orders.path(cfg), encoding="utf-8").read()
    assert os.stat(orders.path(cfg)).st_mode & 0o777 == 0o600


def test_one_reply_answers_the_oldest_of_two_orders(cfg, ask):
    _order(ask, "web-dev", "a")
    _back(cfg, 600)
    _order(ask, "web-dev", "b")
    _back(cfg, 60)
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "Done")
    rows = [(o["status"], o["minutes_ago"]) for o in ask("replies")["orders"]]
    assert rows == [("open", 1), ("answered", 11)]


def test_a_reply_from_before_the_order_or_from_someone_else_answers_nothing(cfg, ask, monkeypatch):
    old = [
        {"seq": 1, "ts": _ago(5), "from": "web-dev", "text": "before"},
        {"seq": 2, "ts": "no time", "from": "web-dev", "text": "x"},
        {"seq": 3, "ts": _ago(-1), "from": "web-dev@host-b", "text": "x"},
        {"seq": 4, "ts": _ago(-1), "from": "disk-dev (as web-dev)", "text": "x"},
    ]
    monkeypatch.setattr(headless, "messages", lambda _cfg, _name: old)
    monkeypatch.setattr(tools, "_sender_hidden", lambda _cfg, _sender: False)
    _order(ask, "web-dev", "a")
    (row,) = ask("replies")["orders"]
    assert row["status"] == "open"


@pytest.mark.parametrize(
    ("code", "said"),
    [(0, "open"), (2, "not sent"), (4, "not sent"), (127, "not sent")]
    + [(c, "not confirmed") for c in (1, 3, 5, 6, 8, 9, 77, True, "0")],
)
def test_only_a_code_that_is_certain_says_not_sent(ask, code, said):
    _order(ask, "web-dev", "a", code)
    assert [o["status"] for o in ask("replies")["orders"]] == [said]


def test_a_send_that_was_cut_off_is_not_confirmed(cfg, ask):
    _order(ask, "web-dev", "a", None)
    ask("order_end", id="b", rc=None)  # a row without its first one
    assert [o["status"] for o in ask("replies")["orders"]] == ["on its way"]
    _back(cfg, orders.RUNS_S - 5)
    assert [o["status"] for o in ask("replies")["orders"]] == ["on its way"]
    _back(cfg, 10)  # longer than any send: the dash died
    assert [o["status"] for o in ask("replies")["orders"]] == ["not confirmed"]
    _order(ask, "disk-dev", "c", None)
    ask("order_end", id="c", rc=None)  # it was stopped: known at once
    assert [o["status"] for o in ask("replies")["orders"]] == ["not confirmed"] * 2
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "Got it")
    assert [o["status"] for o in ask("replies")["orders"]] == ["not confirmed", "answered"]


def _late(cfg, capsys, ids, tool="needs_human", args=None, who=()):
    capsys.readouterr()
    argv = ["tool", *who, "--ended", ids, tool, json.dumps(args or {})]
    assert switch.command(cfg, argv) == 0
    out = capsys.readouterr().out
    assert len(out) <= toolsock.ANSWER_MAX
    return json.loads(out)


def test_any_answer_tells_how_a_late_order_ended(cfg, ask, capsys, monkeypatch):
    for oid, to, code in (
        ("a", "web-dev", 2),
        ("b", "disk-dev", 5),
        ("c", "web-dev", 0),
        ("d", "web-dev", None),
    ):
        _order(ask, to, oid, code)
    ended = _late(cfg, capsys, "a,b,c,d,nothing")["orders_ended"]
    a = {"order": "a", "to": "web-dev", "status": "not sent"}
    b = {"order": "b", "to": "disk-dev", "status": "not confirmed"}
    assert sorted(ended, key=lambda o: o["order"]) == [a, b]
    assert "orders_ended" not in _late(cfg, capsys, "c,d")
    # a failed question tells nothing, and neither does a private target
    assert _late(cfg, capsys, "a", "agent_status", {"name": "disk-dev"})["orders_ended"] == [a]
    with contextlib.redirect_stdout(io.StringIO()):
        assert privacy.command(cfg, ["Org", "on"], "Disks") == 0
    assert _late(cfg, capsys, "a,b")["orders_ended"] == [a]
    monkeypatch.setattr(tools, "ENDED_ROOM", 20)
    assert "orders_ended" not in _late(cfg, capsys, "a")


def test_a_clone_is_told_of_its_own_late_orders(cfg, ask, capsys, monkeypatch):
    voice = "web-dev-voice"
    monkeypatch.setattr(clones, "binding", lambda _cfg, _clone: {"master": "c-1"})
    monkeypatch.setattr(tools, "_clone", lambda *_a: {"n": 1})
    _order(ask, "web-dev", "a", 2)
    tools.order(cfg, {"agent": "disk-dev", "id": "b"}, voice)
    ask("order_end", id="b", rc=2)
    got = _late(cfg, capsys, "a,b", who=("--as", voice))
    assert got == {"n": 1, "orders_ended": [{"order": "b", "to": "disk-dev", "status": "not sent"}]}
    monkeypatch.setattr(tools, "_clone", lambda *_a: {"error": "no"})
    assert _late(cfg, capsys, "b", who=("--as", voice)) == {"error": "no"}


def test_a_full_answer_still_has_room_for_a_late_order(cfg, ask, capsys, monkeypatch):
    _order(ask, "web-dev", "a", 2)
    full = {"x": "y" * (tools.ANSWER_MAX - 10)}
    monkeypatch.setitem(tools.READERS, "needs_human", lambda _cfg, _args: dict(full))
    got = _late(cfg, capsys, "a")
    assert got["x"] == full["x"] and len(got["orders_ended"]) == 1


def test_a_reply_does_not_answer_an_order_that_never_went_out(cfg, ask):
    _order(ask, "web-dev", "a", 2)
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "Hello")
    assert [o["status"] for o in ask("replies")["orders"]] == ["not sent"]


def test_an_order_to_a_private_agent_is_like_one_to_nobody(cfg, ask):
    before = ask("replies")
    for name in (PRIV, "nobody-here", "Web dev", ""):
        assert ask("order", agent=name, id="a", call="c1") == {"noted": False}
    assert not os.path.exists(orders.path(cfg)) and ask("replies") == before
    # one that turns private later leaves no trace either, in the rows or in a count
    _order(ask, "disk-dev", "b")
    assert len(ask("replies")["orders"]) == 1
    with contextlib.redirect_stdout(io.StringIO()):
        assert privacy.command(cfg, ["Org", "on"], "Disks") == 0
    assert ask("replies") == before


def test_an_order_follows_the_agent_and_not_the_name(cfg, ask):
    _order(ask, "web-dev", "a")
    path = mapping_mod.path(cfg, "web-dev")
    row = {"name": "web-dev", "fleet": "web", "uuid": "u-2", "cct_uuid": "c-other"}
    write_json_atomic(path, row)  # another agent has the name now
    privacy.reset()
    assert "orders" not in ask("replies")
    write_json_atomic(
        mapping_mod.path(cfg, "web-new"), {**row, "name": "web-new", "cct_uuid": "c-web-dev"}
    )
    privacy.reset()
    assert [o["to"] for o in ask("replies")["orders"]] == ["web-new"]  # renamed


def test_a_caller_hears_only_its_own_orders(cfg, ask, monkeypatch):
    _order(ask, "web-dev", "a")
    voice, held = "web-dev-voice", {"master": "c-1"}
    monkeypatch.setattr(clones, "binding", lambda _cfg, _clone: held)
    assert tools.order(cfg, {"agent": "disk-dev", "id": "b", "call": "c2"}, voice) == {
        "noted": True
    }
    assert [o["to"] for o in tools.replies(cfg, {}, voice)["orders"]] == ["disk-dev"]
    assert [o["to"] for o in ask("replies")["orders"]] == ["web-dev"]
    held["master"] = "c-2"  # a later clone with the same name
    assert "orders" not in tools.replies(cfg, {}, voice)
    held.clear()
    assert tools.order(cfg, {"agent": "disk-dev", "id": "c"}, voice) == {"noted": False}


def test_orders_never_push_a_reply_out(cfg, ask, monkeypatch):
    for n in range(orders.MOST + 2):
        _order(ask, "web-dev", f"o{n}")
    got = ask("replies")
    assert (len(got["orders"]), got["orders_not_shown"]) == (orders.MOST, 2)
    for n in range(3):
        headless.store(cfg, display.DEFAULT_CALL, "disk-dev", f"{n}" + "x" * 390)
    bare = len(
        json.dumps({"replies": ask("replies")["replies"], "next": 3, "orders_not_shown": 10})
    )
    monkeypatch.setattr(tools, "ANSWER_MAX", bare + 20)
    got = ask("replies")
    assert (len(got["replies"]), got["next"], got["orders"]) == (3, 3, [])
    assert got["orders_not_shown"] == orders.MOST + 2 and "not_shown" not in got


def test_a_file_nobody_can_read_is_not_called_empty(cfg, ask, tmp_path, monkeypatch):
    file = orders.path(cfg)
    os.symlink(tmp_path / "elsewhere", file)
    assert ask("order", agent="web-dev", id="a", call="c1") == {"noted": False}
    assert ask("replies") == {"orders": None, "replies": [], "next": 0}
    assert not os.path.exists(tmp_path / "elsewhere")
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "x" * 390)
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "y" * 390)
    monkeypatch.setattr(tools, "ANSWER_MAX", 600)
    got = ask("replies")  # the cut goes on to the replies
    assert (got["orders"], len(got["replies"]), got["not_shown"]) == (None, 1, 1)


def test_broken_rows_and_wrong_times_are_skipped(cfg, ask):
    _order(ask, "web-dev", "good")
    with open(orders.path(cfg), encoding="utf-8") as f:
        good = json.loads(f.readline())
    now = int(time.time())
    odd = [
        {**good, "id": f"x{n}", "ts": ts}
        for n, ts in enumerate((now + 900, now - 90000, "5", True))
    ]
    odd += [
        {**good, "id": 7},
        {**good, "to": ""},
        {**good, "by_id": None},
        {**good, "to_id": ["x"]},
    ]
    with open(orders.path(cfg), "a", encoding="utf-8") as f:
        f.write("not json\n[1]\n" + "".join(json.dumps(r) + "\n" for r in odd))
    assert [(o["to"], o["status"]) for o in ask("replies")["orders"]] == [("web-dev", "open")]


def test_a_reply_from_an_agent_that_is_private_now_is_not_shown(cfg, ask):
    for sender in (PRIV, "nobody-knows", "disk-dev", "alex"):
        headless.store(cfg, display.DEFAULT_CALL, sender, "words")
    got = ask("replies")
    assert [r["from"] for r in got["replies"]] == ["disk-dev", "alex"]
    assert got["next"] == 4
    headless.store(cfg, display.DEFAULT_CALL, PRIV, "words")
    assert ask("replies", since=4) == {
        "replies": [],
        "next": 4,
    }  # nothing tells that one was left out


@pytest.mark.parametrize("name", ["web-dev", "alex", "human", "Not A Name"])
def test_without_the_registered_call_master_there_are_no_tools(ask, own, name):
    own(CCT_HUMAN="alex", CCT_CALL_NAME=name)  # an ordinary agent is not enough
    assert ask("agent_status", name="web-dev") == {
        "error": "the fleet tools are not set up: the call agent is not registered, or"
        " CCT_CALL_NAME cannot be its name"
    }


def test_the_tools_run_as_the_call_master(cfg, ask):
    ask("replies")
    assert cfg.child_env()["CCT_SEND_ORIGIN"] == display.DEFAULT_CALL


@pytest.mark.parametrize(
    "argv", [[], ["replies"], ["replies", "{"], ["send", "{}"], ["replies", '{"since": true}']]
)
def test_a_bad_question_is_a_usage_error(cfg, argv):
    with pytest.raises(CctError, match="usage: cct calls tool") as e:
        switch.command(cfg, ["tool", *argv])
    assert e.value.exit_code == EXIT_USAGE


def _files(root):
    return {
        os.path.join(d, f): (
            os.stat(os.path.join(d, f)).st_mtime_ns,
            os.path.getsize(os.path.join(d, f)),
        )
        for d, _, fs in os.walk(root)
        for f in fs
    }


WATCH = {"on": False, "seen": []}


def _writes(seen):
    flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    for event, args in seen:
        if event == "open" and args[2] & flags:
            yield args[0]
        elif event in ("os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.truncate"):
            yield event
        elif event == "subprocess.Popen" and args[1][0] != "tmux":
            yield args[1]


def test_no_tool_can_write(cfg, ask, tmp_path):
    headless.store(cfg, display.DEFAULT_CALL, "web-dev", "hello")
    assert set(tools.READERS) == {*toolsock.TOOLS, "fleet_counts"}
    # a hook can not be taken out again; one line, because coverage does not see inside hooks
    sys.addaudithook(lambda *seen: WATCH["on"] and WATCH["seen"].append(seen))
    before = _files(tmp_path)
    for tool, args in (
        ("fleet_overview", {}),
        ("fleet_overview", {"fleet": "web"}),
        ("needs_human", {}),
        ("agent_status", {"name": "disk-dev"}),
        ("agent_status", {"name": "nobody"}),
        ("replies", {}),
        ("reply_more", {"id": 1, "offset": 0}),
    ):
        WATCH["on"] = True
        try:
            ask(tool, **args)
        finally:
            WATCH["on"] = False
    assert ("open" in {e for e, _ in WATCH["seen"]}, list(_writes(WATCH["seen"]))) == (True, [])
    assert _files(tmp_path) == before
    # the check itself sees each kind of write
    fake = [("open", ("f", "w", os.O_WRONLY)), ("os.remove", ("f",))]
    fake += [("subprocess.Popen", ("x", ["cct", "send"], None, None)), ("open", ("f", "r", 0))]
    assert list(_writes(fake)) == ["f", "os.remove", ["cct", "send"]]


def _rows(cfg):
    with contextlib.closing(db.open_local(cfg)) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: list(map(tuple, con.execute(f'SELECT * FROM "{t}"'))) for t in tables}  # noqa: S608 -- its own table names


def test_the_same_with_the_database_on(cfg, tmp_path, monkeypatch, capsys):
    """The lab's hosts keep mappings, status, settings and reports there, not in files."""
    started = []  # nothing detached may run: the queue is emptied right here
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, _env: started.append(argv))
    home = str(tmp_path / "db")
    env = {**cfg.env, "HOME": home, "CCT_DIR": home + "/cct"}
    stores = "orgs,settings,mappings,agent_status,fleet_reports"
    env |= {"CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": stores}
    c = Config.from_env(env)
    os.makedirs(os.path.join(c.agent_root, "proj-a"))
    db.init(c)
    for fleet in ("hush", "Disks"):
        orgs.add_fleet(c, "Org", fleet, create_org=fleet == "hush")
    # `cct register --headless` can not create a mapping in the database yet (#1617)
    mapping_mod.upsert(c, display.DEFAULT_CALL, cwd="", project="proj-a", fleet="Disks")
    mapping_mod.set_fields(c, display.DEFAULT_CALL, kind=headless.KIND)
    for name, fleet in ((PRIV, "hush"), ("disk-dev", "Disks")):
        mapping_mod.upsert(c, name, cwd=c.agent_root, uuid="u-" + name, fleet=fleet)
        status.agent_status(c, World(c), "blocked", f"{name} words | Q: Why?", name=name)
        headless.store(c, display.DEFAULT_CALL, name, f"{name} says")
        dbreports.set_report(c, fleet, name, "here", _ago(3), {"cooking": fleet})
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    dbq.drain(c)
    before, answers = _rows(c), {}
    assert before["agent_status"]
    _live(monkeypatch, "disk-dev", PRIV)
    started.clear()
    for tool, args in (
        ("fleet_overview", {}),
        ("needs_human", {}),
        ("agent_status", {"name": "disk-dev"}),
        ("agent_status", {"name": PRIV}),
        ("replies", {}),
    ):
        capsys.readouterr()
        assert switch.command(c, ["tool", tool, json.dumps(args)]) == 0
        answers[tool, args.get("name")] = json.loads(capsys.readouterr().out)
    assert (_rows(c), started) == (before, [])
    assert "hush" not in json.dumps(list(answers.values()))
    (disks,) = answers["fleet_overview", None]["fleets"]
    assert (disks["headline"], disks["blocked"], disks["open_questions"]) == ("Disks", 1, 1)
    assert answers["agent_status", "disk-dev"]["doing"] == "disk-dev words"
    assert "error" in answers["agent_status", PRIV]
    assert [r["text"] for r in answers["replies", None]["replies"]] == ["disk-dev says"]
