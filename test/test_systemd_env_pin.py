"""The systemd unit markers never leak into a test.

tmux runs in cct-tmux-home.service, so every pane inherits them.
"""

import os


def test_markers_are_unset_by_default():
    assert "INVOCATION_ID" not in os.environ
    assert "JOURNAL_STREAM" not in os.environ


def test_a_test_may_set_them_itself(monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "abc")
    assert os.environ["INVOCATION_ID"] == "abc"


def test_the_set_value_does_not_outlive_the_test():
    assert "INVOCATION_ID" not in os.environ
