"""`cct ls --json --groups`: the declared-only groups (cct/groups.py) in the envelope."""

import json

import pytest

from cct import cli, fleet, groups
from cct.errors import CctError


@pytest.mark.parametrize(
    ("row", "want"),
    [
        ({"state": "blocked"}, "needs-input"),
        ({"state": "waiting", "on": "human"}, "needs-input"),
        ({"state": "waiting", "on": "agent"}, "idle"),
        ({"state": "done"}, "ready-for-review"),
        ({"state": "working"}, "working"),
        ({"state": "idle"}, "idle"),
        ({}, "idle"),
    ],
)
def test_group_of(row, want):
    assert groups.group_of(row) == want


def test_annotate_is_additive_and_lists_every_group():
    env = {"schema": 1, "live": [{"name": "a", "state": "done"}, {"name": "b"}], "dormant": []}
    out = groups.annotate(env)
    assert out["schema"] == 1 and out["groups_schema"] == groups.GROUPS_SCHEMA
    assert out["groups"] == {
        "needs-input": [],
        "ready-for-review": ["a"],
        "working": [],
        "idle": ["b"],
    }
    assert [r["group"] for r in out["live"]] == ["ready-for-review", "idle"]
    assert groups.annotate({})["groups"] == {g: [] for g in groups.GROUPS}


def _fake_ls(env, rc=0):
    def ls(cfg, world, *, as_json, out, **kw):
        assert as_json
        out.write(json.dumps(env))
        return rc

    return ls


def test_ls_groups_prints_the_annotated_envelope(iso, monkeypatch, capsys):
    env = {"schema": 1, "live": [{"name": "a", "state": "blocked"}]}
    monkeypatch.setattr(fleet, "ls", _fake_ls(env))
    assert cli.cmd_ls(iso.cfg, ["ls", "--json", "--groups"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["groups"]["needs-input"] == ["a"] and got["live"][0]["group"] == "needs-input"


def test_ls_groups_passes_a_failure_through_unprinted(iso, monkeypatch, capsys):
    monkeypatch.setattr(fleet, "ls", _fake_ls({}, rc=3))
    assert cli.cmd_ls(iso.cfg, ["ls", "--json", "--groups"]) == 3
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "argv",
    [["--groups"], ["--json", "--groups", "--names"], ["--json", "--groups", "--archived"]],
)
def test_ls_groups_refuses_what_it_cannot_honour(iso, argv):
    with pytest.raises(CctError, match="--groups"):
        cli.cmd_ls(iso.cfg, ["ls", *argv])
