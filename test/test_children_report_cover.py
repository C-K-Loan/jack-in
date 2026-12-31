# ruff: noqa: F811, F401
"""CHILDREN (B2): the failure paths of the child-done report."""

from __future__ import annotations

import json

from test_children import _rep, rig, sent

from cct import children


def test_chr_01_a_send_that_answers_nonzero_is_recorded_failed(rig, sent, monkeypatch):
    monkeypatch.setattr(children.messaging, "send", lambda *a, **k: 3)
    assert _rep(rig) is False
    row = json.loads(open(children.reports_path(rig.cfg)).read().splitlines()[-1])
    assert row["result"] == "failed"


def test_chr_02_an_unconfirmed_send_still_counts_as_sent(rig, sent, monkeypatch):
    monkeypatch.setattr(children.messaging, "send", lambda *a, **k: 5)
    assert _rep(rig) is True


def test_chr_03_any_unexpected_error_is_swallowed_with_a_note(rig, sent, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("log disk gone")

    monkeypatch.setattr(children, "append_jsonl", boom)
    assert _rep(rig) is False
    assert "child report skipped: log disk gone" in capsys.readouterr().err
