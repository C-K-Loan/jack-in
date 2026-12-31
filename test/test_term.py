"""SND-TERM section — a dash-leading payload must actually be typed (TEST_SPEC §45).

`Tmux.send_literal` built `send-keys -l <text>` with no `--` terminator, so tmux parsed any
payload starting with `-` as OPTIONS, exited 1 and typed NOTHING. `send_literal` discarded the
returncode — the last sibling still doing so — and `lifecycle` unlinks the brief BEFORE
delivering. A brief beginning with a dash was therefore written, deleted, never delivered, and
reported rc 0 with no warning anywhere.

It hid for so long because the end state (no brief file, no user turn) is byte-identical to the
intended `--no-brief` behaviour, so `test_ba_03` was green for a bug's reason rather than a
feature's.
"""

import os

import pytest
from conftest import wait_for

from cct.tmuxctl import Tmux

pytestmark = pytest.mark.integration


def _pane(iso, suffix):
    name = iso.name(suffix)
    iso.raw_session(name)
    return name


@pytest.mark.parametrize(
    ("tag", "payload"),
    [
        ("dash", "--x marks the spot"),
        ("plain", "hello world"),  # POSITIVE CONTROL: the terminator must not break the 99% case
    ],
)
def test_term_01_a_dash_leading_payload_is_typed(iso, tag, payload):
    """The terminator, measured at the tmux boundary rather than inferred."""
    name = _pane(iso, tag)
    tmux = Tmux(iso.cfg)
    assert tmux.send_literal(name, payload) is True
    wait_for(lambda: payload in iso.pane_text(name), desc=f"{tag} payload typed")


def test_term_02_the_outcome_is_returned_not_discarded(iso):
    """`send_literal` reports its rc like `send_enter` and `send_key` — it was the last
    sibling dropping it, and dropping it is what turned a refused keystroke into a lost
    brief that nobody could see."""
    tmux = Tmux(iso.cfg)
    assert tmux.send_literal(_pane(iso, "rc"), "ok") is True
    assert tmux.send_literal(iso.name("no-such-session-at-all"), "ok") is False


def test_term_03_a_dash_leading_brief_is_delivered(iso):
    """THE REVIEWER'S REPRO, end to end: `cct branch <topic> "--x"` must ARRIVE.

    This is the production path — a question legitimately starting with a dash (a markdown
    rule, a quoted flag, a leading `--` note). Before the fix the brief was written, unlinked,
    refused by tmux and lost, with rc 0 and no warning. Asserted on the FORK's transcript, not
    on our restraint: the message either reached the conversation or it did not.
    """
    from test_bras import fork_launch, fork_user_turns, spawn

    # A MARKDOWN RULE, not the literal flag string. `--no-brief` on an unmutated tree is a
    # REAL flag, so no brief is written and zero turns is the CORRECT answer — verifying this
    # fix with it measures the feature and reads as a failure. The payload has to be
    # dash-leading and NOT a known flag.
    parent, _ = spawn(iso, "term3")
    iso.run_in(parent, "branch", "dashq", "--- please review this", check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    buuid = fl[0]["sid"]
    iso.wait_ready(f"{parent}-branch-dashq")
    wait_for(lambda: fork_user_turns(iso, buuid) != [], desc="dash-leading brief delivered")
    assert not os.path.isdir(os.path.join(iso.cct_dir, "briefs")) or not [
        f for f in os.listdir(os.path.join(iso.cct_dir, "briefs")) if f.endswith(".txt")
    ]
