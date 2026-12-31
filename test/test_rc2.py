"""RC2 — the engine statements the architect found unreached without the live suite (handoff
2026-11-03 §1.1), each pinned by a dummy-only case so `make check` covers them on any box."""

from __future__ import annotations

import io
import json
import os
import threading
import time

import pytest
from conftest import wait_for
from test_cov_top import _Pad
from test_inb import SEND_ENV

from cct import backup, inbox, peek, rename, top
from cct import mapping as mapping_mod
from cct.config import Config
from cct.resolve import World


def test_rc2_01_backup_a_directory_that_vanishes_between_isdir_and_listdir(iso, monkeypatch):
    # backup.py: `except FileNotFoundError: names = []` — the dir went between the two calls
    d = os.path.join(iso.cfg.map_dir, "gone-dir")
    os.makedirs(d)
    with open(os.path.join(iso.cfg.map_dir, "keep.json"), "w") as fh:
        fh.write("{}")
    real = os.listdir

    def vanishing(path):
        if path == d:
            os.rmdir(d)  # between isdir() and listdir()
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(backup.os, "listdir", vanishing)
    out = io.StringIO()
    snap = backup.backup(
        iso.cfg, None, stamp="20260101-000000", dest=os.path.join(iso.cct_dir, "b"), out=out
    )
    assert os.path.isfile(os.path.join(snap, "sessions", "keep.json"))
    assert os.path.isdir(
        os.path.join(snap, "sessions", "gone-dir")
    )  # created, empty: nothing to copy


def test_rc2_02_set_fields_merge_runs_on_the_legacy_mirror_path_too(iso):
    # mapping.py: `kv = {**kv, **merge(prev)}` in the CCT_IDV2=off branch
    cfg = Config.from_env(dict(iso.env, CCT_IDV2="off"))
    name = iso.name("legacy-merge")
    iso.write_mapping(name, uuid="u-l", tags=["keep"])
    rec = mapping_mod.set_fields(
        cfg, name, merge=lambda prev: {"tags": [*prev.get("tags", []), "new"]}
    )
    assert rec["tags"] == ["keep", "new"]
    assert iso.read_mapping(name)["tags"] == ["keep", "new"]


@pytest.mark.integration
def test_rc2_03_control_dies_between_the_drain_and_the_re_settle(iso):
    # messaging.py: the ControlError fallback around the post-drain re-settle (SND-21 probe
    # point `resettle`): the send still lands, on the scrape path
    name = iso.name("resettle-die")
    iso.run(name, "--detach", "--new", env={"DUMMY_RESPONSE_DELAY": "1"}, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    inbox.park(iso.cfg, name, "peer-a", "parked first")
    env = {
        **SEND_ENV,
        "CCT_SEND_TRANSPORT": "control",
        "CCT_TEST_CONTROL_DIE": "resettle",
        "CCT_SEND_SETTLE_TIMEOUT": "30",
    }
    t0 = time.monotonic()
    r = iso.run("send", "--", name, "after the fallback", env=env, check=None, timeout=90)
    took = round(time.monotonic() - t0, 1)
    pane = iso.pane_text(name)
    ev = f"\nsend took {took}s rc={r.returncode}\nstderr:\n{r.stderr}\npane:\n{pane[-1500:]}"
    assert "delivered 1 parked on-wake message(s)" in r.stderr, ev
    assert r.returncode == 0, ev
    assert "parked first" in pane and "after the fallback" in pane, ev
    assert pane.index("parked first") < pane.index("after the fallback"), ev


def test_rc2_04_the_forward_bus_reader_with_no_bus_is_empty(iso):
    # peek.py: `except OSError: return` in _iter_bus
    assert list(peek._iter_bus(iso.cfg)) == []


def test_rc2_05_a_corrupt_registry_is_skipped_by_rename_and_rename_fleet(iso):
    # rename.py: `if not isinstance(d, dict): continue` in _sync_registries and _retag_fleet
    repo = iso.repo("corrupt-reg")
    reg = os.path.join(repo, iso.cfg.registry_file)
    with open(reg, "w") as fh:
        fh.write("{ not json")
    old, new = iso.name("ren-old"), iso.name("ren-new")
    iso.write_mapping(old, uuid="u-r", fleet="f1")
    assert rename.rename_session(iso.cfg, World(iso.cfg), old, new, send_tui=False) == 0
    assert iso.read_mapping(new)["uuid"] == "u-r"
    assert rename.rename_fleet(iso.cfg, World(iso.cfg), "f1", "f2") == 0
    assert iso.read_mapping(new)["fleet"] == "f2"
    assert open(reg).read() == "{ not json"  # untouched, never rewritten


def test_rc2_06_top_draws_the_remote_note_in_its_hint():
    # top.py: `if st.get("remote_note"): hint += ...`
    drawn = []

    class _Rec(_Pad):
        def addnstr(self, y, x, s, *a):
            drawn.append(s)

    st = {"query": "", "sort": "state", "interval": 2.0, "remote_note": "[remote 3s ago]"}
    top._draw(_Rec(), [], st)
    assert any("[remote 3s ago]" in s for s in drawn)
    drawn.clear()
    top._draw(_Rec(), [], {"query": "", "sort": "state", "interval": 2.0})
    assert not any("remote" in s for s in drawn)
    assert json is not None and threading is not None


@pytest.mark.integration
def test_rc2_07_a_send_path_drain_through_the_socket_skips_the_re_settle(iso):
    # messaging.py: `if not ipc_sock:` false arc — the backlog went through the socket, nothing
    # was typed, the engine orders the payload itself, and target_state stays `ipc`
    from test_ipc import _ipc_env

    env = _ipc_env(iso)
    name = iso.name("ipc-resettle")
    iso.run(name, "--detach", "--new", env=env, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    inbox.park(iso.cfg, name, "peer-a", "parked first")  # mail for a LIVE target
    r = iso.run(
        "send",
        "--",
        name,
        "the payload",
        env={**SEND_ENV, **env, "CCT_SEND_TRANSPORT": "ipc"},
        check=None,
        timeout=60,
    )
    assert "delivered 1 parked on-wake message(s)" in r.stderr, r.stderr
    assert r.returncode == 0, r.stderr
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows[-1]["target_state"] == "ipc"  # not overwritten by a pane verdict
    got = [
        x["text"]
        for x in iso.dummy_received(iso.read_mapping(name)["uuid"])
        if x.get("via") == "ipc"
    ]
    assert [t for t in got if "parked first" in t] and [t for t in got if "the payload" in t]
