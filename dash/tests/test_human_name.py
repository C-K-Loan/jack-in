#!/usr/bin/env python3
"""CCT_HUMAN_NAME: no person's name in the page or in the dash's messages to agents unless it is configured. Unset = "needs you" / "The human answers"; set (env or profile) = that name, escaped for the page."""
import os
import subprocess
import sys

import _bootstrap  # isolate the host profile/DB before importing the app  # noqa: F401

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here)); sys.path.insert(0, os.path.dirname(os.path.dirname(here)))
import app

bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:96} -> {got!r}"[:240] + ("" if ok else f"   expected {want!r}"))
H = app.HTML
check("default: the page's name constant is empty (placeholder filled)", 'const HN0="",' in H and "__HUMAN_NAME__" not in H and "__HU__" not in H and "__AFK__" not in H and "__SLEEP__" not in H)
check("default: AFK button and box are neutral", ">😴 AFK</button>" in H and "<b>YOU ARE SLEEPING / AFK</b>" in H)
check("default: the state link says waiting on you", "waiting on you, in flight" in H)
SP = app.state_page()
check("default: the /state page says waiting on you and a neutral need pill", ("Waiting on you <" in SP, 'const HN0="",' in SP, 'need ${HN||"you"}' in SP, "__HU__" not in SP and "__HUMAN_NAME__" not in SP), (True, True, True, True))
check("default: a message to an agent says the human", app.item_action_text("yn", "q", "f", "yes").startswith('The human answered YES'))
check("default: the AFK text and tag", app.AFK_TEXT.startswith("[HUMAN AFK] The human is sleeping") and "needs the human:" in app.AFK_TEXT)
check("default: the stale-ask nudge says the human", "the human cannot tell" in app.stale_ask_text("needs", "x", 0, 5 * 86400))
from srv.config import human_ref

check("human_ref: neutral, capitalised", (human_ref(), human_ref(True)), ("the human", "The human"))
import srv.reports

_saved = srv.reports.HUMAN_NAME
srv.reports.HUMAN_NAME = "Ann<"  # state_page() reads it at call time, so the set case needs no child process
SP = app.state_page()
srv.reports.HUMAN_NAME = _saved
check("set: the /state page carries the name, html- and js-escaped", ("Waiting on Ann&lt; <" in SP, 'const HN0="Ann\\u003c",' in SP, "__HU__" not in SP and "__HUMAN_NAME__" not in SP), (True, True, True))
CHILD = "import _bootstrap, sys; (len(sys.argv) > 1 and open(str(_bootstrap.PROFILE), 'a').write('CCT_HUMAN_NAME=Ann<\\n')); sys.path.insert(0, %r); import app; from srv.config import human_ref; H = app.HTML; print(repr((human_ref(), human_ref(True), 'const HN0=\"Ann\\\\u003c\",' in H, '>😴 Ann&lt; AFK</button>' in H, 'ANN&lt; IS SLEEPING / AFK' in H, 'waiting on Ann&lt;, in flight' in H, app.item_action_text('yn', 'q', 'f', 'no').startswith('Ann< answered NO'), app.AFK_TEXT.startswith('[Ann< AFK] Ann< is sleeping'))))" % os.path.dirname(here)
want = "('Ann<', 'Ann<', True, True, True, True, True, True)"
for how in ("env", "profile"):
    env = dict(os.environ)
    if how == "env":
        env["CCT_HUMAN_NAME"] = "Ann<"
    r = subprocess.run([sys.executable, "-c", CHILD] + ([] if how == "env" else ["profile"]), env=env, cwd=here, capture_output=True, text=True, timeout=120, check=False)
    check(f"set via {how}: name in the page and the messages, html-escaped / js-escaped", r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-300:], want)
# CCT_HUMAN, the label a browser's send is signed with: the account's own ~/.cct/config, never a variable or the HOME of whoever started the dash
from srv import cctnames
os.environ["CCT_HUMAN"] = "mallory"
check("CCT_HUMAN in the environment is ignored", cctnames.human_name(), "user")
(_bootstrap.ACCOUNT / ".cct").mkdir(parents=True)
(_bootstrap.ACCOUNT / ".cct" / "config").write_text("# mine\nCCT_HUMAN='ann'\n")
check("CCT_HUMAN from the account's own config", cctnames.human_name(), "ann")
del os.environ["CCT_HUMAN"]
print("\nall passed" if not bad else f"\n{bad} FAILED"); sys.exit(1 if bad else 0)
