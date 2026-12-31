"""INX-REMOTE: close typed items in the posting host's store."""

from __future__ import annotations

import os
import socket
import subprocess
from dataclasses import replace

import pytest

from cct import cli, items, modelswitch, provenance, remote
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    """These tests are about routing: the caller is a person at a terminal unless a test says so."""
    monkeypatch.setattr(modelswitch, "_not_human", lambda *_a: "")
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")


def test_only_the_human_closes_an_item_on_another_host(iso, monkeypatch):
    rec = _remote_item(iso)
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("peer\n")
    hops = []
    monkeypatch.setattr(remote, "simple", lambda *a, **_k: hops.append(a) or 0)
    mine = (rec["from"], "resolved", True)  # same name, not its host
    monkeypatch.setattr(provenance, "_by_tree", lambda *_a: mine)
    with pytest.raises(CctError, match="only its poster or the human") as caught:
        cli._inbox_done(iso.cfg, [rec["id"], "--answer", "yes"])
    assert caught.value.exit_code == EXIT_BLOCKED and hops == []


def test_a_relayed_close_is_judged_as_a_relay(iso, monkeypatch):
    rec = _remote_item(iso)
    seen = []
    monkeypatch.setattr(
        modelswitch, "_not_human", lambda cfg, _w: seen.append(cfg.env.get("CCT_ROUTED")) or "no"
    )
    monkeypatch.setattr(items, "agent_runtime_env", lambda _env: False)
    cfg = replace(
        iso.cfg, env={**iso.cfg.env, "CCT_INBOX_NO_FORWARD": "1", "SSH_CONNECTION": "a 1 b 2"}
    )
    with pytest.raises(CctError, match="only its poster or the human"):
        cli._inbox_done(cfg, [rec["id"]])
    assert seen == ["1"]
    # no /proc (macOS): the hop cannot be proven there, so the sending host's check stands
    monkeypatch.setattr(modelswitch, "_proc_mounted", lambda: False)
    assert cli._inbox_done(cfg, [rec["id"]]) == 0
    assert items.load(cfg, rec["id"])["closed_by"] == "human" and seen == ["1"]


def _remote_item(iso, host="peer"):
    rec = items.post(iso.cfg, World(iso.cfg), "q", "which build?", sender="user")
    rec["host"] = host
    rec["hostname"] = "peer-machine"
    write_json_atomic(os.path.join(items.items_dir(iso.cfg), rec["id"] + ".json"), rec, indent=2)
    return rec


def test_remote_done_routes_to_poster_and_does_not_close_local_copy(iso, monkeypatch, capsys):
    rec = _remote_item(iso)
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("peer\n")
    calls = []

    def simple(cfg, host, args, *, env=None):
        calls.append((host, args, env))
        return 0

    monkeypatch.setattr(remote, "simple", simple)
    rc = cli._inbox_done(iso.cfg, [rec["id"], "--answer", "RC first", "--json"])
    capsys.readouterr()
    assert rc == 0
    assert calls == [
        (
            "peer",
            ["inbox", "done", rec["id"], "--answer", "RC first", "--json"],
            {"CCT_INBOX_NO_FORWARD": "1"},
        )
    ]
    assert items.load(iso.cfg, rec["id"])["status"] == "open"


def test_remote_done_failure_keeps_local_copy_open(iso, monkeypatch, capsys):
    rec = _remote_item(iso)
    with open(remote.hosts_file(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("peer\n")

    def unreachable(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 255, "", "connection refused")

    monkeypatch.setattr(remote, "run", unreachable)
    with pytest.raises(CctError) as caught:
        cli._inbox_done(iso.cfg, [rec["id"]])
    capsys.readouterr()
    assert caught.value.exit_code == EXIT_FAILED
    assert items.load(iso.cfg, rec["id"])["status"] == "open"


def test_remote_done_requires_a_configured_host_and_keeps_item_visible(iso, capsys):
    rec = _remote_item(iso, "unlisted-peer")
    with pytest.raises(CctError) as caught:
        cli._inbox_done(iso.cfg, [rec["id"]])
    capsys.readouterr()
    assert caught.value.exit_code == EXIT_BLOCKED
    assert items.load(iso.cfg, rec["id"])["status"] == "open"
    assert rec["id"] in {item["id"] for item in items.rows(iso.cfg)}


def test_remote_done_without_answer_uses_only_id_and_json_if_requested(iso, monkeypatch, capsys):
    rec = _remote_item(iso)
    with open(remote.hosts_file(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("peer\n")
    calls = []
    monkeypatch.setattr(
        remote,
        "simple",
        lambda _cfg, host, args, **_kwargs: calls.append((host, args)) or 0,
    )
    cli._inbox_done(iso.cfg, [rec["id"], "--json"])
    capsys.readouterr()
    assert calls == [("peer", ["inbox", "done", rec["id"], "--json"])]
    assert items.load(iso.cfg, rec["id"])["status"] == "open"


def test_forward_marker_closes_locally_without_a_second_hop(iso, monkeypatch, capsys):
    rec = _remote_item(iso, "poster-cct-host")
    cfg = replace(iso.cfg, env={**iso.cfg.env, "CCT_INBOX_NO_FORWARD": "1"})
    monkeypatch.setattr(
        remote,
        "simple",
        lambda *_args, **_kwargs: pytest.fail("forwarded close must not relay again"),
    )
    assert cli._inbox_done(cfg, [rec["id"]]) == 0
    capsys.readouterr()
    assert items.load(cfg, rec["id"])["status"] == "done"


def test_stale_custom_host_label_is_local_when_hostname_matches(iso, monkeypatch, capsys):
    rec = _remote_item(iso, "old-custom-label")
    rec["hostname"] = socket.gethostname()
    write_json_atomic(os.path.join(items.items_dir(iso.cfg), rec["id"] + ".json"), rec, indent=2)
    cfg = replace(
        iso.cfg,
        host_label="current-custom-label",
        env={**iso.cfg.env, "CCT_HOST": "current-custom-label"},
    )
    monkeypatch.setattr(
        remote,
        "simple",
        lambda *_args, **_kwargs: pytest.fail("matching hostname should close locally"),
    )
    assert cli._inbox_done(cfg, [rec["id"]]) == 0
    capsys.readouterr()
    assert items.load(cfg, rec["id"])["status"] == "done"


def test_remote_done_refusal_wording_is_pinned_for_the_dash_regex(iso, capsys):
    """The dash (#89) matches this EXACT text to turn a permanent refusal into a stop-retrying
    verdict; a reword must break an engine test, not silently turn it back into retry-forever."""
    rec = _remote_item(iso, "unlisted-peer")
    with pytest.raises(CctError) as caught:
        cli._inbox_done(iso.cfg, [rec["id"]])
    capsys.readouterr()
    msg = str(caught.value)
    assert "poster host '" in msg and "' is not configured" in msg
    assert "poster host 'unlisted-peer' is not configured" in msg


def test_done_host_flag_relays_an_item_this_host_never_had(iso, monkeypatch):
    """#80: the dash shows a remote item; this host has no copy, so --host names the poster."""
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(iso.cfg), "w", encoding="utf-8") as fh:
        fh.write("peer\n")
    calls = []
    monkeypatch.setattr(
        remote, "simple", lambda cfg, host, args, **k: calls.append((host, args, k)) or 0
    )
    assert cli._inbox_done(iso.cfg, ["q-9", "--host", "peer", "--answer", "yes"]) == 0
    assert calls == [
        (
            "peer",
            ["inbox", "done", "q-9", "--answer", "yes"],
            {"env": {"CCT_INBOX_NO_FORWARD": "1"}},
        )
    ]


def test_done_host_flag_naming_this_host_closes_locally(iso, capsys):
    rec = _remote_item(iso, host=iso.cfg.host_label)
    assert cli._inbox_done(iso.cfg, [rec["id"], "--host", iso.cfg.host_label]) == 0
    assert items.load(iso.cfg, rec["id"])["status"] == "done"


def test_done_host_flag_with_an_unconfigured_host_refuses_and_stays_open(iso):
    with pytest.raises(CctError) as caught:
        cli._inbox_done(iso.cfg, ["q-9", "--host", "zz-nowhere"])
    assert caught.value.exit_code == EXIT_BLOCKED
