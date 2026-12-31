"""PRM: `cct prompts` / `cct answer`: the catalog, the generic net, the answer guards.

Screens marked REAL are verbatim captures (dash/tests/fixtures); the rest are SYNTHETIC: built from
each dialog's documented wording and shape, labelled as such like the other fixtures in this repo.
A real capture that the catalog misses goes in the corpus (`<cct_dir>/corpus/<engine>/`) and then
here."""

import json
import os
import types

import pytest
from conftest import OLD_LABEL
from test_mdl import run_here

from cct import engines, modelswitch, privacy, probes, promptcli, prompts
from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_NEEDS_LOGIN, EXIT_USAGE, CctError

FIX = os.path.join(os.path.dirname(__file__), "..", "dash", "tests", "fixtures")


@pytest.fixture(autouse=True)
def _labelled(own, old_names):
    """The account's own config names the human as our machines do."""
    own(CCT_HUMAN=OLD_LABEL)


def real(name):
    with open(os.path.join(FIX, name)) as fh:
        return "".join(ln for ln in fh if not ln.startswith("# "))


SCREENS = {
    "perm": """
 Bash command

   git push origin main

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for git push commands in /repo
   3. No, and tell Claude what to do differently (esc)
""",
    "question": """
 ☐ Library

Which library should we use?

❯ 1. React
     A UI library
  2. Vue
  3. Type something.
────────────────────────
  4. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
""",
    # structure captured from a LIVE AskUserQuestion that sat unanswered for hours (2026-11-25);
    # the project text is replaced, every glyph, rule, wrap and spacing is kept
    "real-question": """
  Ran 1 shell command
────────────────────────────────────────────────────────────────────────────────────
 ☐ Final run
│ The final run on the held-back tasks had just started when you asked about
│ tuning. I have paused it and nobody has read a result. Do we finish
│ the final now, or tune more first?
❯ 1. Resume final now (Recommended)
     Keep the config as is. The last round's ideas were small effects, too small to
     show without many more seeds. Results come in about 13-15 h.
  2. More tuning first
     Throw away the partial final run, run more optimizer
     rounds, then lock and run the final again. Adds days.
  3. Final now, tune more after
     Finish the final for the paper. Keep tuning on practice tasks
     afterwards for a later version.
  4. Type something.
────────────────────────────────────────────────────────────────────────────────────
  5. Chat about this
Enter to select · ↑/↓ to navigate · Esc to cancel
─────────────────────────────────────────────────────────── some-agent ─
""",
    "multi": """
 ☐ Features

Which features?

❯ 1. [ ] Auth
  2. [✔] Logging
  3. Type something
  4. Submit

Enter to select · ↑/↓ to navigate · Esc to cancel
""",
    "plan": """
 Here is Claude's plan:
   1. edit a.py
 Would you like to proceed?
 ❯ 1. Yes, and bypass permissions
   2. Yes, manually approve edits
   3. No, keep planning
""",
    "resume": """
 Resume Session

 ❯ fix the login bug
   add dark mode

 ↑↓ to navigate · Enter to select · Esc to cancel
""",
    "model": """
 Select model
 Switch between Claude models.

 ❯ 1. Default (recommended) ✔
   2. Sonnet
   3. Haiku

 Enter to confirm · Esc to exit
""",
    "mcp": """
 New MCP server found in .mcp.json: github

 ❯ 1. Use this and all future MCP servers in this project
   2. Use this MCP server
   3. Continue without using this MCP server
""",
    "login": """
 Select login method:

 ❯ 1. Claude account with subscription
   2. Anthropic Console account
""",
    "code": """
 Browser didn't open? Use the url below to sign in
 https://claude.ai/oauth/authorize?x=1
 Paste code here if prompted >
""",
    "limit": """
 You've hit your limit · resets 9pm
 What do you want to do?
 ❯ 1. Stop and wait for limit to reset
   2. Upgrade your plan
""",
    "bypass": """
 WARNING: Claude Code running in Bypass Permissions mode
 ❯ 1. No, exit
   2. Yes, I accept
""",
    "update": """
 Update available! 2.1.0 -> 2.2.0
 ❯ 1. Update now
   2. Skip
""",
    "exec": """
  Would you like to run the following command?

  $ rm -rf build

› 1. Yes, proceed (y)
  2. Yes, and don't ask again for commands that start with `rm` (a)
  3. No, and tell Codex what to do differently (esc)
""",
    "patch": """
  Would you like to make the following edits?
  src/a.py (+1 -1)
› 1. Yes, proceed (y)
  2. No, and tell Codex what to do differently (esc)
""",
    "rate": """
  Approaching rate limits
  Switch to gpt-5.1-codex-mini for lower credit usage?
› 1. Switch to gpt-5.1-codex-mini
  2. Keep current model
""",
    "codex-login": """
  Welcome to Codex
› 1. Sign in with ChatGPT
  2. Provide your own API key
""",
    "continue": "  Setup finished\n  Press any key to continue\n",
    "choice": " Which database?\n ❯ 1. sqlite\n   2. postgres\n",
    "yesno": "$ ./install.sh\nOverwrite the config file? [y/N] ",
    "sudo": "$ sudo apt update\n[sudo] password for user: ",
    "shape": "loading plugins...\nresolving workspace\n",
}
# (screen key, engine, kind, option count, multi, free_text, secret)
CASES = [
    ("perm", "claude", "permission", 3, False, True, False),
    ("question", "claude", "question", 4, False, True, False),
    ("multi", "claude", "question", 4, True, True, False),
    ("real-question", "claude", "question", 5, False, True, False),
    ("plan", "claude", "plan-approval", 3, False, False, False),
    ("resume", "claude", "resume-picker", 0, False, False, False),
    ("model", "claude", "model-picker", 3, False, False, False),
    ("mcp", "claude", "mcp-approval", 3, False, False, False),
    ("login", "claude", "login", 2, False, False, False),
    ("code", "claude", "login-code", 0, False, False, True),
    ("limit", "claude", "usage-limit", 2, False, False, False),
    ("bypass", "claude", "bypass-warning", 2, False, False, False),
    ("update", "claude", "update", 2, False, False, False),
    ("exec", "codex", "exec-approval", 3, False, True, False),
    ("patch", "codex", "patch-approval", 2, False, True, False),
    ("rate", "codex", "rate-limit", 2, False, False, False),
    ("codex-login", "codex", "login", 2, False, False, False),
    ("continue", "codex", "continue", 0, False, False, False),
    ("choice", "claude", "choice", 2, False, False, False),
    ("yesno", "claude", "yes-no", 0, False, True, False),
    ("sudo", "claude", "secret", 0, False, False, True),
    ("shape", "claude", "unknown", 0, False, True, False),
]


def det(engine, text, quiet=30.0, idle=True):
    return prompts.detect(engine, text, quiet=quiet, idle=idle)


@pytest.mark.parametrize(("key", "eng", "kind", "n", "multi", "free", "secret"), CASES)
def test_prm_01_every_catalog_entry_is_recognised(key, eng, kind, n, multi, free, secret):
    d = det(eng, SCREENS[key])
    assert d is not None
    assert (d.kind, len(d.options), d.multi, d.free_text, d.secret) == (
        kind,
        n,
        multi,
        free,
        secret,
    )
    assert d.screen_hash == prompts.screen_hash(prompts.tail_rows(SCREENS[key]))
    assert d.as_dict()["kind"] == kind


@pytest.mark.parametrize(
    ("fixture", "eng", "kind", "labels"),
    [
        ("claude-trust-dialog.txt", "claude", "trust", ["Yes, I trust this folder", "No, exit"]),
        ("codex-trust-dialog.txt", "codex", "trust", ["Yes, continue", "No, quit"]),
        ("codex-hooks-dialog.txt", "codex", "hooks", ["Review hooks", "Trust all and continue"]),
        ("codex-update-dialog.txt", "codex", "update", ["Update now", "Skip", "Skip until"]),
    ],
)
def test_prm_02_real_captures(fixture, eng, kind, labels):
    d = det(eng, real(fixture))
    assert d.kind == kind
    assert [o["label"][: len(lb)] for o, lb in zip(d.options, labels, strict=False)] == labels
    assert [o["selected"] for o in d.options][:1] == [True]


def test_prm_03_options_carry_number_label_selection_and_checks():
    d = det("claude", SCREENS["multi"])
    assert d.options[0] == {"n": 1, "label": "Auth", "selected": True, "checked": False}
    assert d.options[1]["checked"] is True
    assert "checked" not in d.options[3]
    d = det("claude", SCREENS["question"])
    assert [o["n"] for o in d.options] == [1, 2, 3, 4]  # a description row and a rule are bridged


def test_prm_04_unnumbered_checkboxes_are_numbered_in_screen_order():
    screen = " Pick\n Enter to select · ↑/↓ to navigate\n ☐ a\n ☑ b\n"
    d = det("claude", screen)
    assert [(o["n"], o["label"], o["checked"]) for o in d.options] == [
        (1, "a", False),
        (2, "b", True),
    ]
    assert d.multi


def test_prm_05_a_dismissed_dialog_above_the_ready_prompt_is_not_reported():
    for eng, ready in (("claude", "❯ \n"), ("codex", "› \n")):
        text = SCREENS["perm"] + "\n────\n" + ready + "────\n  ? for shortcuts\n"
        assert det(eng, text) is None
    # ... but a dialog BELOW an old prompt row is live
    assert det("claude", "❯ old\n" + SCREENS["perm"]).kind == "permission"
    # a resume list has title rows below its anchor and is still live
    assert det("claude", SCREENS["resume"]).kind == "resume-picker"


def test_prm_06_generic_never_fires_on_a_ready_prompt_compaction_or_boot():
    idle = real("claude-idle.txt")
    assert det("claude", idle) is None
    assert det("codex", real("codex-idle.txt")) is None
    assert det("claude", "") is None
    assert det("claude", "   \n\n") is None
    # a draft in the input box is still a ready prompt
    assert det("claude", "────\n❯ half typed\n────\n  ? for shortcuts\n") is None
    # compaction: busy glyph + quiet, tail is "compacting"
    comp = "✻ Compacting conversation… (esc to interrupt)\n"
    assert det("claude", comp) is None or det("claude", comp).kind != "unknown"
    assert (
        det("claude", real("claude-working.txt")) is None
        or det("claude", real("claude-working.txt")).kind != "unknown"
    )


def test_prm_07_generic_needs_every_proof():
    shape = SCREENS["shape"]
    assert prompts.detect("claude", shape, quiet=30, idle=True).kind == "unknown"
    assert prompts.detect("claude", shape, quiet=30, idle=None) is None  # a probe could not answer
    assert prompts.detect("claude", shape, quiet=30, idle=False) is None  # work or net proven
    assert prompts.detect("claude", shape, quiet=prompts.GENERIC_QUIET_S - 1, idle=True) is None
    assert prompts.detect("claude", shape, quiet=None, idle=True) is None


def test_prm_08_secret_and_yes_no_need_the_short_quiet_and_no_ready_prompt():
    assert prompts.detect("claude", SCREENS["sudo"], quiet=1).kind if False else True
    assert prompts.detect("claude", SCREENS["sudo"], quiet=1) is None  # still being printed
    assert prompts.detect("claude", SCREENS["sudo"], quiet=6).kind == "secret"
    assert prompts.detect("claude", SCREENS["yesno"], quiet=6).kind == "yes-no"
    # the words in an engine ready prompt are not a secret prompt
    ready = "Enter your password:\n────\n❯ \n────\n  ? for shortcuts\n"
    assert prompts.detect("claude", ready, quiet=30) is None


def test_prm_09_ansi_is_stripped_and_the_tail_is_bounded():
    rows = prompts.tail_rows("\x1b[1mhello\x1b[0m   \n\n" + "\n".join(f"r{i}" for i in range(50)))
    assert len(rows) == prompts.TAIL_ROWS and rows[-1] == "r49"
    assert prompts.tail_rows("\x1b[1mhello\x1b[0m   ") == ["hello"]
    assert prompts.screen_hash(["a"]) != prompts.screen_hash(["b"])


def test_prm_09b_a_turning_spinner_is_not_the_screen_moving():
    # opencode's subagent row (`⠸ General Task`) keeps turning while its permission waits: a hash
    # that followed the frame made that dialog impossible to answer (live S6b: every answer stale)
    task = "General Task — fake subtask"
    a, b = [f"⠸ {task}", "Allow once"], [f"⠼ {task}", "Allow once"]
    assert prompts.screen_hash(a) == prompts.screen_hash(b)
    assert prompts.screen_hash(a) != prompts.screen_hash(["⠸ Other Task", "Allow once"])


def test_prm_09c_a_narrow_pane_keeps_the_hint_off_the_last_choice():
    # 80 columns: the footer hint sits TWO spaces after `Reject` (live S6b) and read as part of that
    # label, so no choice stood out by colour: every answer was refused as "cannot tell which"
    foot = "Allow once   Allow always   Reject  ctrl+f fullscreen  ⇆ select  enter con"
    d = prompts.opencode_detect(["  ┃  △ Permission required", "  ┃  $ touch x", f"  ┃   {foot}"])
    assert [o["label"] for o in d.options] == ["Allow once", "Allow always", "Reject"]


# ── answer planning ──────────────────────────────────────────────────────────────────────────────
def test_prm_10_pick_navigates_from_the_selected_row_then_confirms():
    d = det("claude", SCREENS["perm"])
    assert promptcli.plan_pick(d, [1]) == ["Enter"]
    assert promptcli.plan_pick(d, [3]) == ["Down", "Down", "Enter"]
    moved = det("claude", SCREENS["perm"].replace("❯ 1.", "  1.").replace("  3. No", "❯ 3. No"))
    assert promptcli.plan_pick(moved, [1]) == ["Up", "Up", "Enter"]
    for bad, msg in (([9], "no option"), ([1, 2], "exactly one")):
        with pytest.raises(CctError, match=msg):
            promptcli.plan_pick(d, bad)
    with pytest.raises(CctError, match="shows no options"):
        promptcli.plan_pick(det("claude", SCREENS["shape"]), [1])


def test_prm_11_multi_pick_toggles_the_difference_then_submits():
    d = det("claude", SCREENS["multi"])
    # want only 1 checked: check 1, uncheck 2, then to Submit
    assert promptcli.plan_pick(d, [1]) == ["Space", "Down", "Space", "Down", "Down", "Enter"]
    assert promptcli.plan_pick(d, [2]) == ["Down", "Down", "Down", "Enter"]  # nothing to toggle
    with pytest.raises(CctError, match="no checkbox"):
        promptcli.plan_pick(d, [3])
    # with no Submit row Enter is pressed where the cursor stopped
    bare = det("claude", " Pick\n Enter to select · ↑/↓ to navigate\n ☐ a\n ☐ b\n")
    assert promptcli.plan_pick(bare, [2]) == ["Down", "Space", "Enter"]


def test_prm_12_text_goes_to_the_free_row_or_the_prompt_and_never_a_secret():
    d = det("claude", SCREENS["perm"])
    assert promptcli.plan_text(d) == (["Down", "Down"], ["Enter"])
    assert promptcli.plan_text(det("claude", SCREENS["yesno"])) == ([], ["Enter"])
    with pytest.raises(CctError) as e:
        promptcli.plan_text(det("claude", SCREENS["sudo"]))
    assert e.value.exit_code == EXIT_NEEDS_LOGIN and "terminal" in str(e.value)
    with pytest.raises(CctError, match="takes no text"):
        promptcli.plan_text(det("claude", SCREENS["plan"]))


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["a", "--hash", "h"],  # no action
        ["a", "--pick", "1", "--keys", "Enter", "--hash", "h"],  # two actions
        ["a", "--pick", "x", "--hash", "h"],
        ["a", "--pick", "100", "--hash", "h"],
        ["a", "--keys", "Enter", "--hash"],  # missing value
        ["a", "--keys", "Enter"],  # no hash
        ["a", "b", "--keys", "Enter", "--hash", "h"],
        ["a", "--keys", "ctrl-c", "--hash", "h"],
        ["a", "--keys", "C-c", "--hash", "h"],
        ["a", "--keys", ",".join(["Up"] * 21), "--hash", "h"],
        ["a", "--text", "", "--hash", "h"],
        ["a", "--text", "x" * 501, "--hash", "h"],
        ["a", "--text", "line\nbreak", "--hash", "h"],
        ["a", "--bogus", "--hash", "h"],
    ],
)
def test_prm_13_usage_errors_send_nothing(argv):
    with pytest.raises(CctError) as e:
        promptcli.parse_answer(argv)
    assert e.value.exit_code == EXIT_USAGE


def test_prm_14_the_key_allowlist_is_exactly_the_brief():
    assert set(promptcli.KEY_NAMES) == {
        "Enter", "Esc", "Up", "Down", "Left", "Right", "Tab", "Space", "y", "n", "BSpace",
        *"123456789",
    }  # fmt: skip
    a = promptcli.parse_answer(["a", "--hash", "h", "--keys", "Esc,y", "--keys", "3"])
    assert a["keys"] == ["Esc", "y", "3"]
    a = promptcli.parse_answer(["--hash", "h", "--pick", "2", "--pick", "3", "--", "-x"])
    assert (a["rest"], a["picks"]) == (["-x"], [2, 3])
    a = promptcli.parse_answer(["a", "--hash", "h", "--text", "-rm --pick"])
    assert a["text"] == "-rm --pick"  # a value is a value, whatever it looks like
    assert promptcli.argv_for_hop(a) == ["--hash", "h", "--text", "-rm --pick"]
    a = promptcli.parse_answer(["a", "--hash", "h", "--pick", "1", "--pick", "2"])
    assert promptcli.argv_for_hop(a) == ["--hash", "h", "--pick", "1", "--pick", "2"]
    a = promptcli.parse_answer(["a", "--hash", "h", "--keys", "Esc,y"])
    assert promptcli.argv_for_hop(a) == ["--hash", "h", "--keys", "Esc,y"]


# ── a fake world for scan / answer ─────────────────────────────────────────────────────────────
class FakeTmux:
    def __init__(self, panes, act=None, pids=None, dead=()):
        self.panes, self.act, self.pids, self.dead = panes, act or {}, pids or {}, set(dead)
        self.keys, self.lit, self.refuse = [], [], None
        self.after = {}  # name -> pane shown after any key (the dialog went away)

    def capture_pane(self, name, scrollback=None):
        return self.panes.get(name, "")

    def capture_pane_esc(self, name):
        return getattr(self, "esc", {}).get(name, "")

    def display(self, name, fmt):
        return str(self.pids.get(name, ""))

    def window_activity(self, name):
        return self.act.get(name)

    def pane_dead(self, name):
        return name in self.dead

    def send_key(self, name, key):
        if key == self.refuse:
            return False
        self.keys.append(key)
        if name in self.after:
            self.panes[name] = self.after[name]
        return True

    def send_literal(self, name, text):
        self.lit.append(text)
        return text != "REFUSED"


class FakeWorld:
    def __init__(self, tmux, engines=None):
        self.tmux, self.engines = tmux, engines or {}

    def live_names(self):
        return list(self.tmux.panes)

    def has_live(self, name):
        return name in self.tmux.panes

    def mapping(self, name):
        return {"engine": self.engines.get(name, "claude")} if name != "nomap" else None


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_ANSWER_GAP_S", "0")
    # a stub without a settings store: no fleet is private (privacy itself needs a whole Config)
    monkeypatch.setattr(privacy, "is_private", lambda cfg, name: False)
    monkeypatch.setattr(privacy, "is_private_fleet", lambda cfg, fleet: False)
    return types.SimpleNamespace(
        host_label="hh",
        env={"CCT_ANSWER_GAP_S": "0", "CCT_ANSWER_SETTLE_S": "0"},
        cct_dir=str(tmp_path / "cct"),
        db_enabled=False,
        map_dir=str(tmp_path / "maps"),
    )


def test_prm_15_scan_lists_catalog_prompts_and_skips_the_rest(cfg, monkeypatch):
    import time

    now = int(time.time())
    tm = FakeTmux(
        {
            "waiting": SCREENS["perm"],
            "cx": SCREENS["exec"],
            "idle": real("claude-idle.txt"),
            "nomap": SCREENS["perm"],
            "dead": SCREENS["perm"],
            "noact": SCREENS["perm"],
        },
        act={"waiting": now - 40, "cx": now - 3, "idle": now - 300, "nomap": now, "dead": now},
        dead=["dead"],
    )
    rows = promptcli.scan(cfg, FakeWorld(tm, {"cx": "codex"}))
    assert [(r["name"], r["host"], r["engine"], r["kind"]) for r in rows] == [
        ("cx", "hh", "codex", "exec-approval"),
        ("noact", "hh", "claude", "permission"),
        ("waiting", "hh", "claude", "permission"),
    ]
    by = {r["name"]: r for r in rows}
    assert (
        by["waiting"]["age_s"] >= 40
        and by["noact"]["age_s"] is None
        and by["noact"]["since"] is None
    )
    assert by["waiting"]["options"][0]["label"] == "Yes"
    assert by["waiting"]["screen_hash"] and "Do you want to proceed?" in by["waiting"]["tail"]
    assert "nomap" not in by and "dead" not in by and "idle" not in by


def test_prm_16_generic_layer_runs_the_probes_only_for_quiet_unknown_panes(cfg, monkeypatch):
    import time

    now = int(time.time())
    tm = FakeTmux(
        {
            "a": SCREENS["shape"],
            "b": SCREENS["shape"],
            "c": SCREENS["shape"],
            "d": SCREENS["shape"],
        },
        act={"a": now - 60, "b": now - 60, "c": now - 5, "d": now - 60},
    )
    seen = []

    def fake_idle(world, names):
        seen.append(names)
        return {"a": True, "b": False, "d": None}

    monkeypatch.setattr(promptcli, "_idle_map", fake_idle)
    os.makedirs(cfg.map_dir)  # the corpus keeps no screen of a name without a mapping
    with open(os.path.join(cfg.map_dir, "a.json"), "w", encoding="utf-8") as fh:
        json.dump({"name": "a", "uuid": "u-a"}, fh)
    rows = promptcli.scan(cfg, FakeWorld(tm))
    assert seen == [["a", "b", "d"]]  # c is not quiet: no probe read for it
    assert [(r["name"], r["kind"]) for r in rows] == [("a", "unknown")]
    corpus = os.path.join(cfg.cct_dir, "corpus", "claude")
    assert len(os.listdir(corpus)) == 1  # the unknown tail went to the corpus
    # nothing quiet and unknown: the probes are never read at all
    seen.clear()
    assert (
        promptcli.scan(cfg, FakeWorld(FakeTmux({"x": real("claude-idle.txt")}, act={"x": 1}))) == []
    )
    assert seen == []


def test_prm_17_idle_map_proves_idle_only_from_the_kernel(monkeypatch):
    def snap(procs):
        return probes.Snapshot(procs=procs)

    s1 = snap({10: (1, 0), 11: (10, 50), 12: (10, 5)})
    s2 = snap({10: (1, 0), 11: (10, 50), 12: (10, 5), 20: (1, 0), 21: (20, 0), 22: (20, 0)})
    shots = iter([s1, s2])
    monkeypatch.setattr(probes, "snapshot", lambda: next(shots))
    monkeypatch.setattr(promptcli.time, "sleep", lambda s: None)
    nets = {10: False}
    monkeypatch.setattr(probes, "net_open", lambda snap, pids: nets.get(pids[0]))
    tm = FakeTmux({}, pids={"quiet": 10, "newchild": 20, "nopid": "", "gone": 99})
    # 20 did not exist in the first read: its child 21/22 are new = work
    idle = promptcli._idle_map(FakeWorld(tm), ["quiet", "newchild", "nopid", "gone"])
    assert idle == {"quiet": True, "newchild": None, "nopid": None, "gone": None}
    # net answered True: busy; a CPU burn between the two reads: busy
    shots = iter([s1, s2])
    nets[10], nets[20] = True, False
    idle = promptcli._idle_map(FakeWorld(tm), ["quiet", "newchild"])
    assert idle["quiet"] is False and idle["newchild"] is False
    burn = snap({10: (1, 0), 11: (10, 60), 12: (10, 5)})
    shots = iter([s1, burn])
    nets[10] = False
    assert promptcli._idle_map(FakeWorld(tm), ["quiet"]) == {"quiet": False}
    # an unreadable /proc answers nothing
    shots = iter([snap({}), snap({})])
    assert promptcli._idle_map(FakeWorld(tm), ["quiet"]) == {"quiet": None}


# ── answer ───────────────────────────────────────────────────────────────────────────────────────
def hash_of(text):
    return prompts.screen_hash(prompts.tail_rows(text))


def answer(cfg, tm, argv, engines=None):
    monkey = promptcli.modelswitch
    monkey_orig = monkey._not_human
    monkey._not_human = lambda c, w: ""
    try:
        return promptcli.run_answer(cfg, FakeWorld(tm, engines), argv)
    finally:
        monkey._not_human = monkey_orig


def audit(cfg):
    with open(os.path.join(cfg.cct_dir, "answers.jsonl")) as fh:
        return [json.loads(ln) for ln in fh]


def test_prm_20_pick_presses_the_planned_keys_audits_and_reports(cfg, capsys):
    tm = FakeTmux({"w": SCREENS["perm"]})
    tm.after["w"] = " ❯ \n"
    rc = answer(
        cfg, tm, ["w", "--hash", hash_of(SCREENS["perm"]), "--pick", "3", "--from", "oldhuman"]
    )
    assert rc == 0 and tm.keys == ["Down", "Down", "Enter"]
    (row,) = audit(cfg)
    assert (row["who"], row["name"], row["kind"], row["hash"]) == (
        "oldhuman",
        "w",
        "permission",
        hash_of(SCREENS["perm"]),
    )
    assert row["pressed"] == ["Down", "Down", "Enter"] and row["origin"] == "oldhuman"
    assert oct(os.stat(os.path.join(cfg.cct_dir, "answers.jsonl")).st_mode & 0o777) == "0o600"
    assert "sent; the screen changed" in capsys.readouterr().err


def test_prm_21_a_moved_screen_is_refused_with_rc3_and_nothing_pressed(cfg):
    tm = FakeTmux({"w": SCREENS["perm"]})
    with pytest.raises(CctError) as e:
        answer(cfg, tm, ["w", "--hash", "0" * 16, "--keys", "Enter"])
    assert e.value.exit_code == EXIT_FAILED and "changed" in str(e.value)
    assert tm.keys == [] and not os.path.exists(os.path.join(cfg.cct_dir, "answers.jsonl"))


def test_prm_22_the_screen_moving_between_read_and_press_is_caught(cfg):
    tm = FakeTmux({"w": SCREENS["perm"]})
    reads = iter([SCREENS["perm"], SCREENS["perm"] + "\nmore\n"])
    tm.capture_pane = lambda name, scrollback=None: next(reads)
    with pytest.raises(CctError, match="moved just now"):
        answer(cfg, tm, ["w", "--hash", hash_of(SCREENS["perm"]), "--keys", "Enter"])
    assert tm.keys == []


def test_prm_23_text_is_typed_literally_and_secrets_are_refused(cfg):
    tm = FakeTmux({"w": SCREENS["question"], "s": SCREENS["sudo"]})
    answer(cfg, tm, ["w", "--hash", hash_of(SCREENS["question"]), "--text", "use Vue; why not"])
    assert tm.keys == ["Down", "Down", "Enter"] and tm.lit == ["use Vue; why not"]
    assert audit(cfg)[0]["pressed"] == ["Down", "Down", "text:use Vue; why not", "Enter"]
    with pytest.raises(CctError) as e:
        answer(cfg, tm, ["s", "--hash", hash_of(SCREENS["sudo"]), "--text", "hunter2"])
    assert e.value.exit_code == EXIT_NEEDS_LOGIN
    assert tm.lit == ["use Vue; why not"] and len(audit(cfg)) == 1  # nothing typed, nothing audited
    # only Enter / Esc remain possible on a secret prompt; a digit or y/n could type a PIN
    answer(cfg, tm, ["s", "--hash", hash_of(SCREENS["sudo"]), "--keys", "Esc"])
    assert tm.keys[-1] == "Escape"
    sent = list(tm.keys)
    for words in (["--keys", "1,2,3,4"], ["--keys", "Esc,y"], ["--keys", "n"], ["--pick", "1"]):
        with pytest.raises(CctError) as e:
            answer(cfg, tm, ["s", "--hash", hash_of(SCREENS["sudo"]), *words])
        assert e.value.exit_code == EXIT_NEEDS_LOGIN and "PIN" in str(e.value)
    answer(cfg, tm, ["s", "--hash", hash_of(SCREENS["sudo"]), "--keys", "Enter"])
    assert tm.keys == [*sent, "Enter"]  # the refusals pressed nothing
    # the OAuth login code is a secret too
    code = FakeTmux({"c": SCREENS["code"]})
    with pytest.raises(CctError, match=r"\(login-code\) asks for a secret"):
        answer(cfg, code, ["c", "--hash", hash_of(SCREENS["code"]), "--keys", "5"])
    assert code.keys == []
    # the terminal refusing the text is reported
    tm2 = FakeTmux({"w": SCREENS["yesno"]})
    with pytest.raises(CctError, match="refused the text"):
        answer(cfg, tm2, ["w", "--hash", hash_of(SCREENS["yesno"]), "--text", "REFUSED"])


def test_prm_24_keys_map_to_named_tmux_keys_and_a_refused_key_stops(cfg):
    tm = FakeTmux({"w": SCREENS["yesno"]})
    answer(cfg, tm, ["w", "--hash", hash_of(SCREENS["yesno"]), "--keys", "Esc,y,3,BSpace"])
    assert tm.keys == ["Escape", "y", "3", "BSpace"]
    tm = FakeTmux({"w": SCREENS["yesno"]})
    tm.refuse = "y"
    with pytest.raises(CctError, match="refused 'y' after 1 key"):
        answer(cfg, tm, ["w", "--hash", hash_of(SCREENS["yesno"]), "--keys", "Esc,y,n"])
    assert tm.keys == ["Escape"]


def test_prm_25_not_running_and_not_waiting_are_refused(cfg):
    tm = FakeTmux({"w": real("claude-idle.txt")})
    with pytest.raises(CctError, match="not running here"):
        answer(cfg, tm, ["gone", "--hash", "h", "--keys", "Enter"])
    with pytest.raises(CctError, match="not waiting on a prompt"):
        answer(cfg, tm, ["w", "--hash", hash_of(real("claude-idle.txt")), "--keys", "Enter"])
    with pytest.raises(CctError, match="bad target"):
        answer(cfg, tm, ["--hash", "h", "--keys", "Enter", "--", "-x"])
    assert tm.keys == []


def test_prm_26_an_unchanged_screen_after_the_answer_is_said_plainly(cfg, capsys):
    tm = FakeTmux({"w": SCREENS["yesno"]})
    answer(cfg, tm, ["w", "--hash", hash_of(SCREENS["yesno"]), "--keys", "n"])
    assert "did NOT change" in capsys.readouterr().err


def test_prm_27_origin_is_always_the_human_label(cfg):
    tm = FakeTmux({"w": SCREENS["yesno"]})
    answer(
        cfg, tm, ["w", "--hash", hash_of(SCREENS["yesno"]), "--keys", "y", "--from", "evil-agent"]
    )
    assert audit(cfg)[0]["origin"] == "oldhuman" and audit(cfg)[0]["who"] == "oldhuman"


def test_prm_28_a_non_human_caller_is_refused_before_anything(cfg, monkeypatch):
    monkeypatch.setattr(modelswitch, "_not_human", lambda c, w: "this process runs under an agent")
    tm = FakeTmux({"w": SCREENS["yesno"]})
    with pytest.raises(CctError) as e:
        promptcli.run_answer(
            cfg, FakeWorld(tm), ["w", "--hash", hash_of(SCREENS["yesno"]), "--keys", "y"]
        )
    assert e.value.exit_code == EXIT_BLOCKED and "refused" in str(e.value)
    assert tm.keys == []


def test_prm_29_a_remote_target_is_one_guarded_hop(cfg, monkeypatch):
    from cct import remote

    monkeypatch.setattr(
        remote, "parse_addr", lambda c, t: ("farhost", "agent") if ":" in t else None
    )
    got = []
    monkeypatch.setattr(remote, "answer_hop", lambda *a: got.append(a) or 0)
    cfg.env = {}
    rc = answer(
        cfg,
        FakeTmux({}),
        ["farhost:agent", "--hash", "h", "--pick", "2", "--from", "oldhuman@dash"],
    )
    assert rc == 0
    (c, host, name, words, origin) = got[0]
    assert (host, name, words, origin) == (
        "farhost",
        "agent",
        ["--hash", "h", "--pick", "2"],
        "oldhuman@dash",
    )
    answer(cfg, FakeTmux({}), ["farhost:agent", "--hash", "h", "--keys", "y"])
    assert got[1][4] == "oldhuman@hh"


# ── prompts verb ─────────────────────────────────────────────────────────────────────────────────
def test_prm_30_usage_json_and_human_output(cfg, monkeypatch, capsys):
    import time

    tm = FakeTmux({"w": SCREENS["perm"]}, act={"w": int(time.time()) - 50})
    world = FakeWorld(tm)
    for bad in (["--bogus"], ["--json", "--json"]):
        with pytest.raises(CctError, match="usage: cct prompts"):
            promptcli.run_prompts(cfg, world, bad)
    assert promptcli.run_prompts(cfg, world, ["--json", "--local"]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["name"] == "w" and row["kind"] == "permission" and row["multi"] is False
    promptcli.run_prompts(cfg, world, ["--local"])
    out = capsys.readouterr().out
    assert "w  (hh, claude)  permission" in out and "hash " + row["screen_hash"] in out
    sec = FakeTmux({"s": SCREENS["sudo"]}, act={"s": int(time.time()) - 50})
    promptcli.run_prompts(cfg, FakeWorld(sec), ["--local"])
    assert "[secret]" in capsys.readouterr().out
    promptcli.run_prompts(cfg, FakeWorld(FakeTmux({})), ["--local"])
    cap = capsys.readouterr()
    assert cap.out == "" and "no agent is waiting" in cap.err


def test_prm_31_fleet_merges_remote_rows_and_warns_per_failed_host(cfg, monkeypatch, capsys):
    from cct import remote

    cfg.env = {}
    monkeypatch.setattr(remote, "list_hosts", lambda c: ["h1", "h2", "h3", "h4", "h5"])
    local = {"name": "zz", "host": "hh"}

    def hop(c, host):
        if host == "h2":
            raise CctError("cct: host 'h2' did not answer in time")
        rc = {"h1": 0, "h3": 1, "h4": 0, "h5": 0}[host]
        out = {
            "h1": json.dumps([{"name": "a"}, "junk", {"name": "b", "host": "named"}]),
            "h4": "not json",
            "h5": json.dumps({"not": "a list"}),
        }.get(host, "")
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="refused: old" if rc else "")

    monkeypatch.setattr(remote, "prompts_hop", hop)
    monkeypatch.setattr(promptcli, "scan", lambda c, w: [local])
    rows, warns = promptcli.fleet(cfg, None, local=False)
    assert [(r["name"], r["host"]) for r in rows] == [  # ordered by host, then name
        ("a", "h1"),
        ("zz", "hh"),
        ("b", "named"),
    ]
    assert sorted(warns) == [
        "cct prompts: host h2: unreachable: cct: host 'h2' did not answer in time",
        "cct prompts: host h3: refused: old",
        "cct prompts: host h4: unreadable reply",
    ]
    rows, warns = promptcli.fleet(cfg, None, local=True)  # --local: the relay is never touched
    assert rows == [local] and warns == []
    promptcli.run_prompts(cfg, None, ["--json"])
    assert "host h2" in capsys.readouterr().err
    monkeypatch.setattr(
        remote,
        "prompts_hop",
        lambda c, h: types.SimpleNamespace(returncode=3, stdout="", stderr=""),
    )
    assert promptcli._remote_rows(cfg, "h9") == ([], "rc 3")


def test_prm_32_float_knobs_fall_back_to_the_default():
    assert promptcli._float("x", 1.5) == 1.5
    assert promptcli._float(None, 2.0) == 2.0
    assert promptcli._float("0.25", 2.0) == 0.25


# ── the real CLI (tmux + dummy engine): feature flag, refusal, relay ─────────────────────────────
HUMAN = {"CCT_SEND_ORIGIN": "oldhuman"}


@pytest.fixture
def answer_caller(monkeypatch):
    """The shared seam patch for the answer tests that mean 'the human pressed it'
    (prm_43/44): the fail-closed human gate refuses the harness's own /proc shape by
    design, and those tests exercise the answer PATH, not the gate. The gate itself is
    tested against the REAL check by test_mdl; a test that asserts a REFUSAL must not
    take this fixture (test_mdl_35 pins that the same flag without a token is refused).
    """
    monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, world, *a, **k: "")


@pytest.mark.integration
def test_prm_40_version_advertises_the_feature_and_the_verbs_are_registered(iso):
    from cct import commands

    r = iso.run("--version", "--json", check=0)
    assert "answer-prompts" in json.loads(r.stdout)["features"]
    assert {"prompts", "answer"} <= {c.name for c in commands.COMMANDS}


@pytest.mark.integration
def test_prm_41_prompts_json_is_empty_for_an_idle_fleet(iso):
    from test_snd import spawn_ready

    spawn_ready(iso, "idle41")
    r = iso.run("prompts", "--json", "--local", check=0)
    assert json.loads(r.stdout) == []
    assert iso.run("prompts", "--bogus", check=None).returncode == EXIT_USAGE


@pytest.mark.integration
def test_prm_42_an_agent_cannot_answer_even_claiming_to_be_the_human(iso):
    from test_snd import spawn_ready

    target, uuid = spawn_ready(iso, "target42")
    agent, _ = spawn_ready(iso, "agent42")
    words = [target, "--hash", "0" * 16, "--keys", "Enter"]
    r = iso.run_in(agent, "answer", "--from", "oldhuman", *words, env=HUMAN, check=None)
    assert r.returncode == EXIT_BLOCKED and "refused" in r.stderr
    r = iso.run("answer", *words, env={**HUMAN, "CLAUDECODE": "1"}, check=None)
    assert r.returncode == EXIT_BLOCKED and "agent runtime" in r.stderr
    assert [x for x in iso.dummy_received(uuid) if x["text"] == ""] == []


@pytest.mark.integration
def test_prm_43_a_bare_human_with_a_stale_hash_gets_rc3(iso, answer_caller):
    from test_snd import spawn_ready

    target, _ = spawn_ready(iso, "target43")
    r = run_here(
        iso, "answer", target, "--hash", "0" * 16, "--keys", "Enter", env=HUMAN, check=None
    )
    assert r.returncode == EXIT_FAILED and "changed" in r.stderr
    assert "nothing was sent" in r.stderr


@pytest.mark.integration
def test_prm_44_a_remote_answer_is_one_guarded_hop(iso, answer_caller):
    env = {"CCT_SSH": iso.ssh_recorder(), **HUMAN, "CCT_SEND_DEVICE": "iphone"}
    r = run_here(
        iso, "answer", "somehost:agent", "--hash", "h", "--keys", "Esc,y", env=env, check=0
    )
    (argv,) = iso.ssh_argv_lines()
    line = argv[-1]
    assert "grep -q '\"answer-prompts\"'" in line and "exit 1" in line
    assert "cct answer --from oldhuman@" in line and "--hash h --keys Esc,y -- agent" in line
    assert "CCT_ROUTED=1" in line and "CCT_SEND_DEVICE=iphone" in line
    r = run_here(
        iso,
        "answer",
        "somehost:agent",
        "--hash",
        "h",
        "--keys",
        "y",
        env={"CCT_SSH": iso.ssh_recorder(exit_code=255), **HUMAN},
        check=EXIT_FAILED,
    )
    assert "nothing was pressed" in r.stderr
    r = run_here(
        iso,
        "answer",
        "somehost:agent",
        "--hash",
        "h",
        "--keys",
        "y",
        env={"CCT_SSH": iso.ssh_recorder(exit_code=1), **HUMAN},
        check=1,
    )
    # an old peer's refusal is passed through (rc 1, not EXIT_FAILED)


@pytest.mark.integration
def test_prm_45_prompts_fan_out_over_the_relay_with_the_feature_guard(iso):
    os.makedirs(iso.cfg.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cfg.cct_dir, "hosts"), "w") as fh:
        fh.write("farhost\n")
    reply = json.dumps([{"name": "far", "kind": "trust", "screen_hash": "abc"}])
    env = {"CCT_SSH": iso.ssh_recorder(stdout=reply)}
    r = iso.run("prompts", "--json", env=env, check=0)
    (row,) = json.loads(r.stdout)
    assert (row["name"], row["host"]) == ("far", "farhost")
    (argv,) = iso.ssh_argv_lines()
    line = argv[-1]
    assert "grep -q '\"answer-prompts\"'" in line and "cct prompts --json --local" in line
    # an old peer: refused, reported on stderr, the local result still printed
    env = {"CCT_SSH": iso.ssh_recorder(exit_code=1)}
    r = iso.run("prompts", "--json", env=env, check=0)
    assert json.loads(r.stdout) == [] and "host farhost" in r.stderr


def test_prm_33_the_live_question_answers_by_navigation_and_the_free_row():
    d = det("claude", SCREENS["real-question"])
    assert [o["n"] for o in d.options] == [1, 2, 3, 4, 5] and d.options[0]["selected"]
    assert promptcli.plan_pick(d, [3]) == ["Down", "Down", "Enter"]
    assert promptcli.plan_text(d) == (["Down", "Down", "Down"], ["Enter"])  # "Type something."


# ── the FORM catalog: captured panes (test/formpanes) read as kind + form + options + keys ───────
FORMPANES = os.path.join(os.path.dirname(__file__), "formpanes")


def pane(name):
    with open(os.path.join(FORMPANES, name)) as fh:
        return "".join(ln for ln in fh if not ln.startswith("# "))


FORM_CASES = [
    # file, engine, kind, form, option count, selected row label prefix
    ("claude-ask-single.txt", "claude", "question", "single-select", 4, "React"),
    ("claude-ask-multi.txt", "claude", "question", "multi-select", 4, "Auth"),
    ("claude-ask-free-text.txt", "claude", "question", "free-text", 1, "Type something"),
    ("claude-ask-multi-tab.txt", "claude", "question", "multi-tab", 4, "The 4 shared"),
    ("claude-permission.txt", "claude", "permission", "permission", 3, "Yes"),
    ("claude-permission-countdown.txt", "claude", "permission", "permission", 2, "Yes"),
    ("claude-plan-approval.txt", "claude", "plan-approval", "plan-approval", 3, "Yes, and"),
    ("claude-model-picker.txt", "claude", "model-picker", "model-picker", 3, "Default"),
    ("claude-trust.txt", "claude", "trust", "trust", 2, "Yes, I trust"),
    ("claude-usage-limit.txt", "claude", "usage-limit", "usage-limit", 2, "Stop and wait"),
    ("codex-rate-limit.txt", "codex", "rate-limit", "rate-limit", 2, "Switch to"),
]


@pytest.mark.parametrize(("fname", "eng", "kind", "form", "n", "sel"), FORM_CASES)
def test_prm_50_every_form_pane_names_its_kind_form_options_and_keys(
    fname, eng, kind, form, n, sel
):
    d = det(eng, pane(fname))
    assert (d.kind, d.form, len(d.options)) == (kind, form, n)
    assert next(o["label"] for o in d.options if o["selected"]).startswith(sel)
    assert d.keys == prompts.FORMS[form] and d.as_dict()["form"] == form
    assert d.question  # the question text is read for every form


def test_prm_58_a_wrapped_codex_option_label_is_read_whole():
    # live 80-column capture (0.179.0): option 2 wraps over three rows, after a `/` and a `-`
    cmd = (
        "touch /home/user/some-very-long-directory-name/another-long-directory-name/"
        "build-output-artifacts.txt"
    )
    d = det("codex", pane("codex-exec-approval-wrapped.txt"))
    assert [o["label"] for o in d.options] == [
        "Yes, proceed (y)",
        f"Yes, and don't ask again for commands that start with `{cmd}` (p)",
        "No, and tell Codex what to do differently (esc)",
    ]


def test_prm_59_only_codex_rows_under_an_option_label_are_joined_to_it():
    screen = (
        "  Would you like to run the following command?\n"
        "› 1. Yes, proceed and run a command with a dash -\n"
        "     then words (y)\n"
        "  2. No (esc)\n"
        "  Press enter to confirm or esc to cancel\n"
    )
    assert [o["label"] for o in det("codex", screen).options] == [
        "Yes, proceed and run a command with a dash - then words (y)",
        "No (esc)",
    ]
    # claude hangs a DESCRIPTION under an option: that stays its own row
    assert "     then words (y)" in prompts.screen_rows("claude", screen)


def test_prm_51_resume_picker_pane_and_plain_rows_have_no_options_but_a_form():
    d = det("claude", pane("claude-resume-picker.txt"))
    assert (d.kind, d.form) == ("resume-picker", "resume-picker")


def test_prm_57_the_countdown_permission_variant_reads_options_not_chrome():
    # P0 2026-12-21: claude's dangerous-removal dialog (the auto-block countdown, the scrolled
    # "↑ N more lines", the "tab to amend" footer) read as a permission with Yes / No options
    d = det("claude", pane("claude-permission-countdown.txt"))
    assert [(o["n"], o["label"], o["selected"]) for o in d.options] == [
        (1, "Yes", True),
        (2, "No", False),
    ]
    assert d.question.endswith("Do you want to proceed?")
    # the countdown is chrome: never an option, never part of the question
    assert "1:41" not in d.question and "automatically block" not in d.question
    assert all("block this request" not in o["label"] for o in d.options)
    # the scrolled-command row is context, the footer is chrome: neither is an option
    assert "↑ 9 more lines" in d.question and "tab to amend" not in d.question
    assert all("more lines" not in o["label"] for o in d.options)
    assert all("esc to cancel" not in o["label"] for o in d.options)
    assert promptcli.plan_pick(d, [1]) == ["Enter"]
    assert promptcli.plan_pick(d, [2]) == ["Down", "Enter"]


def test_prm_58_a_boxed_dialog_is_unboxed_a_boxquote_is_not():
    # claude's newer dialogs sit in a "│ ... │" box: the border is chrome. A transcript row
    # claude boxquotes carries its bar on the left only: that is content and stays.
    raw = pane("claude-permission-countdown.txt")
    boxed = "\n".join(
        ("│ " + ln).ljust(76).rstrip() + " │" if ln.strip() else ln for ln in raw.splitlines()
    )
    d = det("claude", boxed)
    assert d.kind == "permission" and [o["label"] for o in d.options] == ["Yes", "No"]
    assert d.question == det("claude", raw).question
    assert prompts.screen_hash(prompts.screen_rows("claude", boxed)) == prompts.screen_hash(
        prompts.screen_rows("claude", raw)
    )  # the border is not part of the identity: both panes are the same screen
    quoted = "│ The final run had just started when you asked.\n" + raw
    assert prompts.screen_rows("claude", quoted)[0].startswith("│")  # left-only bar: kept


def test_prm_59_a_ticking_countdown_is_the_same_screen_to_answer(cfg, capsys):
    # the countdown ticks a digit a second; a hash read seconds earlier still answers (a
    # stale-hash refusal would make the countdown dialog unanswerable from the dash)
    raw = pane("claude-permission-countdown.txt")
    tm = FakeTmux({"w": raw}, act={"w": 1})
    (row,) = promptcli.scan(cfg, FakeWorld(tm))
    assert row["kind"] == "permission" and row["options"][1]["label"] == "No"
    tm.panes["w"] = raw.replace("in 1:41", "in 1:39")  # two seconds later
    tm.after["w"] = " ❯ \n"  # the dialog went away once the pick landed
    assert answer(cfg, tm, ["w", "--hash", row["screen_hash"], "--pick", "2"]) == 0
    assert tm.keys == ["Down", "Enter"]
    assert "sent; the screen changed" in capsys.readouterr().err


def plain_raw(raw):
    return raw.replace("\x1b[7m", "").replace("\x1b[27m", "")


def test_prm_52_multi_tab_reads_the_tab_strip_the_active_tab_and_the_question():
    raw = pane("claude-ask-multi-tab.txt")
    d = det("claude", raw)
    assert d.tabs == ["Ask", "Demo scope", "Sample use", "Submit"]
    assert d.tab == "Demo scope"  # reverse video marks it
    assert d.question.startswith("I have sample data for only 2 of 9")
    assert d.question.endswith("never committed.")
    assert "Ask" not in d.question.split()[:1]  # the tab strip is not part of the question
    plain = det("claude", plain_raw(raw))
    assert plain.tab is None and plain.form == "multi-tab"  # a plain capture: tab unknown
    other = det("claude", plain_raw(raw).replace("Esc to cancel", "\x1b[7mEsc to cancel\x1b[27m"))
    assert other.tab is None  # reverse video on something that is not a tab


def test_prm_53_a_form_is_never_a_draft():
    from cct import engines

    for fname, eng, *_ in FORM_CASES:
        if eng == "claude":
            assert engines.input_line_text("claude", pane(fname)) is None, fname


def test_prm_54_non_forms_carry_no_form_name():
    d = det("claude", SCREENS["yesno"])
    assert (d.form, d.question, d.tabs, d.keys) == ("", "", [], "")
    assert det("claude", SCREENS["choice"]).form == ""


def test_prm_56_the_row_that_takes_typed_text_is_flagged_free_for_the_ui():
    d = det("claude", pane("claude-ask-multi-tab.txt"))
    assert [o.get("free", False) for o in d.options] == [False, False, False, True]
    assert d.as_dict()["options"][3]["free"] is True
    perm = det("claude", pane("claude-permission.txt")).options  # "No, and tell..." too
    assert [o.get("free", False) for o in perm] == [False, False, True]


# ── the bench-org exception: a non-human caller may answer ONLY a throwaway agent of cct-bench ────
class BenchWorld(FakeWorld):
    def __init__(self, tmux, fleet="cct-bench-forms-b"):
        super().__init__(tmux)
        self.fleet = fleet

    def mapping(self, name):
        return {"engine": "claude", "fleet": self.fleet} if self.fleet else {"engine": "claude"}


def _bench_env(monkeypatch, cfg, *, org="cct-bench", kind="bench", ttl=True, name="w"):
    from cct import orgs
    from cct import ttl as ttl_mod

    monkeypatch.setattr(modelswitch, "_not_human", lambda c, w: "this process runs under an agent")
    monkeypatch.setattr(orgs, "org_of_fleet", lambda c, f: org)
    monkeypatch.setattr(orgs, "fleet_links", lambda c: ({}, {"cct-bench-forms-b": kind}))
    path = os.path.join(cfg.cct_dir, "ttl", f"{name}.json")
    monkeypatch.setattr(ttl_mod, "record_path", lambda c, n: path)
    if ttl:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write("{}")


def _try(cfg, world, tm, target="w"):
    argv = [target, "--hash", hash_of(SCREENS["perm"]), "--pick", "1"]
    return promptcli.run_answer(cfg, world, argv)


def test_prm_60_an_agent_may_answer_a_throwaway_agent_of_the_bench_org_and_it_is_logged(
    cfg, monkeypatch
):
    _bench_env(monkeypatch, cfg)
    tm = FakeTmux({"w": SCREENS["perm"]})
    assert _try(cfg, BenchWorld(tm), tm) == 0 and tm.keys == ["Enter"]
    (row,) = audit(cfg)
    assert row["via"] == "bench-org exception" and row["name"] == "w"


@pytest.mark.parametrize(
    "case", ["other-org", "not-bench-kind", "no-ttl", "no-fleet", "remote", "not-live"]
)
def test_prm_61_everything_else_stays_human_only(cfg, monkeypatch, case):
    kw = {
        "other-org": {"org": "cct"},
        "not-bench-kind": {"kind": ""},
        "no-ttl": {"ttl": False},
    }.get(case, {})
    _bench_env(monkeypatch, cfg, **kw)
    tm = FakeTmux({"w": SCREENS["perm"]})
    world = BenchWorld(tm, fleet="" if case == "no-fleet" else "cct-bench-forms-b")
    target = {"remote": "host:w", "not-live": "ghost"}.get(case, "w")
    with pytest.raises(CctError) as e:
        _try(cfg, world, tm, target)
    assert e.value.exit_code == EXIT_BLOCKED and "refused" in str(e.value)
    assert tm.keys == [] and not os.path.exists(os.path.join(cfg.cct_dir, "answers.jsonl"))


def test_prm_62_a_client_claim_never_opens_the_exception(cfg, monkeypatch):
    """--from oldhuman, a fleet label in the env, a bench-looking name: none of it is read."""
    _bench_env(monkeypatch, cfg, org="cct", ttl=False)
    monkeypatch.setenv("CCT_FLEET", "cct-bench-forms-b")
    tm = FakeTmux({"cct-bench-w": SCREENS["perm"]})
    argv = ["cct-bench-w", "--hash", hash_of(SCREENS["perm"]), "--pick", "1", "--from", "oldhuman"]
    with pytest.raises(CctError, match="this process runs under an agent"):
        promptcli.run_answer(cfg, BenchWorld(tm), argv)
    assert tm.keys == []


def test_prm_55_the_bare_submit_row_of_a_real_multi_select_is_an_option_and_the_last_stop():
    d = det("claude", pane("claude-ask-multi-submit.txt"))
    assert (d.kind, d.form, d.multi) == ("question", "multi-select", True)
    assert [o["label"] for o in d.options][-2:] == ["Type something else", "Submit"]
    assert d.options[-1]["n"] == 5 and d.options[-1]["selected"] is False
    # check A and C, walk down to Submit, Enter (the screen the live bench agent showed)
    keys = ["Space", "Down", "Down", "Space", "Down", "Down", "Enter"]
    assert promptcli.plan_pick(d, [1, 3]) == keys
    # a bare "Submit" under the cursor is the selected option
    on_submit = (
        pane("claude-ask-multi-submit.txt")
        .replace("❯ 1.", "  1.")
        .replace("   Submit", " ❯ Submit")
    )
    assert [o["selected"] for o in det("claude", on_submit).options][-1] is True


# ── vibe: the open approval comes from the journal, the answer is its own digit key ──────────
VIBE_FIX = os.path.join(os.path.dirname(__file__), "fixtures", "vibe-store")
VSID = "44444444-5555-6666-7777-888888888888"  # Vibe 3.2.3 record shapes: registered, then resolved


class VibeWorld(FakeWorld):
    def mapping(self, name):
        return {"engine": "vibe", "uuid": VSID}


def vibe_answer(cfg, world, argv):
    orig = promptcli.modelswitch._not_human
    promptcli.modelswitch._not_human = lambda c, w: ""
    try:
        return promptcli.run_answer(cfg, world, argv)
    finally:
        promptcli.modelswitch._not_human = orig


def _vibe_home(tmp_path, *, resolved=False):
    import shutil

    d = tmp_path / ".vibe" / "logs" / "session" / "unified" / VSID
    shutil.copytree(os.path.join(VIBE_FIX, VSID), d)
    jf = d / "journal" / "0000000000000001.jsonl"
    lines = jf.read_text().splitlines()
    jf.write_text("\n".join(lines if resolved else lines[:1]) + "\n")
    return jf, lines[1]


def test_prm_50_a_vibe_dialog_is_read_from_the_journal_and_answered_by_its_digit(
    cfg, tmp_path, capsys
):
    jf, resolving = _vibe_home(tmp_path)
    cfg.home = str(tmp_path)
    pane = real("vibe-approval.txt")

    class Tmux(FakeTmux):
        def send_key(self, name, key):
            # vibe appends the resolving record the moment the dialog is answered
            jf.write_text(jf.read_text() + resolving + "\n")
            return super().send_key(name, key)

    tm = Tmux({"v": pane}, act={"v": 1})
    world = VibeWorld(tm)
    rows = promptcli.scan(cfg, world)
    assert [(r["name"], r["kind"], r["callback"]) for r in rows] == [
        ("v", "permission", "approval-call_9-3089852b")
    ]
    assert [(o["n"], o["label"], o["key"]) for o in rows[0]["options"]] == [
        (1, "approve", "1"),
        (2, "approve_for_session", "2"),
        (3, "approve_permanently", "3"),
        (4, "deny", "4"),
    ]
    assert rows[0]["question"] == "file_system.bash: touch cct-probe.txt"
    vibe_answer(cfg, world, ["v", "--hash", rows[0]["screen_hash"], "--pick", "1"])
    assert tm.keys == ["1"]  # the digit, no Down/Enter navigation
    assert "journal resolved the approval: approve" in capsys.readouterr().err


def test_prm_51_an_unanswered_dialog_is_said_plainly_and_a_closed_one_is_not_listed(
    cfg, tmp_path, capsys
):
    _vibe_home(tmp_path)
    cfg.home = str(tmp_path)
    pane = real("vibe-approval.txt")
    tm = FakeTmux({"v": pane}, act={"v": 1})
    world = VibeWorld(tm)
    det = promptcli._detect(cfg, world, "v", "vibe", pane)
    vibe_answer(cfg, world, ["v", "--hash", det.screen_hash, "--pick", "4"])
    assert tm.keys == ["4"]
    assert "journal has NOT resolved the approval yet" in capsys.readouterr().err
    # once the journal closes it, the pane text alone is not an approval (it is not trusted)
    _vibe_home(tmp_path / "b", resolved=True)
    cfg.home = str(tmp_path / "b")
    assert promptcli._detect(cfg, world, "v", "vibe", pane) is None


def test_prm_52_the_pick_shortcut_is_only_for_options_that_carry_one(cfg):
    keyed = prompts.vibe_detect(
        {"id": "x", "tool": "t", "command": "c", "choices": ["approve", "deny"]}, "a\nb"
    )
    assert promptcli.plan_pick(keyed, [2]) == ["2"]
    assert (
        "callback" in keyed.as_dict()
        and "callback" not in prompts.detect("claude", SCREENS["perm"]).as_dict()
    )
    plain = prompts.detect("claude", SCREENS["perm"])
    assert promptcli.plan_pick(plain, [2])[-1] == "Enter"  # arrow navigation, unchanged


def _down_hop(calls, plan):
    def hop(c, host):
        calls.append(host)
        v = plan[host]
        if isinstance(v, Exception):
            raise v
        return types.SimpleNamespace(returncode=v[0], stdout=v[1], stderr=v[2])

    return hop


def test_prm_33_down_host_skipped_then_retried_answering_host_never(cfg, monkeypatch):
    from cct import remote

    cfg.env = {}
    clock = [1000.0]
    monkeypatch.setattr(promptcli.time, "time", lambda: clock[0])
    monkeypatch.setattr(remote, "list_hosts", lambda c: ["dead", "ssh255", "old", "ok"])
    monkeypatch.setattr(promptcli, "scan", lambda c, w: [])
    calls: list[str] = []
    plan = {
        "dead": CctError("cct: timed out"),
        "ssh255": (255, "", "ssh: connect: Connection timed out\n"),
        "old": (3, "", "refused: old"),
        "ok": (0, json.dumps([{"name": "a"}]), ""),
    }
    monkeypatch.setattr(remote, "prompts_hop", _down_hop(calls, plan))
    rows, warns = promptcli.fleet(cfg, None, local=False)
    assert sorted(calls) == ["dead", "ok", "old", "ssh255"] and [r["name"] for r in rows] == ["a"]
    assert "cct prompts: host dead: unreachable: cct: timed out" in warns
    assert "cct prompts: host ssh255: unreachable: ssh: connect: Connection timed out" in warns
    # in the window: only answering hosts are asked again; dead ones are reported, not missing
    calls.clear()
    clock[0] += 100
    rows, warns = promptcli.fleet(cfg, None, local=False)
    assert sorted(calls) == ["ok", "old"]
    assert "cct prompts: host dead: unreachable (skipped, retry in 201s)" in warns
    assert any("host ssh255: unreachable (skipped" in w for w in warns)
    # after the window: one retry; still down -> skipped again from the new stamp
    calls.clear()
    clock[0] += 201
    promptcli.fleet(cfg, None, local=False)
    assert sorted(calls) == ["dead", "ok", "old", "ssh255"]
    calls.clear()
    clock[0] += 1
    promptcli.fleet(cfg, None, local=False)
    assert sorted(calls) == ["ok", "old"]
    # the host comes back: retried after the window, answers, and is forgotten
    plan["dead"] = (0, "[]", "")
    calls.clear()
    clock[0] += 400
    _, warns = promptcli.fleet(cfg, None, local=False)
    assert "dead" in calls and not any("host dead" in w for w in warns)
    assert "dead" not in promptcli._down_load(cfg)


def test_prm_34_down_cache_tolerates_garbage_and_unwritable_dir(cfg, tmp_path):
    import os

    os.makedirs(cfg.cct_dir)
    with open(promptcli._down_path(cfg), "w") as fh:
        fh.write("[1]")
    assert promptcli._down_load(cfg) == {}
    with open(promptcli._down_path(cfg), "w") as fh:
        fh.write("{bad")
    assert promptcli._down_load(cfg) == {}
    with open(promptcli._down_path(cfg), "w") as fh:
        fh.write('{"a": 5, "b": "x"}')
    assert promptcli._down_load(cfg) == {"a": 5.0}
    cfg.cct_dir = str(tmp_path / "file")
    (tmp_path / "file").write_text("x")  # a FILE where the dir should be: the write fails quietly
    promptcli._down_save(cfg, {"a": 1.0})
    cfg.env = {"CCT_PROMPTS_DOWN_S": "7"}
    assert promptcli._down_s(cfg) == 7.0


# ── opencode permission modal (PR: clean summary + the 3 choices as buttons) ──────────────────────
# REAL captures, opencode 1.19.6 (loopback fake model); the .ansi ones carry the highlight (the
# selected choice sits on its own SGR background, measured: Right/Left WRAP round the 3 choices).
# opencode-perm-sel0/1/2.ansi have no header line: throwaway captures from that same fake model.
def oc_ansi(n):
    here = os.path.dirname(__file__)
    with open(os.path.join(here, "fixtures", f"opencode-perm-sel{n}.ansi")) as fh:
        return fh.read()


def oc_det(n):
    esc = oc_ansi(n)
    return prompts.detect("opencode", esc, esc=esc)


def test_prm_oc_01_the_modal_is_a_clean_summary_plus_three_choices():
    d = prompts.detect("opencode", real("opencode-approval.txt"))
    assert (d.kind, d.form, d.axis) == ("permission", "permission", "h")
    assert [(o["n"], o["label"]) for o in d.options] == [
        (1, "Allow once"),
        (2, "Allow always"),
        (3, "Reject"),
    ]
    assert d.question == "Shell command:\n$ touch cct-dialog-probe.txt"
    assert d.tail == d.question + "\nAllow once  Allow always  Reject"
    assert not any(t in d.tail + d.question for t in ("┃", "ctrl+f", "⇆", "fullscreen"))
    assert "Left/Right" in d.keys
    assert not any(o["selected"] for o in d.options)  # a plain capture carries no colour


@pytest.mark.parametrize("sel", [0, 1, 2])
def test_prm_oc_02_the_highlighted_choice_is_read_off_the_colour(sel):
    assert [o["selected"] for o in oc_det(sel).options] == [i == sel for i in range(3)]


def test_prm_oc_03_pick_walks_the_wrapping_row_the_short_way():
    for cur, to, keys in (
        (0, 1, ["Right"]),
        (0, 2, ["Left"]),  # wraps: one Left from the first is the last
        (1, 0, ["Left"]),
        (1, 2, ["Right"]),
        (2, 0, ["Right"]),  # wraps the other way
        (2, 1, ["Left"]),
        (0, 0, []),
    ):
        assert promptcli.plan_pick(oc_det(cur), [to + 1]) == [*keys, "Enter"]


def test_prm_oc_04_an_unreadable_highlight_is_never_guessed():
    d = prompts.detect("opencode", real("opencode-approval.txt"))
    with pytest.raises(CctError, match="cannot tell which choice is highlighted"):
        promptcli.plan_pick(d, [1])


def test_prm_oc_05_an_odd_modal_gets_a_clean_summary_and_no_buttons():
    pane = (
        "  ┃  △ Permission required\n  ┃    # Edit file\n  ┃  /tmp/x/a.py\n"
        "  ┃   Maybe   Later        ctrl+f fullscreen\n"
    )
    d = prompts.detect("opencode", pane)
    assert (d.kind, d.options, d.form, d.axis, d.keys) == ("permission", [], "", "", "")
    assert d.question == "Edit file:\n/tmp/x/a.py\nMaybe   Later"
    assert "┃" not in d.question and "ctrl+f" not in d.tail
    bare = prompts.detect("opencode", "  ┃  Permission required\n")
    assert (bare.question, bare.options) == ("", [])


def test_prm_oc_06_no_dialog_no_prompt():
    assert prompts.detect("opencode", "  ┃  hello\n  ┃  build · model\n") is None
    assert prompts.opencode_detect(["just text"]) is None


def test_prm_oc_07_highlight_parser_edges():
    lab = ["Allow once", "Allow always", "Reject"]
    assert prompts._oc_selected(None, lab) is None
    assert prompts._oc_selected("no labels here\nAllow once only", lab) is None
    # all three on one background: nobody stands out
    flat = "\x1b[48;5;9mAllow once Allow always Reject"
    assert prompts._oc_selected(flat, lab) is None
    two = "\x1b[48;5;9mA\x1b[48;5;1mB"  # two labels cannot name an odd one out
    assert prompts._oc_selected(two, ["A", "B"]) is None
    # every SGR spelling of a background: 4x, 10x, truecolour, reset, 38 (foreground, skipped)
    line = "\x1b[41mAllow once\x1b[0m \x1b[44mAllow always\x1b[49m \x1b[38;5;3;1mReject"
    assert prompts._oc_selected(line, lab) is None  # three different backgrounds: no single odd one
    assert prompts._sgr_bg("48;2;1;2;3", None) == "48;2;1;2;3"
    assert prompts._sgr_bg("48;5;7;1", None) == "48;5;7"
    assert prompts._sgr_bg("38;2;1;2;3;42", None) == "42"
    assert prompts._sgr_bg("101", "x") == "101"
    assert prompts._sgr_bg("", "x") is None and prompts._sgr_bg("49", "x") is None
    assert prompts._sgr_bg("1;3", "x") == "x"
    odd = "\x1b[41mAllow once \x1b[42mAllow always \x1b[41mReject"
    assert prompts._oc_selected(odd, lab) == 1


def test_prm_oc_08_scan_reads_the_highlight_from_the_colour_capture(cfg):
    tm = FakeTmux({"oc": oc_ansi(1)}, act={"oc": 1})
    tm.esc = {"oc": oc_ansi(1)}
    (row,) = promptcli.scan(cfg, FakeWorld(tm, {"oc": "opencode"}))
    assert [o["selected"] for o in row["options"]] == [False, True, False]
    assert row["question"].startswith("Shell command")


def test_prm_oc_09_a_human_pick_presses_the_keys_and_a_non_human_is_refused(cfg):
    plain = prompts.tail_rows(oc_ansi(2))
    tm = FakeTmux({"oc": oc_ansi(2)})
    tm.esc = {"oc": oc_ansi(2)}
    argv = ["oc", "--hash", prompts.screen_hash(plain), "--pick", "1", "--from", "oldhuman"]
    assert answer(cfg, tm, argv, {"oc": "opencode"}) == 0
    assert tm.keys == ["Right", "Enter"]  # Reject -> (wrap) Allow once
    tm2 = FakeTmux({"oc": oc_ansi(0)})
    tm2.esc = {"oc": oc_ansi(0)}
    argv2 = ["oc", "--hash", prompts.screen_hash(prompts.tail_rows(oc_ansi(0))), "--pick", "3"]
    old = modelswitch._not_human
    modelswitch._not_human = lambda c, w: "this process runs under an agent"
    try:
        with pytest.raises(CctError) as e:
            promptcli.run_answer(cfg, FakeWorld(tm2, {"oc": "opencode"}), argv2)
    finally:
        modelswitch._not_human = old
    assert e.value.exit_code == EXIT_BLOCKED and tm2.keys == []


@pytest.mark.parametrize(
    ("fname", "kind", "end"),
    [
        ("codex-exec-approval-live.txt", "exec-approval", "'return a + b'))\""),
        ("codex-patch-approval-live.txt", "patch-approval", "/home/user/Agent/cct/e2e-cx/calc.py"),
    ],
)
def test_prm_58_a_codex_approval_question_is_the_dialog_not_the_chat_above_it(fname, kind, end):
    # measured live on codex 0.179.0: the dash showed the whole conversation tail as the question
    d = det("codex", pane(fname))
    assert d.kind == kind and len(d.options) == 3
    assert d.question.startswith("Would you like to ") and d.question.endswith(end)
    assert "[from " not in d.question


def test_prm_59_a_codex_approval_without_its_question_line_keeps_what_is_above():
    d = det("codex", "Run it?\nAllow command?\n\n\u203a 1. Yes, proceed (y)\n  2. No (esc)\n")
    assert d.kind == "exec-approval" and d.question == "Run it? Allow command?"


# ── P0 2026-12-23: a reply that names the resume picker is not the resume picker ─────────────────
_RULE_LINE = "─" * 60
_PROSE = "● Resume session is one of two ways:\n  1. cct restart keeps it\n  2. a fork copies it\n"
_LONE = "● The dialog was the old one.\n  Resume session\n  1. first\n  2. second\n"


@pytest.mark.parametrize(
    "said", [_PROSE, _LONE, _LONE.replace("  Resume session", "Resume session")]
)
@pytest.mark.parametrize(
    "composer",
    [
        f"{_RULE_LINE}\n❯ \n{_RULE_LINE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n",
        f"{_RULE_LINE}\n❯ \n{_RULE_LINE}\n  ? for shortcuts\n",
        f"{_RULE_LINE}\n❯ a half typed line\n{_RULE_LINE}\n  ? for shortcuts\n",
        f"{_RULE_LINE}\n❯ a half typed line\n{_RULE_LINE}\n  ⏵⏵ accept edits on\n",
    ],
    ids=["empty-mode", "empty-plain", "draft-plain", "draft-mode"],
)
def test_prm_90_a_reply_that_names_the_resume_picker_is_not_a_form(said, composer):
    assert det("claude", said + composer) is None
    assert engines.form_open("claude", said + composer) == ""


def test_prm_91_the_real_picker_is_still_a_form_and_an_unsure_one_is_held():
    picker = pane("claude-resume-picker.txt")
    numbered = picker.replace("❯ fix", "❯ 1. fix").replace("   add", "   2. add")
    for shape in (picker, f"{_RULE_LINE}\n{picker}"):
        assert det("claude", shape).kind == "resume-picker"
    named = picker.replace("fix the login bug", "resume session bug")
    assert det("claude", named).kind == "resume-picker"  # a listed chat may carry the words
    for shape in (numbered, _PROSE + picker):  # numbered rows on screen: held as such a form
        assert engines.form_open("claude", shape)
    no_footer = "Resume Session\n ❯ fix the login bug\n   add dark mode\n"
    assert det("claude", no_footer).kind == "resume-picker"  # no composer either: hold
    assert engines.form_open("claude", "Resume Session\n  loading\n") == ""  # no list on screen
