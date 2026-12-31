"""Dormant codex agent: chat view resolves the rollout by MAPPING uuid (same lookup as the table row)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

UID = "01a164e4-4ea3-7bf0-bbfb-543af2bb933a"
d = tempfile.mkdtemp()
f = os.path.join(d, f"rollout-2026-10-22T20-34-06-{UID}.jsonl")
open(f, "w").write(json.dumps({"timestamp": "2026-10-22T20:00:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello dormant"}]}}) + "\n")
app.codex_rollout = lambda u: f if u == UID else None
rows = {"cx": {"name": "cx", "engine": "codex", "mapping_uuid": UID}, "cy": {"name": "cy", "engine": "codex", "mapping_uuid": "nope"}}
app.known_rows = lambda: rows
app.tmux_sessions = lambda: {}
c, p = app.chat_payload("cx")
ok = c == 200 and p["source"] == "transcript" and [i["text"] for i in p["items"]] == ["hello dormant"]
c2, p2 = app.chat_payload("cy")
ok2 = p2["source"] == "none" and "dormant" in p2["note"]
print("dormant codex resolves by mapping uuid:", "ok" if ok else f"FAIL {p}")
print("unknown uuid stays 'none':", "ok" if ok2 else f"FAIL {p2}")
sys.exit(0 if ok and ok2 else 1)
