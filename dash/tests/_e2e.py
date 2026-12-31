"""End-to-end harness (USER 12-09: "robustly use the UI"): the REAL dash handler and page on loopback, fed by fixture.py, with ONE thing
scripted: `cct send` (a fake that records its argv and answers the rc a test asks for). Nothing else is mocked, so a regression anywhere between
the composer and the `cct send` argv (or in the label that rc paints) fails here, unlike the route-mocked tests.
    d = Dash(); d.rc["alpha-dev-1"] = 5; pg = d.page(phone=False); d.open_chat(pg, "alpha-dev-1")
Browsers run on host-c only (_nobrowser); a dash test must run through tests/_bootstrap.py (see run_all.sh)."""
import os, sys, types

import _bootstrap  # noqa: F401  (isolate the host profile/DB before importing the app)

D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, D)
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.cache/ms-playwright"))  # fixture.serve moves HOME

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: no playwright")
    sys.exit(0)
import fixture  # noqa: E402

bad = 0


def check(label, ok, extra=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else extra)


class Dash:
    """One fixture dash. `rc[target]` is what a fake `cct send` to that target exits with (default 0); `sends` records every argv."""

    def __init__(self, allow=()):
        self.base, self.app, self.stop = fixture.serve(0)
        self.rc, self.sends, self.errs, self.wakes, self.unfaked = {}, [], [], [], []
        # the Profiles tab reads THIS host (the installed cct's source, `cct roles`): a fixture dash has none of it
        self.app.dashprofiles.local_inputs = lambda: ("", {}, "", [])
        inner = self.app.subprocess.run
        inner_popen = self.app.subprocess.Popen

        def un_faked(cmd):
            """A cct call this fixture does not fake would hit the REAL cct (and the machine's real fleet)."""
            argv = [cmd] if isinstance(cmd, str) else list(cmd)
            if any(a == "cct" or str(a).endswith("/cct") for a in argv if isinstance(a, str)):
                if not any(a in allow for a in argv[1:2]):
                    self.unfaked.append(list(argv))  # the app has `except Exception` sites: the raise can be swallowed
                    raise AssertionError(f"un-faked cct call: {cmd}")

        def run(cmd, **kw):
            if "send" in cmd[:4]:
                self.sends.append(list(cmd))
                return types.SimpleNamespace(returncode=self.rc.get(cmd[-2], 0), stdout="", stderr="")
            if cmd[:1] and str(cmd[0]).split("/")[-1] == "cct":
                if cmd[1:3] == ["org", "runner"]:  # the org runner table: none configured
                    return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")
                if cmd[1:] == ["--version", "--json"]:  # the page's prompts poll asks what this cct can do: nothing extra
                    return types.SimpleNamespace(returncode=0, stdout='{"features": []}', stderr="")
                if cmd[1:2] == ["ls"]:  # the queue-depth refresher thread: an empty fleet
                    return types.SimpleNamespace(returncode=0, stdout="[]", stderr="")
                if cmd[1:2] == ["peek"]:  # a pane tail: the fixture has no live panes
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="no such agent")
                if cmd[1:2] == ["draft"]:  # the composer's draft probe: no live pane here
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="no such agent")
                if cmd[-1:] == ["--detach"]:  # waking a sleeping agent before the send
                    self.wakes.append(list(cmd))
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            un_faked(cmd)
            return inner(cmd, **kw)

        def popen(cmd, *a, **kw):
            un_faked(cmd)
            return inner_popen(cmd, *a, **kw)

        self.app.subprocess.run = run
        self.app.subprocess.Popen = popen
        self.app.verify_attempt = lambda att, now, t_next=None: {"v": "pending", "note": "", "at": None}  # the transcript proof never arrives
        self.p = sync_playwright().start()
        self.browsers = {}

    def page(self, phone=False, voice=None):
        kind = "webkit" if phone else "chromium"
        if kind not in self.browsers:
            self.browsers[kind] = getattr(self.p, kind).launch()
        ctx = self.browsers[kind].new_context(**self.p.devices["iPhone 15"]) if phone else self.browsers[kind].new_context(viewport={"width": 1280, "height": 800})
        if voice is not None:
            import json
            ctx.route("**/api/voice", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "enabled": voice})))
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: self.errs.append(str(e)))
        pg.clock.set_fixed_time(fixture.NOW)
        pg.goto(self.base + "/")
        pg.wait_for_function("window.__dkReady && rows.length>2", timeout=30000)
        return pg

    def open_chat(self, pg, name):
        pg.evaluate("n=>openFullChat(n,'')", name)
        pg.wait_for_selector(".cw.full .cwin textarea", timeout=15000)
        pg.wait_for_function(  # the composer is live and the log is drawn: no fixed sleep
            "(()=>{const t=document.querySelector('.cw.full .cwin textarea');"
            "return t&&!t.disabled&&document.querySelector('.cw.full .cwlog')})()",
            timeout=15000,
        )

    def close(self):
        for b in self.browsers.values():
            b.close()
        self.p.stop()
        self.stop()


def submit(pg, phone):
    """Send the full chat's composer the way a person does: Enter on a desktop, the paper-plane tap on a phone."""
    if phone:
        pg.tap(".cw.full .cwsend")
    else:
        pg.keyboard.press("Enter")


def wait_for(pg, js, ms=20000):
    try:
        pg.wait_for_function(js, timeout=ms)
        return True
    except Exception:
        return False


def res_text(pg):
    return pg.evaluate("[...document.querySelectorAll('.cw.full .cwres,.cw.full .m.pend')].map(e=>e.textContent).join(' | ')")
