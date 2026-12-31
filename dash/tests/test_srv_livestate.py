#!/usr/bin/env python3
"""srv.livestate (refactor slice S1): the pure pane classifier reaches every branch through app's re-exports.
Closes the 100% line+branch gap `make dash-cov` measures for dash/srv/livestate.py."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

import app
from srv import config, livestate

check("app re-exports classify_pane", app.classify_pane is livestate.classify_pane)
check("app re-exports PHRASES", app.PHRASES is config.PHRASES)
check("input_kind: no ansi row is undecidable", app.input_kind("claude", None), None)
check("input_kind: plain text after the last escape is a draft", app.input_kind("claude", "❯ \x1b[2mhint\x1b[0m typed"), "draft")
check("empty pane is unknown", app.classify_pane("claude", "")["detail"], "empty pane")
r = app.classify_pane("claude", "❯\nwrapped draft text\n")
check("wrapped draft under a bare prompt row", (r["state"], r["sub"]), ("input-busy", "draft or hint?"))
r = app.classify_pane("claude", "❯ press up to edit queued messages\n")
check("queued placeholder", (r["state"], r["sub"]), ("idle", "queued"))
r = app.classify_pane("claude", "⏵⏵ bypass permissions · esc to interrupt\n")
check("busy footer and no prompt row is working", (r["state"], "no prompt row" in r["detail"]), ("working", True))
check("_working with a transcript that has no age", "no transcript to compare" in app._working({}, {"age": None})["detail"])
# S4 draft guard: a boxed composer (opencode) and the engines' own placeholders (cct engines._composer_rows / _not_hint)
def _box(text, eng="opencode"):
    return livestate._box_text(livestate._rows(text), config.PHRASES[eng])


check("_box_text reads the in-box draft, never the status line", _box("  ┃\n  ┃  a human draft\n  ┃\n  ┃  Build · fake-m Fake\n  ╹▀▀▀\n"), "a human draft")
check("_box_text: an empty box is empty", _box("  ┃\n  ┃\n  ┃  Build · fake-m Fake\n  ╹▀▀▀\n"), "")
check("_box_text: a right-aligned badge row is not a draft", _box("  ┃                          /tmp/proj\n  ┃  a draft\n  ┃  Build · fake-m Fake\n  ╹▀▀▀\n"), "a draft")
check("_box_text: a row without the bar above the box ends the composer", _box("a chat row\n  ┃  a draft\n  ┃  Build · fake-m Fake\n  ╹▀▀▀\n"), "a draft")
check("_box_text: no box on screen", _box("just chat\n"), "")
check("_box_text: an engine without a box", _box("  ┃  a draft\n  ╹▀▀┃\n", "claude"), "")
check("_not_hint: the engine's own placeholder is not a draft", livestate._not_hint(config.PHRASES["codex"], "Ask Codex to do anything"), "")
check(
    "_not_hint: a draft that STARTS with the placeholder stays a draft (never cleared by a send)",
    livestate._not_hint(config.PHRASES["codex"], "ask codex to do anything about the flaky test"),
    "ask codex to do anything about the flaky test",
)
r = app.classify_pane("opencode", "  ┃  a draft\n  ┃  Build · fake-m Fake\n  ╹▀▀▀\n  tab agents  ctrl+p commands\n")
check("a boxed draft reads input-busy", (r["state"], r["sub"]), ("input-busy", "draft or hint?"))
sys.exit(1 if bad else 0)
