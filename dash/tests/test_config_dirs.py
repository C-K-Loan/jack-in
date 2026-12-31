#!/usr/bin/env python3
"""profiles.config_dirs(home): `.claude` plus every `.claude-<account>` dir that exists (cct's account
convention), so the Agent profiles tab is not tied to the literal account `b`."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, sys, tempfile
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
import profiles as P
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

with tempfile.TemporaryDirectory() as h:
    check("blank home: only .claude", P.config_dirs(h), (".claude",))
    os.mkdir(os.path.join(h, ".claude-b"))
    os.mkdir(os.path.join(h, ".claude-work"))
    open(os.path.join(h, ".claude-backup.log"), "w").close()   # a FILE with the prefix is not an account
    os.mkdir(os.path.join(h, ".claude-code-cache-too-long"))   # not the account shape
    check("accounts b and work are found, files and odd names are not", P.config_dirs(h), (".claude", ".claude-b", ".claude-work"))
check("a missing home does not raise", P.config_dirs("/nonexistent-home-xyz"), (".claude",))
sys.exit(1 if bad else 0)
