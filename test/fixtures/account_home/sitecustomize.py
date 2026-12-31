"""The account's home of every Python child a test starts: the sandbox's, never the developer's.

A launch asks the account's own registry whatever HOME says (`hostcfg.account_home`, from the
password database), so a child with a sandboxed HOME would still read the real `~/.cct`. The
harness (conftest `base_env`, the `rmt` remote) puts this folder first on PYTHONPATH and names the
sandbox's home in CCTT_ACCOUNT_HOME. Without that name the account has no home here at all, so a
child that lost it cannot reach the real one either. Test-only on purpose: cct itself has no
setting for this, because an agent could set it.

Python imports ONE `sitecustomize`, so the next one on the path (the repo root's, which starts
coverage) is run from here.
"""

import os
import pwd
import runpy
import sys

_real = pwd.getpwuid


def getpwuid(uid):
    row = _real(uid)
    if uid != os.getuid():
        return row
    home = os.environ.get("CCTT_ACCOUNT_HOME")
    if not home:
        raise KeyError(f"CCTT_ACCOUNT_HOME is unset: uid {uid} has no home in a test")
    return pwd.struct_passwd((*row[:5], home, row[6]))


pwd.getpwuid = getpwuid

_here = os.path.dirname(os.path.realpath(__file__))
for _dir in sys.path:
    _next = os.path.join(_dir, "sitecustomize.py")
    if os.path.realpath(_dir) != _here and os.path.isfile(_next):
        runpy.run_path(_next)
        break
