#!/usr/bin/env python3
"""Two-classifier parity: every pane fixture goes through cct's `engines.classify` AND the dash's `classify_pane`, and the states must agree.

The dash keeps its own copy of the marker table (srv/config.py PHRASES, "mirrors cct's markers without importing cct"). That copy drifted for
opencode (a busy turn read idle, an idle cell read working, forms read unknown: 21 of 35 fixtures disagreed) and nothing noticed. This test is the
tie: it imports cct ONLY here (the dash itself still never does) and fails on any new disagreement.

KNOWN is the closed list of disagreements that remain. Each is either BENIGN (the dash lacks an input the poller adds later: the ANSI row, the
transcript, the clock; or the pane carries no decisive marker) or NOT INVESTIGATED (outside the opencode/codex slice that wrote this file). A stale entry
(the two now agree) fails too, so the list can only shrink. Add a fixture: it must agree, or be listed here with a reason.
Run: python3 tests/test_state_parity.py"""
import _bootstrap  # noqa: F401  isolate the host profile/DB before importing the app
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, ROOT)
import app  # noqa: E402
from cct import engines  # noqa: E402

# cct lifecycle state -> the dash state word it must read as
CCT_TO_DASH = {
    "cooking": "working",
    "idle": "idle",
    "idle_bg": "idle",
    "blocked": "blocked",
    "input_busy": "input-busy",
    "needs_login": "error",
    "usage_capped": "error",
    "rate_limited": "error",
}
BENIGN = "BENIGN"
TODO = "NOT INVESTIGATED (outside S1)"
# fixture -> (dash state, cct state, why)
KNOWN = {
    # no input box on screen: cct calls it idle, the dash has no decisive row and never guesses
    "opencode-exited.txt": ("unknown", "idle", BENIGN + ": exited shell, no composer row"),
    "opencode-nobox-unknown.txt": ("unknown", "idle", BENIGN + ": no input box and no form; the dash never guesses"),
    # (codex-idle / codex-busy-misread / opencode-home moved OUT of this list in S4: the dash now reads the
    # composer's own placeholder and the opencode box, so it agrees with cct on them without the ANSI row)
    # claude: the dash folds the transcript clock and time-gates errors differently from cct
    "claude-429.txt": ("error", "cooking", TODO),
    "claude-idle-busy-footer-no-shells.txt": ("idle", "cooking", TODO),
    "claude-org-disabled.txt": ("error", "idle", TODO),
    "claude-busy-footer-no-shells-apiretry-real.txt": ("idle", "cooking", TODO),
    "goose-stream.txt": ("unknown", "blocked", TODO),
    "vibe-live-form.txt": ("input-busy", "blocked", TODO),
    "vibe-signin.txt": ("input-busy", "blocked", TODO),
    "vibe-trust.txt": ("unknown", "blocked", TODO),
}


def pane(path):
    with open(path) as fh:
        return "".join(ln for ln in fh if not ln.startswith("# "))


def fixtures():
    seen = {}
    live = os.path.join(ROOT, "test", "fixtures", "codex_live", "*")  # one folder per codex version (make live-codex)
    for d in (os.path.join(HERE, "fixtures"), os.path.join(ROOT, "test", "fixtures"), live):
        for path in sorted(glob.glob(os.path.join(d, "*.txt"))):
            name = os.path.basename(path)
            eng = next((e for e in sorted(engines.ENGINES, key=len, reverse=True) if name.startswith(e + "-")), None)
            if eng and eng in app.PHRASES:
                seen.setdefault((name, eng), []).append(path)
    return seen


def run():
    bad, n, agree = 0, 0, 0
    used = set()
    for (name, eng), paths in sorted(fixtures().items()):
        for path in paths:
            n += 1
            text = pane(path)
            dash = app.classify_pane(eng, text)["state"]
            cct = engines.classify(eng, text)
            want = CCT_TO_DASH.get(cct, "?" + cct)
            if name in KNOWN:
                used.add(name)
                ok = (dash, cct) == KNOWN[name][:2]
                if not ok:
                    print(f"FAIL {name:48} {eng:8} listed as dash={KNOWN[name][0]} cct={KNOWN[name][1]}, now dash={dash} cct={cct}: update or drop the KNOWN entry")
            else:
                ok = dash == want
                agree += ok
                if not ok:
                    print(f"FAIL {name:48} {eng:8} dash={dash} but cct={cct} (= {want}): fix the dash table (srv/config.py PHRASES) or list it in KNOWN with a reason")
            bad += not ok
    for name in sorted(set(KNOWN) - used):
        bad += 1
        print(f"FAIL KNOWN lists {name}, which is not a fixture of a dash engine any more")
    # S9 retry frames (SYNTHETIC: no capture exists): both sides read a retrying turn as a running turn
    foot = "\u203a Ask Codex to do anything\n  gpt-5.5 medium \u00b7 ~/p\n"
    for eng, text in (
        ("codex", "\u2022 Reconnecting... 2/5 (12s \u2022 esc to interrupt)\n" + foot),
        ("opencode", "  \u2503  Build\n  \u2579\u2580\n  \u2b1d\u25a0  Rate limited [retrying in 5s attempt #2]  esc interrupt   ctrl+p commands\n"),
    ):
        d = app.classify_pane(eng, text)
        got = (d["state"], d["sub"], engines.classify(eng, text), engines.tail_kind(eng, text))
        ok = got == ("working", "retrying", "cooking", "retry")
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} retry parity {eng}: {got}")
    # the test can fail: a drifted table must turn it red
    saved = app.PHRASES["opencode"]["busy"]
    app.PHRASES["opencode"]["busy"] = ["• opencode"]  # the pre-fix marker: the version badge
    drift = app.classify_pane("opencode", pane(os.path.join(HERE, "fixtures", "opencode-busy.txt")))["state"]
    app.PHRASES["opencode"]["busy"] = saved
    ok = drift != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: the old opencode busy marker reads the busy capture {drift!r} (must not be working)")
    print(f"{'ok  ' if not bad else 'FAIL'} parity: {agree} of {n} fixture panes agree, {len(used)} listed in KNOWN")
    return bad


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
