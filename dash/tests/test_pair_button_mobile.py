#!/usr/bin/env python3
"""The "Pair a phone" button is visible and tappable on an iPhone-sized viewport without opening the filters (the human pairs from Safari on the phone). Browser test: host-b only."""
import _bootstrap  # noqa: F401
import os, socket, subprocess, sys, tempfile, time
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("skip: playwright not installed"); sys.exit(0)
d = tempfile.mkdtemp()
with socket.socket() as sk:
    sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]
env = {**os.environ, "CCT_DASH_PORT": str(port), "CCT_DASH_BIND": "loopback", "CCT_DASH_FAVS": f"{d}/f.json", "CCT_DASH_UPLOADS": f"{d}/u", "CCT_DASH_ANSWERS": f"{d}/a.json",
       "CCT_DASH_STATUS_DIR": f"{d}/st", "CCT_DASH_NUDGE_LOG": f"{d}/n.jsonl", "CCT_DASH_NUDGE": "0", "CCT_DASH_DEVICES": f"{d}/dev.json"}
srv = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0
try:
    for _ in range(60):
        try: socket.create_connection(("127.0.0.1", port), 1).close(); break
        except OSError: time.sleep(1)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True); pg.goto(f"http://127.0.0.1:{port}/")
        pg.wait_for_selector("#pairbtn", state="attached", timeout=60000)
        if pg.locator("text=dashboard ›").count(): pg.click("text=dashboard ›"); pg.wait_for_timeout(500)  # the phone opens on the Recent chats panel; "dashboard" leads to the header
        vis = pg.is_visible("#pairbtn"); print("ok  " if vis else "FAIL", "pair button visible on a 390px phone with the filters closed"); bad += not vis
        pg.click("#pairbtn"); pg.wait_for_function("document.querySelector('#pairout b')", timeout=15000)
        code = pg.inner_text("#pairout b"); ok = len(code) == 8; print("ok  " if ok else "FAIL", "tapping it shows an 8-char code", code); bad += not ok
        b.close()
finally:
    srv.terminate()
print("\nFAILED:", bad) if bad else print("\nall passed"); sys.exit(1 if bad else 0)
