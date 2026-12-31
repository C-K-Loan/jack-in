"""S2: answering opencode `question` forms from `cct answer` (human-only, screen-hash guarded).

opencode's own keys (1.19.6 source): a digit selects its row and, on a single question or a tab,
saves it at once; on a multi-select it toggles, then Right (the Confirm tab) and Enter send; the
custom row's digit opens an editor whose Enter saves. Fixtures are REAL 1.19.6 captures
(test/oc_live_harness.py): the `.txt` plain, the `.ansi` with the colour that marks the active tab.
"""

import os

import pytest
import test_prm
from test_prm import FakeTmux, FakeWorld, answer, real

from cct import modelswitch, promptcli, prompts
from cct.errors import EXIT_BLOCKED, CctError

cfg = test_prm.cfg  # the shared fixture
FIX = os.path.join(os.path.dirname(__file__), "..", "dash", "tests", "fixtures")


def det(fname, esc=None):
    return prompts.detect("opencode", real(fname), esc=esc)


def ansi(fname):
    """The colour capture that goes with a plain fixture."""
    with open(os.path.join(FIX, fname.replace(".txt", ".ansi"))) as fh:
        return fh.read()


def press(cfg, fname, *args, esc=None):
    pane = real(fname)
    tm = FakeTmux({"oc": pane})
    tm.esc = {"oc": esc or pane}
    h = prompts.screen_hash(prompts.tail_rows(pane))
    rc = answer(cfg, tm, ["oc", "--hash", h, *args], {"oc": "opencode"})
    return rc, tm


def test_ocq_01_single_pick_is_its_digit_and_nothing_else(cfg):
    rc, tm = press(cfg, "opencode-question-single.txt", "--pick", "2")
    assert (rc, tm.keys, tm.lit) == (0, ["2"], [])
    assert promptcli.plan_pick(det("opencode-question-single.txt"), [1]) == ["1"]


def test_ocq_02_single_refusals():
    d = det("opencode-question-single.txt")
    for picks, why in (([1, 2], "exactly one"), ([9], "no option 9"), ([3], "use --text")):
        with pytest.raises(CctError, match=why):
            promptcli.plan_pick(d, picks)


def test_ocq_03_custom_text_is_digit_literal_enter(cfg):
    rc, tm = press(cfg, "opencode-question-single.txt", "--text", "teal")
    assert (rc, tm.keys, tm.lit) == (0, ["3", "Enter"], ["teal"])


def test_ocq_04_multi_toggles_only_the_boxes_that_differ_then_right_enter(cfg):
    f = "opencode-question-multi.txt"  # nothing ticked; the tab on show is read off the colour
    d = det(f, ansi(f))
    assert d.tab == "Toppings"
    assert promptcli.plan_pick(d, [1]) == ["1", "Right", "Enter"]
    assert promptcli.plan_pick(d, [1, 2]) == ["1", "2", "Right", "Enter"]
    ticked = det("opencode-question-multi-picked.txt", ansi("opencode-question-multi-picked.txt"))
    assert promptcli.plan_pick(ticked, [1]) == ["Right", "Enter"]  # already the wanted set
    assert promptcli.plan_pick(ticked, [2]) == ["1", "2", "Right", "Enter"]
    rc, tm = press(cfg, f, "--pick", "1", "--pick", "2", esc=ansi(f))
    assert (rc, tm.keys) == (0, ["1", "2", "Right", "Enter"])
    with pytest.raises(CctError, match="use --text"):
        promptcli.plan_pick(d, [3])
    with pytest.raises(CctError, match="no option 7"):
        promptcli.plan_pick(d, [7])


def test_ocq_05_multi_custom_text_adds_it_then_sends(cfg):
    f = "opencode-question-multi.txt"
    rc, tm = press(cfg, f, "--text", "docs", esc=ansi(f))
    assert (rc, tm.keys, tm.lit) == (0, ["3", "Enter", "Right", "Enter"], ["docs"])


def test_ocq_06_a_tab_pick_is_one_digit_and_needs_the_tab_on_show(cfg):
    f = "opencode-question-tabs.txt"
    d = det(f, ansi(f))
    assert d.tab == "Size" and promptcli.plan_pick(d, [2]) == ["2"]
    rc, tm = press(cfg, f, "--pick", "1", esc=ansi(f))
    assert (rc, tm.keys) == (0, ["1"])
    rc, tm = press(cfg, f, "--text", "teal", esc=ansi(f))
    assert (tm.keys, tm.lit) == (["3", "Enter"], ["teal"])
    second = det("opencode-question-tabs-2.txt", ansi("opencode-question-tabs-2.txt"))
    assert second.tab == "Speed" and promptcli.plan_pick(second, [2]) == ["2"]
    plain = det(f)  # no colour: the tab is unreadable
    for call in (lambda: promptcli.plan_pick(plain, [1]), lambda: promptcli.plan_text(plain)):
        with pytest.raises(CctError, match="which tab is on show"):
            call()


def test_ocq_07_the_review_tab_submits_with_pick_1(cfg):
    d = det("opencode-question-tabs-review.txt")
    assert d.keys == prompts.OC_REVIEW_KEYS
    rc, tm = press(cfg, "opencode-question-tabs-review.txt", "--pick", "1")
    assert (rc, tm.keys) == (0, ["Enter"])
    with pytest.raises(CctError, match="shows no options"):
        promptcli.plan_pick(d, [2])
    with pytest.raises(CctError, match="takes no typed answer"):
        promptcli.plan_text(d)


def test_ocq_08_a_row_past_nine_is_refused_never_navigated():
    rows = ["  ┃  Pick one?", *[f"  ┃  {n}. Opt{n}" for n in range(1, 11)]]
    rows.append("  ┃  enter submit  esc dismiss")
    d = prompts.detect("opencode", "\n".join(rows) + "\n")
    assert promptcli.plan_pick(d, [9]) == ["9"]
    with pytest.raises(CctError, match="no single-digit key"):
        promptcli.plan_pick(d, [10])


def test_ocq_09_no_custom_row_means_no_text():
    d = det("opencode-question-single.txt")
    d.options = [o for o in d.options if not o.get("free")]
    with pytest.raises(CctError, match="takes no typed answer"):
        promptcli.plan_text(d)


def test_ocq_10_escape_dismisses(cfg):
    rc, tm = press(cfg, "opencode-question-single.txt", "--keys", "Esc")
    assert (rc, tm.keys) == (0, ["Escape"])


def test_ocq_11_a_moved_screen_or_an_agent_presses_nothing(cfg):
    pane = real("opencode-question-single.txt")
    tm = FakeTmux({"oc": pane})
    tm.esc = {"oc": pane}
    with pytest.raises(CctError, match="changed"):
        answer(cfg, tm, ["oc", "--hash", "0" * 12, "--pick", "1"], {"oc": "opencode"})
    h = prompts.screen_hash(prompts.tail_rows(pane))
    old = modelswitch._not_human
    modelswitch._not_human = lambda c, w: "this process runs under an agent"
    try:
        with pytest.raises(CctError) as e:
            promptcli.run_answer(
                cfg,
                FakeWorld(tm, {"oc": "opencode"}),
                ["oc", "--hash", h, "--pick", "1"],
            )
    finally:
        modelswitch._not_human = old
    assert e.value.exit_code == EXIT_BLOCKED and tm.keys == []


def test_ocq_12_the_net_stays_hold_only_and_the_second_stages_answer():
    with pytest.raises(CctError, match="held"):
        promptcli.plan_pick(det("opencode-nobox-unknown.txt"), [1])
    # the Always-allow confirm needs the colour capture to name its highlight; blind, it refuses
    with pytest.raises(CctError, match="cannot tell which choice is highlighted"):
        promptcli.plan_pick(det("opencode-perm-always.txt"), [1])
    assert promptcli.plan_text(det("opencode-perm-reject-sub.txt")) == ([], ["Enter"])
