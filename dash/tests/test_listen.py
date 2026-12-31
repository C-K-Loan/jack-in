#!/usr/bin/env python3
"""The dashboard listens on the tailnet only when asked: unset = loopback only (12-31 audit H1: the page
carries the send token, so every tailnet device that could open it could drive the agents)."""
import _bootstrap  # noqa: F401  (isolate the host profile before importing srv)
import _t
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from srv import listen

check = _t.checker("tl", width=70, sep="  expected ", want_default=False)
for raw, want in (("1", True), ("0", False), ("", False), ("yes", False)):
    check(f"CCT_DASH_TAILNET={raw!r}, no CCT_DASH_BIND", listen.tailnet({}, lambda k, r=raw: r), want)
check("CCT_DASH_BIND set wins over CCT_DASH_TAILNET=1", listen.tailnet({"CCT_DASH_BIND": "loopback"}, lambda k: "1"), False)
asked = []
listen.tailnet({}, lambda k: asked.append(k) or "")
check("the key it reads", asked, ["CCT_DASH_TAILNET"])
# the real reader: environment first, then the cct profile file
d = tempfile.mkdtemp()
prof = os.path.join(d, "config")
with open(prof, "w") as fh:
    fh.write("CCT_DASH_TAILNET=1\n")
old = {k: os.environ.pop(k, None) for k in ("CCT_DASH_TAILNET", "CCT_DASH_BIND", "CCT_PROFILE")}
try:
    os.environ["CCT_PROFILE"] = prof
    check("from the profile file", listen.tailnet(), True)
    os.environ["CCT_DASH_BIND"] = "loopback"
    check("from the profile, CCT_DASH_BIND set", listen.tailnet(), False)
    del os.environ["CCT_DASH_BIND"]
    os.environ["CCT_PROFILE"] = os.path.join(d, "none")
    check("no profile, nothing set = loopback only", listen.tailnet(), False)
finally:
    for k, v in old.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
print("all passed" if not check.bad else f"FAILED: {check.bad}")
check.finish()
