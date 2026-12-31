#!/usr/bin/env python3
"""Fixture tests for the live-state classifier (pure functions). Run: python3 tests/test_state.py

Every case lists where its fixture came from (REAL capture, verbatim session capture, or SYNTHETIC) in the
fixture file's first line. Each case must be able to fail: the last block mutates the table and expects red.
"""
import _bootstrap  # isolate the host profile/DB before importing the app
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import app  # noqa: E402

FX = os.path.join(HERE, "fixtures")


def pane(name):
    with open(os.path.join(FX, name)) as fh:
        return "".join(l for l in fh if not l.startswith("# "))


def ansi_row(name):
    with open(os.path.join(FX, name)) as fh:
        return fh.read().rstrip("\n")


QUIET = {"age": 900.0, "last": "assistant", "growing": False}
FRESH = {"age": 3.0, "last": "user", "growing": True}

# (fixture, engine, tx, idle_s, expected state, expected sub, substring that must appear in detail+text)
CASES = [
    ("claude-working.txt", "claude", FRESH, None, "working", "", "spinner row"),
    ("claude-working.txt", "claude", QUIET, None, "working", "", "NO transcript write for 15 min"),
    # footer busy marker alone is NOT working: a background task keeps it painted at an idle prompt
    ("claude-idle-busy-footer-no-shells.txt", "claude", QUIET, None, "idle", "bg tasks", "background task is alive"),
    ("claude-idle-busy-footer-one-shell.txt", "claude", QUIET, None, "idle", "bg tasks", "1 shell"),
    ("claude-idle-busy-footer-one-shell.txt", "claude", FRESH, None, "working", "", "transcript written 3s ago"),
    ("claude-idle-busy-footer-one-shell.txt", "claude", None, None, "idle", "bg tasks", "no transcript to confirm"),
    ("claude-idle-two-shells.txt", "claude", QUIET, 300, "idle", "bg tasks", "2 shells"),
    ("claude-idle-after-turn.txt", "claude", QUIET, 300, "idle", "", "no output for 5 min"),
    ("claude-idle.txt", "claude", None, 600, "idle", "", "no output for 10 min"),
    ("claude-429.txt", "claude", None, None, "error", "rate limited", "Retrying in 11s"),
    ("claude-org-disabled.txt", "claude", None, None, "error", "org disabled", "organization has disabled"),
    ("claude-needs-login.txt", "claude", None, None, "error", "needs login", "login"),
    ("claude-trust-dialog.txt", "claude", None, None, "blocked", "", "2. No, exit"),
    ("codex-update-dialog.txt", "codex", None, None, "blocked", "", "Skip until next version"),
    ("codex-trust-dialog.txt", "codex", None, None, "blocked", "", "Do you trust the contents"),
    ("codex-hooks-dialog.txt", "codex", None, None, "blocked", "", "Continue without trusting"),
    ("agy-trust-dialog.txt", "agy", None, None, "blocked", "", "Do you trust the contents of this project"),
    ("codex-working.txt", "codex", None, None, "working", "", "busy marker"),
    # gemini (REAL captures, Gemini CLI 0.70.0): the turn row is ABOVE the composer, and the status header below it is not a draft
    ("gemini-idle.txt", "gemini", None, 600, "idle", "", "no output for 10 min"),
    ("gemini-busy.txt", "gemini", None, None, "working", "", "busy marker"),
    ("gemini-auth-chooser.txt", "gemini", None, None, "blocked", "", "Use Enter to select"),
    # pi (REAL captures, pi 1.6.0): the footer is the bottom row idle AND busy; the turn row is the editor's top rule with a spinner frame
    ("pi-idle.txt", "pi", None, 600, "idle", "", "no output for 10 min"),
    ("pi-done.txt", "pi", None, 600, "idle", "", "no output for 10 min"),
    ("pi-busy.txt", "pi", None, None, "working", "", "busy marker"),
    # qwen (REAL captures, Qwen Code 0.28.4): placeholder composer; the turn row sits above its top rule; an approval dialog has no composer
    ("qwen-idle.txt", "qwen", None, 600, "idle", "", "no output for 10 min"),
    ("qwen-done.txt", "qwen", None, 600, "idle", "", "no output for 10 min"),
    ("qwen-busy.txt", "qwen", None, None, "working", "", "busy marker"),
    ("qwen-approval.txt", "qwen", None, None, "blocked", "", "allow once"),
    # crush (REAL captures, Crush 0.102.0): the composer placeholder follows the state, the footer carries 'esc cancel' while busy
    ("crush-idle.txt", "crush", None, 600, "idle", "", "no output for 10 min"),
    ("crush-done.txt", "crush", None, 600, "idle", "", "no output for 10 min"),
    ("crush-busy.txt", "crush", None, None, "working", "", "busy marker"),
    # goose (REAL captures, goose 1.60.2): placeholder composer; the spinner row exists only before the first token
    ("goose-idle.txt", "goose", None, 600, "idle", "", "no output for 10 min"),
    ("goose-done.txt", "goose", None, 600, "idle", "", "no output for 10 min"),
    ("goose-busy.txt", "goose", None, None, "working", "", "busy marker"),
    ("goose-telemetry.txt", "goose", None, None, "blocked", "", "usage data"),
    # aider (REAL captures, aider 0.86.2): bare '>' prompt; the spinner row exists only before the first token; a (Y)es/(N)o question has no prompt
    ("aider-idle.txt", "aider", None, 600, "idle", "", "no output for 10 min"),
    ("aider-done.txt", "aider", None, 600, "idle", "", "no output for 10 min"),
    ("aider-busy.txt", "aider", None, None, "working", "", "busy marker"),
    ("aider-dialog.txt", "aider", None, None, "blocked", "", "(Y)es/(N)o"),
    # tool-permission dialogs (REAL captures): each must read blocked, and the answered screens must not
    ("gemini-approval.txt", "gemini", None, None, "blocked", "", "Allow execution of"),
    ("crush-approval.txt", "crush", None, None, "blocked", "", "Allow for Session Deny"),
    ("crush-approval-wide.txt", "crush", None, None, "blocked", "", "Allow for Session Deny"),
    ("goose-approval.txt", "goose", None, None, "blocked", "", "Goose would like"),
    ("goose-approval-answered.txt", "goose", None, 600, "idle", "", "no output for 10 min"),
    ("aider-approval.txt", "aider", None, None, "blocked", "", "(Y)es/(N)o"),
    ("aider-approval-answered.txt", "aider", None, 600, "idle", "", "no output for 10 min"),
    # vibe (REAL captures, Vibe 3.2.3, loopback model): bare '>' row; the turn row above it; the permission dialog
    ("vibe-done.txt", "vibe", None, 600, "idle", "", "no output for 10 min"),
    ("vibe-busy.txt", "vibe", None, None, "working", "", "busy marker"),
    ("vibe-approval.txt", "vibe", None, None, "blocked", "", "Permission for the"),
    ("opencode-approval.txt", "opencode", None, None, "blocked", "", "Permission required"),
    # opencode 1.19.6 (REAL captures; table mirrors cct's, see test_state_parity.py): busy = `esc interrupt` row (the `• OpenCode` badge is
    # in EVERY footer), idle = ready footer, and every question/permission stage/modal reads blocked, not unknown
    ("opencode-idle.txt", "opencode", None, 600, "idle", "", "no output for 10 min"),
    ("opencode-busy.txt", "opencode", None, None, "working", "", "busy marker"),
    ("opencode-busy-esc-armed.txt", "opencode", None, None, "working", "", "busy marker"),
    ("opencode-question-single.txt", "opencode", None, None, "blocked", "", "enter submit"),
    ("opencode-question-multi.txt", "opencode", None, None, "blocked", "", "enter toggle"),
    ("opencode-question-tabs.txt", "opencode", None, None, "blocked", "", "esc dismiss"),
    ("opencode-perm-always.txt", "opencode", None, None, "blocked", "", "until OpenCode is restarted"),
    ("opencode-perm-always-star.txt", "opencode", None, None, "blocked", "", "until OpenCode is restarted"),
    ("opencode-perm-reject-sub.txt", "opencode", None, None, "blocked", "", "what to do differently"),
    ("opencode-modal-models.txt", "opencode", None, None, "blocked", "", "Select model"),
    ("opencode-modal-update.txt", "opencode", None, None, "blocked", "", "Update available"),
    ("opencode-cell-idle.txt", "opencode", None, 600, "idle", "", "no output for 10 min"),
    ("opencode-idle-wrapped-footer.txt", "opencode", None, 600, "idle", "", "no output for 10 min"),  # 80 columns: footer wrapped over two rows
    # codex: the startup dialogs; the busy and idle (hint) cases are above and in the input-line block
    ("codex-idle.txt", "codex", None, None, "idle", "", "prompt ready"),
    # opencode home screen (REAL capture): the box paints the engine's own placeholder, so it is NOT a draft
    ("opencode-home.txt", "opencode", None, 600, "idle", "", "no output for 10 min"),
    ("unknown-shape.txt", "claude", None, None, "unknown", "", "resolving workspace"),
]

# S4 draft guard: the composer fixtures this slice adds live in the CCT tree (test/fixtures), where cct's own
# tests read them, because the engines they pin are the ones `cct send` types into. The dash must read the same
# panes the same way: the engine's placeholder is IDLE, a human's half-typed text is input-busy (protected), and
# nothing about a dialog is a draft. (fixture, engine, expected state, expected sub, needle in detail+text)
ROOT_FX = os.path.join(os.path.dirname(HERE), "..", "test", "fixtures")


def rpane(name):
    with open(os.path.join(ROOT_FX, name)) as fh:
        return "".join(l for l in fh if not l.startswith("# "))


def rrow(name, glyph):
    """The ONE escape-coded prompt row the poller hands over (app.py picks the row with the glyph)."""
    with open(os.path.join(ROOT_FX, name)) as fh:
        return next(r for r in reversed(fh.read().splitlines()) if glyph in r)


ROOT_CASES = [
    ("codex-hint.txt", "codex", "idle", "", "prompt ready"),
    ("codex-draft.txt", "codex", "input-busy", "draft or hint?", "draft vs engine hint"),
    ("codex-draft-numbered.txt", "codex", "input-busy", "draft or hint?", "draft vs engine hint"),
    ("opencode-draft.txt", "opencode", "input-busy", "draft or hint?", "draft vs engine hint"),
]


def run():
    bad = 0
    for fx, eng, tx, idle, st, sub, needle in CASES:
        r = app.classify_pane(eng, pane(fx), None, tx, idle)
        blob = r["detail"] + " " + r["text"]
        ok = r["state"] == st and r["sub"] == sub and needle in blob
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {fx:28} {eng:6} -> {r['state']:10} {r['sub']:14} | {r['detail'][:80]}")
        if not ok:
            print(f"     expected {st}/{sub} containing {needle!r}")
    for fx, eng, st, sub, needle in ROOT_CASES:  # S4: the composer fixtures in the cct tree
        r = app.classify_pane(eng, rpane(fx))
        ok = r["state"] == st and r["sub"] == sub and needle in r["detail"] + " " + r["text"]
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {fx:28} {eng:6} -> {r['state']:10} {r['sub']:14} | {r['detail'][:80]}")
        if not ok:
            print(f"     expected {st}/{sub} containing {needle!r}")

    # input line: dim = engine hint, non-dim = draft, no escapes = undecidable (never guess)
    cl_rows = pane("claude-idle.txt").splitlines()
    typed = "\n".join(cl_rows[:-1] + ["❯ example engine hint"])  # idle pane with text on the prompt row
    hint = ansi_row("claude-hint-prompt-row.ansi")
    draft = hint.replace("\x1b[2m", "\x1b[0m")  # same row, dim removed => typed text
    cx_rows = pane("codex-idle.txt")
    cx_typed = cx_rows if "Ask Codex" in cx_rows else cx_rows + "› Ask Codex to do anything\n"
    cx_hint = ansi_row("codex-idle-prompt-row.ansi")
    io = [
        ("claude dim hint -> idle/hint", app.classify_pane("claude", typed, hint), "idle", "hint"),
        ("claude typed (non-dim) -> input-busy/draft", app.classify_pane("claude", typed, draft), "input-busy", "draft"),
        ("claude text, no escapes -> undecidable, never guessed", app.classify_pane("claude", typed, None), "input-busy", "draft or hint?"),
        ("codex dim hint -> idle/hint", app.classify_pane("codex", cx_typed, cx_hint), "idle", "hint"),
        ("claude empty input -> idle", app.classify_pane("claude", pane("claude-idle.txt")), "idle", ""),
        # S4: the same text-only codex pane, but with the poller's escape-coded row: the DIM placeholder is a hint
        ("codex placeholder, escapes -> idle/hint", app.classify_pane("codex", rpane("codex-hint.txt"), rrow("codex-hint.ansi", "\u203a")), "idle", "hint"),
        # ... and the same row with the escapes of a half-typed draft is protected, never called idle
        ("codex draft, escapes -> input-busy/draft", app.classify_pane("codex", rpane("codex-draft.txt"), rrow("codex-draft.ansi", "\u203a")), "input-busy", "draft"),
    ]
    for label, r, st, sub in io:
        ok = r["state"] == st and r["sub"] == sub
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {label:56} -> {r['state']}/{r['sub']}")
    r = app.classify_pane("claude", typed, None)
    ok = r["need_ansi"] is True
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} undecidable text asks the poller for an ANSI capture (need_ansi={r['need_ansi']})")

    # prose about a state above the prompt must not trip it (per-row, bottom-up)
    filler = "\n".join(f"  line {n} of an earlier answer" for n in range(10))
    prose = "The agent said: 1. Yes I will continue, and the API Error: handling is fine\n" + filler + "\n" + pane("claude-idle.txt")
    r = app.classify_pane("claude", prose)
    ok = r["state"] == "idle"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} dialog/error words in old prose (more than 8 rows above the bottom) do not trip (got {r['state']})")
    near = "API Error: handling is fine\n" + pane("claude-idle.txt")
    print(f"info KNOWN LIMIT: the same phrase within the last 8 rows reads {app.classify_pane('claude', near)['state']!r} (same as cct's own classify; tooltip shows the matched row)")

    # S9 (SYNTHETIC frames): a model-call retry mid-turn is working/retrying; the same row left after the turn is history
    foot = "\u203a Ask Codex to do anything\n  gpt-5.5 medium \u00b7 ~/p\n"
    work = "\u25e6 Working (3s \u2022 esc to interrupt) \u00b7 1 background terminal running\n"
    cx_re = "\u2022 Reconnecting... 2/5 (12s \u2022 esc to interrupt)\n" + foot
    cx_drop = "\u26a0 stream disconnected - retrying turn (1/5 in 200ms)\u2026\n" + work + foot
    cx_old = "\u26a0 stream disconnected - retrying turn (1/5 in 200ms)\u2026\nDone.\n" + foot
    box = "  earlier answer\n\n  \u2503\n  \u2503  Build \u00b7 m\n  \u2579\u2580\u2580\u2580\n"
    bar = "   \u2b1d\u2b1d\u25a0\u25a0\u25a0\u25a0  {}esc interrupt      tab agents  ctrl+p commands\n"
    oc_re = box + bar.format("Rate limited [retrying in 5s attempt #2]  ")
    for label, eng, text, st, sub in (
        ("codex reconnecting", "codex", cx_re, "working", "retrying"),
        ("codex dropped stream", "codex", cx_drop, "working", "retrying"),
        ("codex retry row after the turn", "codex", cx_old, "idle", ""),
        ("opencode retry quoting a rate limit", "opencode", oc_re, "working", "retrying"),
        ("opencode plain turn", "opencode", box + bar.format(""), "working", ""),
    ):
        r = app.classify_pane(eng, text)
        ok = (r["state"], r["sub"]) == (st, sub)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} S9 {label:40} -> {r['state']}/{r['sub']}")

    # S9 live strip: each engine's turn row is "the spinner"; the opencode composer box is not output
    saved_cap = app._capture
    for name, eng, text, spin, tail in (
        ("cxbot", "codex", work + foot, work.strip(), ["gpt-5.5 medium \u00b7 ~/p"]),
        ("ocbot", "opencode", oc_re, "\u2b1d\u2b1d\u25a0\u25a0\u25a0\u25a0 Rate limited [retrying in 5s attempt #2] esc interrupt", ["earlier answer"]),
        ("ocnew", "opencode", "plain row\n", None, ["plain row"]),
        ("octop", "opencode", "  \u2503  Build\n  \u2579\u2580\n", None, []),
    ):
        app._capture = lambda n, ansi=False, text=text: text
        got = app.live_tail(name, eng)
        rep = app.live_reply_extract(text, eng, name)
        ok = (got["spinner"], got["tail"], rep["spinner"], rep["working"]) == (spin, tail, spin, spin is not None)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} S9 live strip {name}: {got} | reply {rep['reply']!r}")
    app._capture = saved_cap

    # mutation: without the spinner pattern, a quiet-transcript pane with a spinner reads idle(bg) -> the spinner rule is load-bearing
    saved_sp = app.SPINNER
    app.SPINNER = __import__("re").compile(r"^never$")
    r = app.classify_pane("claude", pane("claude-working.txt"), None, QUIET, None)
    app.SPINNER = saved_sp
    ok = r["state"] != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: spinner pattern disabled + quiet transcript reads {r['state']!r}/{r['sub']!r} (must not be working)")

    # mutation check: with the dialog markers emptied the trust dialog must stop being 'blocked' (test can fail)
    saved = app.PHRASES["claude"]["dialog"]
    app.PHRASES["claude"]["dialog"] = []
    r = app.classify_pane("claude", pane("claude-trust-dialog.txt"))
    app.PHRASES["claude"]["dialog"] = saved
    ok = r["state"] != "blocked"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: emptying claude dialog markers turns the trust dialog {r['state']!r} (must not be blocked)")
    # mutation: without busy_above the gemini turn row (above the composer) is never consulted -> a busy pane must stop reading working
    saved_ba = app.PHRASES["gemini"]["busy_above"]
    app.PHRASES["gemini"]["busy_above"] = 0
    r = app.classify_pane("gemini", pane("gemini-busy.txt"))
    app.PHRASES["gemini"]["busy_above"] = saved_ba
    ok = r["state"] != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: gemini busy_above=0 reads the busy capture {r['state']!r} (must not be working)")
    # mutation: opencode's questions / always-allow stages / modals are told apart only by dialog_any + the modal title shape
    saved_da = app.PHRASES["opencode"]["dialog_any"]
    app.PHRASES["opencode"]["dialog_any"] = []
    r = app.classify_pane("opencode", pane("opencode-question-single.txt"))
    app.PHRASES["opencode"]["dialog_any"] = saved_da
    ok = r["state"] != "blocked"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: opencode dialog_any emptied reads the question {r['state']!r} (must not be blocked)")
    # mutation: the busy marker is what separates a running turn from the idle footer
    saved_b = app.PHRASES["opencode"]["busy"]
    app.PHRASES["opencode"]["busy"] = ["never"]
    r = app.classify_pane("opencode", pane("opencode-busy.txt"))
    app.PHRASES["opencode"]["busy"] = saved_b
    ok = r["state"] != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: opencode busy marker removed reads the busy capture {r['state']!r} (must not be working)")
    # mutation: with pi's turn row not looked for above the footer, the busy capture must stop reading working
    saved_ba = app.PHRASES["pi"]["busy_above"]
    app.PHRASES["pi"]["busy_above"] = 0
    r = app.classify_pane("pi", pane("pi-busy.txt"))
    app.PHRASES["pi"]["busy_above"] = saved_ba
    ok = r["state"] != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: pi busy_above=0 reads the busy capture {r['state']!r} (must not be working)")
    # mutation: with qwen's turn row not looked for above the composer, the busy capture must stop reading working
    saved_ba = app.PHRASES["qwen"]["busy_above"]
    app.PHRASES["qwen"]["busy_above"] = 0
    r = app.classify_pane("qwen", pane("qwen-busy.txt"))
    app.PHRASES["qwen"]["busy_above"] = saved_ba
    ok = r["state"] != "working"
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} mutation: qwen busy_above=0 reads the busy capture {r['state']!r} (must not be working)")
    print("\nFAILED:", bad) if bad else print("\nall passed")
    return bad


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
