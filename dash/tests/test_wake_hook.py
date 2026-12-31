#!/usr/bin/env python3
"""CCT_DASH_WAKE_HOOK `<host alias>=<command>` names the one hook that wakes a sleeping host; no host or script is built in."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import os, sys
sys.path.insert(0, os.environ.get("DASH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else repr(got)[:500])
check("a host and its command, ~ expanded", app.wake_hooks("host-a=~/bin/wake --no-wait"), {"host-a": [os.path.expanduser("~/bin/wake"), "--no-wait"]})
check("unset: no hook", app.wake_hooks(""), {})
check("no command: no hook", app.wake_hooks("host-a="), {})
check("no host: no hook", app.wake_hooks("=/bin/true"), {})
check("an unbalanced quote: no hook, no crash", app.wake_hooks("host-a=/bin/true 'x"), {})
check("no '=': no hook", app.wake_hooks("/bin/true"), {})
sys.exit(1 if bad else 0)
