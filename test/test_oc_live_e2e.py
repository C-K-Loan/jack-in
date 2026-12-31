# ruff: noqa: E501
"""LIVE, opt-in, END TO END: the real `cct` driving the INSTALLED opencode against the fake provider.

Skipped unless `CCT_LIVE_OC=1` (needs `opencode` and `tmux`, a quiet box: load under 25). No network and no
model: test/oc_fake_provider.py is loopback-only and scripts each turn. Omitted from the coverage floor like
the other opt-in files (pyproject omit, named in test_qa). Run (one at a time, at nice 19):

    CCT_LIVE_OC=1 flock -o <repo>/reviews/.lanes-prepush.lock nice -n 19 \\
        python -m pytest test/test_oc_live_e2e.py

Each case spawns ONE agent through `cct <name> --detach --new --engine opencode` in the sandbox of the
`iso` fixture (own tmux socket, own HOME), then uses only the real paths: `cct send`, `cct prompts`,
`cct answer` (the command the dash buttons run) and `cct <name> --detach` (revive). Raw tmux keys are
used ONLY to close a dialog the way a human at the terminal would. The provider log is the proof of
what opencode was actually asked: a message that was typed but not sent, or sent twice, shows there.
"""

import json
import os
import re
import shutil
import time

import oc_live_harness as lh
import pytest
from conftest import wait_for

LIVE = os.environ.get("CCT_LIVE_OC") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not LIVE or not shutil.which("opencode") or not shutil.which("tmux"),
        reason="CCT_LIVE_OC=1 (needs opencode + tmux): boots a real opencode against a loopback fake model",
    ),
]
BOOT = 60.0
READY = "ctrl+p commands"  # the engine's own ready marker (a one-agent footer)


class Agent:
    """One cct-spawned opencode agent on the fake provider, with the helpers the cases share."""

    def __init__(self, iso, fake, name):
        self.iso, self.fake, self.name = iso, fake, name

    def screen(self):
        return self.iso.pane_text(self.name)

    def wait(self, needle, timeout=40, gone=False):
        def seen():
            s = self.screen()
            return (bool(needle.search(s)) if hasattr(needle, "search") else needle in s) != gone

        return wait_for(
            seen,
            timeout=timeout,
            desc=f"{needle!r} {'gone from' if gone else 'on'} the pane",
            diag=self.screen,
        )

    def send(self, text, *flags, timeout=90):
        return self.iso.run(
            "send",
            *flags,
            "--",
            self.name,
            text,
            env={
                "CCT_SEND_ORIGIN": "cct-test-sender",
                "CCT_SEND_SETTLE_TIMEOUT": "60",
                "CCT_SEND_TOTAL_TIMEOUT": str(int(timeout)),
            },
            timeout=timeout + 15,
        )

    def asked(self, token):
        """The model requests whose newest user text carries `token`: what opencode really sent."""
        return [r for r in self.fake.requests() if token in r["last_user"] and r["tools"]]

    def wait_idle(self, timeout=60):
        self.wait("esc interrupt", timeout, gone=True)

    def prompts(self):
        """`cct prompts <name>` as the dash reads it: the open form (kind, hash, options) or None."""

        def rows():
            r = self.iso.run("prompts", "--json", timeout=30)
            return [x for x in json.loads(r.stdout or "[]") if x["name"] == self.name]

        try:  # a form counts as asked only once the pane has been quiet a moment
            return wait_for(
                rows, timeout=20, interval=1.0, desc="cct prompts row", diag=self.screen
            )[0]
        except (AssertionError, TimeoutError):
            return None

    def answer(self, *flags):
        """The human answer path: `cct answer` with the hash of the screen just read (what the dash sends)."""
        form = self.prompts()
        assert form, f"no form to answer; screen:\n{self.screen()}"
        # an OPENCODE_* variable in the environment marks the caller as an agent runtime (refused rc 2):
        # the human's shell has none, so the oc config vars leave the env for this one call
        kept = {k: self.iso.env.pop(k) for k in list(self.iso.env) if k.startswith("OPENCODE_")}
        try:
            r = self.iso.run_as_human(
                "answer", "--hash", form["screen_hash"], *flags, "--", self.name, timeout=60
            )
        finally:
            self.iso.env.update(kept)
        return form, r


@pytest.fixture
def oc(iso):
    if not lh.quiet_box():
        pytest.skip(
            f"box busy (load {lh.load1():.0f} >= {lh.MAX_LOAD:.0f}): a live run would spin opencode"
        )
    fake = lh.Fake()
    fake.serve()
    iso.env.update(
        {k: v for k, v in fake.env.items() if k.startswith(("OPENCODE_", "HTTP", "NO_PROXY"))}
    )
    iso.env["CCT_READY_TIMEOUT"] = str(int(BOOT))
    name = iso.name("oc")
    keys = os.path.join(iso.cct_dir, "keys")  # opencode agents need a fleet key file: a fake one
    os.makedirs(keys, exist_ok=True)
    with open(os.path.join(keys, "fake.key"), "w") as fh:
        fh.write("sk-or-fake-not-a-key\n")
    os.chmod(os.path.join(keys, "fake.key"), 0o600)
    try:
        r = iso.run(
            name,
            "--detach",
            "--new",
            "--engine",
            "opencode",
            "--fleet",
            "fake",
            "--cwd",
            str(fake.proj),
            timeout=BOOT + 30,
        )
        assert r.returncode == 0, r.stderr
        a = Agent(iso, fake, name)
        a.wait(READY, BOOT)
        yield a
    finally:
        iso.tmux("kill-server")
        fake.stop()


def _human_keys(oc, *keys, literal=False):
    """Keys typed at the pane the way a person at the terminal would (only to open or close a dialog)."""
    for i, k in enumerate(keys):
        if i:
            time.sleep(0.7)  # opencode repaints between keys
        oc.iso.tmux("send-keys", "-t", f"={oc.name}:", *(["-l"] if literal else []), k)


def _open_always(oc):
    oc.send("BASH go")
    oc.wait("Allow once")
    _human_keys(oc, "Right")
    time.sleep(0.7)
    _human_keys(oc, "Enter")
    oc.wait("Always allow")


def _open_sub_reject(oc):
    oc.send("SUB go")
    oc.wait("Allow once", 60)
    _human_keys(oc, "Right", "Right", "Enter")
    oc.wait("what to do differently")


def _open_modal(oc):
    _human_keys(oc, "/models", literal=True)
    time.sleep(1)
    _human_keys(oc, "Enter")
    oc.wait("Select model")


def _open_via_send(word, needle, timeout=40):
    def open_(oc):
        oc.send(f"{word} go")
        oc.wait(needle, timeout)

    return open_


# (id, open it, a word that proves it is on screen, keys that close it)
DIALOGS = [
    ("question", _open_via_send("Q1", "Which colour"), "Which colour", ("Escape",)),
    ("permission", _open_via_send("BASH", "Allow once"), "Allow once", ("Escape",)),
    (
        "always-confirm",
        _open_always,
        "Always allow",
        ("Right", "Enter", "Escape"),
    ),  # Cancel returns to the permission; Escape rejects it
    ("subagent-reject-textarea", _open_sub_reject, "what to do differently", ("Enter",)),
    ("modal-overlay", _open_modal, "Select model", ("Escape",)),
]


def test_send_to_idle_pane_lands_exactly_once(oc):
    r = oc.send("hello idle-token-1")
    assert r.returncode == 0, r.stderr
    oc.wait("fake reply", 40)
    assert len(oc.asked("idle-token-1")) == 1
    assert oc.screen().count("idle-token-1") == 1


def test_send_to_busy_pane_queues_and_lands_after_the_turn_once(oc):
    assert oc.send("NAP go").returncode == 0
    oc.wait("esc interrupt", 30)
    r = oc.send("after-nap-token-2")
    assert r.returncode == 0, r.stdout + r.stderr
    oc.wait("fake reply", 60)
    nap, late = oc.asked("NAP go"), oc.asked("after-nap-token-2")
    assert len(nap) == 1 and len(late) == 1
    assert late[0]["t"] >= nap[0]["t"] + lh_nap_seconds() - 2, (
        "the second message ran INSIDE the first turn"
    )
    assert oc.screen().count("after-nap-token-2") == 1


def lh_nap_seconds():
    import oc_fake_provider

    return oc_fake_provider.NAP_SECONDS


@pytest.mark.parametrize(
    ("opener", "seen", "close"), [d[1:] for d in DIALOGS], ids=[d[0] for d in DIALOGS]
)
def test_send_during_a_dialog_is_held_and_lands_after_it_closes(oc, opener, seen, close):
    token = "held-token-" + re.sub(r"\W", "", seen)[:8]
    opener(oc)
    shot = oc.screen()
    r = oc.send(token, timeout=30)
    assert r.returncode == 2, f"expected blocked rc 2, got {r.returncode}: {r.stdout}{r.stderr}"
    assert "NOT typed" in r.stderr + r.stdout
    assert token not in oc.screen() and oc.asked(token) == [], (
        "the held message was typed into the dialog"
    )
    still = oc.screen()
    assert seen in still and _calm(still) == _calm(shot), "the held send disturbed the dialog"
    _human_keys(oc, *close)
    oc.wait(seen, 20, gone=True)
    oc.wait_idle(90)
    assert oc.prompts() is None, "the dialog did not close:\n" + oc.screen()
    r = oc.send(token, timeout=60)  # the dialog is closed: the same message now goes through
    assert r.returncode == 0, r.stderr
    wait_for(
        lambda: oc.asked(token),
        timeout=30,
        desc="the held message reaching the model",
        diag=oc.screen,
    )
    assert len(oc.asked(token)) == 1


def _calm(screen):
    """A screen with its spinner frames flattened (a subagent row keeps turning behind its dialog)."""
    return re.sub("[\u2800-\u28ff]", "*", screen)


def _after_answer(oc, needle=None, *, tool_ran=False):
    oc.wait_idle()
    if needle:
        assert needle in oc.screen(), oc.screen()
    if tool_ran:
        assert (oc.fake.proj / "fake-probe.txt").exists(), (
            "the tool never ran: the turn did not continue"
        )
    oc.wait("fake reply", 30)


def test_answer_question_single_choice_continues_the_turn(oc):
    oc.send("Q1 go")
    oc.wait("Which colour")
    form, r = oc.answer("--pick", "2")
    assert r.returncode == 0, r.stdout
    assert form["kind"] == "opencode-question"
    _after_answer(oc, "Blue")


def test_answer_question_multi_choice_continues_the_turn(oc):
    oc.send("QM go")
    oc.wait("fake toppings")
    form, r = oc.answer("--pick", "1", "--pick", "2")
    assert r.returncode == 0, r.stdout
    assert form["multi"]
    _after_answer(oc, "Olives")


def test_answer_permission_once_runs_the_tool_and_continues(oc):
    oc.send("BASH go")
    oc.wait("Allow once")
    form, r = oc.answer("--pick", "1")
    assert r.returncode == 0, r.stdout
    assert form["kind"] == "permission"
    _after_answer(oc, tool_ran=True)


def test_answer_permission_always_goes_through_the_confirm_stage(oc):
    oc.send("BASH go")
    oc.wait("Allow once")
    form, r = oc.answer("--pick", "2")
    assert r.returncode == 0, r.stdout
    oc.wait("Always allow")  # the second stage is its own form, the human confirms it
    form, r = oc.answer("--pick", "1")
    assert form["kind"] == "permission-always"
    assert r.returncode == 0, r.stdout
    _after_answer(oc, tool_ran=True)


def test_answer_subagent_reject_with_text_continues_the_turn(oc):
    oc.send("SUB go")
    oc.wait("Allow once", 60)
    form, r = oc.answer("--pick", "3")
    assert r.returncode == 0, r.stdout
    oc.wait("what to do differently")
    form, r = oc.answer("--text", "use another way")
    assert form["kind"] == "permission-reject"
    assert r.returncode == 0, r.stdout
    oc.wait("what to do differently", 20, gone=True)
    oc.wait_idle(90)
    assert not (oc.fake.proj / "fake-probe.txt").exists(), "a rejected tool ran"


def test_revive_with_session_resumes_the_same_conversation(oc):
    oc.send("hello revive-token-5")
    oc.wait("fake reply", 40)
    oc.wait_idle()
    oc.iso.tmux("set-option", "-t", f"={oc.name}:", "remain-on-exit", "on")  # keep the exit screen
    _human_keys(oc, "/exit", literal=True)
    time.sleep(1)
    _human_keys(oc, "Enter")
    oc.wait(re.compile(r"opencode -s ses_\w+"), 30)
    sid = re.search(r"opencode -s (ses_\w+)", oc.screen()).group(1)
    r = oc.iso.run(oc.name, "--detach", timeout=120)
    assert r.returncode == 0, r.stderr
    assert f"resume {sid}" in r.stderr, r.stderr
    oc.wait("ctrl+p commands", 60)
    oc.wait("revive-token-5", 20)  # the same conversation, not a blank one
    assert oc.iso.read_mapping(oc.name)["uuid"] == sid
