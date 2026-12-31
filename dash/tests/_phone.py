"""Shared by the UI tests: on a PHONE (coarse pointer, <= 760 px) Enter in a chat composer is a newline and the paper-plane button sends; elsewhere Enter sends."""
def is_phone(pg):
    return pg.evaluate("matchMedia('(pointer:coarse) and (max-width:760px)').matches")
def submit_full(pg):
    """send the full-screen chat's composer"""
    if is_phone(pg): pg.locator(".cw.full .cwsend").click()
    else: pg.keyboard.press("Enter")
def to_dashboard(pg):
    """On a phone the Recent chats list is the home screen and covers the dashboard; a test that works on the dashboard goes there first (the 'dashboard' button of the list)."""
    if pg.evaluate("matchMedia('(max-width:760px)').matches&&typeof DK!=='undefined'&&!!window.__dkReady"):
        pg.evaluate("DK.pdash=true;dkRender()"); pg.wait_for_timeout(150)
def seed_dock(pg, open_=(), min_=(), expanded=False):
    """A dock window state is per device now (never read from the server): seed THIS browser's localStorage before the page loads (only when it has none yet, so a reload keeps what the page itself saved)."""
    import json as _j
    pg.add_init_script("if(!localStorage.getItem('cctdock'))localStorage.setItem('cctdock'," + _j.dumps(_j.dumps({"open": list(open_), "min": list(min_), "expanded": bool(expanded)})) + ")")
