#!/usr/bin/env python3
"""FINDINGS-chat H + I: no user-visible em-dash in the recording status / failed-voice message (house rule: a colon), and the dead `if(c.pin)try{pin(c)}` in openFullChat is gone (the chat object has no `pin`)."""
import _bootstrap  # noqa: F401  (sandbox paths and HOME)
from _page import page_source
import re, sys
html = page_source()
import _check
from _check import check
check("recording status has no em-dash", " — tap ■ to stop" not in html)
check("failed voice note message has no em-dash", '" — nothing was sent' not in html)
check("the dead c.pin call is gone", "if(c.pin)try{pin(c)}" not in html)
sys.exit(1 if _check.bad else 0)
