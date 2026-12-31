#!/usr/bin/env python3
"""LIVE form micro-tests: a throwaway Haiku agent produces each input form on request, and the whole
chain is proven on the real thing: capture the pane -> `prompts.detect` names the kind and form ->
answer through the dash chat-button path (`dash/app.py answer_prompt`, the `/api/answer-prompt` handler)
-> the agent reports what it received -> a `cct send` queued while the form was open is delivered.

ON DEMAND, before a release. NOT part of the gate, NOT collected by pytest (no test_ prefix). One case =
one short Haiku turn (the agent is reused, so a run is 6 turns and one session start); it prints the
token total it read from the agent's own transcript. Run it pinned:

    taskset -c 4-7,12-15 nice -n 10 python3 bench/live_forms.py [--detect-only] [case ...]

The answer step goes through `cct answer`, which refuses any process under an agent session EXCEPT
for a throwaway agent of the `cct-bench` org (a bench sub-fleet + a live TTL, decided server-side;
every such answer is logged with via="bench-org exception"). So this runs unattended from an agent
session; a real agent can still only be answered by the human.

Cases: ask-single ask-multi ask-multi-tab ask-free-text permission plan-approval. Rate-limit, model and
resume pickers and the trust folder cannot be produced on request: they are fixtures only
(test/formpanes). The bench org is `cct-bench` (fleets cct-bench-forms / cct-bench-forms-b); the agent
is killed by its exact name at the end, even when a case fails.
"""

# ruff: noqa: ANN001, ANN201, D103, D205, E501, EXE001, PLW1510, PT018, S101, SIM115  (on-demand live harness, not shipped)
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cct import prompts  # noqa: E402
from cct.config import Config  # noqa: E402
from cct.tmuxctl import Tmux  # noqa: E402

NAME = f"formtest-{os.getpid()}"  # a fresh name per run: never resumes an old session
FLEET = "cct-bench-forms"
WAIT_FORM_S = 120
WAIT_REPLY_S = 120
DETECT_ONLY = False  # --detect-only: produce + detect each form, close it with Esc, do not answer

ASK = "Use the AskUserQuestion tool right now. "
# (case, prompt, expected form, number of tabs, answer steps, the reply the agent must give)
# answer step: {"picks": [..]} or {"text": ".."}; a multi-tab form takes one step per screen.
CASES = [
    (
        "ask-single",
        ASK + "ONE question 'Pick a color?' (header 'Color'), options Red and Blue, single select. "
        "Then reply with exactly GOT:<label chosen>.",
        "single-select",
        0,
        [{"picks": [2]}],
        "GOT:Blue",
    ),
    (
        "ask-multi",
        ASK
        + "ONE question 'Pick letters?' (header 'Letters'), multiSelect true, options A, B and C. "
        "Then reply with exactly GOT:<labels chosen, comma separated, no spaces>.",
        "multi-select",
        0,
        [{"picks": [1, 3]}],
        "GOT:A,C",
    ),
    (
        "ask-multi-tab",
        ASK
        + "TWO questions in one call: 'Pick a color?' (header 'Color', options Red and Blue) and "
        "'Pick a size?' (header 'Size', options Big and Small). Then reply with exactly "
        "GOT:<color>/<size>.",
        "multi-tab",
        4,
        [{"picks": [2]}, {"picks": [1]}, {"picks": [1]}],
        "GOT:Blue/Big",
    ),
    (
        "ask-free-text",
        ASK
        + "ONE question 'Pick a color?' (header 'Color'), options Red and Blue. Then reply with "
        "exactly GOT:<the answer, as typed>.",
        "single-select",
        0,
        [{"text": "purple"}],
        "GOT:purple",
    ),
    (
        "permission",
        "Use the Write tool to create the file {marker} containing x. Then reply with exactly GOT:done.",
        "permission",
        0,
        [{"picks": [1]}],
        "GOT:done",
    ),
    (
        "plan-approval",
        "Make a one-step plan 'create nothing' and call the ExitPlanMode tool. Then reply with "
        "exactly GOT:planned.",
        "plan-approval",
        0,
        [{"picks": [2]}],
        "GOT:planned",
    ),
]

# every `cct` this run starts (spawn, send, answer, the dash handler's) is THIS checkout's: the suite
# proves the code about to ship, and nothing is installed anywhere
os.environ["PATH"] = os.path.join(ROOT, "bin") + os.pathsep + os.environ.get("PATH", "")
tmux = Tmux(Config.from_env())
log: list[str] = []


def say(msg: str) -> None:
    print(msg, flush=True)
    log.append(msg)


def pane() -> str:
    return tmux.capture_pane(NAME)


def cct(*argv: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["cct", *argv], capture_output=True, text=True, timeout=timeout)


def wait(pred, secs: float, what: str):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(1.0)
    raise AssertionError(f"timed out after {secs:.0f}s waiting for {what}\n{pane()[-800:]}")


# The bench agent starts in bypass mode (`cct yolo forever`), where no permission dialog and no plan
# mode exist. Shift+Tab on ITS OWN throwaway pane cycles the mode: the footer says where it stands.
MODES = {"permission": "default", "plan-approval": "plan"}
_FOOTER = {
    "bypass": "bypass permissions on",
    "accept": "accept edits on",
    "plan": "plan mode on",
    "auto": "auto mode on",
}


def mode_now() -> str:
    text = pane().lower()
    named = next((k for k, v in _FOOTER.items() if v in text), "")
    return named or ("default" if "? for shortcuts" in text else "unknown")


def set_mode(want: str | None) -> None:
    if want is None:
        return
    for _ in range(6):
        if mode_now() == want:
            return
        tmux.send_key(NAME, "BTab")
        time.sleep(1.0)
    raise AssertionError(f"could not reach mode {want}; footer says {mode_now()}")


def answer(step: dict, d: prompts.Detected) -> None:
    """The chat-button path: the dash handler runs `cct answer` as the human."""
    sys.path.insert(0, os.path.join(ROOT, "dash"))
    import app as dash_app

    # importing the dash puts ~/.local/bin (the deployed cct) first: put the checkout back in front
    os.environ["PATH"] = os.path.join(ROOT, "bin") + os.pathsep + os.environ.get("PATH", "")

    req = {"name": NAME, "hash": d.screen_hash, **step}
    code, res = dash_app.answer_prompt(req, True)
    assert code == 200 and res.get("ok"), f"answer_prompt {step}: {code} {res}"


def run_case(case) -> None:
    name, prompt, form, ntabs, steps, reply = case
    marker = os.path.join(tempfile.gettempdir(), f"live-forms-{os.getpid()}-{name}")
    prompt = prompt.format(marker=marker)
    set_mode(MODES.get(name))
    t0 = time.monotonic()
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(prompt)
    r = cct("send", "--file", fh.name, NAME)
    assert r.returncode in (0, 9), f"send of the prompt rc {r.returncode}: {r.stderr[-200:]}"
    d = wait(lambda: prompts.detect("claude", pane()), WAIT_FORM_S, "the form")
    assert d.form == form, f"form {d.form!r} != {form!r} (kind {d.kind})"
    assert len(d.tabs) == ntabs, f"tabs {d.tabs}\n{pane()[-900:]}"
    assert d.question, "no question read"
    say(f"  {name}: detected kind={d.kind} form={d.form} options={len(d.options)} tabs={d.tabs}")
    if DETECT_ONLY:  # a shell that is not a bare human cannot answer (cct refuses it by design)
        tmux.send_key(NAME, "Escape")
        wait(lambda: prompts.detect("claude", pane()) is None, 30, "the form to close")
        say(f"  {name}: DETECTED ({time.monotonic() - t0:.0f}s; answer path skipped)")
        return
    # a send queued while the form is open must arrive once it is answered
    a, b = 6, 7 + len(name) % 3
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as pf:
        pf.write(f"Reply with the word PONG followed by the digits of {a}*{b}, nothing else.")
    ping = subprocess.Popen(
        ["cct", "send", "--file", pf.name, NAME], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    for step in steps:
        d = prompts.detect("claude", pane())
        assert d is not None, "the form went away before the last step"
        answer(step, d)
        time.sleep(2.0)
    wait(lambda: reply in pane(), WAIT_REPLY_S, f"the agent's reply {reply!r}")
    if name == "permission":
        assert os.path.exists(marker), "the approved command did not run"
        os.unlink(marker)
    rc = ping.wait(timeout=WAIT_REPLY_S)
    if rc == 2:  # blocked while the dialog was up (nothing sent): the dash queue sends it again
        rc = subprocess.run(
            ["cct", "send", "--file", pf.name, NAME], capture_output=True
        ).returncode
    assert rc in (0, 5, 9), f"queued send rc {rc}"  # 5: unconfirmed; the pane is the proof
    wait(lambda: f"PONG{a * b}" in pane(), WAIT_REPLY_S, "the queued send's answer")
    say(f"  {name}: PASS in {time.monotonic() - t0:.0f}s (answer received, queued send delivered)")


def tokens(cwd: str) -> str:
    """Total tokens the agent's transcript recorded (input + cache + output), or why not."""
    total, turns = 0, 0
    for path in glob.glob(
        os.path.expanduser(
            f"~/.claude/projects/*{os.path.basename(cwd).replace('_', '-')}*/*.jsonl"
        )
    ):
        for line in open(path, errors="replace"):
            try:
                u = json.loads(line).get("message", {}).get("usage") or {}
            except ValueError:
                continue
            if u:
                turns += 1
                total += sum(
                    int(v) for k, v in u.items() if k.endswith("tokens") and isinstance(v, int)
                )
    if not turns:
        return "token total not readable (no transcript found)"
    return f"{total} tokens over {turns} model calls"


ORG, SUB = "cct-bench", "cct-bench-forms-b"


def org_up() -> None:
    """The throwaway bench org + its fleet + the bench sub-fleet `--bench` spawns land in."""
    cct(
        "org",
        "add",
        ORG,
        "--mission",
        "throwaway live form micro-tests (Haiku); removed after a run",
    )
    cct("org", "add-fleet", ORG, FLEET)
    cct("org", "add-fleet", ORG, SUB, "--parent", FLEET, "--kind", "bench")


def org_down() -> None:
    """Remove them again by exact name (fleets first); never anything else."""
    cct("org", "remove-fleet", SUB)
    cct("org", "remove-fleet", FLEET)
    cct("org", "rm", ORG)


def main(argv: list[str]) -> int:
    globals()["DETECT_ONLY"] = "--detect-only" in argv
    argv = [a for a in argv if a != "--detect-only"]
    want = set(argv) or {c[0] for c in CASES}
    cwd = tempfile.mkdtemp(prefix="live-forms-")
    t0 = time.monotonic()
    org_up()
    sp = cct(
        NAME, "--bench", "--fleet", FLEET, "--engine", "claude", "-m", "haiku", "--ttl", "45m",
        "--detach", "--cwd", cwd, "--brief", "Reply with exactly: READY",
    )  # fmt: skip
    if sp.returncode:
        say(f"spawn failed rc {sp.returncode}: {sp.stderr[-300:]}")
        org_down()
        return 1
    failed = 0
    try:
        wait(lambda: "READY" in pane() and prompts.detect("claude", pane()) is None, 120, "READY")
        for case in CASES:
            if case[0] not in want:
                continue
            try:
                run_case(case)
            except (AssertionError, subprocess.SubprocessError) as e:
                failed += 1
                say(f"  {case[0]}: FAIL {str(e)[:600]}")
                d = prompts.detect("claude", pane())
                if d:  # leave the agent usable for the next case
                    tmux.send_key(NAME, "Escape")
                    time.sleep(2.0)
        say(f"RESULT: {len(want) - failed}/{len(want)} passed, {time.monotonic() - t0:.0f}s wall")
        say(f"COST: {len(want) + 1} short Haiku turns (one READY + one per case); {tokens(cwd)}")
    finally:
        cct("kill", NAME)
        cct("archive", NAME)
        org_down()
        shutil.rmtree(cwd, ignore_errors=True)  # the empty dir this run made, nothing else
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
