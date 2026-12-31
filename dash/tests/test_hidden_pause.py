#!/usr/bin/env python3
"""M19: a hidden tab polls nothing. Every setInterval/loop in the page that touches the network must be guarded by vis(); this static check keeps it that way (the three
unguarded timers left are pure-UI: the mic timer, the stale-build reload check and two tooltip cleaners; live dictation's part cutter must run hidden; a live call's clock and its keep-alive ping
must run hidden too, or the call drops when USER looks at another tab: they start only inside a call the human tapped and stop with it).."""
from _page import page_source
import _bootstrap  # isolate the host profile/DB before importing the app
import os, re, sys
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
html = page_source()
import _check
from _check import check
unguarded = [l.strip()[:90] for l in html.splitlines() if "setInterval(" in l and "vis()" not in l]
allowed = ("MIC.tick", "L.timer=setInterval", "L.tick=setInterval", "setInterval(tryStaleReload", "setInterval(()=>{if(tipEl", "PCALL.timer=setInterval(pcRender", "PCALL.ping=setInterval(")
bad_ones = [l for l in unguarded if not any(a in l for a in allowed)]
check("every setInterval that is not pure-UI is guarded by vis()", not bad_ones, str(bad_ones))
check("favourites poll is guarded", "setInterval(()=>{if(vis())loadFavs()},60000)" in html)
sys.exit(1 if _check.bad else 0)
