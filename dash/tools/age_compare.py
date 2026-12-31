#!/usr/bin/env python3
"""Acceptance check: does `cct top --json` age agree with the last real message in each session's transcript?

Truth = the dashboard's msg_ts (last non-sidechain user/assistant row of the terminal transcript; app.last_msg_ts), read from
the dashboard on 127.0.0.1:8765 (override with CCT_DASH_URL). Compares local managed (non-unmanaged) claude rows by cct's last_activity_epoch (age string if absent); tolerance max(120 s, 15 %).
Exit 0 when every compared row agrees, 1 otherwise. Run: python3 tools/age_compare.py [--list]"""
import json, os, re, subprocess, sys, time, urllib.request

URL = os.environ.get("CCT_DASH_URL", "http://127.0.0.1:8765")
UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

def secs(a):
    m = re.fullmatch(r"(\d+)([smhdw])", str(a or ""))
    return int(m[1]) * UNIT[m[2]] if m else None

rows = {r["name"]: r for r in json.load(urllib.request.urlopen(URL + "/api/sessions", timeout=60))["rows"]}
top = json.loads(subprocess.run(["cct", "top", "--json"], capture_output=True, text=True, timeout=120).stdout)
now = time.time()
n, bad = 0, []
for t in top:
    r = rows.get(t["name"])
    if not r or r.get("remote") or r.get("engine") != "claude" or not r.get("msg_ts") or t.get("kind") == "unmanaged":
        continue  # unmanaged rows are old transcripts that only share a name with a managed session
    a = now - t["last_activity_epoch"] if t.get("last_activity_epoch") else secs(t.get("age"))
    real = now - r["msg_ts"]
    if a is None:
        continue
    n += 1
    if abs(a - real) > max(120, 0.15 * real):
        bad.append((t["name"], t.get("age"), round(real / 3600, 1), r["state"]))
print(f"compared {n} local claude rows: {n - len(bad)} agree, {len(bad)} disagree")
if "--list" in sys.argv:
    for name, age, real_h, st in sorted(bad):
        print(f"  {name:40} cct says {age:>5}   real {real_h}h   {st}")
sys.exit(1 if bad else 0)
