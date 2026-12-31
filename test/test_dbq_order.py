"""A queued spawn that arrives late never overwrites a newer spawn of the same agent."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
from test_db import _q
from test_dbmappings import _install, _primary, _replica

from cct import bus, db, dbq, lifecycle, mapping, remote
from cct.errors import EXIT_QUEUED, CctError

DOWN = SimpleNamespace(
    returncode=255, stdout=b"", stderr=b"ssh: connect to host db-primary port 22: No route to host"
)
LOST = SimpleNamespace(returncode=255, stdout=b"", stderr=b"Connection to db-primary closed")


@pytest.fixture
def world(iso, monkeypatch):
    """A replica host and its primary, both throwaway; `script` says how the next hops end."""
    primary, cfg, script, told = _primary(iso), _replica(iso), [], []
    db.init(primary)
    _install(cfg, primary)

    def hop(_cfg, _host, argv, *, input, deadline):  # noqa: A002 -- transport signature
        if script:
            return script.pop(0)
        try:
            text = db.apply_lines(
                primary, input.decode(), atomic="--atomic" in argv, snapshot=False
            )
        except CctError as e:
            return SimpleNamespace(returncode=e.exit_code, stdout=b"", stderr=str(e).encode())
        return SimpleNamespace(returncode=0, stdout=text.encode(), stderr=b"")

    monkeypatch.setattr(remote, "run_io", hop)
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *_a: None)
    monkeypatch.setattr(bus, "log_message", lambda _c, _f, _to, *a, **_k: told.append(a[3]))
    name = iso.name("agent")
    _spawn(cfg, name, "first")
    return SimpleNamespace(primary=primary, cfg=cfg, script=script, told=told, name=name)


def _spawn(cfg, name, model):
    return mapping.upsert(cfg, name, cwd=cfg.agent_root, engine="claude", uuid="e1", model=model)


def _ops(w, model, *, server=""):
    """A spawn as `upsert` writes it, with the agent's tmux server in the same batch if given."""
    m = mapping.load(w.cfg, w.name)
    who = {"name": w.name, "cct_uuid": m["cct_uuid"]}
    fields = {"cwd": w.cfg.agent_root, "engine": "claude", "uuid": "e1", "model": model}
    spawn = {**who, "existing": True, "uuid": "e1", "fields": {**fields, "started_at": 1}}
    ops = [db.make_op(w.cfg, "mappings", "spawn", spawn, writer="tester@replica")]
    if server:
        args = {**who, "fields": {"tmux_socket": server}}
        ops.append(db.make_op(w.cfg, "mappings", "fields", args, writer="tester@replica"))
    return ops


def _write(w, ops):
    return dbq.write_through(w.cfg, ops, atomic=len(ops) > 1, out=io.StringIO())


def _lose(w, ops):
    """Neither the hop nor the second ask is answered: the ops stay queued."""
    w.script += [LOST, LOST]
    with pytest.raises(CctError) as e:
        _write(w, ops)
    assert e.value.exit_code == EXIT_QUEUED


def _row(w):
    ((*row, body),) = _q(w.primary, "SELECT seq, journal_op, host, name, body FROM mappings")
    return row, body


def _drain(w):
    return dbq.drain(w.cfg, "mappings", out=io.StringIO())


@pytest.mark.parametrize("server", ["", "/tmp/tmux-1/old"])
def test_an_older_spawn_never_replays_over_a_newer_one(world, server):
    """The drain before the new spawn fails, the new spawn lands, the old one arrives last."""
    w = world
    old = _ops(w, "old", server=server)
    _lose(w, old)
    w.script.append(DOWN)  # the drain in front of the new spawn
    _write(w, _ops(w, "new", server=server and "/tmp/tmux-1/new"))
    before = _row(w)
    assert json.loads(before[1])["model"] == "new"
    assert [r["id"] for r in dbq.pending(w.cfg, "mappings")] == [op["op_id"] for op in old]
    assert _drain(w) == len(old)
    assert _row(w) == before  # byte for byte
    assert dbq.inflight(w.cfg, "mappings") == []
    (tomb,) = dbq.refused_rows(w.cfg)
    assert "superseded: " in tomb["detail"]
    assert len(w.told) == 1 and "superseded: " in w.told[0]
    assert mapping.load(w.cfg, w.name)["model"] == "new"


def test_a_lone_server_write_does_not_replay_over_a_newer_spawn(world):
    w = world
    _spawn_op, server = _ops(w, "x", server="/tmp/tmux-1/old")
    _lose(w, [server])
    w.script.append(DOWN)
    _spawn(w.cfg, w.name, "new")
    before = _row(w)
    assert _drain(w) == 1 and _row(w) == before
    assert "superseded: " in dbq.refused_rows(w.cfg)[0]["detail"]


def test_queued_spawns_still_apply_in_order(world):
    w = world
    _lose(w, _ops(w, "second"))
    w.script.append(DOWN)
    _lose(w, _ops(w, "third", server="/tmp/tmux-1/s"))
    assert _drain(w) == 3 and dbq.refused_rows(w.cfg) == []
    body = json.loads(_row(w)[1])
    assert (body["model"], body["tmux_socket"]) == ("third", "/tmp/tmux-1/s")


def test_another_late_field_write_still_applies_after_a_newer_spawn(world):
    w = world
    who = {"name": w.name, "cct_uuid": mapping.load(w.cfg, w.name)["cct_uuid"]}
    args = {**who, "fields": {"note": "kept"}}
    _lose(w, [db.make_op(w.cfg, "mappings", "fields", args, writer="tester@replica")])
    w.script.append(DOWN)
    _spawn(w.cfg, w.name, "new")
    assert _drain(w) == 1 and dbq.refused_rows(w.cfg) == []
    body = json.loads(_row(w)[1])
    assert (body["model"], body["note"]) == ("new", "kept")


def test_a_live_spawn_lands_after_the_clock_was_set_back(world):
    w = world
    (op,) = _ops(w, "after the step")
    assert _write(w, [{**op, "t": 1.0}])[0]["outcome"] == db.APPLIED
    assert json.loads(_row(w)[1])["model"] == "after the step"
